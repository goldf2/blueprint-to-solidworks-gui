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
                self.assertEqual(wb.parts_table.columnCount(), 18)
                self.assertEqual(wb.parts_table.horizontalHeaderItem(0).text(), "选")
                self.assertEqual(wb.parts_table.horizontalHeaderItem(8).text(), "综合工单价(元/h)")
                self.assertEqual(wb.parts_table.horizontalHeaderItem(13).text(), "小计总成本(元)")
                self.assertEqual(wb.parts_table.horizontalHeaderItem(17).text(), "计入成本")
                self.assertEqual(wb.parts_table.horizontalHeader().visualIndex(17), 1)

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

                self.assertEqual(w.mat_machining_card.minimumWidth(), 264)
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
                self.assertEqual(hdr.sectionSize(1), 138)
                self.assertEqual(hdr.sectionSize(3), 128)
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
                    self.assertGreaterEqual(hdr.sectionSize(c), 66)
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


class TestPhase2BCostingSchemes(unittest.TestCase):
    """Phase 2B: per-part cost exclusion, batch-min isolation, persistence, exporters, and GUI."""

    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _make_sample_parts() -> list[PartItem]:
        return [
            PartItem(
                safe_id="SCH-A",
                drawing_no="SCH-A",
                name="导柱A",
                module="模架",
                category="钢件",
                material="45",
                qty=1,
                nominal_weight_kg=2.0,
                part_type="shaft_revolve",
                surface_finish="发蓝",
                geometry_dims={"outer_d": 30.0, "total_length": 120.0},
            ),
            PartItem(
                safe_id="SCH-B",
                drawing_no="SCH-B",
                name="拉杆B",
                module="传动",
                category="钢件",
                material="45",
                qty=2,
                nominal_weight_kg=20.0,
                part_type="shaft_revolve",
                surface_finish="发蓝",
                geometry_dims={"outer_d": 50.0, "total_length": 500.0},
            ),
            PartItem(
                safe_id="SCH-C",
                drawing_no="SCH-C",
                name="底板C",
                module="机座",
                category="钢件",
                material="Q235-A",
                qty=1,
                nominal_weight_kg=10.0,
                part_type="plate",
                geometry_dims={"length_mm": 300.0, "width_mm": 200.0, "thickness_mm": 20.0},
            ),
        ]

    def test_engine_exclusion_batch_min_isolation_and_empty_states(self) -> None:
        from mfg_quote.models import CostingScheme

        rates = ShopRatesConfig.workshop_standard_rates()
        # Ensure surface finish '发蓝' batch min (60 RMB) clearly exceeds SCH-A's raw cost alone,
        # while SCH-A + SCH-B together exceed 60 RMB.
        sf_preset = next(t for t in rates.treatment_catalog if t.code == "发蓝")
        sf_preset.price_per_kg = 2.0
        sf_preset.batch_min_rmb = 60.0
        parts = self._make_sample_parts()
        purchased = [
            PurchasedItem(code="P1", name="标准轴承", spec="6204", qty=2, unit_price_rmb=25.0)
        ]

        # All included: A (2kg * 2 = 4元) + B (40kg * 2 = 80元) = 84元 >= 60元 -> A gets 4元
        res_all = analyze_project(parts, purchased, rates)
        self.assertEqual(res_all.active_scheme_id, "default")
        self.assertEqual(res_all.included_part_types, 3)
        self.assertEqual(res_all.excluded_part_types, 0)
        part_a_all = next(p for p in res_all.parts if p.drawing_no == "SCH-A")
        self.assertAlmostEqual(part_a_all.surface_treat_cost, 4.0, places=2)

        # Exclude SCH-B and SCH-C -> SCH-A alone must hit the 60 RMB lot minimum (NO pooling with excluded SCH-B!)
        res_only_a = analyze_project(
            parts,
            purchased,
            rates,
            excluded_drawing_nos=["  SCH-B ", "SCH-C", "SCH-B"],
            scheme_id="sch_only_a",
            scheme_name="仅导柱方案",
        )
        self.assertEqual(res_only_a.active_scheme_id, "sch_only_a")
        self.assertEqual(res_only_a.active_scheme_name, "仅导柱方案")
        self.assertEqual(res_only_a.total_part_types, 3)
        self.assertEqual(res_only_a.included_part_types, 1)
        self.assertEqual(res_only_a.excluded_part_types, 2)
        self.assertEqual(res_only_a.total_piece_count, 1)

        by_dno = {p.drawing_no: p for p in res_only_a.parts}
        self.assertTrue(by_dno["SCH-A"].included_in_cost)
        self.assertFalse(by_dno["SCH-B"].included_in_cost)
        self.assertFalse(by_dno["SCH-C"].included_in_cost)

        # Batch-minimum isolation verified
        self.assertAlmostEqual(by_dno["SCH-A"].surface_treat_cost, 60.0, places=2)
        # Excluded parts still keep standalone routes & reference costs
        self.assertGreater(len(by_dno["SCH-B"].process_steps), 0)
        self.assertGreater(by_dno["SCH-B"].batch_cost, 0.0)
        self.assertAlmostEqual(by_dno["SCH-B"].surface_treat_cost, 80.0, places=2)
        self.assertGreater(by_dno["SCH-C"].batch_cost, 0.0)

        # Totals strictly aggregate included parts + assembly + purchased
        self.assertAlmostEqual(res_only_a.self_made_cost, by_dno["SCH-A"].batch_cost, places=2)
        self.assertAlmostEqual(
            res_only_a.total_hours,
            round(sum(w.total_hours for w in res_only_a.workcenter_loads), 2),
            places=2,
        )
        self.assertLess(res_only_a.total_hours, res_all.total_hours)
        self.assertLess(res_only_a.grand_total_quote, res_all.grand_total_quote)
        self.assertEqual(
            round(sum(s.total_hours for s in by_dno["SCH-A"].process_steps if s.step_type == "inhouse") + res_only_a.final_assembly_hours, 2),
            res_only_a.total_hours,
        )

        # Empty parts list preserves exact contract
        res_empty = analyze_project([], [], rates)
        self.assertEqual(res_empty.bottleneck_workcenter, "暂无待加工零件")
        self.assertEqual(res_empty.total_hours, 0.0)
        self.assertEqual(res_empty.final_assembly_cost, 0.0)

        # All parts excluded with no purchased items yields "当前方案无计入零件"
        res_all_excl = analyze_project(
            parts,
            [],
            rates,
            excluded_drawing_nos=[p.drawing_no for p in parts],
            scheme_id="sch_none",
            scheme_name="全排除方案",
        )
        self.assertEqual(res_all_excl.included_part_types, 0)
        self.assertEqual(res_all_excl.excluded_part_types, 3)
        self.assertEqual(res_all_excl.bottleneck_workcenter, "当前方案无计入零件")
        self.assertEqual(res_all_excl.self_made_cost, 0.0)
        self.assertEqual(res_all_excl.total_hours, 0.0)
        self.assertEqual(res_all_excl.final_assembly_cost, 0.0)
        self.assertEqual(res_all_excl.workcenter_loads, [])
        self.assertEqual(res_all_excl.schedule_stages, [])
        self.assertEqual(res_all_excl.total_calendar_days, 0)

        # CostingScheme normalizes blanks and duplicates preserving order
        sch = CostingScheme(
            scheme_id="  sch_1 ",
            name="  测试方案 ",
            excluded_drawing_nos=[" SCH-B ", "", "SCH-A", "SCH-B", "   "],
            notes="  备注  ",
        )
        self.assertEqual(sch.scheme_id, "sch_1")
        self.assertEqual(sch.name, "测试方案")
        self.assertEqual(sch.excluded_drawing_nos, ["SCH-B", "SCH-A"])
        self.assertEqual(sch.notes, "备注")

    def test_database_costing_schemes_roundtrip_legacy_and_corrupt(self) -> None:
        import sqlite3
        from mfg_quote.database import ProcessDatabase
        from mfg_quote.models import CostingScheme

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "schemes.db"
            db = ProcessDatabase(db_path)

            # Default returned when missing or blank key
            s0, a0 = db.load_project_costing_schemes("proj_a")
            self.assertEqual(len(s0), 1)
            self.assertEqual(s0[0].scheme_id, "default")
            self.assertEqual(a0, "default")
            sb, ab = db.load_project_costing_schemes("   ")
            self.assertEqual((len(sb), ab), (1, "default"))

            # Round-trip isolated per project_key + deduplication
            schemes_a = [
                CostingScheme(scheme_id="default", name="默认全套方案"),
                CostingScheme(scheme_id="sch_sub", name="核心件报价", excluded_drawing_nos=["P-02"]),
                CostingScheme(scheme_id="sch_sub", name="重复ID忽略", excluded_drawing_nos=["P-03"]),
            ]
            db.save_project_costing_schemes("proj_a", schemes_a, "sch_sub")
            db.save_project_costing_schemes(
                "proj_b",
                [CostingScheme(scheme_id="default", name="项目B默认", excluded_drawing_nos=["B-09"])],
                "default",
            )

            la, act_a = db.load_project_costing_schemes("proj_a")
            self.assertEqual(act_a, "sch_sub")
            self.assertEqual([s.scheme_id for s in la], ["default", "sch_sub"])
            self.assertEqual(la[1].excluded_drawing_nos, ["P-02"])

            lb, act_b = db.load_project_costing_schemes("proj_b")
            self.assertEqual(act_b, "default")
            self.assertEqual(lb[0].excluded_drawing_nos, ["B-09"])

            # Invalid active_scheme_id on save raises ValueError
            with self.assertRaises(ValueError):
                db.save_project_costing_schemes("proj_a", schemes_a[:1], "missing_id")

            # Corrupt JSON logs warning and falls back cleanly to default
            from contextlib import closing

            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    "UPDATE project_costing_schemes SET schemes_json = ? WHERE project_key = ?",
                    ("{broken json", "proj_a"),
                )
                conn.commit()
            with self.assertLogs("mfg_quote.database", level="WARNING") as cm:
                lc, act_c = db.load_project_costing_schemes("proj_a")
            self.assertTrue(any("Corrupt project_costing_schemes" in m for m in cm.output))
            self.assertEqual(lc[0].scheme_id, "default")
            self.assertEqual(act_c, "default")

            # Legacy DB without project_costing_schemes table opens cleanly
            legacy_path = root / "legacy.db"
            ProcessDatabase(legacy_path)
            with closing(sqlite3.connect(str(legacy_path))) as conn:
                conn.execute("DROP TABLE project_costing_schemes")
                conn.commit()
            legacy_db = ProcessDatabase.open_existing_database(legacy_path)
            ll, act_l = legacy_db.load_project_costing_schemes("any_proj")
            self.assertEqual((ll[0].scheme_id, act_l), ("default", "default"))

    def test_exporters_exclude_parts_and_append_audit_sheet_only_when_needed(self) -> None:
        from mfg_quote.exporters import export_customer_quote, export_master_workbook

        rates = ShopRatesConfig.workshop_standard_rates()
        parts = self._make_sample_parts()
        res_full = analyze_project(parts, [], rates)
        res_sub = analyze_project(
            parts,
            [],
            rates,
            excluded_drawing_nos=["SCH-B"],
            scheme_id="sch_no_b",
            scheme_name="不含拉杆方案",
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Full scheme: 8 sheets, NO 未计入本方案零件清单
            full_xlsx = export_master_workbook(res_full, root / "full.xlsx")
            wb_f = openpyxl.load_workbook(full_xlsx, data_only=False)
            self.assertNotIn("未计入本方案零件清单", wb_f.sheetnames)
            self.assertEqual(wb_f["逐件工艺与成本明细"].max_row, 5)  # header + 3 parts + total
            wb_f.close()

            # Sub scheme: excludes SCH-B from Sheet 3 & Sheet 4, appends audit sheet
            sub_xlsx = export_master_workbook(res_sub, root / "sub.xlsx")
            wb_s = openpyxl.load_workbook(sub_xlsx, data_only=False)
            self.assertIn("未计入本方案零件清单", wb_s.sheetnames)
            self.assertIn("不含拉杆方案", str(wb_s["总成本与报价汇总"]["B2"].value))
            self.assertIn("计入 2 / 排除 1 种", str(wb_s["总成本与报价汇总"]["B2"].value))

            ws_p = wb_s["逐件工艺与成本明细"]
            part_dnos = [ws_p.cell(r, 2).value for r in range(2, ws_p.max_row)]
            self.assertEqual(part_dnos, ["SCH-A", "SCH-C"])

            ws_st = wb_s["全工序明细表"]
            step_dnos = {ws_st.cell(r, 2).value for r in range(2, ws_st.max_row)}
            self.assertNotIn("SCH-B", step_dnos)
            self.assertIn("SCH-A", step_dnos)
            self.assertIn("SCH-C", step_dnos)

            ws_ex = wb_s["未计入本方案零件清单"]
            self.assertEqual(ws_ex.cell(2, 1).value, "SCH-B")
            self.assertEqual(ws_ex.cell(2, 12).value, "当前方案不计入总成本")
            self.assertGreater(ws_ex.cell(2, 11).value, 0.0)
            wb_s.close()

            # Customer quote HTML & Excel include scheme header and exclude SCH-B module
            q_html, q_xlsx = export_customer_quote(res_sub, root / "quote.html", root / "quote.xlsx")
            html_txt = q_html.read_text(encoding="utf-8")
            self.assertIn("核算方案：不含拉杆方案（计入 2/3 种）", html_txt)
            self.assertNotIn("<td>传动</td>", html_txt)
            self.assertIn("<td>模架</td>", html_txt)
            wb_q = openpyxl.load_workbook(q_xlsx, data_only=False)
            self.assertIn("核算方案：不含拉杆方案（计入 2/3 种）", str(wb_q["客户报价单"]["A3"].value))
            self.assertAlmostEqual(float(wb_q["客户报价单"]["E5"].value), res_sub.self_made_cost, places=2)
            wb_q.close()

    def test_gui_schemes_checkbox_review_panel_dialog_clipping_and_zero_emoji(self) -> None:
        from PySide6.QtCore import Qt
        from mfg_quote.gui.costing_scheme_dialog import CostingSchemeCompareDialog
        from mfg_quote.gui.main_window import MainWindow

        # Zero emoji check across all Phase 2B files
        phase2b_files = (
            "mfg_quote/models.py",
            "mfg_quote/engine.py",
            "mfg_quote/database.py",
            "mfg_quote/exporters.py",
            "mfg_quote/gui/costing_scheme_dialog.py",
            "mfg_quote/gui/main_window.py",
            "mfg_quote/gui/part_review_panel.py",
            "mfg_quote/gui/all_steps_table.py",
        )
        for rel in phase2b_files:
            text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
            m = _EMOJI_RE.search(text)
            if m is not None:
                self.fail(f"Forbidden emoji {m.group(0)!r} found in {rel}")

        parts = self._make_sample_parts()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wb = MainWindow(config_dir=root / "cfg", auto_load_default=False, embedded=True)
            try:
                wb.set_shell_chrome_compact(True)
                wb.set_shell_section("process")
                wb.resize(1280, 760)
                wb.show()
                wb.load_external_parts(parts, project_name="方案UI测试", export_dir=root / "exp")
                self.app.processEvents()

                # Initial state: 3/3 included
                self.assertIsNotNone(wb.result)
                full_quote = wb.result.grand_total_quote
                self.assertIn("默认全套方案 (3/3)", wb.lbl_compact_summary.text())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_cost_schemes.isVisible())
                wb.set_shell_section("cost")
                self.app.processEvents()
                # Aux panel open on Tab 3 -> scheme controls live in right aux panel
                self.assertTrue(wb.bom_quote_panel.is_aux_panel_visible())
                self.assertTrue(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_cost_schemes.isVisible())
                wb.bom_quote_panel.set_aux_panel_visible(False)
                self.app.processEvents()
                self.assertFalse(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertTrue(wb._act_cb_cost_scheme.isVisible())
                self.assertTrue(wb._act_btn_cost_schemes.isVisible())
                wb.bom_quote_panel.set_aux_panel_visible(True)
                wb.set_shell_section("process")
                self.app.processEvents()
                self.assertEqual(wb.parts_table.columnCount(), 18)
                self.assertEqual(wb.parts_table.horizontalHeader().visualIndex(17), 1)

                # Zero horizontal clipping of f_row3 widgets at 1280x760
                left_w = wb.tab1_splitter.sizes()[0]
                for widget in (wb.btn_select_all, wb.btn_select_none, wb.btn_inclusion_menu, wb.btn_process_only_mode, wb.verified_only_chk):
                    right_x = widget.mapTo(wb.tabs.widget(0), widget.rect().bottomRight()).x()
                    self.assertLessEqual(
                        right_x,
                        left_w + 10,
                        f"{widget.text()!r} clips horizontally at 1280x760 ({right_x} > {left_w + 10})",
                    )

                # Toggle column-17 checkbox on SCH-B to exclude it
                row_b = -1
                for r in range(wb.parts_table.rowCount()):
                    if wb.parts_table.item(r, 2).text() == "SCH-B":
                        row_b = r
                        break
                self.assertGreaterEqual(row_b, 0)
                wb.parts_table.item(row_b, 17).setCheckState(Qt.CheckState.Unchecked)
                self.app.processEvents()
                self.assertEqual(wb.result.excluded_part_types, 1)
                self.assertLess(wb.result.grand_total_quote, full_quote)
                self.assertIn("(2/3)", wb.lbl_compact_summary.text())

                # Tab 2 shows [不计入] prefix on SCH-B rows
                dno_texts = [
                    wb.all_steps_widget.table.item(r, 1).text()
                    for r in range(wb.all_steps_widget.table.rowCount())
                ]
                self.assertTrue(any(t.startswith("[不计入] SCH-B") for t in dno_texts))
                self.assertIn("不计入", wb.all_steps_widget.subtotal_label.text())

                # Review panel sync & toggle restores SCH-B
                wb.select_part_by_drawing_no("SCH-B")
                self.app.processEvents()
                self.assertFalse(wb.review_panel.chk_include_in_cost.isChecked())
                self.assertIn("不计入总成本", wb.review_panel.cost_summary_label.text())
                wb.review_panel.chk_include_in_cost.setChecked(True)
                self.app.processEvents()
                self.assertEqual(wb.result.excluded_part_types, 0)
                self.assertAlmostEqual(wb.result.grand_total_quote, full_quote, places=2)

                # Create a new scheme from checked parts (only SCH-A checked)
                wb._checked_drawing_nos = {"SCH-A"}
                sch_a = wb._create_scheme("仅A方案", ["SCH-B", "SCH-C"])
                self.app.processEvents()
                self.assertEqual(wb.result.active_scheme_id, sch_a.scheme_id)
                self.assertEqual(wb.result.included_part_types, 1)

                # Switch back via cb_cost_scheme combo
                idx_def = wb.cb_cost_scheme.findData("default")
                self.assertGreaterEqual(idx_def, 0)
                wb.cb_cost_scheme.setCurrentIndex(idx_def)
                self.app.processEvents()
                self.assertEqual(wb.result.active_scheme_id, "default")
                self.assertEqual(wb.result.included_part_types, 3)

                # Master section hides toolbar scheme widgets
                wb.set_shell_section("master")
                self.app.processEvents()
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_cost_schemes.isVisible())

                # Filter "仅不计入总成本"
                wb.set_shell_section("process")
                idx_a = wb.cb_cost_scheme.findData(sch_a.scheme_id)
                wb.cb_cost_scheme.setCurrentIndex(idx_a)
                wb.review_status_filter.setCurrentText("仅不计入总成本")
                self.app.processEvents()
                self.assertEqual(wb.parts_table.rowCount(), 2)

                # CostingSchemeCompareDialog displays side-by-side totals & diffs
                dlg = CostingSchemeCompareDialog(
                    parts=wb._raw_parts,
                    purchased_items=wb._purchased_items,
                    rates=wb._rates,
                    schemes=wb._costing_schemes,
                    active_scheme_id=wb._active_scheme_id,
                    palette=wb._theme_palette,
                    parent=wb,
                )
                try:
                    self.assertEqual(dlg.table.rowCount(), 2)
                    self.assertEqual(dlg.table.columnCount(), 9)
                    self.assertFalse(dlg.table.showGrid())
                    self.assertTrue(dlg.btn_delete.isEnabled())
                    # Verify diff between default (all 3) and active (仅A) is positive
                    diff_default = dlg.table.item(0, 8).text()
                    self.assertTrue(diff_default.startswith("+"))
                finally:
                    dlg.close()
                    dlg.deleteLater()
            finally:
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()


    def test_failed_project_load_keeps_active_schemes_and_clears_stale_checked(self) -> None:
        from unittest.mock import patch
        from mfg_quote.database import canonical_project_key
        from mfg_quote.gui.main_window import MainWindow
        from mfg_quote.models import CostingScheme

        parts = self._make_sample_parts()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            exp_a = root / "proj_a"
            exp_b = root / "proj_b"
            exp_a.mkdir()
            exp_b.mkdir()
            wb = MainWindow(config_dir=cfg_dir, auto_load_default=False, embedded=True)
            try:
                # Seed Project A with a custom active scheme
                wb.load_external_parts(parts, project_name="项目A", export_dir=exp_a)
                sch_a = wb._create_scheme("项目A专属方案", ["SCH-C"])
                key_a = wb.project_key
                key_b = canonical_project_key(None, exp_b)

                # Persist a distinct scheme for Project B directly in DB
                wb.db.save_project_costing_schemes(
                    key_b,
                    [CostingScheme(scheme_id="sch_b", name="项目B专属方案", excluded_drawing_nos=["SCH-A"])],
                    "sch_b",
                )

                # Simulate analyze_project failure when switching to Project B via load_external_parts
                with patch("mfg_quote.gui.main_window.analyze_project", side_effect=RuntimeError("boom")):
                    with self.assertRaises(RuntimeError):
                        wb.load_external_parts(parts, project_name="项目B", export_dir=exp_b)

                # Project A state and costing schemes MUST remain untouched
                self.assertEqual(wb.project_key, key_a)
                self.assertEqual(wb._active_scheme_id, sch_a.scheme_id)
                self.assertEqual([s.scheme_id for s in wb._costing_schemes], ["default", sch_a.scheme_id])

                # Also verify load_project transactional rollback on analyze_project failure
                bom_b = exp_b / "fake_b.xlsx"
                bom_b.write_bytes(b"placeholder")
                key_bom_b = canonical_project_key(bom_b, exp_b)
                wb.db.save_project_costing_schemes(
                    key_bom_b,
                    [CostingScheme(scheme_id="sch_bom_b", name="BOM B方案", excluded_drawing_nos=["SCH-B"])],
                    "sch_bom_b",
                )
                with (
                    patch("mfg_quote.gui.main_window.load_z25_bom_excel", return_value=parts),
                    patch("mfg_quote.gui.main_window.audit_bom", return_value=[]),
                    patch("mfg_quote.gui.main_window.analyze_project", side_effect=RuntimeError("bom boom")),
                ):
                    with self.assertRaises(RuntimeError):
                        wb.load_project(bom_b)

                self.assertEqual(wb.project_key, key_a)
                self.assertEqual(wb._active_scheme_id, sch_a.scheme_id)
                self.assertEqual([s.scheme_id for s in wb._costing_schemes], ["default", sch_a.scheme_id])

                # Verify load_project clears stale _checked_drawing_nos from Project A
                wb._checked_drawing_nos = {"STALE-OLD-PART"}
                parts_b = [
                    PartItem(
                        safe_id="B-01",
                        drawing_no="B-01",
                        name="新项目零件",
                        module="模块B",
                        category="钢件",
                        material="45",
                        qty=1,
                        nominal_weight_kg=5.0,
                        part_type="plate",
                        geometry_dims={"length_mm": 100.0, "width_mm": 80.0, "thickness_mm": 10.0},
                    )
                ]
                with (
                    patch("mfg_quote.gui.main_window.load_z25_bom_excel", return_value=parts_b),
                    patch("mfg_quote.gui.main_window.audit_bom", return_value=[]),
                ):
                    wb.load_project(bom_b)
                self.assertEqual(wb._checked_drawing_nos, set())

                # Even if stale drawing_nos are somehow injected later, _only_include_drawings and
                # _on_scheme_new_from_checked must ignore them and never create an all-excluded scheme.
                wb._checked_drawing_nos = {"STALE-FROM-OTHER"}
                scheme_count_before = len(wb._costing_schemes)
                with (
                    patch("mfg_quote.gui.main_window.QMessageBox.information") as mock_info,
                    patch("mfg_quote.gui.main_window.QInputDialog.getText") as mock_input,
                ):
                    wb._only_include_drawings(wb._checked_drawing_nos)
                    wb._on_scheme_new_from_checked()
                self.assertEqual(mock_info.call_count, 2)
                mock_input.assert_not_called()
                self.assertEqual(len(wb._costing_schemes), scheme_count_before)
                self.assertEqual(wb.result.included_part_types, 1)
            finally:
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()

    def test_bom_quote_panel_tristate_bundling_jump_hide_schedule_and_exporter(self) -> None:
        from PySide6.QtCore import Qt
        from mfg_quote.exporters import export_customer_quote
        from mfg_quote.gui.main_window import MainWindow

        # Zero emojis across all v1.3.2-rc.4 touched/created files
        rc4_files = (
            "bp2sw/version.py",
            "bp2sw/gui/multi_project_window.py",
            "bp2sw/gui/main_window.py",
            "mfg_quote/gui/bom_quote_panel.py",
            "mfg_quote/gui/main_window.py",
            "mfg_quote/gui/rate_settings.py",
            "mfg_quote/exporters.py",
        )
        for rel in rc4_files:
            text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
            m = _EMOJI_RE.search(text)
            if m is not None:
                self.fail(f"Forbidden emoji {m.group(0)!r} found in {rel}")

        parts = self._make_sample_parts()
        parts.append(
            PartItem(
                safe_id="SCH-D",
                drawing_no="SCH-D",
                name="导套D",
                module="模架",
                category="钢件",
                material="45",
                qty=2,
                nominal_weight_kg=3.0,
                part_type="shaft_revolve",
                geometry_dims={"outer_d": 36.0, "total_length": 90.0},
            )
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # Standalone MainWindow keeps btn_project_library & cb_rate_profile visible, hides Tab 4
            sw = MainWindow(config_dir=root / "sw_cfg", auto_load_default=False, embedded=False)
            try:
                sw.show()
                self.app.processEvents()
                self.assertTrue(sw._act_btn_project_library.isVisible())
                self.assertTrue(sw._act_cb_rate_profile.isVisible())
                self.assertTrue(sw._act_lbl_cost_scheme.isVisible())
                self.assertEqual(sw.tabs.tabText(3), "3. BOM 组件打包报价")
                self.assertEqual(sw.tabs.tabText(5), "4. 外购件与标准件")
                self.assertFalse(sw.tabs.isTabVisible(4))
                self.assertEqual(sw.rate_settings.sub_tabs.tabText(4), "报价费率与汇总")
            finally:
                sw.shutdown_workers()
                sw.close()
                sw.deleteLater()
                self.app.processEvents()

            # Embedded compact mode with BOM bundling & tri-state interactions
            wb = MainWindow(config_dir=root / "cfg", auto_load_default=False, embedded=True)
            try:
                wb.set_shell_chrome_compact(True)
                wb.set_shell_section("cost")
                wb.resize(1280, 760)
                wb.show()
                wb.load_external_parts(parts, project_name="BOM打包测试", export_dir=root / "exp")
                self.app.processEvents()

                self.assertEqual(wb._shell_section, "cost")
                self.assertEqual(wb.tabs.currentIndex(), 3)
                self.assertEqual(wb.tabs.tabText(3), "1. BOM 组件打包报价")
                self.assertEqual(wb.tabs.tabText(5), "2. 外购件与标准件")
                for idx in (3, 5):
                    self.assertTrue(wb.tabs.isTabVisible(idx))
                for idx in (0, 1, 2, 4):
                    self.assertFalse(wb.tabs.isTabVisible(idx))
                self.assertFalse(wb._act_btn_project_library.isVisible())
                self.assertFalse(wb._act_cb_rate_profile.isVisible())
                self.assertFalse(wb._act_btn_presets.isVisible())
                self.assertFalse(wb._act_btn_theme_menu.isVisible())
                self.assertTrue(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertFalse(wb._act_lbl_cost_scheme.isVisible())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_cost_schemes.isVisible())
                self.assertFalse(wb._act_btn_include_all_quote.isVisible())
                self.assertEqual(wb.btn_cost_schemes.text(), "方案管理")
                self.assertEqual(wb.bom_quote_panel.btn_aux_scheme_menu.text(), "管理")
                self.assertTrue(wb.compact_summary_bar.isHidden())

                panel = wb.bom_quote_panel
                self.assertTrue(panel.action_bar.isHidden())
                self.assertEqual(panel.bom_bundle_table.columnCount(), 8)
                self.assertEqual(panel.bom_parts_table.columnCount(), 8)
                self.assertEqual(panel.detail_tabs.count(), 2)
                self.assertTrue(panel.detail_tabs.tabText(0).startswith("组件零件 · "))
                self.assertEqual(panel.detail_tabs.tabText(1), "成本图表与校验")
                self.assertTrue(panel.aux_panel.isAncestorOf(panel.waterfall_table))
                self.assertEqual(panel.waterfall_table.rowCount(), 10)
                self.assertEqual(panel.waterfall_table.columnCount(), 3)
                self.assertIn("说明：", panel.waterfall_table.item(0, 0).toolTip())
                self.assertFalse(panel.bom_bundle_table.showGrid())
                self.assertEqual(panel.bom_bundle_table.rowCount(), 3)  # 传动, 机座, 模架
                self.assertTrue(wb._act_btn_toggle_quote_aux.isVisible())
                self.assertTrue(panel.is_aux_panel_visible())

                # Tab 5 anti-rainbow buttons & hairline grid
                self.assertEqual(wb.btn_add_purchased.objectName(), "")
                self.assertEqual(wb.btn_del_purchased.objectName(), "mutedDangerBtn")
                self.assertEqual(wb.btn_save_purchased.objectName(), "primaryBtn")
                self.assertEqual(wb.btn_reset_purchased.objectName(), "")
                self.assertFalse(wb.purchased_table.showGrid())

                # Component sums match result.self_made_cost
                bundle_sum = sum(
                    float(panel.bom_bundle_table.item(r, 6).text().replace(",", ""))
                    for r in range(panel.bom_bundle_table.rowCount())
                )
                self.assertAlmostEqual(bundle_sum, wb.result.self_made_cost, places=2)

                # Locate 模架 (has SCH-A & SCH-D) and 传动 (has SCH-B)
                row_by_mod = {
                    panel.bom_bundle_table.item(r, 1).text(): r
                    for r in range(panel.bom_bundle_table.rowCount())
                }
                row_frame = row_by_mod["模架"]
                row_drive = row_by_mod["传动"]
                self.assertEqual(panel.bom_bundle_table.item(row_frame, 0).checkState(), Qt.CheckState.Checked)
                self.assertEqual(panel.bom_bundle_table.item(row_drive, 0).checkState(), Qt.CheckState.Checked)

                full_quote = wb.result.grand_total_quote

                # Toggle whole 传动 component OFF -> Unchecked & recalculates
                panel.bom_bundle_table.item(row_drive, 0).setCheckState(Qt.CheckState.Unchecked)
                self.app.processEvents()
                self.assertEqual(panel.bom_bundle_table.item(row_drive, 0).checkState(), Qt.CheckState.Unchecked)
                self.assertIn("SCH-B", wb._active_costing_scheme().excluded_drawing_nos)
                self.assertLess(wb.result.grand_total_quote, full_quote)

                # Select 模架 and toggle single part SCH-A OFF -> 模架 becomes PartiallyChecked
                panel.bom_bundle_table.selectRow(row_frame)
                self.app.processEvents()
                part_row_a = next(
                    r for r in range(panel.bom_parts_table.rowCount())
                    if panel.bom_parts_table.item(r, 1).text() == "SCH-A"
                )
                panel.bom_parts_table.item(part_row_a, 0).setCheckState(Qt.CheckState.Unchecked)
                self.app.processEvents()
                self.assertEqual(
                    panel.bom_bundle_table.item(row_frame, 0).checkState(),
                    Qt.CheckState.PartiallyChecked,
                )

                # Toggling PartiallyChecked 模架 includes ALL parts in 模架 (Checked)
                panel.bom_bundle_table.item(row_frame, 0).setCheckState(Qt.CheckState.Unchecked)
                self.app.processEvents()
                self.assertEqual(
                    panel.bom_bundle_table.item(row_frame, 0).checkState(),
                    Qt.CheckState.Checked,
                )
                self.assertNotIn("SCH-A", wb._active_costing_scheme().excluded_drawing_nos)
                self.assertNotIn("SCH-D", wb._active_costing_scheme().excluded_drawing_nos)

                # Double-click part in bom_parts_table switches section cost -> process, emits signal, selects part on Tab 0
                emitted_sections = []
                wb.shell_section_requested.connect(emitted_sections.append)
                part_row_d = next(
                    r for r in range(panel.bom_parts_table.rowCount())
                    if panel.bom_parts_table.item(r, 1).text() == "SCH-D"
                )
                panel.bom_parts_table.cellDoubleClicked.emit(part_row_d, 1)
                self.app.processEvents()
                self.assertEqual(wb._shell_section, "process")
                self.assertIn("process", emitted_sections)
                self.assertEqual(wb.tabs.currentIndex(), 0)
                self.assertEqual(wb._selected_drawing_no, "SCH-D")
                for idx in (0, 1):
                    self.assertTrue(wb.tabs.isTabVisible(idx))
                for idx in (2, 3, 4, 5):
                    self.assertFalse(wb.tabs.isTabVisible(idx))
                self.assertFalse(wb._act_lbl_cost_scheme.isVisible())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_cost_schemes.isVisible())

                # Clicking btn_goto_cost_analysis transitions back to "cost" / Tab 3
                emitted_sections.clear()
                wb.btn_goto_cost_analysis.click()
                self.app.processEvents()
                self.assertEqual(wb._shell_section, "cost")
                self.assertIn("cost", emitted_sections)
                self.assertEqual(wb.tabs.currentIndex(), 3)

                # Include all components via aux scheme card button restores full quote
                self.assertIn("排除", panel.lbl_aux_scheme_meta.text())
                self.assertTrue(panel.btn_aux_include_all.isEnabled())
                self.assertIn("已排除", wb.btn_include_all_quote.text())
                panel.btn_aux_include_all.click()
                self.app.processEvents()
                self.assertEqual(panel.btn_aux_include_all.text(), "全部计入")
                self.assertFalse(panel.btn_aux_include_all.isEnabled())
                self.assertEqual(wb.btn_include_all_quote.text(), "全部计入")
                self.assertTrue(wb.btn_include_all_quote.isEnabled())
                self.assertAlmostEqual(wb.result.grand_total_quote, full_quote, places=2)

                # Toggling compact chrome off restores standalone tab labels & toolbar controls (Tab 4 still hidden)
                wb.set_shell_chrome_compact(False)
                self.assertEqual(wb.tabs.tabText(3), "3. BOM 组件打包报价")
                self.assertEqual(wb.tabs.tabText(5), "4. 外购件与标准件")
                self.assertFalse(wb.tabs.isTabVisible(4))
                self.assertTrue(wb._act_btn_project_library.isVisible())
                self.assertTrue(wb._act_cb_rate_profile.isVisible())
                self.assertTrue(wb._act_lbl_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_include_all_quote.isVisible())
                self.assertFalse(wb._act_btn_toggle_quote_aux.isVisible())
                self.assertFalse(wb._act_btn_save_quote.isVisible())
                self.assertFalse(wb._act_btn_quote_export.isVisible())
                self.assertFalse(panel.action_bar.isHidden())
                wb.set_shell_chrome_compact(True)
                wb.set_shell_section("master")
                self.assertFalse(wb._act_btn_toggle_quote_aux.isVisible())
                wb.set_shell_section("process")
                self.assertFalse(wb._act_btn_toggle_quote_aux.isVisible())
                wb.set_shell_section("cost")
                self.assertTrue(wb._act_btn_toggle_quote_aux.isVisible())
                self.assertEqual(wb.tabs.tabText(3), "1. BOM 组件打包报价")
                self.assertEqual(wb.tabs.tabText(5), "2. 外购件与标准件")
                self.assertFalse(wb.tabs.isTabVisible(4))
                self.assertTrue(panel.action_bar.isHidden())

                # Verify customer quote HTML & Excel contain BOM breakdown and zero fake 日历天
                q_html, q_xlsx = export_customer_quote(
                    wb.result, root / "bom_quote.html", root / "bom_quote.xlsx"
                )
                html_txt = q_html.read_text(encoding="utf-8")
                self.assertIn("二、BOM 组件打包报价明细", html_txt)
                self.assertIn("计入 BOM 组件", html_txt)
                self.assertNotIn("日历天", html_txt)
                self.assertNotIn("预计生产交期", html_txt)

                wb_q = openpyxl.load_workbook(q_xlsx, data_only=False)
                self.assertIn("总制造工时：", str(wb_q["客户报价单"]["E2"].value))
                self.assertNotIn("日历天", str(wb_q["客户报价单"]["E2"].value))
                self.assertEqual(wb_q["客户报价单"]["A16"].value, "二、BOM 组件打包报价明细")
                wb_q.close()

                # Verify Unchecked, PartiallyChecked, and Checked render pairwise distinctly across all 4 themes
                from mfg_quote.gui.styles import THEME_ORDER, get_theme_palette

                def _grab_col0_img(tbl, row: int):
                    rect = tbl.visualRect(tbl.model().index(row, 0))
                    return tbl.viewport().grab(rect).toImage()

                def _count_diff_pixels(img_a, img_b) -> int:
                    w = min(img_a.width(), img_b.width())
                    h = min(img_a.height(), img_b.height())
                    diff = 0
                    for y in range(h):
                        for x in range(w):
                            if img_a.pixel(x, y) != img_b.pixel(x, y):
                                diff += 1
                    return diff

                # Set up 3 distinct visual states: row_drive=Unchecked, row_frame=PartiallyChecked, row_base=Checked
                row_base = row_by_mod["机座"]
                panel.bom_bundle_table.item(row_drive, 0).setCheckState(Qt.CheckState.Unchecked)
                self.app.processEvents()
                panel.bom_bundle_table.selectRow(row_frame)
                self.app.processEvents()
                part_row_a2 = next(
                    r for r in range(panel.bom_parts_table.rowCount())
                    if panel.bom_parts_table.item(r, 1).text() == "SCH-A"
                )
                panel.bom_parts_table.item(part_row_a2, 0).setCheckState(Qt.CheckState.Unchecked)
                self.app.processEvents()
                # Clear selection highlight on col 0 so pixel diff reflects the checkbox indicator itself
                panel.bom_bundle_table.clearSelection()
                self.app.processEvents()

                self.assertEqual(panel.bom_bundle_table.item(row_drive, 0).checkState(), Qt.CheckState.Unchecked)
                self.assertEqual(panel.bom_bundle_table.item(row_frame, 0).checkState(), Qt.CheckState.PartiallyChecked)
                self.assertEqual(panel.bom_bundle_table.item(row_base, 0).checkState(), Qt.CheckState.Checked)

                # Compare the SAME row (row_frame) across Unchecked, PartiallyChecked, and Checked
                # so alternating-row background colors cannot inflate pixel diffs.
                for theme_id in THEME_ORDER:
                    pal = get_theme_palette(theme_id)
                    wb.apply_theme(theme_id, save=False)
                    panel.apply_theme(pal)
                    imgs_by_state = {}
                    for st in (
                        Qt.CheckState.Unchecked,
                        Qt.CheckState.PartiallyChecked,
                        Qt.CheckState.Checked,
                    ):
                        panel._updating_tables = True
                        try:
                            panel.bom_bundle_table.item(row_frame, 0).setCheckState(st)
                        finally:
                            panel._updating_tables = False
                        panel.bom_bundle_table.clearSelection()
                        self.app.processEvents()
                        imgs_by_state[st] = _grab_col0_img(panel.bom_bundle_table, row_frame)
                    d_up = _count_diff_pixels(
                        imgs_by_state[Qt.CheckState.Unchecked],
                        imgs_by_state[Qt.CheckState.PartiallyChecked],
                    )
                    d_cp = _count_diff_pixels(
                        imgs_by_state[Qt.CheckState.Checked],
                        imgs_by_state[Qt.CheckState.PartiallyChecked],
                    )
                    d_uc = _count_diff_pixels(
                        imgs_by_state[Qt.CheckState.Unchecked],
                        imgs_by_state[Qt.CheckState.Checked],
                    )
                    self.assertGreater(d_up, 0, f"{theme_id}: Unchecked vs PartiallyChecked identical")
                    self.assertGreater(d_cp, 0, f"{theme_id}: Checked vs PartiallyChecked identical")
                    self.assertGreater(d_uc, 0, f"{theme_id}: Unchecked vs Checked identical")
            finally:
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()


