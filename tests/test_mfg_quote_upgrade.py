"""Unit and Qt-offscreen tests for Track A1: quote bridge, cold-heading routing, UI, IO, and printable A4 cards."""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
import zipfile
from pathlib import Path

import openpyxl
import pymupdf as fitz

from bp2sw.quote_bridge import (
    partition_quote_ready_tasks,
    task_is_quote_ready,
    task_records_to_part_items,
)
from bp2sw.schemas import BlueprintSpec, DrawingDimensionItem, TaskRecord
from mfg_quote.engine import analyze_project
from mfg_quote.exporters import (
    _safe_excel_text,
    export_batch_part_process_details,
    export_per_part_process_excel,
    export_per_part_process_json,
    export_printable_process_cards_html,
    export_printable_process_cards_pdf,
    import_batch_process_details,
    import_per_part_process_file,
    parsed_record_to_override,
)
from mfg_quote.models import AuditFinding, PartItem, ProcessStep, PurchasedItem, ShopRatesConfig

_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u23F0-\u23FA\u2460-\u2473]")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_OWNED_FILES = (
    "bp2sw/quote_bridge.py",
    "mfg_quote/models.py",
    "mfg_quote/engine.py",
    "mfg_quote/exporters.py",
    "mfg_quote/gui/main_window.py",
    "mfg_quote/gui/part_review_panel.py",
    "mfg_quote/gui/process_editor.py",
    "tests/test_mfg_quote_upgrade.py",
)


def _build_cold_heading_tasks() -> list[TaskRecord]:
    specs = [
        (
            "JBG102-72123A",
            "刹车座",
            "FC250",
            345.0,
            "",
            BlueprintSpec(
                drawing_number="JBG102-72123A",
                part_name="刹车座",
                material="FC250",
                blueprint_weight_kg=345.0,
                default_roughness="Ra6.3",
                category="custom_script",
                custom_geometry_summary="大型灰铸铁刹车座 1120×680×420，带润滑油槽及主轴承孔Ø180H7",
                technical_notes=["铸件清砂去应力时效", "底面平面度0.05", "8×M20攻丝", "4处沉孔Ø32"],
                drawing_annotations=[
                    DrawingDimensionItem(label="1120×680×420", dim_type="linear"),
                    DrawingDimensionItem(label="8×M20", dim_type="thread"),
                ],
            ),
        ),
        (
            "JBG101-70001F",
            "主滑板",
            "FCD600",
            238.0,
            "",
            BlueprintSpec(
                drawing_number="JBG101-70001F",
                part_name="主滑板",
                material="FCD600",
                blueprint_weight_kg=238.0,
                default_roughness="Ra1.6",
                category="custom_script",
                custom_geometry_summary="球墨铸铁主滑板 1260×540×140，含2处导槽与润滑油槽，6×Ø22安装孔",
                technical_notes=["滑动面Ra1.6 平行度0.02", "4×M16螺纹孔"],
            ),
        ),
        (
            "JBG103-70006A",
            "大齿轮",
            "FCD700",
            75.5,
            "",
            BlueprintSpec(
                drawing_number="JBG103-70006A",
                part_name="大齿轮",
                material="FCD700",
                blueprint_weight_kg=75.5,
                default_roughness="Ra3.2",
                category="custom_script",
                custom_geometry_summary="球墨铸铁大齿轮 外径Ø520 内孔Ø110H7 厚95 模数m=8 Z=63齿 2处键槽",
                technical_notes=["铸造齿坯无气孔缩松", "齿端倒角去毛刺"],
            ),
        ),
        (
            "JBG103-80025",
            "蜗线斜齿轮(上)",
            "20CrMo",
            2.5,
            "渗碳淬火 58~62HRC",
            BlueprintSpec(
                drawing_number="JBG103-80025",
                part_name="蜗线斜齿轮(上)",
                material="20CrMo",
                blueprint_weight_kg=2.5,
                default_roughness="Ra1.6",
                heat_treatment="渗碳淬火 58~62HRC",
                category="custom_script",
                custom_geometry_summary="蜗线斜齿轮 外径Ø128 内孔Ø38H7 厚42 m=4 齿数Z=28 键槽b=10",
                technical_notes=["渗碳淬火后配对研齿", "Ra0.8内孔精磨"],
            ),
        ),
        (
            "JBG103-50081",
            "成型模后托大螺丝",
            "40Cr",
            0.89,
            "调质 T235",
            BlueprintSpec(
                drawing_number="JBG103-50081",
                part_name="成型模后托大螺丝",
                material="40Cr",
                blueprint_weight_kg=0.89,
                default_roughness="Ra3.2",
                heat_treatment="调质 T235",
                category="custom_script",
                custom_geometry_summary="大螺丝 外径Ø36 总长L=185 外螺纹M30×2 带六角扳手扁方",
                technical_notes=["调质处理T235", "螺纹通止规检验"],
            ),
        ),
    ]
    tasks: list[TaskRecord] = []
    for dno, name, mat, wt, _ht, spec in specs:
        tasks.append(
            TaskRecord(
                task_id=f"ch_{dno}",
                drawing_number=dno,
                part_name=name,
                material=mat,
                bom_qty="1",
                bom_weight_kg=wt,
                calculated_mass_kg=wt,
                image_path="",
                spec_json=spec.model_dump_json(),
            )
        )
    return tasks


class TestQuoteReadyFilter(unittest.TestCase):
    def test_skips_unanalyzed_empty_drawings_and_prevents_fake_cost(self) -> None:
        empty_task = TaskRecord(
            task_id="empty_1",
            drawing_number="UN-001",
            part_name="未识图空白图纸",
            image_path="",
        )
        non_part_task = TaskRecord(
            task_id="np_1",
            drawing_number="ASM-001",
            part_name="总装配图",
            image_path="",
            manual_non_part=True,
        )
        mass_only_task = TaskRecord(
            task_id="m_1",
            drawing_number="M-001",
            part_name="实测件",
            calculated_mass_kg=1.25,
            image_path="",
        )
        bom_mat_only_task = TaskRecord(
            task_id="b_1",
            drawing_number="B-001",
            image_path="",
        )
        bom_data = {
            "B-001": {"drawing_number": "B-001", "part_name": "BOM件", "material": "45", "qty": 2},
            "UN-001": {"drawing_number": "UN-001", "part_name": "空BOM行", "material": "", "weight_kg": 0},
        }

        self.assertFalse(task_is_quote_ready(empty_task, bom_data))
        self.assertFalse(task_is_quote_ready(non_part_task, bom_data))
        self.assertTrue(task_is_quote_ready(mass_only_task, bom_data))
        self.assertTrue(task_is_quote_ready(bom_mat_only_task, bom_data))

        ready, skipped_un = partition_quote_ready_tasks(
            [empty_task, non_part_task, mass_only_task, bom_mat_only_task],
            bom_data=bom_data,
        )
        self.assertEqual([t.drawing_number for t in ready], ["M-001", "B-001"])
        self.assertEqual(skipped_un, 1)  # non-part is excluded, not counted as unanalyzed

        default_parts = task_records_to_part_items(
            [empty_task, non_part_task, mass_only_task, bom_mat_only_task],
            bom_data=bom_data,
        )
        self.assertEqual([p.drawing_no for p in default_parts], ["M-001", "B-001"])

        with_empty = task_records_to_part_items(
            [empty_task, non_part_task, mass_only_task, bom_mat_only_task],
            bom_data=bom_data,
            include_unanalyzed=True,
        )
        self.assertEqual([p.drawing_no for p in with_empty], ["UN-001", "M-001", "B-001"])


