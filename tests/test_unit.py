"""Automated unit tests for Blueprint-to-SolidWorks Studio (offline, fast)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import openpyxl

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from bp2sw.antigravity_agent import AntigravityBridgeManager, AntigravityCLIAgent
from bp2sw.config import AppConfig
from bp2sw.excel_tracker import (
    export_progress_excel,
    guess_drawing_no_from_filename,
    load_bom_excel,
    normalize_drawing_no,
)
from bp2sw.physics_validator import validate_blueprint_spec
from bp2sw.presets import get_demo_presets
from bp2sw.updater import parse_release_payload
from bp2sw.version import APP_VERSION, is_newer_version, parse_version
from bp2sw.schemas import (
    BlueprintSpec,
    BushingOrFlangeSpec,
    HoleSpec,
    PlateSpec,
    ProfileTubeSpec,
    QAReport,
    TaskRecord,
)


class TestAgyJsonExtraction(unittest.TestCase):
    def setUp(self):
        self.agent = AntigravityCLIAgent(AppConfig())

    def test_outer_envelope_with_fenced_json_response(self):
        inner = {"drawing_number": "P-1001", "part_name": "皮带轮", "category": "custom_script"}
        envelope = {
            "conversation_id": "abc-123",
            "status": "SUCCESS",
            "response": f"```json\n{json.dumps(inner, ensure_ascii=False)}\n```",
        }
        parsed = self.agent._extract_json_from_cli_stdout(json.dumps(envelope, ensure_ascii=False))
        self.assertEqual(parsed["drawing_number"], "P-1001")
        self.assertEqual(parsed["part_name"], "皮带轮")

    def test_outer_envelope_with_prose_and_fenced_python_code(self):
        inner = {
            "python_code": "import math\n# comment with {braces}\nrev = revolve_boss(doc, sk, 360.0)\n",
            "explanation": "Revolved pulley",
        }
        envelope = {
            "status": "SUCCESS",
            "response": "Here is the script:\n```json\n" + json.dumps(inner) + "\n```\nDone.",
        }
        parsed = self.agent._extract_json_from_cli_stdout(json.dumps(envelope))
        self.assertIn("revolve_boss", parsed["python_code"])

    def test_outer_envelope_with_dict_structured_output(self):
        envelope = {"status": "SUCCESS", "structured_output": {"passed": True, "score": 96}}
        parsed = self.agent._extract_json_from_cli_stdout(json.dumps(envelope))
        self.assertTrue(parsed["passed"])
        self.assertEqual(parsed["score"], 96)

    def test_error_status_raises(self):
        envelope = {"status": "ERROR", "error": "Quota exceeded"}
        with self.assertRaises(RuntimeError):
            self.agent._extract_json_from_cli_stdout(json.dumps(envelope))


class TestPhysicsValidator(unittest.TestCase):
    def test_demo_presets_pass_physics(self):
        for dno, (spec, _rot, _img) in get_demo_presets().items():
            res = validate_blueprint_spec(spec)
            self.assertIsNotNone(res.estimated_mass_kg)
            self.assertGreater(res.estimated_mass_kg, 0.1)
            self.assertLess(abs(res.mass_diff_pct or 0.0), 15.0, f"{dno}: {res.warnings}")

    def test_bushing_and_profile_mass(self):
        bf = BlueprintSpec(
            drawing_number="TEST-BF",
            part_name="法兰套",
            material="45",
            category="bushing_or_flange",
            bushing_or_flange=BushingOrFlangeSpec(
                outer_diameter_mm=120,
                bore_diameter_mm=45,
                total_length_mm=50,
                hub_diameter_mm=75,
                hub_length_mm=30,
                bolt_hole_count=4,
                bolt_circle_diameter_mm=95,
                bolt_hole_diameter_mm=12,
            ),
        )
        res_bf = validate_blueprint_spec(bf)
        self.assertIsNotNone(res_bf.estimated_mass_kg)
        self.assertGreater(res_bf.estimated_mass_kg, 1.5)

        pt = BlueprintSpec(
            drawing_number="TEST-PT",
            part_name="方管支架",
            material="Q235-A",
            category="profile_tube",
            profile_tube=ProfileTubeSpec(
                profile_type="square_tube",
                width_mm=50,
                height_mm=50,
                wall_thickness_mm=5,
                length_mm=320,
                holes=[HoleSpec(x_mm=60, y_mm=25, diameter_mm=10), HoleSpec(x_mm=260, y_mm=25, diameter_mm=10)],
            ),
        )
        res_pt = validate_blueprint_spec(pt)
        self.assertIsNotNone(res_pt.estimated_mass_kg)
        self.assertGreater(res_pt.estimated_mass_kg, 2.0)

    def test_plate_hole_out_of_bounds_warning(self):
        bad_plate = BlueprintSpec(
            drawing_number="BAD-PL",
            part_name="越界孔板",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(
                length_mm=100,
                width_mm=80,
                thickness_mm=10,
                origin_mode="center_x_bottom_y",
                holes=[HoleSpec(x_mm=49, y_mm=40, diameter_mm=10)],
            ),
        )
        res = validate_blueprint_spec(bad_plate)
        self.assertFalse(res.ok)
        self.assertTrue(any("超出板件外轮廓" in w for w in res.warnings))


class TestExcelAndBridge(unittest.TestCase):
    def test_normalize_drawing_no(self):
        self.assertEqual(guess_drawing_no_from_filename("P1001.JPG"), "P1001")
        self.assertEqual(normalize_drawing_no("P1002/01"), "P1002-1")
        self.assertEqual(normalize_drawing_no("  P1001-01 "), "P1001-1")
        self.assertEqual(normalize_drawing_no("DEMO-100-01"), "DEMO-100-01")

    def test_synthetic_bom_excel_parsing(self):
        with tempfile.TemporaryDirectory() as td:
            xlsx = Path(td) / "demo_bom.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["序号", "图号", "名称", "材料", "数量", "净重(kg)"])
            ws.append([1, "DEMO-01", "双槽V带轮", "HT250", 1, 3.7])
            ws.append([2, "P1002/01", "多孔连接板", "Q235-A", 2, 2.6])
            wb.save(str(xlsx))

            bom = load_bom_excel(str(xlsx))
            self.assertIn("DEMO-1", bom)
            self.assertIn("P1002-1", bom)
            self.assertEqual(bom["DEMO-1"]["part_name"], "双槽V带轮")
            self.assertAlmostEqual(bom["P1002-1"]["weight_kg"], 2.6)

    def test_excel_export_and_bridge_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            presets = []
            for dno, (sp, rot, img) in get_demo_presets().items():
                presets.append(
                    TaskRecord(
                        task_id=f"t_{dno}",
                        drawing_number=sp.drawing_number,
                        part_name=sp.part_name,
                        material=sp.material,
                        image_path=img,
                        rotation_deg=rot,
                        spec_json=sp.model_dump_json(),
                    )
                )
            xlsx_out = str(Path(td) / "progress.xlsx")
            export_progress_excel(presets, xlsx_out)
            self.assertTrue(Path(xlsx_out).exists())
            self.assertGreater(Path(xlsx_out).stat().st_size, 4000)

            batch_path, prompt = AntigravityBridgeManager.export_pending_analyze_batch(presets[:1], {}, td, max_parallel=2)
            self.assertTrue(batch_path.exists())
            self.assertIn("bp2sw-concurrent-reader", prompt)

            dirs = AntigravityBridgeManager.ensure_dirs(td)
            t0 = presets[0]
            (dirs["results"] / f"{t0.task_id}.json").write_text(
                json.dumps(
                    {
                        "task_id": t0.task_id,
                        "applied_rotation_deg": 90,
                        "spec": json.loads(t0.spec_json),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (dirs["qa_results"] / f"{t0.task_id}.json").write_text(
                json.dumps(
                    {
                        "task_id": t0.task_id,
                        "drawing_number": t0.drawing_number,
                        "report": QAReport(passed=True, score=95, summary="Looks clean").model_dump(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            specs, qas, errs = AntigravityBridgeManager.poll_results(td)
            self.assertEqual(errs, [])
            self.assertEqual(len(specs), 1)
            self.assertEqual(specs[0].applied_rotation_deg, 90)
            self.assertEqual(len(qas), 1)
            self.assertTrue(qas[0].report.passed)

    def test_output_path_and_export_config(self):
        cfg = AppConfig(
            output_dir=r"C:\TestOut",
            use_type_subfolders=True,
            export_sldprt=True,
            export_step=True,
            export_slddrw=False,
            export_pdf=True,
            export_dwg=True,
        )
        self.assertEqual(cfg.resolve_parts_dir(), Path(r"C:\TestOut\01_零件_Parts"))
        self.assertEqual(cfg.resolve_drawings_dir(), Path(r"C:\TestOut\03_工程图_Drawings"))
        self.assertEqual(cfg.export_summary_text(), "SLDPRT+STEP+PDF+DWG")

        cfg.use_type_subfolders = False
        self.assertEqual(cfg.resolve_parts_dir(), Path(r"C:\TestOut"))
        self.assertEqual(cfg.resolve_drawings_dir(), Path(r"C:\TestOut"))

        cfg.parts_output_dir = r"D:\CustomParts"
        cfg.drawings_output_dir = r"D:\CustomDrws"
        self.assertEqual(cfg.resolve_parts_dir(), Path(r"D:\CustomParts"))
        self.assertEqual(cfg.resolve_drawings_dir(), Path(r"D:\CustomDrws"))


class TestVersioningAndUpdater(unittest.TestCase):
    def test_semver_comparison(self):
        self.assertEqual(parse_version("v1.0.0"), (1, 0, 0))
        self.assertEqual(parse_version("1.2"), (1, 2, 0))
        self.assertTrue(is_newer_version("v1.1.0", "1.0.0"))
        self.assertTrue(is_newer_version("2.0.0", "1.9.9"))
        self.assertFalse(is_newer_version("v1.0.0", "1.0.0"))
        self.assertFalse(is_newer_version("v0.9.9", "1.0.0"))
        self.assertEqual(parse_version(APP_VERSION)[0], 1)

    def test_parse_github_release_payload(self):
        payload = {
            "tag_name": "v1.2.0",
            "name": "Studio v1.2.0",
            "html_url": "https://github.com/goldf2/blueprint-to-solidworks-gui/releases/tag/v1.2.0",
            "body": "Added auto-updater",
            "published_at": "2026-12-27T10:00:00Z",
            "zipball_url": "https://api.github.com/repos/goldf2/blueprint-to-solidworks-gui/zipball/v1.2.0",
            "assets": [
                {
                    "name": "Blueprint2SolidWorksStudio-v1.2.0-win64.zip",
                    "browser_download_url": "https://example.com/app.zip",
                    "size": 123456789,
                },
                {
                    "name": "Blueprint2SolidWorksStudio-v1.2.0-win64.zip.sha256",
                    "browser_download_url": "https://example.com/app.zip.sha256",
                    "size": 128,
                },
            ],
        }
        info = parse_release_payload(payload)
        self.assertEqual(info.version, "1.2.0")
        self.assertEqual(info.tag_name, "v1.2.0")
        self.assertEqual(info.asset_name, "Blueprint2SolidWorksStudio-v1.2.0-win64.zip")
        self.assertEqual(info.sha256_url, "https://example.com/app.zip.sha256")
        self.assertEqual(info.published_at, "2026-12-27")


if __name__ == "__main__":
    unittest.main(verbosity=2)