class TestV132Rc7LazyStartupAndCache(unittest.TestCase):
    """v1.3.2-rc.7 regressions: lazy imports, material preset cache invalidation, and deferred large all-steps table."""

    @classmethod
    def setUpClass(cls) -> None:
        import os
        from PySide6.QtWidgets import QApplication

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_main_window_import_does_not_load_matplotlib_or_openpyxl(self) -> None:
        import subprocess
        import sys

        code = (
            "import sys; "
            "import mfg_quote.gui.main_window; "
            "loaded = [m for m in ('matplotlib', 'openpyxl') if m in sys.modules]; "
            "assert not loaded, f'Unexpectedly imported heavy modules: {loaded}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Subprocess failed (rc={proc.returncode}): stdout={proc.stdout!r} stderr={proc.stderr!r}",
        )

    def test_resolve_material_preset_cache_invalidation_and_copy_isolation(self) -> None:
        rates = ShopRatesConfig.workshop_standard_rates()
        p1 = rates.resolve_material_preset("45")
        orig_price = p1.price_per_kg

        # Mutate material_prices dict in place -> cache must invalidate immediately
        new_price_1 = orig_price + 3.5
        rates.material_prices["45"] = new_price_1
        p2 = rates.resolve_material_preset("45")
        self.assertAlmostEqual(p2.price_per_kg, new_price_1, places=6)

        # Mutate material_catalog entry in place -> cache must invalidate immediately
        mat_45 = next(m for m in rates.material_catalog if m.code == "45")
        new_price_2 = new_price_1 + 4.25
        mat_45.price_per_kg = new_price_2
        p3 = rates.resolve_material_preset("45")
        self.assertAlmostEqual(p3.price_per_kg, new_price_2, places=6)

        # Deep copy must have isolated cache and return its own catalog instance
        cloned_deep = rates.model_copy(deep=True)
        cloned_p = cloned_deep.resolve_material_preset("45")
        self.assertIs(cloned_p, cloned_deep.get_material("45"))
        self.assertIsNot(cloned_p, p3)
        self.assertAlmostEqual(cloned_p.price_per_kg, new_price_2, places=6)

        cloned_deep.material_prices["45"] = new_price_2 + 10.0
        self.assertAlmostEqual(cloned_deep.resolve_material_preset("45").price_per_kg, new_price_2 + 10.0, places=6)
        self.assertAlmostEqual(rates.resolve_material_preset("45").price_per_kg, new_price_2, places=6)

    def test_large_project_defers_all_steps_widget_until_tab1(self) -> None:
        from mfg_quote.gui.main_window import MainWindow

        parts = [
            PartItem(
                safe_id=f"BIG-{i:02d}",
                drawing_no=f"BIG-{i:02d}",
                name=f"支架{i:02d}",
                module="主架",
                category="钢件",
                material="Q235-A",
                qty=1,
                nominal_weight_kg=2.0,
                part_type="plate",
                geometry_dims={"length": 100.0, "width": 60.0, "thickness": 10.0},
            )
            for i in range(1, 36)
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wb = MainWindow(config_dir=root / "cfg", auto_load_default=False, embedded=True)
            try:
                self.assertEqual(wb.tabs.currentIndex(), 0)
                wb.load_external_parts(parts, project_name="Large35", export_dir=root / "exp")
                self.assertTrue(wb._all_steps_dirty)
                self.assertEqual(wb.all_steps_widget.table.rowCount(), 0)

                wb.tabs.setCurrentIndex(1)
                self.assertFalse(wb._all_steps_dirty)
                self.assertGreater(wb.all_steps_widget.table.rowCount(), 0)
            finally:
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()


class TestV133Rc1QuoteAuxPanel(unittest.TestCase):
    """v1.3.3-rc.1 Phase 1: Quote page right-side auxiliary panel, quick rates, preview, and toolbar toggle."""

    @classmethod
    def setUpClass(cls) -> None:
        import os
        from PySide6.QtWidgets import QApplication

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_quote_aux_panel_quick_rates_preview_and_toolbar_layout(self) -> None:
        from unittest.mock import patch
        from PIL import Image
        from mfg_quote.gui.bom_quote_panel import BomComponentQuotePanel
        from mfg_quote.gui.main_window import MainWindow
        from mfg_quote.gui.styles import get_theme_qss

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bp_img = root / "aux_part_a.png"
            Image.new("RGB", (120, 80), (40, 120, 200)).save(bp_img)
            bad_txt = root / "notes.txt"
            bad_txt.write_text("not an image", encoding="utf-8")

            parts = [
                PartItem(
                    safe_id="AUX-A",
                    drawing_no="AUX-A",
                    name="主支架板",
                    module="机架组件",
                    category="钢件",
                    material="Q235-A",
                    qty=1,
                    nominal_weight_kg=5.0,
                    part_type="plate",
                    geometry_dims={"length": 200.0, "width": 120.0, "thickness": 12.0},
                    upright_image=str(bp_img),
                ),
                PartItem(
                    safe_id="AUX-B",
                    drawing_no="AUX-B",
                    name="UNC测试件",
                    module="机架组件",
                    category="钢件",
                    material="45",
                    qty=2,
                    nominal_weight_kg=1.5,
                    part_type="shaft",
                    geometry_dims={"diameter": 30.0, "length": 150.0},
                    upright_image=r"\\server\share\blocked.png",
                ),
            ]

            # Standalone BomComponentQuotePanel fallback path guard (blocks non-image ext & symlink-to-UNC)
            standalone_panel = BomComponentQuotePanel()
            try:
                txt_part = parts[0].model_copy(
                    update={"upright_image": str(bad_txt), "blueprint_path": str(bad_txt)}
                )
                self.assertIsNone(standalone_panel._resolve_blueprint_for_part(txt_part))
                with patch.object(Path, "resolve", return_value=Path(r"\\evil\share\leak.png")):
                    self.assertIsNone(standalone_panel._resolve_blueprint_for_part(parts[0]))
            finally:
                standalone_panel.deleteLater()

            wb = MainWindow(config_dir=root / "cfg", auto_load_default=False, embedded=True)
            try:
                wb.setStyleSheet(get_theme_qss("dark_cad"))
                wb.set_shell_chrome_compact(True)
                wb.set_shell_section("cost")
                wb.resize(1280, 760)
                wb.show()
                wb.load_external_parts(parts, project_name="AuxTest", export_dir=root / "exp")
                self.app.processEvents()

                panel = wb.bom_quote_panel
                self.assertEqual(panel.detail_tabs.count(), 2)
                self.assertEqual(panel.waterfall_table.rowCount(), 10)
                self.assertEqual(panel.waterfall_table.columnCount(), 3)
                self.assertTrue(panel.aux_panel.isAncestorOf(panel.waterfall_table))

                # Lazy blueprint decode: on Tab 0 after load, image is deferred
                self.assertEqual(panel.aux_tabs.currentIndex(), 0)
                self.assertIn("AUX-A", panel.lbl_aux_part_title.text())
                self.assertTrue(panel._aux_preview_image_dirty)
                self.assertFalse(panel.aux_blueprint_viewer.has_image())

                # Toolbar button visibility and non-overlap check at 1280x760
                self.assertTrue(wb._act_btn_toggle_quote_aux.isVisible())
                self.assertTrue(wb._act_btn_save_quote.isVisible())
                self.assertTrue(wb._act_btn_quote_export.isVisible())
                r_aux = wb.btn_toggle_quote_aux.geometry()
                r_save = wb.btn_save_quote.geometry()
                r_exp = wb.btn_quote_export.geometry()
                self.assertFalse(r_aux.intersects(r_save), f"aux {r_aux} overlaps save {r_save}")
                self.assertFalse(r_save.intersects(r_exp), f"save {r_save} overlaps export {r_exp}")
                self.assertLessEqual(r_exp.right(), wb.main_toolbar.width())

                # Toggle aux panel via toolbar button and programmatic API
                emitted_vis = []
                panel.aux_visibility_changed.connect(emitted_vis.append)
                wb.btn_toggle_quote_aux.click()
                self.app.processEvents()
                self.assertFalse(panel.is_aux_panel_visible())
                self.assertFalse(wb.btn_toggle_quote_aux.isChecked())
                self.assertEqual(emitted_vis[-1], False)

                panel.set_aux_panel_visible(True)
                self.app.processEvents()
                self.assertTrue(panel.is_aux_panel_visible())
                self.assertTrue(wb.btn_toggle_quote_aux.isChecked())
                self.assertEqual(emitted_vis[-1], True)
                # Still on Tab 0 -> image decode must remain deferred
                self.assertTrue(panel._aux_preview_image_dirty)
                self.assertFalse(panel.aux_blueprint_viewer.has_image())

                # Switch to Tab 1 -> flushes deferred decode and checks compact toolbar fit under dark_cad QSS
                panel.aux_tabs.setCurrentIndex(1)
                self.app.processEvents()
                self.assertFalse(panel._aux_preview_image_dirty)
                self.assertIn("AUX-A", panel.lbl_aux_part_title.text())
                self.assertIn("主支架板", panel.lbl_aux_part_title.text())
                self.assertTrue(panel.aux_blueprint_viewer.has_image())
                self.assertTrue(panel.btn_aux_edit_process.isEnabled())

                viewer = panel.aux_blueprint_viewer
                self.assertLessEqual(viewer.minimumSizeHint().width(), panel.aux_panel.width())
                self.assertLessEqual(viewer.minimumSizeHint().width(), 300)
                for btn in (
                    viewer.btn_ccw,
                    viewer.btn_cw,
                    viewer.btn_180,
                    viewer.btn_fit,
                    viewer.btn_popout,
                ):
                    self.assertIsNotNone(btn)
                    self.assertGreaterEqual(btn.width(), btn.minimumSizeHint().width())

                panel.bom_parts_table.selectRow(1)
                self.app.processEvents()
                self.assertIn("AUX-B", panel.lbl_aux_part_title.text())
                self.assertFalse(panel.aux_blueprint_viewer.has_image())
                self.assertIsNone(wb._resolve_part_blueprint_path(parts[1]))

                # Hidden aux panel also defers decode when selection changes back to AUX-A
                panel.set_aux_panel_visible(False)
                panel.bom_parts_table.selectRow(0)
                self.app.processEvents()
                self.assertTrue(panel._aux_preview_image_dirty)
                self.assertFalse(panel.aux_blueprint_viewer.has_image())
                panel.set_aux_panel_visible(True)
                self.app.processEvents()
                self.assertFalse(panel._aux_preview_image_dirty)
                self.assertTrue(panel.aux_blueprint_viewer.has_image())

                # Quick quote rates trigger live recalculation & single host emission (no double-recalc)
                base_quote = wb.result.grand_total_quote
                emitted_rates = []
                wb.rate_settings.rates_changed.connect(emitted_rates.append)

                orig_recalc = wb.recalculate
                recalc_count = 0

                def _counting_recalc() -> None:
                    nonlocal recalc_count
                    recalc_count += 1
                    orig_recalc()

                wb.recalculate = _counting_recalc
                panel.sp_quick_profit.setValue(wb._rates.profit_pct + 10.0)
                self.app.processEvents()
                self.assertEqual(recalc_count, 1)
                self.assertEqual(len(emitted_rates), 1)
                self.assertGreater(wb.result.grand_total_quote, base_quote)
                after_profit_quote = wb.result.grand_total_quote

                panel.sp_quick_batch.setValue(3)
                self.app.processEvents()
                self.assertEqual(recalc_count, 2)
                self.assertEqual(len(emitted_rates), 2)
                self.assertEqual(wb._rates.batch_sets, 3)
                self.assertEqual(wb.rate_settings.collect_rates().batch_sets, 3)
                self.assertGreater(wb.result.grand_total_quote, after_profit_quote)

                # v1.3.3-rc.2: Aux scheme card visible & toolbar scheme controls hidden on Tab 3 with aux open
                self.assertTrue(panel.aux_scheme_card.isVisible())
                self.assertTrue(panel.cb_aux_cost_scheme.isVisible())
                self.assertTrue(panel.btn_aux_scheme_menu.isVisible())
                self.assertTrue(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_cost_schemes.isVisible())
                self.assertFalse(wb._act_btn_include_all_quote.isVisible())

                # Verify aux_scheme_card + waterfall_table + quick_rates_box fit cleanly at 1280x760
                panel.aux_tabs.setCurrentIndex(0)
                self.app.processEvents()
                aux_h = panel.aux_panel.height()
                card_h = panel.aux_scheme_card.height()
                qr_h = panel.quick_rates_box.height()
                wf_h = panel.waterfall_table.height()
                self.assertGreaterEqual(card_h, 52)
                self.assertGreaterEqual(qr_h, panel.quick_rates_box.minimumSizeHint().height())
                self.assertGreaterEqual(wf_h, 160)
                self.assertLessEqual(card_h + qr_h + wf_h, aux_h + 10)

                # Verify switching scheme via cb_aux_cost_scheme updates result & syncs wb.cb_cost_scheme
                sch_only_a = wb._create_scheme("辅栏仅A方案", ["AUX-B"])
                self.app.processEvents()
                self.assertEqual(wb.result.active_scheme_id, sch_only_a.scheme_id)
                self.assertEqual(panel.cb_aux_cost_scheme.currentData(), sch_only_a.scheme_id)
                self.assertIn("排除 1 种", panel.lbl_aux_scheme_meta.text())
                idx_def_aux = panel.cb_aux_cost_scheme.findData("default")
                self.assertGreaterEqual(idx_def_aux, 0)
                panel.cb_aux_cost_scheme.setCurrentIndex(idx_def_aux)
                self.app.processEvents()
                self.assertEqual(wb.result.active_scheme_id, "default")
                self.assertEqual(wb.cb_cost_scheme.currentData(), "default")
                self.assertIn("全套计入", panel.lbl_aux_scheme_meta.text())

                # Verify aux_steps_table & Tab 1 title reflect selected part's process_steps
                panel.aux_tabs.setCurrentIndex(1)
                panel.bom_parts_table.selectRow(0)
                self.app.processEvents()
                part_a = next(p for p in wb.result.parts if p.drawing_no == "AUX-A")
                self.assertEqual(panel.aux_steps_table.columnCount(), 5)
                self.assertEqual(panel.aux_steps_table.rowCount(), len(part_a.process_steps))
                self.assertEqual(
                    panel.aux_tabs.tabText(1),
                    f"工艺明细 ({len(part_a.process_steps)}道)",
                )
                for r, st in enumerate(part_a.process_steps):
                    self.assertEqual(panel.aux_steps_table.item(r, 0).text(), str(st.step_no))
                    self.assertEqual(panel.aux_steps_table.item(r, 1).text(), st.name)
                    self.assertEqual(
                        panel.aux_steps_table.item(r, 4).text(),
                        f"¥{st.cost_rmb:,.2f}",
                    )
            finally:
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()

    def test_quote_aux_module_switch_auto_selects_row0_steps(self) -> None:
        from mfg_quote.gui.main_window import MainWindow

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parts = [
                PartItem(
                    safe_id="M1-A",
                    drawing_no="M1-A",
                    name="机架板",
                    module="A机架",
                    category="钢件",
                    material="Q235-A",
                    qty=1,
                    nominal_weight_kg=4.0,
                    part_type="plate",
                    geometry_dims={"length": 200.0, "width": 100.0, "thickness": 10.0},
                ),
                PartItem(
                    safe_id="M2-A",
                    drawing_no="M2-A",
                    name="传动轴",
                    module="B传动",
                    category="钢件",
                    material="45",
                    qty=1,
                    nominal_weight_kg=2.0,
                    part_type="shaft",
                    geometry_dims={"diameter": 40.0, "length": 180.0},
                ),
            ]
            wb = MainWindow(config_dir=root / "cfg", auto_load_default=False, embedded=True)
            try:
                wb.set_shell_chrome_compact(True)
                wb.set_shell_section("cost")
                wb.load_external_parts(parts, project_name="ModAutoSel", export_dir=root / "exp")
                wb.resize(1280, 760)
                wb.show()
                self.app.processEvents()

                panel = wb.bom_quote_panel
                self.assertEqual(panel.bom_bundle_table.rowCount(), 2)
                panel.bom_bundle_table.selectRow(1)
                self.app.processEvents()
                part_b = next(p for p in wb.result.parts if p.drawing_no == "M2-A")
                self.assertIn("M2-A", panel.lbl_aux_part_title.text())
                self.assertEqual(panel.aux_steps_table.rowCount(), len(part_b.process_steps))
                self.assertTrue(panel.aux_tabs.tabText(1).startswith("工艺明细 ("))
                # Empty selection fallback resets Tab 1 text
                panel._selected_part_dno = None
                panel._update_aux_part_preview()
                self.assertEqual(panel.aux_tabs.tabText(1), "工艺明细与蓝图")
                self.assertEqual(panel.aux_steps_table.rowCount(), 0)
            finally:
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()

    def test_quote_toolbar_summary_elides_long_scheme_name_without_overflow(self) -> None:
        from mfg_quote.gui.main_window import MainWindow

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parts = [
                PartItem(
                    safe_id="LONG-A",
                    drawing_no="LONG-A",
                    name="测试主支架",
                    module="机架组件",
                    category="钢件",
                    material="Q235-A",
                    qty=1,
                    nominal_weight_kg=3.0,
                    part_type="plate",
                    geometry_dims={"length": 180.0, "width": 100.0, "thickness": 10.0},
                ),
            ]
            wb = MainWindow(config_dir=root / "cfg", auto_load_default=False, embedded=True)
            try:
                wb.set_shell_chrome_compact(True)
                wb.set_shell_section("cost")
                wb.load_external_parts(parts, project_name="LongSchemeTest", export_dir=root / "exp")
                long_name = "超长客户定制报价方案名称用于验证工具栏按钮不被挤入溢出菜单二〇二七版甲乙丙丁戊己庚辛壬癸子丑寅卯"
                self.assertGreaterEqual(len(long_name), 45)
                wb._create_scheme(long_name, [])
                wb.resize(1060, 760)
                wb.show()
                self.app.processEvents()

                self.assertTrue(wb.bom_quote_panel.is_aux_panel_visible())
                self.assertTrue(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertTrue(wb.btn_toggle_quote_aux.isVisible())
                self.assertTrue(wb.btn_save_quote.isVisible())
                self.assertTrue(wb.btn_quote_export.isVisible())
                self.assertIn(long_name, wb.lbl_quote_toolbar_summary.toolTip())
                self.assertIn("计入 1/1 组件 (1/1 种零件)", wb.lbl_quote_toolbar_summary.text())
                self.assertLessEqual(wb.lbl_quote_toolbar_summary.width(), 520)
                self.assertLessEqual(
                    wb.lbl_quote_toolbar_summary.geometry().right(),
                    wb.btn_toggle_quote_aux.geometry().left(),
                )
            finally:
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()

    def test_recalc_button_flushes_pending_review_edit_and_warns_when_empty(self) -> None:
        from unittest.mock import patch

        from mfg_quote.engine import analyze_project as real_analyze_project
        from mfg_quote.gui.main_window import MainWindow

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parts = [
                PartItem(
                    safe_id="RC-01",
                    drawing_no="RC-01",
                    name="调节座",
                    module="进料组件",
                    category="钢件",
                    material="Q235-A",
                    qty=1,
                    nominal_weight_kg=2.5,
                    part_type="plate",
                    geometry_dims={"length": 150.0, "width": 90.0, "thickness": 12.0},
                ),
            ]
            wb = MainWindow(config_dir=root / "cfg", auto_load_default=False, embedded=True)
            try:
                wb.set_shell_chrome_compact(True)
                wb.set_shell_section("process")
                wb.load_external_parts(parts, project_name="RecalcFlush", export_dir=root / "exp")
                wb.parts_table.selectRow(0)
                self.app.processEvents()
                self.assertIsNotNone(wb.result)
                assert wb.result is not None
                initial_quote = wb.result.grand_total_quote

                # Simulate uncommitted spinbox text edit without pressing Enter or clicking save
                wb.review_panel.extra_cost_spin.lineEdit().setText("250.00")
                with patch(
                    "mfg_quote.gui.main_window.analyze_project",
                    side_effect=real_analyze_project,
                ) as mock_analyze:
                    wb.btn_recalc.click()
                    self.app.processEvents()

                self.assertEqual(mock_analyze.call_count, 1)
                self.assertGreater(wb.result.grand_total_quote, initial_quote)
                self.assertTrue(wb.btn_recalc.text().startswith("已重算"))
                wb._restore_recalc_button_label()
                self.assertEqual(wb.btn_recalc.text(), "重新计算")
            finally:
                wb.shutdown_workers()
                wb.close()
                wb.deleteLater()
                self.app.processEvents()

            empty_wb = MainWindow(
                config_dir=root / "cfg_empty",
                auto_load_default=False,
                embedded=False,
            )
            try:
                with patch("mfg_quote.gui.main_window.QMessageBox.information") as mock_info:
                    empty_wb.btn_recalc.click()
                    self.app.processEvents()
                mock_info.assert_called_once()
                self.assertEqual(mock_info.call_args[0][1], "暂无可计算零件")
                self.assertEqual(empty_wb.btn_recalc.text(), "重新计算")
            finally:
                empty_wb.shutdown_workers()
                empty_wb.close()
                empty_wb.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