class TestCastIronAndColdHeadingRouting(unittest.TestCase):
    def test_jis_cast_iron_grades_resolve_to_casting_blanks(self) -> None:
        grades = (
            "FC150", "FC200", "FC250", "FC300",
            "FCD400", "FCD450", "FCD500", "FCD600", "FCD700",
            "GA350", "GG25", "GGG50",
        )
        rates = ShopRatesConfig.workshop_standard_rates()
        tasks = [
            TaskRecord(
                task_id=f"ci_{g}",
                drawing_number=f"CI-{g}",
                part_name="铸件",
                material=g,
                bom_weight_kg=20.0,
                calculated_mass_kg=20.0,
                image_path="",
            )
            for g in grades
        ]
        parts = task_records_to_part_items(tasks)
        res = analyze_project(parts, [], rates, project_name="JIS铸铁测试")
        for p in res.parts:
            self.assertEqual(p.category, "铸铁件", f"{p.material} should be 铸铁件")
            self.assertIn("铸", p.blank_spec, f"{p.material} got non-casting blank: {p.blank_spec}")
            self.assertNotIn("钢板", p.blank_spec, f"{p.material} must never get steel plate blank")
            preset = rates.resolve_material_preset(p.material, p.category, p.part_type)
            self.assertEqual(preset.category, "铸铁件", f"{p.material} resolved to {preset.code}")

    def test_five_cold_heading_parts_extract_features_and_5_to_8_gbt_steps(self) -> None:
        tasks = _build_cold_heading_tasks()
        parts = task_records_to_part_items(tasks)
        self.assertEqual(len(parts), 5)

        by_dno = {p.drawing_no: p for p in parts}
        # Feature extraction checks
        brake = by_dno["JBG102-72123A"]
        self.assertEqual(brake.part_type, "cast_housing")
        self.assertEqual(brake.category, "铸铁件")
        self.assertEqual(brake.geometry_dims.get("length_mm"), 1120.0)
        self.assertEqual(brake.geometry_dims.get("oil_groove"), 1.0)
        self.assertEqual(brake.geometry_dims.get("has_counterbore"), 1.0)
        self.assertEqual(brake.geometry_dims.get("tapped_hole_count"), 8.0)

        slide = by_dno["JBG101-70001F"]
        self.assertEqual(slide.part_type, "slide_guide")
        self.assertEqual(slide.category, "铸铁件")
        self.assertEqual(slide.geometry_dims.get("oil_groove"), 1.0)

        big_gear = by_dno["JBG103-70006A"]
        self.assertEqual(big_gear.part_type, "gear")
        self.assertEqual(big_gear.part_subtype, "spur_gear")
        self.assertEqual(big_gear.geometry_dims.get("gear_teeth"), 63.0)
        self.assertEqual(big_gear.geometry_dims.get("gear_module"), 8.0)
        self.assertEqual(big_gear.geometry_dims.get("keyway_count"), 2.0)

        bevel = by_dno["JBG103-80025"]
        self.assertEqual(bevel.part_type, "gear")
        self.assertEqual(bevel.part_subtype, "spiral_bevel_gear")
        self.assertEqual(bevel.geometry_dims.get("gear_teeth"), 28.0)
        self.assertIn("CARB60", bevel.heat_treatment)

        screw = by_dno["JBG103-50081"]
        self.assertEqual(screw.part_type, "shaft_revolve")
        self.assertEqual(screw.geometry_dims.get("threaded"), 1.0)
        self.assertIn("T235", screw.heat_treatment)

        # Route & blank checks via engine
        rates = ShopRatesConfig.workshop_standard_rates()
        res = analyze_project(parts, [], rates, project_name="冷镦机试算")
        res_by_dno = {p.drawing_no: p for p in res.parts}

        for dno in (
            "JBG102-72123A",
            "JBG101-70001F",
            "JBG103-70006A",
            "JBG103-80025",
            "JBG103-50081",
        ):
            rp = res_by_dno[dno]
            step_count = len(rp.process_steps)
            self.assertGreaterEqual(step_count, 5, f"{dno} only has {step_count} steps: {[s.name for s in rp.process_steps]}")
            self.assertLessEqual(step_count, 8, f"{dno} has too many steps ({step_count})")
            self.assertGreater(rp.batch_cost, 0.0)
            self.assertGreater(rp.total_process_hours, 0.0)

        for ci_dno in ("JBG102-72123A", "JBG101-70001F", "JBG103-70006A"):
            self.assertIn("铸", res_by_dno[ci_dno].blank_spec)
            self.assertNotIn("钢板", res_by_dno[ci_dno].blank_spec)
            self.assertIn("清砂", res_by_dno[ci_dno].process_steps[0].name)

        bevel_res = res_by_dno["JBG103-80025"]
        ht_idx = next(i for i, s in enumerate(bevel_res.process_steps) if s.step_type == "subcontract_ht")
        grind_idx = next(i for i, s in enumerate(bevel_res.process_steps) if s.workcenter == "精密磨削")
        self.assertLess(ht_idx, grind_idx, "CARB60 carburizing must precede precision grinding/lapping")

    def test_single_letter_dim_regex_rejects_material_ht_and_tolerance_tokens(self) -> None:
        cases = [
            ("NEG-01", "大螺丝", "40Cr", "大螺丝 外径Ø36 总长L=185 外螺纹M30×2 调质T235", {"length_mm": 185.0}, ("thickness_mm",)),
            ("NEG-02", "支架", "HT250", "HT250 支架 外径Ø80 内孔Ø30H7", {}, ("height_mm", "thickness_mm")),
            ("NEG-03", "连接板", "6061", "6061-T6 连接板", {}, ("thickness_mm",)),
            ("NEG-04", "壳体", "QT450", "QT450 壳体 HRC60", {}, ("thickness_mm",)),
            ("NEG-05", "面板", "AL5052", "AL5052 面板", {}, ("length_mm",)),
            ("POS-01", "平板", "Q235-A", "平板 W:120 H=80 ×t10mm", {"width_mm": 120.0, "height_mm": 80.0, "thickness_mm": 10.0}, ()),
            ("POS-02", "盖板", "45", "盖板 L=185mm W=80mm H=35mm T=20mm", {"length_mm": 185.0, "width_mm": 80.0, "height_mm": 35.0, "thickness_mm": 20.0}, ()),
            ("POS-03", "侧板", "Q235-A", "侧板 L:185 mm H:40 MM", {"length_mm": 185.0, "height_mm": 40.0}, ()),
        ]
        tasks = [
            TaskRecord(
                task_id=f"rx_{dno}",
                drawing_number=dno,
                part_name=name,
                material=mat,
                bom_weight_kg=2.0,
                calculated_mass_kg=2.0,
                image_path="",
                spec_json=BlueprintSpec(
                    drawing_number=dno,
                    part_name=name,
                    material=mat,
                    blueprint_weight_kg=2.0,
                    category="custom_script",
                    custom_geometry_summary=summary,
                ).model_dump_json(),
            )
            for dno, name, mat, summary, _want, _forbid in cases
        ]
        by_dno = {p.drawing_no: p for p in task_records_to_part_items(tasks)}
        for dno, _name, _mat, _summary, want, forbid in cases:
            dims = by_dno[dno].geometry_dims
            for k, v in want.items():
                self.assertEqual(dims.get(k), v, f"{dno} expected {k}={v}, got {dims}")
            for bad_k in forbid:
                self.assertNotIn(bad_k, dims, f"{dno} must not extract {bad_k}: {dims}")


class TestExportsImportsAndPrintableCards(unittest.TestCase):
    def _sample_result(self):
        parts = task_records_to_part_items(_build_cold_heading_tasks()[:3])
        rates = ShopRatesConfig.workshop_standard_rates()
        return analyze_project(parts, [], rates, project_name="导出导入测试项目")

    def test_single_xlsx_and_json_roundtrip_and_formula_safety(self) -> None:
        res = self._sample_result()
        part = res.parts[0].model_copy(deep=True)
        part.reviewer_note = "=CMD|'/C calc'!A0"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xlsx_p = export_per_part_process_excel(part, res.rates, res.rates.batch_sets, root / "one.xlsx")
            json_p = export_per_part_process_json(part, res.rates, res.rates.batch_sets, root / "one.json")

            # Verify formula injection escaping in raw Excel cell
            wb = openpyxl.load_workbook(xlsx_p, data_only=False)
            try:
                ws = wb["工艺明细"]
                raw_vals = [str(c.value or "") for row in ws.iter_rows() for c in row]
                self.assertTrue(any(v.startswith("'=CMD") for v in raw_vals))
                self.assertFalse(any(v.startswith("=CMD") for v in raw_vals))
            finally:
                wb.close()

            self.assertEqual(_safe_excel_text("=1+1"), "'=1+1")

            parsed_x = import_per_part_process_file(xlsx_p)
            parsed_j = import_per_part_process_file(json_p)

            self.assertEqual(parsed_x["drawing_no"], part.drawing_no)
            self.assertEqual(len(parsed_x["steps"]), len(part.process_steps))
            self.assertEqual(parsed_x["reviewer_note"], "=CMD|'/C calc'!A0")

            self.assertEqual(parsed_j["drawing_no"], part.drawing_no)
            self.assertEqual(len(parsed_j["steps"]), len(part.process_steps))
            self.assertAlmostEqual(parsed_j["blank_weight_kg"], part.blank_weight_kg, places=3)

            # Negative numeric rejection
            bad_json = root / "bad.json"
            bad_data = json.loads(json_p.read_text(encoding="utf-8"))
            bad_data["steps"][0]["setup_hours"] = -1.5
            bad_json.write_text(json.dumps(bad_data, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                import_per_part_process_file(bad_json)

    def test_batch_export_import_folder_zip_and_zip_slip_rejection(self) -> None:
        res = self._sample_result()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            folder_out = root / "batch_dir"
            info_dir = export_batch_part_process_details(res, folder_out, as_zip=False)
            self.assertEqual(info_dir["part_count"], 3)
            self.assertTrue((folder_out / "工艺与成本汇总总表.xlsx").is_file())
            self.assertTrue((folder_out / "供打印工艺卡" / "全部零件_供打印工艺过程卡合集.pdf").is_file())
            self.assertTrue((folder_out / "供打印工艺卡" / "全部零件_供打印工艺过程卡合集.html").is_file())

            ov_dir, stats_dir = import_batch_process_details(folder_out, res.parts, res.rates)
            self.assertEqual(stats_dir["matched_count"], 3)
            self.assertEqual(len(ov_dir), 3)
            self.assertEqual(stats_dir["errors"], [])

            zip_out = root / "batch.zip"
            info_zip = export_batch_part_process_details(res, zip_out, as_zip=True)
            self.assertTrue(zip_out.is_file())
            self.assertEqual(info_zip["part_count"], 3)
            for p_str in info_zip["excel_files"]:
                self.assertFalse(Path(p_str).is_absolute(), f"Should return relative archive path: {p_str}")

            ov_zip, stats_zip = import_batch_process_details(zip_out, res.parts, res.rates)
            self.assertEqual(stats_zip["matched_count"], 3)
            self.assertEqual(len(ov_zip), 3)
            self.assertEqual(stats_zip["errors"], [])

            # Zip-slip attack rejection
            evil_zip = root / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../escape.json", "{}")
            with self.assertRaises(ValueError):
                import_batch_process_details(evil_zip, res.parts, res.rates)

            abs_zip = root / "abs.zip"
            with zipfile.ZipFile(abs_zip, "w") as zf:
                zf.writestr("/etc/passwd.json", "{}")
            with self.assertRaises(ValueError):
                import_batch_process_details(abs_zip, res.parts, res.rates)

    def test_printable_a4_pdf_and_html_with_and_without_costs(self) -> None:
        res = self._sample_result()
        xss_part = res.parts[0].model_copy(deep=True)
        xss_part.reviewer_note = "<script>alert(1)</script>"
        res_xss = res.model_copy(update={"parts": [xss_part] + list(res.parts[1:])})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf_cost = export_printable_process_cards_pdf(res_xss, root / "cards_cost.pdf", include_costs=True)
            pdf_nocost = export_printable_process_cards_pdf(res_xss, root / "cards_nocost.pdf", include_costs=False)

            doc = fitz.open(str(pdf_cost))
            try:
                self.assertEqual(doc.page_count, 3)
                rect = doc[0].rect
                self.assertAlmostEqual(rect.width, 841.89, delta=2.0)
                self.assertAlmostEqual(rect.height, 595.28, delta=2.0)
                txt0 = doc[0].get_text()
                self.assertIn("机械加工工艺过程卡", txt0)
                self.assertIn("JBG102-72123A", txt0)
                self.assertIn("工时价", txt0)
                self.assertIn("编制", txt0)
                self.assertIn("批准", txt0)
            finally:
                doc.close()

            doc_nc = fitz.open(str(pdf_nocost))
            try:
                self.assertEqual(doc_nc.page_count, 3)
                txt_nc = doc_nc[0].get_text()
                self.assertIn("车间无金额版", txt_nc)
                self.assertNotIn("工时价", txt_nc)
                self.assertNotIn("小计总成本", txt_nc)
            finally:
                doc_nc.close()

            html_cost = export_printable_process_cards_html(res_xss, root / "cards_cost.html", include_costs=True)
            html_nocost = export_printable_process_cards_html(res_xss, root / "cards_nocost.html", include_costs=False)

            h_txt = html_cost.read_text(encoding="utf-8")
            self.assertIn("@page { size: A4 landscape;", h_txt)
            self.assertIn("直接打印 (Ctrl+P)", h_txt)
            self.assertIn("切换：含金额报价 / 车间无金额打印版", h_txt)
            self.assertNotIn("<script>alert(1)</script>", h_txt)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", h_txt)

            h_nc = html_nocost.read_text(encoding="utf-8")
            self.assertIn("车间无金额打印版", h_nc)
            self.assertNotIn("小计总成本", h_nc)
            self.assertNotIn(f"{xss_part.batch_cost:,.2f}", h_nc)

    def test_printable_a4_pdf_preserves_long_cjk_step_description(self) -> None:
        rates = ShopRatesConfig.workshop_standard_rates()
        prep_marker = "（备料基准：球化退火料带锯下料与六面粗铣，超声探伤合格后方能转入粗加工工序）"
        notes_marker = "【材料基础加工要点】"
        tail_phrase = "最终检验尺寸精度与表面粗糙度合格后入库。"
        long_desc = (
            "带锯下料留加工余量3~5mm，毛坯矫直调质处理，严格按图纸基准A/B装夹找正，去除飞边毛刺锐边倒钝"
            f"{prep_marker}。{notes_marker}"
            "冷镦机切刀与模具镶块常用高碳高铬合金工具钢，淬透性高但导热性较差，"
            "粗铣时应采用小切深快进给并充分冷却防止表层硬化烧伤，精加工前须预留0.25~0.35mm磨削余量，"
            "热处理后须逐件复检硬度与变形量，确保关键配合面无裂纹及塌边缺陷，"
            f"{tail_phrase}"
        )
        self.assertGreater(len(long_desc), 160)

        part = PartItem(
            drawing_no="PDF-WRAP-001",
            safe_id="PDF_WRAP_001",
            name="超长工艺说明测试件",
            category="钢件",
            material="Cr12MoV",
            part_type="plate",
            nominal_weight_kg=3.2,
            custom_override_steps=[
                ProcessStep(
                    step_no=10,
                    name="下料与粗加工准备",
                    workcenter="铣削/CNC",
                    equipment="加工中心",
                    description=long_desc,
                    setup_hours=0.5,
                    run_hours_per_unit=1.2,
                ),
            ],
        )
        res = analyze_project([part], [], rates, project_name="PDF长文本换行测试")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for include_costs in (True, False):
                out_pdf = export_printable_process_cards_pdf(
                    res,
                    root / f"long_desc_{int(include_costs)}.pdf",
                    include_costs=include_costs,
                )
                doc = fitz.open(str(out_pdf))
                try:
                    raw_text = "".join(page.get_text() for page in doc)
                finally:
                    doc.close()
                compact_text = "".join(raw_text.split())
                self.assertIn(prep_marker, compact_text, f"include_costs={include_costs} dropped prep marker")
                self.assertIn(notes_marker, compact_text, f"include_costs={include_costs} dropped notes marker")
                self.assertIn(tail_phrase, compact_text, f"include_costs={include_costs} dropped tail phrase")

    def test_printable_a4_pdf_truncates_long_header_metadata_without_blank_cell(self) -> None:
        import logging

        from PIL import Image

        rates = ShopRatesConfig.workshop_standard_rates()
        long_tolerances = (
            "±0.1；±0.2；±0.3；±0.5；±0.8；±1.2；±0.25；垂直度0.02；同轴度0.02；"
            "平面度0.03；平行度0.02；跳动0.015；位置度0.05；对称度0.04；直线度0.02"
        )
        long_features = (
            "含多处阶梯定位轴肩、主轴承配合孔、端面密封油槽、均布安装螺纹孔、沉头孔、"
            "定位销孔及加强筋过渡圆角与退刀槽结构"
        )
        self.assertGreater(len(long_tolerances), 80)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            thumb_p = root / "thumb.png"
            Image.new("RGB", (120, 80), (220, 225, 232)).save(thumb_p, format="PNG")

            part = PartItem(
                drawing_no="PDF-META-001",
                safe_id="PDF_META_001",
                name="超长表头元数据测试件",
                category="钢件",
                material="45",
                part_type="shaft_revolve",
                nominal_weight_kg=2.5,
                roughness="Ra12.5",
                tolerances=long_tolerances,
                features_summary=long_features,
                blueprint_path=str(thumb_p),
            )
            res = analyze_project([part], [], rates, project_name="PDF表头溢出测试")

            captured_warnings: list[str] = []

            class _WarnCollector(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    if record.levelno >= logging.WARNING:
                        captured_warnings.append(record.getMessage())

            exp_logger = logging.getLogger("mfg_quote.exporters")
            collector = _WarnCollector()
            exp_logger.addHandler(collector)
            try:
                out_pdf = export_printable_process_cards_pdf(
                    res,
                    root / "long_header_meta.pdf",
                    include_costs=True,
                    include_thumbnail=True,
                )
            finally:
                exp_logger.removeHandler(collector)

            overflow_warnings = [m for m in captured_warnings if "PDF textbox overflow" in m]
            self.assertEqual(overflow_warnings, [], f"Unexpected overflow warnings: {overflow_warnings}")

            doc = fitz.open(str(out_pdf))
            try:
                txt = doc[0].get_text()
            finally:
                doc.close()

            self.assertIn("Ra12.5", txt)
            self.assertIn("±0.1", txt)
            self.assertIn("...", txt)
            self.assertIn("含多处阶梯", txt)

            # Short multi-line metadata that fits once collapsed must NOT get a spurious "..."
            multiline_part = PartItem(
                drawing_no="PDF-META-ML",
                safe_id="PDF_META_ML",
                name="多行表头测试件",
                category="钢件",
                material="45",
                part_type="shaft_revolve",
                nominal_weight_kg=1.2,
                roughness="Ra12.5",
                tolerances="A\nB\nC\nD",
                features_summary="特征1\n特征2\n特征3\n特征4",
                blueprint_path=str(thumb_p),
            )
            ml_res = analyze_project([multiline_part], [], rates, project_name="PDF多行表头测试")
            captured_warnings.clear()
            exp_logger.addHandler(collector)
            try:
                ml_pdf = export_printable_process_cards_pdf(
                    ml_res,
                    root / "short_multiline_header_meta.pdf",
                    include_costs=True,
                    include_thumbnail=True,
                )
            finally:
                exp_logger.removeHandler(collector)

            self.assertEqual(
                [m for m in captured_warnings if "PDF textbox overflow" in m],
                [],
            )
            ml_doc = fitz.open(str(ml_pdf))
            try:
                ml_txt = ml_doc[0].get_text()
            finally:
                ml_doc.close()

            ml_txt_norm = ml_txt.replace("\xa0", " ")
            self.assertIn("Ra12.5 | A B C D", ml_txt_norm)
            self.assertIn("特征1 特征2 特征3 特征4", ml_txt_norm)
            self.assertNotIn("A B C D...", ml_txt_norm)
            self.assertNotIn("特征1 特征2 特征3 特征4...", ml_txt_norm)
            self.assertNotIn("...", ml_txt_norm)

    def test_subset_batch_export_reaggregates_master_workbook_totals(self) -> None:
        parts = task_records_to_part_items(_build_cold_heading_tasks()[:3])
        rates = ShopRatesConfig.workshop_standard_rates()
        pur = [PurchasedItem(code="M-01", name="伺服电机", qty=1, unit_price_rmb=12000.0, total_price_rmb=12000.0)]
        findings = [
            AuditFinding(severity="WARNING", drawing_no="JBG102-72123A", category="重量", description="子集内", financial_impact_rmb=100.0),
            AuditFinding(severity="CRITICAL", drawing_no="JBG103-70006A", category="漏算", description="子集外", financial_impact_rmb=9999.0),
        ]
        full_res = analyze_project(parts, pur, rates, audit_findings=findings, project_name="子集总表测试")
        chosen_dno = "JBG102-72123A"
        chosen_part = next(p for p in full_res.parts if p.drawing_no == chosen_dno)

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "sub"
            info = export_batch_part_process_details(
                full_res,
                out_dir,
                selected_drawing_nos=[chosen_dno],
                as_zip=False,
                include_printable_pdf=False,
                include_printable_html=False,
                include_master_xlsx=True,
            )
            self.assertEqual(info["part_count"], 1)
            wb = openpyxl.load_workbook(out_dir / "工艺与成本汇总总表.xlsx", data_only=False)
            try:
                ws_ov = wb["总成本与报价汇总"]
                self.assertIn("共 1 种", str(ws_ov["C5"].value))
                self.assertIn(f"单台叶件净重 {chosen_part.effective_weight_kg:.1f} kg", str(ws_ov["C6"].value))
                self.assertEqual(ws_ov["B12"].value, 0.0)
                self.assertIn("0 项", str(ws_ov["C13"].value))
                self.assertIn("共检出 1 项", str(ws_ov["C21"].value))

                ws_aud = wb["原表错漏校验清单"]
                self.assertEqual(ws_aud["B2"].value, chosen_dno)
                self.assertEqual(ws_aud["B3"].value, "共 1 项")

                ws_pur = wb["外购件与标准件报价表"]
                self.assertEqual(ws_pur["A2"].value, "合计")
                self.assertEqual(ws_pur["H2"].value, 0.0)
            finally:
                wb.close()

    def test_custom_rate_roundtrip_and_no_freeze_of_unmodified_overrides(self) -> None:
        res = self._sample_result()
        part = res.parts[0].model_copy(deep=True)
        inhouse_idx = next(i for i, s in enumerate(part.process_steps) if s.step_type == "inhouse")
        part.process_steps[inhouse_idx].custom_rate_rmb_h = 188.5

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. JSON round-trip preserves custom_rate_rmb_h and does NOT freeze unmodified fields
            jp = export_per_part_process_json(part, res.rates, res.rates.batch_sets, root / "custom.json")
            parsed_j = import_per_part_process_file(jp)
            ov_j = parsed_record_to_override(parsed_j, res.rates, base_part=part)
            assert ov_j.custom_steps is not None
            self.assertEqual(ov_j.custom_steps[inhouse_idx].custom_rate_rmb_h, 188.5)
            self.assertIsNone(ov_j.blank_weight_override_kg)
            self.assertIsNone(ov_j.material_price_override)
            self.assertIsNone(ov_j.heat_treat_cost_override)
            self.assertIsNone(ov_j.surface_treat_cost_override)

            # 2. Excel round-trip preserves custom_rate_rmb_h & user edits to 工单价(元/h)
            xp = export_per_part_process_excel(part, res.rates, res.rates.batch_sets, root / "custom.xlsx")
            parsed_x = import_per_part_process_file(xp)
            ov_x = parsed_record_to_override(parsed_x, res.rates, base_part=part)
            assert ov_x.custom_steps is not None
            self.assertEqual(ov_x.custom_steps[inhouse_idx].custom_rate_rmb_h, 188.5)
            self.assertIsNone(ov_x.blank_weight_override_kg)
            self.assertIsNone(ov_x.material_price_override)
            self.assertIsNone(ov_x.heat_treat_cost_override)
            self.assertIsNone(ov_x.surface_treat_cost_override)

            # Edit Excel rate cell directly to 222.0 and modify blank weight
            wb = openpyxl.load_workbook(xp)
            try:
                ws = wb["工艺明细"]
                ws.cell(9 + inhouse_idx, 10, 222.0)
                ws.cell(3, 10, round(part.blank_weight_kg + 10.0, 3))
                wb.save(xp)
            finally:
                wb.close()

            parsed_x2 = import_per_part_process_file(xp)
            ov_x2 = parsed_record_to_override(parsed_x2, res.rates, base_part=part)
            assert ov_x2.custom_steps is not None
            self.assertEqual(ov_x2.custom_steps[inhouse_idx].custom_rate_rmb_h, 222.0)
            self.assertAlmostEqual(ov_x2.blank_weight_override_kg or 0.0, part.blank_weight_kg + 10.0, places=3)
            self.assertIsNone(ov_x2.material_price_override)

            # 3. Unknown equipment_code cleared & 待复审 normalized to 已调整
            parsed_bad_eq = dict(parsed_j)
            bad_steps = [dict(s) for s in parsed_j["steps"]]
            bad_steps[inhouse_idx]["equipment_code"] = "EQ-NONEXISTENT"
            parsed_bad_eq["steps"] = bad_steps
            parsed_bad_eq["review_status"] = "待复审"
            ov_eq = parsed_record_to_override(parsed_bad_eq, res.rates, base_part=part)
            assert ov_eq.custom_steps is not None
            self.assertIsNone(ov_eq.custom_steps[inhouse_idx].equipment_code)
            self.assertEqual(ov_eq.review_status, "已调整")

            # 4. Subsequent ShopRatesConfig update still flows to unmodified material price
            new_rates = res.rates.model_copy(deep=True)
            for m in new_rates.material_catalog:
                if m.code == "HT250":
                    m.price_per_kg = 15.0
            re_res = analyze_project([part], [], new_rates, review_overrides={part.drawing_no: ov_j})
            self.assertFalse(re_res.parts[0].material_price_overridden)
            self.assertAlmostEqual(re_res.parts[0].material_unit_price, 15.0, places=2)


class TestZeroEmojiAllOwnedFiles(unittest.TestCase):
    def test_zero_emojis_in_all_eight_owned_files(self) -> None:
        for rel in _OWNED_FILES:
            fpath = _REPO_ROOT / rel
            self.assertTrue(fpath.is_file(), f"Missing owned file: {rel}")
            text = fpath.read_text(encoding="utf-8")
            m = _EMOJI_RE.search(text)
            if m is not None:
                self.fail(f"Forbidden emoji {m.group(0)!r} found in {rel}")


class TestQtGuiOffscreenSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_main_window_review_panel_and_process_editor_smoke(self) -> None:
        from mfg_quote.gui.main_window import MainWindow
        from mfg_quote.gui.process_editor import ProcessEditorWidget

        parts = task_records_to_part_items(_build_cold_heading_tasks()[:2])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            exp_dir = root / "exp"
            wb = MainWindow(config_dir=cfg_dir, auto_load_default=False, embedded=True)
            try:
                # 1. Empty sync shows non-blocking banner
                wb.load_external_parts([], project_name="空项目", export_dir=exp_dir, skipped_unanalyzed_count=3)
                self.app.processEvents()
                self.assertFalse(wb.empty_parts_banner.isHidden())
                self.assertIn("暂无已识图或含 BOM 的零件", wb.empty_parts_banner.text())

                # 2. Populated sync with skipped count
                wb.load_external_parts(parts, project_name="冷镦测试", export_dir=exp_dir, skipped_unanalyzed_count=2)
                self.app.processEvents()
                self.assertFalse(wb.empty_parts_banner.isHidden())
                self.assertIn("已自动跳过 2 项", wb.empty_parts_banner.text())
                self.assertEqual(wb.parts_table.columnCount(), 17)
                self.assertEqual(wb.parts_table.horizontalHeaderItem(0).text(), "选")
                self.assertEqual(wb.parts_table.horizontalHeaderItem(8).text(), "综合工单价(元/h)")
                self.assertEqual(wb.parts_table.horizontalHeaderItem(13).text(), "小计总成本(元)")

                # 3. Select all / deselect all
                wb._on_select_all_parts()
                self.assertEqual(len(wb.selected_or_filtered_drawing_nos()), 2)
                wb._on_deselect_all_parts()
                self.assertEqual(len(wb._checked_drawing_nos), 0)

                # 4. Process-only toggle hides cost columns and cost KPI cards
                wb.set_process_only_mode(True)
                self.app.processEvents()
                self.assertEqual(wb.btn_process_only_mode.text(), "显示成本报价")
                for c in (8, 9, 10, 11, 12, 13):
                    self.assertTrue(wb.parts_table.isColumnHidden(c))
                self.assertTrue(wb._kpi_card_quote.isHidden())
                self.assertTrue(wb.review_panel.steps_table.isColumnHidden(7))
                self.assertTrue(wb.review_panel.steps_table.isColumnHidden(8))
                self.assertIn("仅看加工工艺", wb.review_panel.cost_summary_label.text())

                wb.set_process_only_mode(False)
                self.app.processEvents()
                self.assertEqual(wb.btn_process_only_mode.text(), "仅看加工工艺")
                self.assertFalse(wb.parts_table.isColumnHidden(13))
                self.assertFalse(wb._kpi_card_quote.isHidden())
                self.assertIn("材料成本", wb.review_panel.cost_summary_label.text())

                # 5. Review panel buttons exist
                self.assertEqual(wb.review_panel.btn_export_part.text(), "导出本件明细")
                self.assertEqual(wb.review_panel.btn_import_part.text(), "导入本件明细")
                self.assertEqual(wb.review_panel.btn_print_card.text(), "打印工艺卡")

                # 6. Headless batch export/import wrapper via MainWindow
                zip_p = root / "ui_batch.zip"
                summary = wb.batch_export_process_details(zip_p, as_zip=True)
                self.assertEqual(summary["part_count"], 2)
                stats = wb.batch_import_process_details_from(zip_p)
                self.assertEqual(stats["matched_count"], 2)

                # 7. ProcessEditorWidget explicit 7 columns & summary bar
                assert wb.result is not None
                pe = ProcessEditorWidget(config_dir=cfg_dir, rates=wb._rates)
                pe.set_parts(wb.result.parts)
                self.assertEqual(pe.steps_table.columnCount(), 7)
                self.assertEqual(pe.steps_table.horizontalHeaderItem(2).text(), "工种/设备")
                self.assertEqual(pe.steps_table.horizontalHeaderItem(5).text(), "工单价(元/h)")
                self.assertEqual(pe.steps_table.horizontalHeaderItem(6).text(), "工时价(元)")
                self.assertIn("综合工单价", pe.summary_label.text())
                pe.deleteLater()
            finally:
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()


class TestBaseMaterialMachiningMasterData(unittest.TestCase):
    def test_legacy_catalog_load_and_new_fields_roundtrip_and_cr12mov_resolution(self) -> None:
        rates = ShopRatesConfig.workshop_standard_rates()
        # 1. Default catalog includes all expected entries + Cr12MoV with opt-in blank HT/SF
        cr12 = rates.get_material("Cr12MoV")
        self.assertIsNotNone(cr12)
        assert cr12 is not None
        self.assertAlmostEqual(cr12.machinability_factor, 1.45, places=2)
        self.assertEqual(cr12.default_heat_treatment, "")
        self.assertEqual(cr12.default_surface_finish, "")
        self.assertTrue(bool(cr12.default_blank_form))
        self.assertTrue(bool(cr12.default_pre_process))
        self.assertTrue(bool(cr12.base_machining_notes))
        for m in rates.material_catalog:
            self.assertEqual(m.default_heat_treatment, "", f"{m.code} should default HT empty")
            self.assertEqual(m.default_surface_finish, "", f"{m.code} should default SF empty")

        # Cr12MoV / SKD11 resolution & profile pricing
        self.assertEqual(rates.resolve_material_preset("Cr12MoV").code, "Cr12MoV")
        self.assertEqual(rates.resolve_material_preset("SKD11").code, "Cr12MoV")
        self.assertEqual(rates.resolve_material_preset("D2").code, "Cr12MoV")
        self.assertAlmostEqual(
            ShopRatesConfig.factory_flat_40_rates().get_material("Cr12MoV").price_per_kg, 22.0
        )
        self.assertAlmostEqual(
            ShopRatesConfig.factory_flat_40_rates().get_material("20CrMo").price_per_kg, 9.8
        )
        self.assertAlmostEqual(
            ShopRatesConfig.high_tier_outsource_rates().get_material("Cr12MoV").price_per_kg, 28.0
        )
        self.assertAlmostEqual(
            ShopRatesConfig.high_tier_outsource_rates().get_material("20CrMo").price_per_kg, 12.5
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 2. Legacy material_catalog.json missing all 6 new fields
            legacy_p = root / "legacy_materials.json"
            legacy_p.write_text(
                json.dumps(
                    [
                        {
                            "code": "OLD-ST",
                            "name": "旧版钢材",
                            "category": "钢件",
                            "keywords": "OLD-ST",
                            "density_g_cm3": 7.85,
                            "price_per_kg": 6.2,
                            "blank_ratio": 1.16,
                            "notes": "旧版配置",
                        }
                    ],
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            legacy_loaded = ShopRatesConfig.load_material_catalog(legacy_p)
            self.assertEqual(len(legacy_loaded), 1)
            self.assertAlmostEqual(legacy_loaded[0].machinability_factor, 1.0, places=2)
            self.assertEqual(legacy_loaded[0].default_blank_form, "")
            self.assertEqual(legacy_loaded[0].default_pre_process, "")
            self.assertEqual(legacy_loaded[0].default_heat_treatment, "")
            self.assertEqual(legacy_loaded[0].default_surface_finish, "")
            self.assertEqual(legacy_loaded[0].base_machining_notes, "")

            # 3. Full save/load & preset-bundle round-trip of all 6 new fields
            custom_rates = ShopRatesConfig.workshop_standard_rates()
            target_m = custom_rates.get_material("45")
            assert target_m is not None
            target_m.machinability_factor = 1.37
            target_m.default_blank_form = "定制锻件圆坯"
            target_m.default_pre_process = "正火超声探伤"
            target_m.default_heat_treatment = "T235"
            target_m.default_surface_finish = "发蓝"
            target_m.base_machining_notes = "先粗车再调质后精磨"

            mat_p = custom_rates.save_material_catalog(root / "material_catalog.json")
            reloaded_mats = ShopRatesConfig.load_material_catalog(mat_p)
            m45 = next(m for m in reloaded_mats if m.code == "45")
            self.assertAlmostEqual(m45.machinability_factor, 1.37, places=2)
            self.assertEqual(m45.default_blank_form, "定制锻件圆坯")
            self.assertEqual(m45.default_pre_process, "正火超声探伤")
            self.assertEqual(m45.default_heat_treatment, "T235")
            self.assertEqual(m45.default_surface_finish, "发蓝")
            self.assertEqual(m45.base_machining_notes, "先粗车再调质后精磨")

            bundle_p = custom_rates.export_preset_bundle(root / "bundle.json")
            reloaded_bundle = ShopRatesConfig.import_preset_bundle(bundle_p)
            mb45 = reloaded_bundle.get_material("45")
            assert mb45 is not None
            self.assertAlmostEqual(mb45.machinability_factor, 1.37, places=2)
            self.assertEqual(mb45.default_blank_form, "定制锻件圆坯")
            self.assertEqual(mb45.default_pre_process, "正火超声探伤")
            self.assertEqual(mb45.default_heat_treatment, "T235")
            self.assertEqual(mb45.default_surface_finish, "发蓝")
            self.assertEqual(mb45.base_machining_notes, "先粗车再调质后精磨")

    def test_machinability_factor_scales_cutting_only_and_skips_overrides(self) -> None:
        rates_base = ShopRatesConfig.workshop_standard_rates()
        p304 = PartItem(
            drawing_no="MF-304",
            safe_id="MF_304",
            name="不锈钢轴",
            category="钢件",
            material="304",
            part_type="shaft_revolve",
            nominal_weight_kg=2.0,
            geometry_dims={"outer_d": 40.0, "total_length": 200.0},
        )
        p6061 = p304.model_copy(update={"drawing_no": "MF-6061", "safe_id": "MF_6061", "material": "6061", "category": "有色金属"})
        res_cmp = analyze_project([p304, p6061], [], rates_base)
        by_dno = {p.drawing_no: p for p in res_cmp.parts}
        self.assertGreater(by_dno["MF-304"].total_process_hours, by_dno["MF-6061"].total_process_hours)
        self.assertGreater(by_dno["MF-304"].machining_cost, by_dno["MF-6061"].machining_cost)

        # Custom factor 1.0 -> 1.5 scales cutting run_hours_per_unit, leaves setup & 装配调试 unscaled
        rates_10 = ShopRatesConfig.workshop_standard_rates()
        rates_15 = ShopRatesConfig.workshop_standard_rates()
        m10 = rates_10.get_material("45")
        m15 = rates_15.get_material("45")
        assert m10 is not None and m15 is not None
        m10.machinability_factor = 1.0
        m15.machinability_factor = 1.5

        shaft = PartItem(
            drawing_no="MF-45",
            safe_id="MF_45",
            name="调质主轴",
            category="钢件",
            material="45",
            part_type="shaft_revolve",
            heat_treatment="T235",
            nominal_weight_kg=2.5,
            geometry_dims={"outer_d": 45.0, "total_length": 220.0},
        )
        r10 = analyze_project([shaft], [], rates_10).parts[0]
        r15 = analyze_project([shaft], [], rates_15).parts[0]
        self.assertEqual(len(r10.process_steps), len(r15.process_steps))
        for s10, s15 in zip(r10.process_steps, r15.process_steps):
            self.assertAlmostEqual(s10.setup_hours, s15.setup_hours, places=4)
            if s10.step_type == "inhouse" and s10.workcenter in ("下料切割", "车削", "铣削/CNC", "大型龙门镗铣", "钻攻插槽", "精密磨削"):
                self.assertAlmostEqual(s15.run_hours_per_unit, s10.run_hours_per_unit * 1.5, delta=0.0005)
            elif s10.workcenter in ("铆焊", "装配调试"):
                self.assertAlmostEqual(s15.run_hours_per_unit, s10.run_hours_per_unit, places=4)

        # Custom override steps must NOT be scaled
        override_steps = [
            ProcessStep(
                step_no=10,
                name="人工CNC精铣",
                workcenter="铣削/CNC",
                setup_hours=0.5,
                run_hours_per_unit=1.0,
            ),
            ProcessStep(
                step_no=20,
                name="人工铆焊",
                workcenter="铆焊",
                setup_hours=0.25,
                run_hours_per_unit=0.5,
            ),
        ]
        ov_part = shaft.model_copy(update={"custom_override_steps": override_steps})
        rov = analyze_project([ov_part], [], rates_15).parts[0]
        self.assertAlmostEqual(rov.process_steps[0].run_hours_per_unit, 1.0, places=4)
        self.assertAlmostEqual(rov.process_steps[1].run_hours_per_unit, 0.5, places=4)

    def test_default_treatments_respect_explicit_drawing_and_waiver_notes(self) -> None:
        rates = ShopRatesConfig.workshop_standard_rates()
        m45 = rates.get_material("45")
        assert m45 is not None
        m45.default_heat_treatment = "T235"
        m45.default_surface_finish = "发蓝"

        p_auto = PartItem(
            drawing_no="DT-AUTO",
            safe_id="DT_AUTO",
            name="普通轴",
            category="钢件",
            material="45",
            part_type="shaft_revolve",
            nominal_weight_kg=1.5,
        )
        p_waive_ht = p_auto.model_copy(update={"drawing_no": "DT-NOHT", "safe_id": "DT_NOHT", "tech_notes": ["本件不热处理"]})
        p_waive_ht2 = p_auto.model_copy(update={"drawing_no": "DT-NOHT2", "safe_id": "DT_NOHT2", "tech_notes": ["免热处理"]})
        p_waive_sf = p_auto.model_copy(update={"drawing_no": "DT-NOSF1", "safe_id": "DT_NOSF1", "tech_notes": ["不喷漆"]})
        p_waive_sf2 = p_auto.model_copy(update={"drawing_no": "DT-NOSF2", "safe_id": "DT_NOSF2", "tech_notes": ["不发蓝"]})
        p_waive_sf3 = p_auto.model_copy(update={"drawing_no": "DT-NOSF3", "safe_id": "DT_NOSF3", "tech_notes": ["表面本色"]})
        p_explicit = p_auto.model_copy(
            update={
                "drawing_no": "DT-EXP",
                "safe_id": "DT_EXP",
                "heat_treatment": "48HRC",
                "surface_finish": "镀铬",
                "explicit_heat_treat_in_json": True,
                "explicit_surface_treat_in_json": True,
            }
        )
        p_explicit_empty = p_auto.model_copy(
            update={
                "drawing_no": "DT-EXP-EMPTY",
                "safe_id": "DT_EXP_EMPTY",
                "explicit_heat_treat_in_json": True,
                "explicit_surface_treat_in_json": True,
            }
        )

        res = analyze_project(
            [p_auto, p_waive_ht, p_waive_ht2, p_waive_sf, p_waive_sf2, p_waive_sf3, p_explicit, p_explicit_empty],
            [],
            rates,
        )
        by_dno = {p.drawing_no: p for p in res.parts}
        self.assertEqual(by_dno["DT-AUTO"].heat_treatment, "T235")
        self.assertEqual(by_dno["DT-AUTO"].surface_finish, "发蓝")
        self.assertGreater(by_dno["DT-AUTO"].heat_treat_cost, 0.0)
        self.assertGreater(by_dno["DT-AUTO"].surface_treat_cost, 0.0)
        self.assertEqual(by_dno["DT-NOHT"].heat_treatment, "")
        self.assertEqual(by_dno["DT-NOHT2"].heat_treatment, "")
        self.assertEqual(by_dno["DT-NOSF1"].surface_finish, "")
        self.assertEqual(by_dno["DT-NOSF2"].surface_finish, "")
        self.assertEqual(by_dno["DT-NOSF3"].surface_finish, "")
        self.assertEqual(by_dno["DT-EXP"].heat_treatment, "48HRC")
        self.assertEqual(by_dno["DT-EXP"].surface_finish, "镀铬")
        self.assertEqual(by_dno["DT-EXP-EMPTY"].heat_treatment, "")
        self.assertEqual(by_dno["DT-EXP-EMPTY"].surface_finish, "")

    def test_blank_form_pre_process_and_notes_flow_into_route_and_printable_cards(self) -> None:
        rates = ShopRatesConfig.workshop_standard_rates()
        # 1. No-dims fallback blank_spec honors default_blank_form
        part_nodims = PartItem(
            drawing_no="FLOW-CR12-ND",
            safe_id="FLOW_CR12_ND",
            name="冷镦切刀毛坯",
            category="钢件",
            material="Cr12MoV",
            part_type="plate",
            nominal_weight_kg=1.2,
        )
        # 2. Multi-step part (t=25mm triggers saw + milling) distributes pre_process & machining notes cleanly
        part = PartItem(
            drawing_no="FLOW-CR12",
            safe_id="FLOW_CR12",
            name="冷镦切刀",
            category="钢件",
            material="Cr12MoV",
            part_type="plate",
            nominal_weight_kg=1.2,
            geometry_dims={"thickness_mm": 25.0},
        )
        res_nd = analyze_project([part_nodims], [], rates, project_name="毛坯形式联动测试")
        self.assertIn("退火模块/锻件毛坯", res_nd.parts[0].blank_spec)
        desc_nd = "\n".join(s.description for s in res_nd.parts[0].process_steps)
        self.assertIn("备料基准：球化退火料带锯下料与六面粗铣", desc_nd)
        self.assertIn("【材料基础加工要点】", desc_nd)
        self.assertIn("冷镦机切刀/模具镶块常用料", desc_nd)

        res = analyze_project([part], [], rates, project_name="材料工艺联动测试")
        rp = res.parts[0]
        self.assertIn("退火模块/锻件毛坯", rp.blank_spec)
        self.assertGreaterEqual(len(rp.process_steps), 2)
        self.assertIn("备料基准：球化退火料带锯下料与六面粗铣", rp.process_steps[0].description)
        self.assertIn("【材料基础加工要点】", rp.process_steps[1].description)
        self.assertIn("冷镦机切刀/模具镶块常用料", rp.process_steps[1].description)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            html_p = export_printable_process_cards_html(res, root / "cards.html", include_costs=True)
            pdf_p = export_printable_process_cards_pdf(res, root / "cards.pdf", include_costs=True)
            h_txt = html_p.read_text(encoding="utf-8")
            self.assertIn("退火模块/锻件毛坯", h_txt)
            self.assertIn("备料基准：球化退火料带锯下料与六面粗铣", h_txt)
            self.assertIn("冷镦机切刀/模具镶块常用料", h_txt)

            doc = fitz.open(str(pdf_p))
            try:
                pdf_txt = doc[0].get_text()
                self.assertIn("退火模块/锻件毛坯", pdf_txt)
                self.assertIn("【材料基础加工要点】", pdf_txt)
                self.assertIn("冷镦机切刀/模具镶块常用料", pdf_txt)
            finally:
                doc.close()

    def test_rate_settings_subtab2_gui_roundtrip_and_zero_emoji(self) -> None:
        # Zero emojis in rate_settings.py
        rs_text = (_REPO_ROOT / "mfg_quote/gui/rate_settings.py").read_text(encoding="utf-8")
        m = _EMOJI_RE.search(rs_text)
        if m is not None:
            self.fail(f"Forbidden emoji {m.group(0)!r} found in mfg_quote/gui/rate_settings.py")

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QDoubleSpinBox

        app = QApplication.instance() or QApplication([])
        from mfg_quote.gui.rate_settings import RateSettingsWidget

        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            w = RateSettingsWidget(config_dir=cfg_dir)
            try:
                self.assertEqual(w.sub_tabs.tabText(1), "材料与基础加工库")
                self.assertEqual(w.mat_table.columnCount(), 9)
                self.assertEqual(w.mat_table.currentRow(), 0)

                # Select Cr12MoV row
                cr_row = next(
                    r for r in range(w.mat_table.rowCount())
                    if w.mat_table.item(r, 0).text().strip() == "Cr12MoV"
                )
                w.mat_table.selectRow(cr_row)
                app.processEvents()
                self.assertIn("Cr12MoV", w.mat_card_badge.text())
                self.assertEqual(w.mat_blank_form_edit.text(), "退火模块/锻件毛坯")

                # Edit card fields + col 7 machinability_factor
                factor_sp = w.mat_table.cellWidget(cr_row, 7)
                self.assertIsInstance(factor_sp, QDoubleSpinBox)
                assert isinstance(factor_sp, QDoubleSpinBox)
                factor_sp.setValue(1.65)
                w.mat_blank_form_edit.setText("精锻退火圆饼")
                w.mat_pre_process_edit.setText("探伤检验与六面粗铣")
                ht_idx = w.mat_default_ht_combo.findData("48HRC")
                self.assertGreater(ht_idx, 0)
                w.mat_default_ht_combo.setCurrentIndex(ht_idx)
                sf_idx = w.mat_default_sf_combo.findData("发蓝")
                self.assertGreater(sf_idx, 0)
                w.mat_default_sf_combo.setCurrentIndex(sf_idx)
                w.mat_machining_notes_edit.setPlainText("淬火后线切割与精密平面磨")
                w.mat_notes_edit.setText("冷镦切刀专用料")
                app.processEvents()

                # Two-way sync back to table col 8
                self.assertEqual(w.mat_table.item(cr_row, 8).text(), "精锻退火圆饼")

                collected = w.collect_material_catalog()
                cr_c = next(m for m in collected if m.code == "Cr12MoV")
                self.assertAlmostEqual(cr_c.machinability_factor, 1.65, places=2)
                self.assertEqual(cr_c.default_blank_form, "精锻退火圆饼")
                self.assertEqual(cr_c.default_pre_process, "探伤检验与六面粗铣")
                self.assertEqual(cr_c.default_heat_treatment, "48HRC")
                self.assertEqual(cr_c.default_surface_finish, "发蓝")
                self.assertEqual(cr_c.base_machining_notes, "淬火后线切割与精密平面磨")
                self.assertEqual(cr_c.notes, "冷镦切刀专用料")

                # Save & reload via material_catalog.json
                saved_p = w.save_material_catalog(cfg_dir / "material_catalog.json")
                w.reset_default_material_catalog()
                reloaded = w.load_material_catalog(saved_p)
                cr_r = next(m for m in reloaded if m.code == "Cr12MoV")
                self.assertAlmostEqual(cr_r.machinability_factor, 1.65, places=2)
                self.assertEqual(cr_r.default_blank_form, "精锻退火圆饼")
                self.assertEqual(cr_r.default_pre_process, "探伤检验与六面粗铣")
                self.assertEqual(cr_r.default_heat_treatment, "48HRC")
                self.assertEqual(cr_r.default_surface_finish, "发蓝")
                self.assertEqual(cr_r.base_machining_notes, "淬火后线切割与精密平面磨")
                self.assertEqual(cr_r.notes, "冷镦切刀专用料")

                # Regression: editing treatment code/name in place updates material card combos
                # while preserving active preset and custom selections.
                cr_row2 = next(
                    r for r in range(w.mat_table.rowCount())
                    if w.mat_table.item(r, 0).text().strip() == "Cr12MoV"
                )
                w.mat_table.selectRow(cr_row2)
                app.processEvents()
                self.assertEqual(w.mat_default_ht_combo.currentData(), "48HRC")
                w.mat_default_sf_combo.setCurrentIndex(-1)
                w.mat_default_sf_combo.setEditText("CUSTOM-SF")
                app.processEvents()

                from PySide6.QtWidgets import QComboBox

                tr_row = w.add_treatment_row()
                w.treat_table.item(tr_row, 0).setText("NITRIDE")
                w.treat_table.item(tr_row, 1).setText("气体氮化")
                app.processEvents()
                sf_idx_new = w.mat_default_sf_combo.findData("NITRIDE")
                self.assertGreater(sf_idx_new, 0)
                self.assertEqual(w.mat_default_sf_combo.itemText(sf_idx_new), "NITRIDE | 气体氮化")
                self.assertEqual(w.mat_default_sf_combo.currentText(), "CUSTOM-SF")
                self.assertEqual(w.mat_default_ht_combo.currentData(), "48HRC")

                kind_combo = w.treat_table.cellWidget(tr_row, 2)
                self.assertIsInstance(kind_combo, QComboBox)
                assert isinstance(kind_combo, QComboBox)
                kind_combo.setCurrentIndex(kind_combo.findData("heat_treat"))
                app.processEvents()
                ht_idx_new = w.mat_default_ht_combo.findData("NITRIDE")
                self.assertGreater(ht_idx_new, 0)
                self.assertEqual(w.mat_default_ht_combo.itemText(ht_idx_new), "NITRIDE | 气体氮化")
                self.assertEqual(w.mat_default_sf_combo.findData("NITRIDE"), -1)
                self.assertEqual(w.mat_default_ht_combo.currentData(), "48HRC")
                self.assertEqual(w.mat_default_sf_combo.currentText(), "CUSTOM-SF")
            finally:
                w.close()
                w.deleteLater()
                app.processEvents()


class TestUiOptRound3Regressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_empty_project_returns_zero_hours_cost_and_schedule(self) -> None:
        rates = ShopRatesConfig.workshop_standard_rates()
        res = analyze_project([], [], rates, project_name="13b4s_empty")
        self.assertEqual(res.total_part_types, 0)
        self.assertEqual(res.total_piece_count, 0)
        self.assertEqual(res.final_assembly_hours, 0.0)
        self.assertEqual(res.final_assembly_cost, 0.0)
        self.assertEqual(res.total_hours, 0.0)
        self.assertEqual(res.self_made_cost, 0.0)
        self.assertEqual(res.purchased_cost, 0.0)
        self.assertEqual(res.grand_total_quote, 0.0)
        self.assertEqual(res.bottleneck_workcenter, "暂无待加工零件")
        self.assertEqual(res.total_working_days, 0.0)
        self.assertEqual(res.total_calendar_days, 0)
        self.assertEqual(res.workcenter_loads, [])
        self.assertEqual(res.schedule_stages, [])

    def test_styles_checkbox_indicators_and_header_backgrounds(self) -> None:
        from mfg_quote.gui.styles import get_theme_qss

        styles_text = (_REPO_ROOT / "mfg_quote/gui/styles.py").read_text(encoding="utf-8")
        m = _EMOJI_RE.search(styles_text)
        if m is not None:
            self.fail(f"Forbidden emoji {m.group(0)!r} found in mfg_quote/gui/styles.py")

        dark_qss = get_theme_qss("dark_cad")
        for needle in (
            "QTableWidget::indicator",
            "QTableView::indicator",
            "QTableWidget::indicator:checked",
            "QTableView::indicator:checked",
            "QCheckBox::indicator:checked",
            "#64748b",
            "#1e293b",
            "#3b82f6",
            "QTableView",
            "QHeaderView",
            "QHeaderView:vertical",
            "QHeaderView:horizontal",
            "QTableCornerButton::section",
        ):
            self.assertIn(needle, dark_qss, f"Missing {needle!r} in dark_cad QSS")

        light_qss = get_theme_qss("solidworks_light")
        for needle in (
            "QTableWidget::indicator",
            "QTableView::indicator",
            "QHeaderView:vertical",
            "QTableCornerButton::section",
            "#1d4ed8",
            "#64748b",
        ):
            self.assertIn(needle, light_qss, f"Missing {needle!r} in solidworks_light QSS")

    def test_embedded_ui_empty_kpi_filter_strip_statusbar_and_route_columns(self) -> None:
        from PySide6.QtWidgets import QComboBox

        from mfg_quote.gui.main_window import MainWindow

        parts = task_records_to_part_items(_build_cold_heading_tasks()[:2])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            exp_dir = root / "exp"
            wb = MainWindow(config_dir=cfg_dir, auto_load_default=False, embedded=True)
            wb_standalone = None
            try:
                wb.resize(1500, 900)
                wb.show()
                wb.load_external_parts([], project_name="13b4s", export_dir=exp_dir, skipped_unanalyzed_count=8)
                self.app.processEvents()

                # 1. Empty KPI reflects zero hours and honest bottleneck
                self.assertEqual(wb.kpi_hours_val.text(), "0.0 h")
                self.assertIn("暂无待加工零件", wb.kpi_hours_sub.text())
                self.assertNotIn("装配调试", wb.kpi_hours_sub.text())
                self.assertNotIn("7.1天", wb.kpi_hours_sub.text())

                # 2. Embedded status bar hides duplicate theme/version widgets but keeps core pills
                self.assertTrue(wb.btn_status_theme.isHidden())
                self.assertTrue(wb.lbl_status_version.isHidden())
                self.assertFalse(wb.statusBar().isSizeGripEnabled())
                self.assertFalse(wb.btn_status_review.isHidden())
                self.assertFalse(wb.btn_status_db.isHidden())
                self.assertFalse(wb.btn_status_export_dir.isHidden())

                # Theme sync still works cleanly in embedded mode
                wb.apply_embedded_theme("solidworks_light")
                self.assertEqual(wb._theme_palette.id, "solidworks_light")
                wb.apply_embedded_theme("dark_cad")
                self.assertEqual(wb._theme_palette.id, "dark_cad")

                # 3. Filter strip: compact comboboxes, shortened checkbox, zero clipping at 1500 & 1280
                self.assertEqual(wb.verified_only_chk.text(), "仅已识图")
                for cb in (wb.cat_filter, wb.review_status_filter):
                    self.assertEqual(
                        cb.sizeAdjustPolicy(),
                        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon,
                    )
                    self.assertEqual(cb.minimumWidth(), 0)

                wb.load_external_parts(parts, project_name="冷镦测试", export_dir=exp_dir)
                wb.set_process_only_mode(True)
                for win_w, win_h in ((1500, 900), (1280, 760)):
                    wb.resize(win_w, win_h)
                    self.app.processEvents()
                    cnt_right = wb.filter_count_lbl.mapTo(wb.tabs.widget(0), wb.filter_count_lbl.rect().bottomRight()).x()
                    chk_right = wb.verified_only_chk.mapTo(wb.tabs.widget(0), wb.verified_only_chk.rect().bottomRight()).x()
                    left_w = wb.tab1_splitter.sizes()[0]
                    self.assertLessEqual(cnt_right, left_w + 10, f"filter_count_lbl clips at {win_w}x{win_h}")
                    self.assertLessEqual(chk_right, left_w + 10, f"verified_only_chk clips at {win_w}x{win_h}")

                # 4. Route table key columns (including 工时(h)) fit on 1500x900 in process-only mode
                wb.resize(1500, 900)
                self.app.processEvents()
                hdr = wb.review_panel.steps_table.horizontalHeader()
                visible_through_hours = 0
                for logical_col in (0, 1, 2, 3, 9, 6):
                    if not wb.review_panel.steps_table.isColumnHidden(logical_col):
                        visible_through_hours += hdr.sectionSize(logical_col)
                vh_w = wb.review_panel.steps_table.verticalHeader().width()
                vp_w = wb.review_panel.steps_table.viewport().width() + vh_w
                self.assertLessEqual(
                    visible_through_hours + vh_w,
                    vp_w + 2,
                    f"Route cols through 工时(h) ({visible_through_hours + vh_w}px) exceed table width ({vp_w}px)",
                )

                # Standalone window keeps status theme & version visible
                wb_standalone = MainWindow(config_dir=cfg_dir, auto_load_default=False, embedded=False)
                self.assertFalse(wb_standalone.btn_status_theme.isHidden())
                self.assertFalse(wb_standalone.lbl_status_version.isHidden())
            finally:
                if wb_standalone is not None:
                    wb_standalone.shutdown_workers()
                    wb_standalone.close()
                    wb_standalone.deleteLater()
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()


class TestUiOptRound4RateSettings(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_no_stale_material_dialog_title_and_zero_emoji(self) -> None:
        rs_text = (_REPO_ROOT / "mfg_quote/gui/rate_settings.py").read_text(encoding="utf-8")
        self.assertEqual(rs_text.count("材料与毛坯单价库"), 0, "Stale '材料与毛坯单价库' found in rate_settings.py")
        self.assertIn("保存材料与基础加工库", rs_text)
        self.assertIn("导入材料与基础加工库", rs_text)
        m = _EMOJI_RE.search(rs_text)
        if m is not None:
            self.fail(f"Forbidden emoji {m.group(0)!r} found in mfg_quote/gui/rate_settings.py")

    def test_mat_factor_changed_uses_sender_and_ignores_other_rows(self) -> None:
        from PySide6.QtWidgets import QDoubleSpinBox

        from mfg_quote.gui.rate_settings import RateSettingsWidget

        with tempfile.TemporaryDirectory() as td:
            w = RateSettingsWidget(config_dir=Path(td) / "cfg")
            try:
                self.assertGreaterEqual(w.mat_table.rowCount(), 3)
                w.mat_table.selectRow(0)
                self.app.processEvents()
                row0_code = w.mat_table.item(0, 0).text().strip()
                self.assertIn(row0_code, w.mat_card_badge.text())

                badge_calls: list[int] = []
                orig_update = w._update_mat_card_badge

                def _spy_update(row: int) -> None:
                    badge_calls.append(row)
                    orig_update(row)

                w._update_mat_card_badge = _spy_update  # type: ignore[method-assign]

                # Change row 2's spinbox while row 0 is selected -> must NOT trigger badge update for row 0
                sp2 = w.mat_table.cellWidget(2, 7)
                self.assertIsInstance(sp2, QDoubleSpinBox)
                assert isinstance(sp2, QDoubleSpinBox)
                sp2.setValue(2.35)
                self.app.processEvents()
                self.assertEqual(badge_calls, [])

                # Change row 0's spinbox while row 0 is selected -> MUST update row 0 badge
                sp0 = w.mat_table.cellWidget(0, 7)
                self.assertIsInstance(sp0, QDoubleSpinBox)
                assert isinstance(sp0, QDoubleSpinBox)
                sp0.setValue(1.75)
                self.app.processEvents()
                self.assertEqual(badge_calls, [0])
                self.assertIn(row0_code, w.mat_card_badge.text())
                self.assertIn("1.75", w.mat_card_badge.text())

                # Direct invocation without sender() must be a safe no-op
                badge_calls.clear()
                w._on_mat_factor_changed(9.99)
                self.assertEqual(badge_calls, [])
            finally:
                w.close()
                w.deleteLater()
                self.app.processEvents()

    def test_mat_card_width_table_headers_and_vertical_header_alignment(self) -> None:
        from PySide6.QtCore import Qt

        from mfg_quote.gui.rate_settings import RateSettingsWidget

        with tempfile.TemporaryDirectory() as td:
            w = RateSettingsWidget(config_dir=Path(td) / "cfg")
            try:
                w.resize(1280, 760)
                w.show()
                w.sub_tabs.setCurrentIndex(1)
                w.mat_splitter.setSizes([960, 320])
                self.app.processEvents()

                self.assertEqual(w.mat_machining_card.minimumWidth(), 296)
                self.assertEqual(w.mat_card_scroll.horizontalScrollBar().maximum(), 0)

                for tbl in (w.equip_table, w.mat_table, w.treat_table, w.op_table):
                    self.assertEqual(
                        tbl.verticalHeader().defaultAlignment(),
                        Qt.AlignmentFlag.AlignCenter,
                    )

                hdr = w.mat_table.horizontalHeader()
                for c in (4, 5, 6, 7):
                    txt = w.mat_table.horizontalHeaderItem(c).text()
                    text_w = hdr.fontMetrics().horizontalAdvance(txt)
                    self.assertGreaterEqual(
                        hdr.sectionSize(c),
                        text_w + 16,
                        f"Header col {c} ({txt!r}) width {hdr.sectionSize(c)} < {text_w + 16}",
                    )
            finally:
                w.close()
                w.deleteLater()
                self.app.processEvents()

    def test_round5_mat_table_col8_and_pinned_review_actions(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QHeaderView

        from mfg_quote.gui.part_review_panel import PartReviewPanel
        from mfg_quote.gui.rate_settings import RateSettingsWidget

        with tempfile.TemporaryDirectory() as td:
            w = RateSettingsWidget(config_dir=Path(td) / "cfg")
            try:
                w.resize(1380, 760)
                w.show()
                w.sub_tabs.setCurrentIndex(1)
                self.app.processEvents()
                hdr = w.mat_table.horizontalHeader()
                col8_txt = w.mat_table.horizontalHeaderItem(8).text()
                self.assertEqual(col8_txt, "默认毛坯形式")
                self.assertEqual(
                    hdr.sectionResizeMode(8), QHeaderView.ResizeMode.Stretch
                )
                # Font-independent checks (fallback bitmap font widens col 0/4/5)
                self.assertEqual(hdr.sectionSize(1), 155)
                self.assertEqual(hdr.sectionSize(3), 150)
                self.assertGreaterEqual(
                    hdr.sectionSize(8),
                    hdr.fontMetrics().horizontalAdvance(col8_txt) + 16,
                )
                for c in (4, 5, 6, 7):
                    txt = w.mat_table.horizontalHeaderItem(c).text()
                    self.assertGreaterEqual(
                        hdr.sectionSize(c),
                        hdr.fontMetrics().horizontalAdvance(txt) + 16,
                    )
                for c in (6, 7):
                    self.assertGreaterEqual(hdr.sectionSize(c), 74)
                sp = w.mat_table.cellWidget(0, 6)
                self.assertEqual(sp.minimumWidth(), 62)
            finally:
                w.close()
                w.deleteLater()
                self.app.processEvents()

        panel = PartReviewPanel()
        try:
            part = PartItem(
                safe_id="R5-01",
                drawing_no="R5-01",
                name="测试皮带轮",
                module="主图/1 慢盘",
                category="铸铁件",
                material="FC200",
                qty=1,
                nominal_weight_kg=12.0,
                blank_spec="FC200 毛坯",
                blank_weight_kg=15.0,
                material_unit_price=8.5,
                roughness="Ra6.3",
                tolerances="±0.1",
                features_summary="回转体",
                process_steps=[
                    ProcessStep(
                        step_no=10,
                        name="粗精车",
                        workcenter="车削",
                        machine_name="CK6150",
                        setup_min=20,
                        cycle_min=60,
                    ),
                ],
            )
            panel.set_part(part, None, ShopRatesConfig.factory_flat_40_rates())
            panel.resize(900, 480)
            panel.show()
            self.app.processEvents()

            # Shortened route buttons with descriptive tooltips
            expected_route = {
                panel.btn_add_step: "新增",
                panel.btn_add_from_preset: "工序库",
                panel.btn_reuse_history: "复用",
                panel.btn_del_step: "删除",
                panel.btn_up_step: "上移",
                panel.btn_down_step: "下移",
                panel.btn_reset_steps: "恢复",
            }
            for btn, label in expected_route.items():
                self.assertEqual(btn.text(), label)
                self.assertTrue(bool(btn.toolTip().strip()))
                self.assertGreaterEqual(btn.width(), btn.sizeHint().width())

            # Action footer pinned outside QScrollArea and permanently visible
            self.assertIsNot(panel.action_footer.parentWidget(), panel.right_scroll)
            self.assertFalse(panel.right_scroll.isAncestorOf(panel.action_footer))
            self.assertEqual(
                panel.right_scroll.horizontalScrollBarPolicy(),
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
            )
            self.assertEqual(panel.title_label.minimumWidth(), 0)
            self.assertTrue(panel.title_label.wordWrap())
            for btn in (
                panel.btn_confirm_next,
                panel.btn_flag,
                panel.btn_reset_all,
                panel.btn_save,
                panel.btn_export_part,
                panel.btn_import_part,
                panel.btn_print_card,
            ):
                self.assertTrue(btn.isVisible())
                self.assertFalse(panel.right_scroll.isAncestorOf(btn))
        finally:
            panel.close()
            panel.deleteLater()
            self.app.processEvents()

    def test_round5_tab1_search_and_sw_col_visibility(self) -> None:
        from unittest.mock import patch

        import bp2sw.config as cfg_mod
        from bp2sw.gui.main_window import MainWindow as Bp2SwMainWindow
        from bp2sw.workers import SolidWorksQueueWorker

        with tempfile.TemporaryDirectory() as td:
            orig_cfg_path = cfg_mod.CONFIG_PATH
            orig_qss = self.app.styleSheet()
            cfg_mod.CONFIG_PATH = Path(td) / "config.json"
            try:
                with patch.object(SolidWorksQueueWorker, "start", return_value=None):
                    mw = Bp2SwMainWindow(
                        skip_startup_restore=True,
                        skip_auto_update_check=True,
                    )
                try:
                    mw.cfg.out_dir = td
                    mw.tasks = [
                        TaskRecord(
                            task_id="t1",
                            image_path="a.png",
                            drawing_no="12002A",
                            part_name="马达皮带轮",
                            analyze_status="完成(待复核)",
                            sw_status="完成",
                            source_group="主图/1 慢盘",
                        ),
                    ]
                    mw._refresh_group_filter_items()
                    mw._rebuild_table()
                    mw.resize(1280, 760)
                    mw.show()
                    self.app.processEvents()

                    # Row 1 gives search box generous width; Row 2 keeps group/select/remove visible
                    self.assertGreaterEqual(mw.ed_search.width(), 180)
                    self.assertTrue(mw.lbl_sel_count.isVisible())
                    self.assertTrue(mw.group_filter_bar.isVisible())
                    self.assertFalse(mw._group_row_spacer.isVisible())
                    self.assertTrue(mw.btn_select_menu.isVisible())
                    self.assertTrue(mw.btn_remove_task.isVisible())

                    # SW建模 (col 4) visible inside viewport even at 1280x760 with vertical scrollbar margin
                    cols_0_to_4 = sum(mw.tbl.columnWidth(c) for c in range(5))
                    self.assertLessEqual(cols_0_to_4, mw.tbl.viewport().width())

                    # Removing groups hides group_filter_bar and reveals spacer while keeping actions visible
                    mw.tasks[0].source_group = ""
                    mw._refresh_group_filter_items()
                    self.app.processEvents()
                    self.assertFalse(mw.group_filter_bar.isVisible())
                    self.assertTrue(mw._group_row_spacer.isVisible())
                    self.assertTrue(mw.btn_select_menu.isVisible())
                    self.assertTrue(mw.btn_remove_task.isVisible())
                finally:
                    mw.close()
                    mw.deleteLater()
                    self.app.processEvents()
            finally:
                self.app.setStyleSheet(orig_qss)
                cfg_mod.CONFIG_PATH = orig_cfg_path


if __name__ == "__main__":
    unittest.main()
