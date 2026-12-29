"""Automated unit tests for Blueprint-to-SolidWorks Studio (offline, fast)."""

from __future__ import annotations

import gc
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


def _drain_qt_deletes(app) -> None:
    """Flush queued Qt DeferredDelete events while QApplication is still alive."""
    from PySide6.QtCore import QCoreApplication, QEvent

    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    if app is not None:
        app.processEvents()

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

    def test_inline_json_schema_dereferences_and_unwraps_nullable(self):
        from bp2sw.antigravity_agent import inline_json_schema
        from bp2sw.schemas import CustomScriptResponse

        def _assert_clean_schema(node, path="$"):
            if isinstance(node, dict):
                self.assertNotIn("$defs", node, f"$defs left at {path}")
                self.assertNotIn("$ref", node, f"$ref left at {path}")
                self.assertNotIn("anyOf", node, f"anyOf left at {path}")
                if "default" in node:
                    self.assertIsNotNone(node["default"], f"default: null left at {path}")
                for k, v in node.items():
                    _assert_clean_schema(v, f"{path}.{k}")
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    _assert_clean_schema(v, f"{path}[{i}]")

        bp_raw = BlueprintSpec.model_json_schema()
        self.assertIn("$defs", bp_raw)
        bp_inlined = inline_json_schema(bp_raw)
        _assert_clean_schema(bp_inlined)
        # Ensure original schema dict was not mutated
        self.assertIn("$defs", bp_raw)

        self.assertIn("origin_mode", bp_inlined["properties"]["plate"]["properties"])
        self.assertIn(
            "x_mm",
            bp_inlined["properties"]["plate"]["properties"]["holes"]["items"]["properties"],
        )
        self.assertIn(
            "pitch_diameter_mm",
            bp_inlined["properties"]["v_pulley"]["properties"],
        )

        qa_inlined = inline_json_schema(QAReport.model_json_schema())
        _assert_clean_schema(qa_inlined)
        self.assertIn("severity", qa_inlined["properties"]["issues"]["items"]["properties"])

        cs_inlined = inline_json_schema(CustomScriptResponse.model_json_schema())
        _assert_clean_schema(cs_inlined)
        self.assertIn("python_code", cs_inlined["properties"])

        # Bridge write_schemas persists dereferenced schemas
        with tempfile.TemporaryDirectory() as td:
            spec_p, qa_p = AntigravityBridgeManager.write_schemas(td)
            _assert_clean_schema(json.loads(spec_p.read_text(encoding="utf-8")))
            _assert_clean_schema(json.loads(qa_p.read_text(encoding="utf-8")))

        # Cycle guard prevents infinite recursion on self-referential $defs
        cyclic = {
            "$defs": {"Node": {"type": "object", "properties": {"next": {"$ref": "#/$defs/Node"}}}},
            "$ref": "#/$defs/Node",
        }
        resolved_cyclic = inline_json_schema(cyclic)
        self.assertEqual(resolved_cyclic["type"], "object")
        self.assertNotIn("$defs", resolved_cyclic)

    def test_parse_json_str_concatenated_and_enveloped_duplicates(self):
        concat = '{"drawing_number":"A"}\n{"drawing_number":"B"}'
        self.assertEqual(self.agent._parse_json_str(concat)["drawing_number"], "B")

        envelope = {"status": "SUCCESS", "response": concat}
        self.assertEqual(
            self.agent._extract_json_from_cli_stdout(json.dumps(envelope))["drawing_number"],
            "B",
        )

        dup_envelopes = (
            json.dumps({"status": "SUCCESS", "response": '{"drawing_number":"A"}'})
            + "\n"
            + json.dumps({"status": "SUCCESS", "response": '{"drawing_number":"B"}'})
        )
        self.assertEqual(
            self.agent._extract_json_from_cli_stdout(dup_envelopes)["drawing_number"],
            "B",
        )

        fenced_concat = '```json\n{"drawing_number":"A"}\n{"drawing_number":"C"}\n```'
        self.assertEqual(self.agent._parse_json_str(fenced_concat)["drawing_number"], "C")

        with self.assertRaises(RuntimeError):
            self.agent._parse_json_str("not valid json at all {broken")

        with self.assertRaises(RuntimeError):
            self.agent._parse_json_str("[1, 2, 3]")

    def test_inline_json_schema_adds_omit_not_null_hint_for_nullable_fields(self):
        from bp2sw.antigravity_agent import inline_json_schema

        bp_inlined = inline_json_schema(BlueprintSpec.model_json_schema())
        plate_desc = bp_inlined["properties"]["plate"].get("description", "")
        self.assertIn("do not pass null", plate_desc.lower())
        dno_desc = bp_inlined["properties"]["drawing_number"].get("description", "")
        self.assertNotIn("do not pass null", dno_desc.lower())

        synthetic = {
            "$defs": {
                "Sub": {"type": "object", "properties": {"a": {"type": "string"}}},
            },
            "type": "object",
            "properties": {
                "with_desc": {
                    "anyOf": [{"type": "number"}, {"type": "null"}],
                    "default": None,
                    "description": "Outer diameter",
                },
                "already_hinted": {
                    "anyOf": [{"type": "number"}, {"type": "null"}],
                    "default": None,
                    "description": "Optional value (do not pass null)",
                },
                "no_desc": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "default": None,
                },
                "non_null_ref": {
                    "$ref": "#/$defs/Sub",
                    "description": "Required sub-object",
                },
            },
        }
        res = inline_json_schema(synthetic)
        self.assertEqual(
            res["properties"]["with_desc"]["description"],
            "Outer diameter (omit if unknown/unused; do not pass null)",
        )
        self.assertEqual(
            res["properties"]["already_hinted"]["description"],
            "Optional value (do not pass null)",
        )
        self.assertEqual(
            res["properties"]["no_desc"]["description"],
            "Omit if unknown/unused; do not pass null.",
        )
        self.assertEqual(
            res["properties"]["non_null_ref"]["description"],
            "Required sub-object",
        )

    def test_extract_json_rejects_empty_cli_envelope(self):
        empty_envelopes = [
            {"status": "SUCCESS", "conversation_id": "c-1", "response": ""},
            {"status": "SUCCESS", "conversation_id": "c-2", "response": "   "},
            {"status": "SUCCESS", "conversation_id": "c-3", "response": "\n\t"},
            {"status": "SUCCESS", "session_id": "s-1", "structured_output": None},
            {"status": "SUCCESS", "response": ""},
            {"status": "SUCCESS", "structured_output": {}},
        ]
        for env in empty_envelopes:
            with self.assertRaisesRegex(RuntimeError, "返回空结构化响应"):
                self.agent._extract_json_from_cli_stdout(json.dumps(env))

        # Non-envelope plain payload remains accepted
        plain = {"drawing_number": "P-1001"}
        self.assertEqual(
            self.agent._extract_json_from_cli_stdout(json.dumps(plain)),
            plain,
        )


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


class TestMainWindowUILayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from bp2sw.gui.styles import DARK_CAD_QSS

        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyleSheet(DARK_CAD_QSS)

    def setUp(self):
        from PySide6.QtCore import QObject, Signal
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod

        self._td = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._td.name)
        self.cfg_path = self.tmp_dir / "test_config.json"

        class FakeSolidWorksWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg
                self.opened_files = []
                self.build_calls = []
                self.open_return = True
                self.enqueue_build_return = True
                self.active_tid = None
                self.stopping = False
                self.building = False
                self.pending_builds = 0
                self.checked_connections = 0
                self.started = False
                self.shut_down = False

            def start(self):
                self.started = True

            def shutdown(self):
                self.shut_down = True

            def enqueue_check_connection(self):
                self.checked_connections += 1
                return True

            def enqueue_open_file(self, path: str):
                self.opened_files.append(path)
                return self.open_return

            def enqueue_build(self, task, high_priority: bool = False):
                self.build_calls.append((task.task_id, high_priority))
                return self.enqueue_build_return

            def clear_pending_builds(self):
                self.pending_builds = 0
                return 0

            def is_building(self) -> bool:
                return self.building

            def active_build_task_id(self):
                return self.active_tid

            def pending_build_count(self) -> int:
                return self.pending_builds

            def is_busy_with_builds(self) -> bool:
                return self.building or self.pending_builds > 0

            def is_stopping(self) -> bool:
                return self.stopping

            def update_config(self, cfg):
                self.cfg = cfg

        test_cfg = AppConfig(
            output_dir=str(self.tmp_dir / "out"),
            auto_check_updates=False,
            ai_engine="antigravity_cli",
        )
        self._p_cfg = patch.object(cfg_mod, "CONFIG_PATH", self.cfg_path)
        self._p_sw = patch.object(mw_mod, "SolidWorksQueueWorker", FakeSolidWorksWorker)
        self._p_upd = patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None)
        self._p_cfg.start()
        test_cfg.save()
        self._p_sw.start()
        self._p_upd.start()

        self.win = mw_mod.MainWindow()
        self.win.resize(1280, 760)
        self.win.show()
        self.app.processEvents()

    def tearDown(self):
        self.win.bridge_timer.stop()
        self.win.activity_timer.stop()
        self.win.close()
        self.win.deleteLater()
        self.app.processEvents()
        _drain_qt_deletes(self.app)
        self.win = None
        self._p_upd.stop()
        self._p_sw.stop()
        self._p_cfg.stop()
        self._td.cleanup()

    def test_menubar_and_toolbar_fit_1280(self):
        from PySide6.QtWidgets import QToolButton

        mb = self.win.menuBar()
        titles = [a.text() for a in mb.actions()]
        self.assertEqual(titles, ["文件(&F)", "任务(&T)", "视图(&V)", "工具(&L)", "帮助(&H)"])

        tb = self.win.main_toolbar
        self.assertFalse(tb.isMovable())
        self.assertFalse(tb.isFloatable())
        self.assertLessEqual(tb.sizeHint().width(), 1280)
        ext_btn = tb.findChild(QToolButton, "qt_toolbar_ext_button")
        if ext_btn is not None:
            self.assertFalse(ext_btn.isVisible())

        # Ensure removed buttons are not in the top toolbar
        tb_texts = [w.text() for w in tb.findChildren(QToolButton)]
        self.assertFalse(any("进度表" in t or "停止" in t or "示例样板" in t for t in tb_texts))
        self.assertIsNotNone(self.win.btn_import_menu)
        self.assertEqual(
            self.win.btn_import_menu.popupMode(),
            QToolButton.ToolButtonPopupMode.MenuButtonPopup,
        )

    def test_demo_presets_and_dynamic_counts(self):
        from PySide6.QtCore import Qt

        self.win._load_demo_presets()
        self.app.processEvents()

        total = len(self.win.tasks)
        self.assertGreaterEqual(total, 3)
        self.assertEqual(self.win.lbl_sel_count.text(), f"已选 {total}/{total}")
        self.assertEqual(self.win.btn_sw_batch.text(), f"2. SW建模出图 ({total})")

        expected_ai = sum(1 for t in self.win.tasks if t.image_path and os.path.exists(t.image_path))
        self.assertEqual(self.win.btn_analyze_batch.text(), f"1. 识图 ({expected_ai})")
        self.assertEqual(self.win.btn_qa_batch.text(), "3. 视觉 QA (0)")

        # Uncheck row 0 directly and verify itemChanged updates counts immediately
        self.win.tbl.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
        self.app.processEvents()
        self.assertEqual(self.win.lbl_sel_count.text(), f"已选 {total - 1}/{total}")
        self.assertEqual(self.win.btn_sw_batch.text(), f"2. SW建模出图 ({total - 1})")

        # Filter down to first row's drawing number and verify denominator updates
        first_dno = self.win.tasks[0].drawing_number
        self.win.ed_search.setText(first_dno)
        self.app.processEvents()
        self.assertEqual(self.win.lbl_sel_count.text(), "已选 0/1")
        self.assertEqual(self.win.btn_sw_batch.text(), "2. SW建模出图 (0)")

    def test_remove_single_selected_task(self):
        self.win._load_demo_presets()
        self.app.processEvents()
        orig_ids = [t.task_id for t in self.win.tasks]
        self.assertGreaterEqual(len(orig_ids), 3)

        self.win.tbl.selectRow(1)
        self.app.processEvents()
        removed_id = orig_ids[1]
        self.win._remove_selected_task()
        self.app.processEvents()

        remaining_ids = [t.task_id for t in self.win.tasks]
        self.assertNotIn(removed_id, remaining_ids)
        self.assertEqual(len(remaining_ids), len(orig_ids) - 1)
        self.assertIn(orig_ids[0], remaining_ids)
        self.assertIn(orig_ids[2], remaining_ids)

    def test_artifact_chips_enable_only_for_existing_files(self):
        part_file = self.tmp_dir / "demo.SLDPRT"
        pdf_file = self.tmp_dir / "demo.pdf"
        part_file.write_bytes(b"sldprt")
        pdf_file.write_bytes(b"pdf")

        task = TaskRecord(
            task_id="chip1",
            drawing_number="CHIP-01",
            part_name="测试块",
            image_path="",
            part_path=str(part_file),
            step_path=str(self.tmp_dir / "missing.STEP"),
            drawing_path="",
            pdf_path=str(pdf_file),
            dwg_path=str(self.tmp_dir / "missing.dwg"),
        )
        self.win.tasks.append(task)
        self.win.task_map[task.task_id] = task
        self.win._rebuild_table()
        self.win.tbl.selectRow(0)
        self.app.processEvents()

        self.assertTrue(self.win.artifact_chips["sldprt"].isEnabled())
        self.assertFalse(self.win.artifact_chips["step"].isEnabled())
        self.assertFalse(self.win.artifact_chips["slddrw"].isEnabled())
        self.assertTrue(self.win.artifact_chips["pdf"].isEnabled())
        self.assertFalse(self.win.artifact_chips["dwg"].isEnabled())

        self.win.artifact_chips["sldprt"].click()
        self.assertEqual(self.win.sw_worker.opened_files, [str(part_file)])

        # Also check single-item action buttons are neutral (no primaryBtn/successBtn)
        self.assertNotIn(self.win.btn_one_ai.objectName(), ("primaryBtn", "successBtn"))
        self.assertNotIn(self.win.btn_one_sw.objectName(), ("primaryBtn", "successBtn"))
        self.assertTrue(self.win.btn_one_ai.isEnabled())

    def test_bridge_status_visibility_by_engine(self):
        # Default is antigravity_cli -> hidden
        self.assertFalse(self.win.lbl_bridge_status.isVisible())

        # Switch to antigravity_bridge -> visible
        idx_bridge = self.win._engine_keys.index("antigravity_bridge")
        self.win.cb_engine_bar.setCurrentIndex(idx_bridge)
        self.app.processEvents()
        self.assertTrue(self.win.lbl_bridge_status.isVisible())

        # Switch to gemini_api -> hidden
        idx_api = self.win._engine_keys.index("gemini_api")
        self.win.cb_engine_bar.setCurrentIndex(idx_api)
        self.app.processEvents()
        self.assertFalse(self.win.lbl_bridge_status.isVisible())

    def test_contextual_stop_button_state(self):
        self.assertFalse(self.win._has_active_or_queued_jobs())
        self.assertFalse(self.win.btn_stop.isEnabled())

        task = TaskRecord(task_id="q1", drawing_number="Q-01", image_path="", sw_status="排队中")
        self.win.tasks.append(task)
        self.win.task_map[task.task_id] = task
        self.win._rebuild_table()
        self.app.processEvents()

        self.assertTrue(self.win._has_active_or_queued_jobs())
        self.assertTrue(self.win.btn_stop.isEnabled())

        task.sw_status = "完成"
        self.win._refresh_task_row(task.task_id)
        self.app.processEvents()
        self.assertFalse(self.win._has_active_or_queued_jobs())
        self.assertFalse(self.win.btn_stop.isEnabled())

    def test_log_drawer_collapse_expand_syncs_menu_action(self):
        self.assertTrue(self.win.log_box.isVisible())
        self.assertTrue(self.win.act_toggle_log.isChecked())
        self.assertEqual(self.win.btn_toggle_log.text(), "执行日志")
        self.assertFalse(self.win.btn_toggle_log.icon().isNull())

        # Collapse via toggle button
        self.win.btn_toggle_log.click()
        self.app.processEvents()
        self.assertFalse(self.win.log_box.isVisible())
        self.assertFalse(self.win.act_toggle_log.isChecked())
        self.assertEqual(self.win.btn_toggle_log.text(), "执行日志")
        self.assertFalse(self.win.btn_toggle_log.icon().isNull())
        self.assertLessEqual(self.win.log_panel.maximumHeight(), 40)

        # Expand via 视图 menu action
        self.win.act_toggle_log.trigger()
        self.app.processEvents()
        self.assertTrue(self.win.log_box.isVisible())
        self.assertTrue(self.win.act_toggle_log.isChecked())
        self.assertEqual(self.win.btn_toggle_log.text(), "执行日志")
        self.assertFalse(self.win.btn_toggle_log.icon().isNull())

    def test_filter_dropped_paths_helper(self):
        from bp2sw.gui.main_window import filter_dropped_paths

        dxf = self.tmp_dir / "part.dxf"
        png = self.tmp_dir / "scan.png"
        xlsx = self.tmp_dir / "bom.xlsx"
        temp_xlsx = self.tmp_dir / "~$lock.xlsx"
        txt = self.tmp_dir / "readme.txt"
        sub = self.tmp_dir / "subdir"
        sub.mkdir()
        for f in (dxf, png, xlsx, temp_xlsx, txt):
            f.write_text("x", encoding="utf-8")

        media, boms, dirs = filter_dropped_paths(
            [str(dxf), str(png), str(xlsx), str(temp_xlsx), str(txt), str(sub), str(self.tmp_dir / "nope.png")]
        )
        self.assertEqual(media, [str(dxf), str(png)])
        self.assertEqual(boms, [str(xlsx)])
        self.assertEqual(dirs, [str(sub)])

    def test_remove_middle_task_preserves_subsequent_checkbox_states(self):
        from PySide6.QtCore import Qt

        t_a = TaskRecord(task_id="id_a", drawing_number="D-A", image_path="")
        t_b = TaskRecord(task_id="id_b", drawing_number="D-B", image_path="")
        t_c = TaskRecord(task_id="id_c", drawing_number="D-C", image_path="")
        self.win.tasks = [t_a, t_b, t_c]
        self.win.task_map = {t.task_id: t for t in self.win.tasks}
        self.win._rebuild_table()
        self.app.processEvents()

        # Uncheck row 1 (B), keep A and C checked, then remove B
        self.win.tbl.item(1, 0).setCheckState(Qt.CheckState.Unchecked)
        self.win.tbl.selectRow(1)
        self.app.processEvents()
        self.win._remove_selected_task()
        self.app.processEvents()

        self.assertEqual([t.task_id for t in self.win.tasks], ["id_a", "id_c"])
        self.assertEqual(self.win.tbl.item(0, 0).checkState(), Qt.CheckState.Checked)
        self.assertEqual(self.win.tbl.item(1, 0).checkState(), Qt.CheckState.Checked)
        self.assertEqual(self.win.lbl_sel_count.text(), "已选 2/2")

    def test_stop_queues_resets_waiting_agy_qa_status(self):
        task = TaskRecord(task_id="qa1", drawing_number="QA-01", image_path="", qa_status="等待AGY质检...")
        self.win.tasks = [task]
        self.win.task_map = {task.task_id: task}
        self.win._rebuild_table()
        self.app.processEvents()

        self.assertTrue(self.win.btn_stop.isEnabled())
        self.win._stop_queues()
        self.app.processEvents()

        self.assertEqual(task.qa_status, "未质检")
        self.assertFalse(self.win.btn_stop.isEnabled())

    def test_load_saved_state_normalizes_stale_transient_statuses(self):
        from bp2sw.config import AVAILABLE_AGY_MODELS

        self.assertIn("gemini-helium-medium", AVAILABLE_AGY_MODELS)
        self.assertIn("gemini-helium-low", AVAILABLE_AGY_MODELS)
        self.assertIn("gemini-4-neon-low", AVAILABLE_AGY_MODELS)

        valid_spec = BlueprintSpec(
            drawing_number="STALE-2",
            part_name="底板",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        ).model_dump_json()

        stale_records = [
            TaskRecord(
                task_id="s1",
                drawing_number="STALE-1",
                image_path="",
                analyze_status="排队中",
                sw_status="建模中...",
                qa_status="等待AGY质检...",
            ).model_dump(),
            TaskRecord(
                task_id="s2",
                drawing_number="STALE-2",
                image_path="",
                spec_json=valid_spec,
                analyze_status="识图中...",
                sw_status="排队中",
                qa_status="质检中...",
            ).model_dump(),
            TaskRecord(
                task_id="s3",
                drawing_number="OK-3",
                image_path="",
                spec_json=valid_spec,
                analyze_status="完成",
                sw_status="完成",
                qa_status="通过(95)",
            ).model_dump(),
        ]
        state_file = self.win._state_file()
        state_file.write_text(json.dumps(stale_records, ensure_ascii=False), encoding="utf-8")

        self.win.tasks.clear()
        self.win.task_map.clear()
        self.win._load_saved_state()
        self.app.processEvents()

        t1 = self.win.task_map["s1"]
        self.assertEqual(t1.analyze_status, "待识图")
        self.assertEqual(t1.sw_status, "待建模")
        self.assertEqual(t1.qa_status, "未质检")

        t2 = self.win.task_map["s2"]
        self.assertEqual(t2.analyze_status, "完成")
        self.assertEqual(t2.sw_status, "待建模")
        self.assertEqual(t2.qa_status, "未质检")

        t3 = self.win.task_map["s3"]
        self.assertEqual(t3.analyze_status, "完成")
        self.assertEqual(t3.sw_status, "完成")
        self.assertEqual(t3.qa_status, "通过(95)")

        self.assertFalse(self.win._has_active_or_queued_jobs())
        self.assertFalse(self.win.btn_stop.isEnabled())

    def test_open_current_sw_file_logs_priority_duplicate_and_idle(self):
        part_file = self.tmp_dir / "demo.SLDPRT"
        part_file.write_bytes(b"ok")
        t = TaskRecord(
            task_id="op1",
            drawing_number="OP-01",
            image_path="",
            part_path=str(part_file),
            sw_status="完成",
        )
        self.win.tasks = [t]
        self.win.task_map = {t.task_id: t}
        self.win.current_task_id = t.task_id
        self.win._rebuild_table()

        # Idle -> normal log
        self.win.sw_worker.building = False
        self.win.sw_worker.pending_builds = 0
        self.win.sw_worker.open_return = True
        self.win._open_current_sw_file("part")
        self.assertIn(f"正在 SolidWorks 中打开: {part_file}", self.win.log_box.toPlainText())

        # Actively building with pending builds -> priority jump log with skipped count
        self.win.log_box.clear()
        self.win.sw_worker.building = True
        self.win.sw_worker.pending_builds = 3
        self.win._open_current_sw_file("part")
        log_busy = self.win.log_box.toPlainText()
        self.assertIn("已插入高优先级打开队列（跳过后续 3 个排队零件）", log_busy)

        # Actively building with zero pending builds -> priority jump log without skipped count
        self.win.log_box.clear()
        self.win.sw_worker.pending_builds = 0
        self.win._open_current_sw_file("part")
        log_busy_no_pending = self.win.log_box.toPlainText()
        self.assertIn("已插入高优先级打开队列，等待当前零件建模完成后立即在 SolidWorks 中打开", log_busy_no_pending)

        # Duplicate -> duplicate log
        self.win.log_box.clear()
        self.win.sw_worker.open_return = False
        self.win._open_current_sw_file("part")
        self.assertIn("该文件已在优先打开队列中", self.win.log_box.toPlainText())

    def test_run_single_sw_enqueues_high_priority_and_batch_sw_skips_completed_and_building(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QMessageBox

        spec_json = BlueprintSpec(
            drawing_number="SW-01",
            part_name="底板",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        ).model_dump_json()

        done_part = self.tmp_dir / "done.SLDPRT"
        done_part.write_bytes(b"ok")

        t_done = TaskRecord(
            task_id="sw_done",
            drawing_number="SW-DONE",
            image_path="",
            spec_json=spec_json,
            part_path=str(done_part),
            sw_status="完成",
        )
        t_todo = TaskRecord(
            task_id="sw_todo",
            drawing_number="SW-TODO",
            image_path="",
            spec_json=spec_json,
            sw_status="待建模",
        )
        t_building = TaskRecord(
            task_id="sw_building",
            drawing_number="SW-BUILD",
            image_path="",
            spec_json=spec_json,
            sw_status="建模中...",
        )
        self.win.tasks = [t_done, t_todo, t_building]
        self.win.task_map = {t.task_id: t for t in self.win.tasks}
        self.win._rebuild_table()
        for row in range(len(self.win.tasks)):
            self.win.tbl.item(row, 0).setCheckState(Qt.CheckState.Checked)

        # Single SW passes high_priority=True
        self.win.current_task_id = t_todo.task_id
        self.win.sw_worker.building = True
        self.win._run_single_sw()
        self.assertEqual(self.win.sw_worker.build_calls, [("sw_todo", True)])
        self.assertIn("插入高优先级 SolidWorks 建模队列", self.win.log_box.toPlainText())

        # Reset for batch SW test: simulate clicking "仅建模未完成"
        self.win.sw_worker.build_calls.clear()
        t_todo.sw_status = "待建模"

        class _FakeMsgBox:
            def __init__(self, parent=None):
                self._buttons = []
                self._clicked = None

            def setIcon(self, icon):
                pass

            def setWindowTitle(self, title):
                pass

            def setText(self, text):
                pass

            def addButton(self, label, role):
                btn = object()
                self._buttons.append((label, btn))
                return btn

            def setDefaultButton(self, btn):
                pass

            def setEscapeButton(self, btn):
                pass

            def exec(self):
                for label, btn in self._buttons:
                    if label.startswith("仅建模未完成"):
                        self._clicked = btn
                        return 0
                return 0

            def clickedButton(self):
                return self._clicked

        with patch.object(QMessageBox, "__new__", lambda cls, *a, **kw: _FakeMsgBox(*a, **kw)):
            self.win._run_batch_sw()

        # t_done skipped by user choice; t_building skipped because already "建模中..."
        self.assertEqual(self.win.sw_worker.build_calls, [("sw_todo", False)])
        self.assertEqual(t_done.sw_status, "完成")
        self.assertEqual(t_todo.sw_status, "排队中")
        self.assertEqual(t_building.sw_status, "建模中...")

    def test_stop_queues_and_normalize_restore_complete_when_artifacts_exist(self):
        from bp2sw.gui.main_window import _normalize_loaded_task_statuses, has_completed_sw_artifacts

        real_part = self.tmp_dir / "artifact.SLDPRT"
        real_part.write_bytes(b"ok")

        t_with_file = TaskRecord(
            task_id="art_yes",
            drawing_number="ART-1",
            image_path="",
            part_path=str(real_part),
            sw_status="排队中",
        )
        t_without_file = TaskRecord(
            task_id="art_no",
            drawing_number="ART-2",
            image_path="",
            part_path=str(self.tmp_dir / "missing.SLDPRT"),
            sw_status="排队中",
        )
        self.assertTrue(has_completed_sw_artifacts(t_with_file))
        self.assertFalse(has_completed_sw_artifacts(t_without_file))

        # _stop_queues restores "完成" if artifacts exist on disk, else "待建模"
        self.win.tasks = [t_with_file, t_without_file]
        self.win.task_map = {t.task_id: t for t in self.win.tasks}
        self.win._rebuild_table()
        self.win._stop_queues()
        self.assertEqual(t_with_file.sw_status, "完成")
        self.assertEqual(t_without_file.sw_status, "待建模")

        # _normalize_loaded_task_statuses restores "完成" if artifacts exist on disk, else "待建模"
        t_with_file.sw_status = "建模中..."
        t_without_file.sw_status = "建模中..."
        self.assertTrue(_normalize_loaded_task_statuses(t_with_file))
        self.assertTrue(_normalize_loaded_task_statuses(t_without_file))
        self.assertEqual(t_with_file.sw_status, "完成")
        self.assertEqual(t_without_file.sw_status, "待建模")

    def test_open_current_sw_file_legacy_none_return(self):
        part_file = self.tmp_dir / "legacy.SLDPRT"
        part_file.write_bytes(b"ok")
        t = TaskRecord(task_id="leg1", drawing_number="LEG-01", image_path="", part_path=str(part_file))
        self.win.tasks = [t]
        self.win.task_map = {t.task_id: t}
        self.win.current_task_id = t.task_id
        self.win._rebuild_table()

        self.win.sw_worker.open_return = None
        self.win.sw_worker.building = False
        self.win.log_box.clear()
        self.win._open_current_sw_file("part")
        self.assertIn(f"正在 SolidWorks 中打开: {part_file}", self.win.log_box.toPlainText())

    def test_batch_sw_dialog_branches(self):
        import bp2sw.gui.main_window as mw_mod
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QMessageBox

        spec_json = BlueprintSpec(
            drawing_number="BR-01",
            part_name="底板",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        ).model_dump_json()

        done_file = self.tmp_dir / "br_done.SLDPRT"
        done_file.write_bytes(b"ok")

        t_done = TaskRecord(task_id="d1", drawing_number="D1", image_path="", spec_json=spec_json, part_path=str(done_file), sw_status="完成")
        t_todo = TaskRecord(task_id="t1", drawing_number="T1", image_path="", spec_json=spec_json, sw_status="待建模")
        t_nospec = TaskRecord(task_id="ns1", drawing_number="NS1", image_path="", sw_status="待建模")

        def _check_all():
            self.win._rebuild_table()
            for r in range(len(self.win.tasks)):
                self.win.tbl.item(r, 0).setCheckState(Qt.CheckState.Checked)

        # Branch: empty / no spec
        self.win.tasks = [t_nospec]
        self.win.task_map = {t_nospec.task_id: t_nospec}
        _check_all()
        self.win.sw_worker.build_calls.clear()
        with patch.object(mw_mod.QMessageBox, "information") as mock_info:
            self.win._run_batch_sw()
            mock_info.assert_called_once()
        self.assertEqual(self.win.sw_worker.build_calls, [])

        # Branch: all-done -> No
        self.win.tasks = [t_done]
        self.win.task_map = {t_done.task_id: t_done}
        _check_all()
        with patch.object(mw_mod.QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.win._run_batch_sw()
        self.assertEqual(self.win.sw_worker.build_calls, [])

        # Branch: all-done -> Yes
        with patch.object(mw_mod.QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.win._run_batch_sw()
        self.assertEqual(self.win.sw_worker.build_calls, [("d1", False)])
        t_done.sw_status = "完成"

        # Branch: mixed -> "全部重新建模" / "取消"
        self.win.tasks = [t_done, t_todo]
        self.win.task_map = {t_done.task_id: t_done, t_todo.task_id: t_todo}
        _check_all()
        self.win.sw_worker.build_calls.clear()

        def _make_fake_box(target_prefix: str):
            class _Box:
                Icon = QMessageBox.Icon
                ButtonRole = QMessageBox.ButtonRole
                StandardButton = QMessageBox.StandardButton

                def __init__(self, parent=None):
                    self._buttons = []
                    self._clicked = None

                def setIcon(self, icon):
                    pass

                def setWindowTitle(self, title):
                    pass

                def setText(self, text):
                    pass

                def addButton(self, label, role):
                    btn = object()
                    self._buttons.append((label, btn))
                    return btn

                def setDefaultButton(self, btn):
                    pass

                def setEscapeButton(self, btn):
                    pass

                def exec(self):
                    for label, btn in self._buttons:
                        if label.startswith(target_prefix):
                            self._clicked = btn
                            break
                    return 0

                def clickedButton(self):
                    return self._clicked

            return _Box

        with patch.object(mw_mod, "QMessageBox", _make_fake_box("取消")):
            self.win._run_batch_sw()
        self.assertEqual(self.win.sw_worker.build_calls, [])

        with patch.object(mw_mod, "QMessageBox", _make_fake_box("全部重新建模")):
            self.win._run_batch_sw()
        self.assertEqual(self.win.sw_worker.build_calls, [("d1", False), ("t1", False)])

    def test_show_table_context_menu_labels_busy_idle_and_legacy_worker(self):
        import bp2sw.gui.main_window as mw_mod
        from PySide6.QtCore import QPoint

        captured = []

        class _FakeMenu:
            def __init__(self, parent=None):
                pass

            def addAction(self, text, cb=None):
                captured.append(text)
                act = MagicMock()
                return act

            def addSeparator(self):
                pass

            def exec(self, pos):
                pass

        t = TaskRecord(task_id="cm1", drawing_number="CM-1", image_path="")
        self.win.tasks = [t]
        self.win.task_map = {t.task_id: t}
        self.win._rebuild_table()

        with patch.object(mw_mod, "QMenu", _FakeMenu):
            # Idle
            self.win.sw_worker.building = False
            self.win.sw_worker.pending_builds = 0
            captured.clear()
            self.win._show_table_context_menu(QPoint(5, 5))
            self.assertIn("单张 SW 建模出图", captured)
            self.assertIn("打开 .SLDPRT", captured)
            self.assertIn("打开 .SLDDRW", captured)

            # Busy
            self.win.sw_worker.building = True
            captured.clear()
            self.win._show_table_context_menu(QPoint(5, 5))
            self.assertIn("单张 SW 建模出图（优先插队）", captured)
            self.assertIn("打开 .SLDPRT（当前零件建完即开）", captured)
            self.assertIn("打开 .SLDDRW（当前零件建完即开）", captured)

            # Legacy worker without is_busy_with_builds
            orig_worker = self.win.sw_worker
            self.win.sw_worker = object()
            try:
                captured.clear()
                self.win._show_table_context_menu(QPoint(5, 5))
                self.assertIn("单张 SW 建模出图", captured)
            finally:
                self.win.sw_worker = orig_worker

    def test_stop_queues_preserves_active_sw_and_auto_chain_preserves_building(self):
        spec = BlueprintSpec(
            drawing_number="AC-01",
            part_name="底板",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        )
        t_active = TaskRecord(
            task_id="sw_act",
            drawing_number="AC-01",
            image_path="",
            spec_json=spec.model_dump_json(),
            sw_status="建模中...",
        )
        t_ai = TaskRecord(task_id="ai_1", drawing_number="AI-01", image_path="", analyze_status="识图中...")
        self.win.tasks = [t_active, t_ai]
        self.win.task_map = {t_active.task_id: t_active, t_ai.task_id: t_ai}
        self.win._rebuild_table()

        self.win._running_jobs = {
            ("sw", "sw_act"): ("建模中", time.time()),
            ("ai", "ai_1"): ("识图中", time.time()),
        }
        self.win.sw_worker.active_tid = "sw_act"
        self.win.log_box.clear()
        self.win._stop_queues()
        self.assertIn(("sw", "sw_act"), self.win._running_jobs)
        self.assertNotIn(("ai", "ai_1"), self.win._running_jobs)
        self.assertIn("当前 SolidWorks 正在建模的零件将在完成后正常结束", self.win.log_box.toPlainText())

        # Auto-chain via _on_ai_finished must preserve "建模中..."
        self.win.cfg.auto_build_sw_after_analyze = True
        self.win.sw_worker.build_calls.clear()
        val = validate_blueprint_spec(spec)
        self.win._on_ai_finished("sw_act", spec.model_dump_json(), 0, val, "")
        self.assertEqual(t_active.sw_status, "建模中...")
        self.assertEqual(self.win.sw_worker.build_calls, [])

    def test_dispatch_sw_high_priority_active_and_false_return(self):
        spec_json = BlueprintSpec(
            drawing_number="DS-01",
            part_name="底板",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        ).model_dump_json()

        t = TaskRecord(task_id="ds1", drawing_number="DS-01", image_path="", spec_json=spec_json, sw_status="建模中...")
        self.win.tasks = [t]
        self.win.task_map = {t.task_id: t}
        self.win._rebuild_table()

        # Case 1: high_priority rebuild of currently active task
        self.win.sw_worker.building = True
        self.win.sw_worker.active_tid = "ds1"
        self.win.sw_worker.enqueue_build_return = True
        self.win.log_box.clear()
        self.win._dispatch_sw([t], high_priority=True)
        self.assertIn("已追加一次高优先级重算", self.win.log_box.toPlainText())

        # Case 2: enqueue_build returns False when already pending
        t.sw_status = "排队中"
        self.win.sw_worker.active_tid = None
        self.win.sw_worker.enqueue_build_return = False
        self.win.log_box.clear()
        self.win._dispatch_sw([t], high_priority=True)
        self.assertEqual(t.sw_status, "排队中")
        self.assertIn("已在建模队列中，已刷新参数并优先置顶", self.win.log_box.toPlainText())

        # Case 3: enqueue_build returns False when not pending (worker stopping)
        t.sw_status = "待建模"
        self.win.log_box.clear()
        self.win._dispatch_sw([t], high_priority=True)
        self.assertEqual(t.sw_status, "待建模")
        self.assertIn("未能加入任务 DS-01", self.win.log_box.toPlainText())

        # Case 4: active same-task already has a follow-up rebuild queued (enqueue_build -> False, not stopping)
        t.sw_status = "建模中..."
        self.win.sw_worker.active_tid = "ds1"
        self.win.sw_worker.enqueue_build_return = False
        self.win.sw_worker.stopping = False
        self.win.log_box.clear()
        self.win._dispatch_sw([t], high_priority=True)
        log_case4 = self.win.log_box.toPlainText()
        self.assertEqual(t.sw_status, "建模中...")
        self.assertIn("已排队一次高优先级重算，已刷新待重跑参数", log_case4)
        self.assertNotIn("未能加入任务", log_case4)

        # Case 5: same active task when worker IS stopping -> unavailable message
        self.win.sw_worker.stopping = True
        self.win.log_box.clear()
        self.win._dispatch_sw([t], high_priority=True)
        self.assertIn("未能加入任务 DS-01", self.win.log_box.toPlainText())

    def test_remove_selected_task_ignores_hidden_filtered_row(self):
        t_a = TaskRecord(task_id="hid_a", drawing_number="ALPHA-01", image_path="")
        t_b = TaskRecord(task_id="vis_b", drawing_number="BETA-02", image_path="")
        self.win.tasks = [t_a, t_b]
        self.win.task_map = {t.task_id: t for t in self.win.tasks}
        self.win._rebuild_table()
        self.win.tbl.selectRow(0)
        self.app.processEvents()

        self.win.ed_search.setText("BETA-02")
        self.app.processEvents()
        self.assertTrue(self.win.tbl.isRowHidden(0))

        self.win._remove_selected_task()
        self.app.processEvents()
        self.assertIn("hid_a", [t.task_id for t in self.win.tasks])
        self.assertEqual(len(self.win.tasks), 2)

    def test_open_artifact_handles_oserror_with_warning(self):
        import bp2sw.gui.main_window as mw_mod

        step_file = self.tmp_dir / "part.STEP"
        step_file.write_bytes(b"step")
        task = TaskRecord(task_id="st1", drawing_number="ST-01", image_path="", step_path=str(step_file))
        self.win.tasks = [task]
        self.win.task_map = {task.task_id: task}
        self.win._rebuild_table()
        self.win.tbl.selectRow(0)
        self.app.processEvents()

        with patch("os.startfile", side_effect=OSError(1155, "No application associated")) as mock_start, \
             patch.object(mw_mod.QMessageBox, "warning") as mock_warn:
            self.win._open_current_artifact("step")
            mock_start.assert_called_once_with(str(step_file))
            mock_warn.assert_called_once()

    def test_live_apply_theme_across_all_themes(self):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QColor
        from bp2sw.gui.styles import THEME_ORDER, THEMES

        t_ok = TaskRecord(
            task_id="th1",
            drawing_number="TH-01",
            image_path="",
            analyze_status="完成",
            sw_status="失败",
            qa_status="未质检",
            mass_diff_pct=35.0,
        )
        self.win.tasks = [t_ok]
        self.win.task_map = {t_ok.task_id: t_ok}
        self.win._rebuild_table()
        self.win.tbl.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
        self.app.processEvents()

        for tid in THEME_ORDER:
            pal = THEMES[tid]
            self.win._apply_theme(tid, save=True)
            self.app.processEvents()

            self.assertEqual(self.win.cfg.theme, tid)
            self.assertTrue(self.win._theme_actions[tid].isChecked())
            for other_tid, act in self.win._theme_actions.items():
                if other_tid != tid:
                    self.assertFalse(act.isChecked())

            self.assertEqual(
                self.win.viewer_orig.view.backgroundBrush().color().name().lower(),
                QColor(pal.canvas_bg).name().lower(),
            )
            # Checkbox state must be preserved across theme rebuild
            self.assertEqual(self.win.tbl.item(0, 0).checkState(), Qt.CheckState.Unchecked)

            ok_cell = self.win.tbl.item(0, 3)
            err_cell = self.win.tbl.item(0, 4)
            diff_cell = self.win.tbl.item(0, 6)
            self.assertEqual(ok_cell.background().color().name().lower(), QColor(pal.badge_ok_bg).name().lower())
            self.assertEqual(ok_cell.foreground().color().name().lower(), QColor(pal.badge_ok_fg).name().lower())
            self.assertEqual(err_cell.background().color().name().lower(), QColor(pal.badge_err_bg).name().lower())
            self.assertEqual(err_cell.foreground().color().name().lower(), QColor(pal.badge_err_fg).name().lower())
            self.assertEqual(diff_cell.background().color().name().lower(), QColor(pal.badge_warn_bg).name().lower())
            self.assertEqual(diff_cell.foreground().color().name().lower(), QColor(pal.badge_warn_fg).name().lower())

            if tid == "solidworks_light":
                # Light badges must have dark ink foreground text for crisp readability
                self.assertGreater(ok_cell.background().color().lightness(), 200)
                self.assertLess(ok_cell.foreground().color().lightness(), 100)

        reloaded = AppConfig.load()
        self.assertEqual(reloaded.theme, THEME_ORDER[-1])

    def test_zero_emoji_audit_across_gui_widgets(self):
        import re
        from PySide6.QtWidgets import QAbstractButton, QLabel, QMenu, QTabWidget
        from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog
        from bp2sw.gui.image_viewer import ImageViewerWidget
        from bp2sw.gui.main_window import AntigravityBridgeDialog
        from bp2sw.gui.settings_dialog import SettingsDialog
        from bp2sw.gui.update_dialog import UpdateDialog
        from bp2sw.updater import UpdateInfo

        emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u23F0-\u23FA\u2460-\u2473]")

        def collect_texts(root_widget):
            found = []
            for lbl in root_widget.findChildren(QLabel):
                found.append((type(lbl).__name__, lbl.text()))
            for btn in root_widget.findChildren(QAbstractButton):
                found.append((type(btn).__name__, btn.text()))
            for tw in root_widget.findChildren(QTabWidget):
                for i in range(tw.count()):
                    found.append(("QTab", tw.tabText(i)))
            for menu in root_widget.findChildren(QMenu):
                found.append(("QMenu", menu.title()))
                for act in menu.actions():
                    found.append(("QAction", act.text()))
            if hasattr(root_widget, "menuBar"):
                for act in root_widget.menuBar().actions():
                    found.append(("QMenuBarAction", act.text()))
            return found

        fake_info = UpdateInfo(
            tag_name="v9.9.9",
            version="9.9.9",
            name="Test Update",
            release_notes="Plain release notes",
            published_at="2026-12-27",
            html_url="https://example.com/release",
            asset_name="",
            asset_url="",
            asset_size=0,
            sha256_url="",
            zipball_url="https://example.com/src.zip",
        )
        dlg_settings = SettingsDialog(self.win.cfg, self.win)
        dlg_update = UpdateDialog(fake_info, parent=self.win)
        dlg_bridge = AntigravityBridgeDialog(
            "Bridge Test",
            self.tmp_dir / "batch.json",
            "Run batch",
            2,
            self.win.cfg,
            self.win,
        )
        dlg_multi = MultiFolderImportDialog(
            parent=self.win,
            existing_task_keys=["__no_path__:t1"],
        )
        viewer = ImageViewerWidget(allow_rotate=True, empty_hint="Empty")

        try:
            for name, widget in (
                ("MainWindow", self.win),
                ("SettingsDialog", dlg_settings),
                ("UpdateDialog", dlg_update),
                ("AntigravityBridgeDialog", dlg_bridge),
                ("MultiFolderImportDialog", dlg_multi),
                ("ImageViewerWidget", viewer),
            ):
                for kind, text in collect_texts(widget):
                    self.assertIsNone(
                        emoji_re.search(text),
                        f"Emoji found in {name} {kind}: {text!r}",
                    )
        finally:
            viewer.close()
            dlg_multi.close()
            dlg_bridge.close()
            dlg_update.close()
            dlg_settings.close()


class TestThemeAndIconSystem(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_themes_registry_qss_and_fallback(self):
        from bp2sw.gui.styles import DARK_CAD_QSS, THEME_ORDER, THEMES, get_theme_palette, get_theme_qss

        self.assertEqual(THEME_ORDER, ("dark_cad", "solidworks_light", "graphite_pro", "blueprint_slate"))
        self.assertEqual(set(THEMES.keys()), set(THEME_ORDER))

        for tid in THEME_ORDER:
            qss = get_theme_qss(tid)
            self.assertIsInstance(qss, str)
            self.assertGreater(len(qss), 1000)
            self.assertNotIn("url(data:image/svg+xml", qss)
            self.assertIn("QPushButton#primaryBtn", qss)
            self.assertIn("QLabel#activityLabel", qss)
            self.assertIn("QGraphicsView#viewportCanvas", qss)
            self.assertIn("QWidget#updateHeader", qss)

        self.assertEqual(DARK_CAD_QSS, get_theme_qss("dark_cad"))
        self.assertEqual(get_theme_palette("nonexistent_theme").id, "dark_cad")
        self.assertEqual(get_theme_palette("").id, "dark_cad")
        self.assertTrue(get_theme_palette("solidworks_light").is_light)
        self.assertFalse(get_theme_palette("dark_cad").is_light)

    def test_app_config_persists_and_reloads_theme(self):
        import bp2sw.config as cfg_mod

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path):
                cfg = AppConfig(theme="graphite_pro")
                cfg.save()
                loaded = AppConfig.load()
                self.assertEqual(loaded.theme, "graphite_pro")

                # Backward-compatibility with legacy config lacking "theme"
                cfg_path.write_text(json.dumps({"ai_engine": "gemini_api"}), encoding="utf-8")
                legacy = AppConfig.load()
                self.assertEqual(legacy.theme, "dark_cad")
                self.assertEqual(legacy.ai_engine, "gemini_api")

    def test_make_icon_for_all_icons_and_unknown_key(self):
        from bp2sw.gui.icons import ICONS, make_icon

        expected = {
            "import",
            "scan",
            "cube",
            "shield-check",
            "settings",
            "blueprint",
            "drawing",
            "compare",
            "folder",
            "export",
            "copy",
            "check",
            "stop",
            "chevron-down",
            "chevron-right",
            "rotate-ccw",
            "rotate-cw",
            "flip-180",
            "maximize",
            "external-link",
            "download",
            "dot",
            "trash",
            "list-checks",
            "palette",
        }
        self.assertTrue(expected.issubset(set(ICONS.keys())))

        for name in ICONS:
            ico = make_icon(name, "#ffffff", disabled_color="#64748b", size=16)
            self.assertFalse(ico.isNull(), f"Icon {name!r} rendered null")

        with self.assertRaises(KeyError):
            make_icon("does-not-exist", "#ffffff")

    def test_wcag_aa_contrast_across_all_themes(self):
        from bp2sw.gui.styles import THEME_ORDER, THEMES

        def _linear(channel: int) -> float:
            s = channel / 255.0
            return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

        def _luminance(hex_color: str) -> float:
            hx = hex_color.lstrip("#")
            r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
            return 0.2126 * _linear(r) + 0.7152 * _linear(g) + 0.0722 * _linear(b)

        def _contrast(fg: str, bg: str) -> float:
            hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
            return (hi + 0.05) / (lo + 0.05)

        for tid in THEME_ORDER:
            p = THEMES[tid]
            pairs = (
                ("#ffffff", p.primary, "primary"),
                ("#ffffff", p.primary_hover, "primary_hover"),
                ("#ffffff", p.success, "success"),
                ("#ffffff", p.success_hover, "success_hover"),
                ("#ffffff", p.danger, "danger"),
                ("#ffffff", p.danger_hover, "danger_hover"),
                ("#ffffff", p.accent, "accent"),
                ("#ffffff", p.accent_hover, "accent_hover"),
                (p.text, p.progress_chunk, "text/progress_chunk"),
                (p.text, p.btn_bg, "text/btn_bg"),
                (p.selection_fg, p.selection_bg, "selection_fg/selection_bg"),
            )
            for fg, bg, label in pairs:
                ratio = _contrast(fg, bg)
                self.assertGreaterEqual(
                    ratio,
                    4.5,
                    f"{tid} {label} contrast {ratio:.2f}:1 < 4.5:1 ({fg} on {bg})",
                )


class TestSolidWorksMultiVersionSupport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _create_sw_templates(base_dir: Path, year: int, names: tuple[str, ...]) -> Path:
        tpl_dir = base_dir / "SOLIDWORKS" / f"SOLIDWORKS {year}" / "templates"
        tpl_dir.mkdir(parents=True, exist_ok=True)
        for name in names:
            p = tpl_dir / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("dummy", encoding="utf-8")
        return tpl_dir

    def test_solidworks_year_from_revision(self):
        from bp2sw.config import solidworks_year_from_revision

        self.assertEqual(solidworks_year_from_revision("34.0.0"), 2026)
        self.assertEqual(solidworks_year_from_revision("33.2.0"), 2025)
        self.assertEqual(solidworks_year_from_revision("32.0.0"), 2024)
        self.assertEqual(solidworks_year_from_revision("31.1.0"), 2023)
        self.assertEqual(solidworks_year_from_revision(" 34.1 "), 2026)
        self.assertIsNone(solidworks_year_from_revision("24.0.0"))
        self.assertIsNone(solidworks_year_from_revision("61.0.0"))
        self.assertIsNone(solidworks_year_from_revision("invalid"))
        self.assertIsNone(solidworks_year_from_revision(""))

    def test_is_standard_sw_template_path(self):
        from bp2sw.config import is_standard_sw_template_path

        self.assertTrue(is_standard_sw_template_path(""))
        self.assertTrue(is_standard_sw_template_path("   "))
        self.assertTrue(
            is_standard_sw_template_path(
                r"C:\ProgramData\SolidWorks\SOLIDWORKS 2025\templates\gb_part.prtdot"
            )
        )
        self.assertTrue(
            is_standard_sw_template_path(
                "c:/programdata/solidworks/SOLIDWORKS 2026/templates/gb_a3.drwdot"
            )
        )
        self.assertFalse(is_standard_sw_template_path(r"D:\Custom\my.prtdot"))
        self.assertFalse(
            is_standard_sw_template_path(r"C:\Users\me\Documents\gb_part.prtdot")
        )

    def test_detect_solidworks_templates_versions_and_priority(self):
        from bp2sw.config import detect_solidworks_templates

        with tempfile.TemporaryDirectory() as td:
            pd = Path(td)
            self._create_sw_templates(
                pd, 2025, ("gb_part.prtdot", "gb_a3.drwdot", "gb_a4.drwdot")
            )
            self._create_sw_templates(
                pd, 2026, ("gb_part.prtdot", "gb_a3.drwdot", "gb_a4p.drwdot")
            )

            latest = detect_solidworks_templates(program_data_dir=pd)
            self.assertEqual(latest["year"], "2026")
            self.assertIn("SOLIDWORKS 2026", latest["part"])
            self.assertTrue(latest["part"].endswith("gb_part.prtdot"))
            self.assertTrue(latest["a3"].endswith("gb_a3.drwdot"))
            self.assertTrue(latest["a4"].endswith("gb_a4p.drwdot"))

            prefer_2025 = detect_solidworks_templates(preferred_year=2025, program_data_dir=pd)
            self.assertEqual(prefer_2025["year"], "2025")
            self.assertIn("SOLIDWORKS 2025", prefer_2025["part"])
            self.assertTrue(prefer_2025["a4"].endswith("gb_a4.drwdot"))

        with tempfile.TemporaryDirectory() as td2:
            pd2 = Path(td2)
            self._create_sw_templates(
                pd2, 2026, ("Part.PRTDOT", "MBD/mbd_part.prtdot", "drawing.drwdot")
            )
            only_2026 = detect_solidworks_templates(program_data_dir=pd2)
            self.assertEqual(only_2026["year"], "2026")
            self.assertTrue(only_2026["part"].endswith("Part.PRTDOT"))
            self.assertTrue(only_2026["a3"].endswith("drawing.drwdot"))
            self.assertTrue(only_2026["a4"].endswith("drawing.drwdot"))

        with tempfile.TemporaryDirectory() as td_empty:
            empty = detect_solidworks_templates(program_data_dir=Path(td_empty))
            self.assertEqual(empty.get("year"), "")
            self.assertEqual(empty.get("part", ""), "")
            self.assertEqual(empty.get("a3", ""), "")
            self.assertEqual(empty.get("a4", ""), "")

    def test_app_config_load_heals_stale_standard_paths_without_rewriting_file(self):
        import bp2sw.config as cfg_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pd = root / "ProgramData"
            tpl_2026 = self._create_sw_templates(
                pd, 2026, ("gb_part.prtdot", "gb_a3.drwdot", "gb_a4.drwdot")
            )
            cfg_path = root / "cfg.json"
            stale_part = str(
                root / "ProgramData" / "SolidWorks" / "SOLIDWORKS 2018" / "templates" / "gb_part.prtdot"
            )
            custom_a3 = r"D:\Custom\my_a3.drwdot"
            stale_a4 = str(
                root / "ProgramData" / "SolidWorks" / "SOLIDWORKS 2018" / "templates" / "gb_a4.drwdot"
            )
            raw_payload = {
                "part_template": stale_part,
                "drawing_a3_template": custom_a3,
                "drawing_a4_template": stale_a4,
            }
            cfg_path.write_text(json.dumps(raw_payload), encoding="utf-8")
            original_text = cfg_path.read_text(encoding="utf-8")

            orig_detect = cfg_mod.detect_solidworks_templates
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), patch.object(
                cfg_mod,
                "detect_solidworks_templates",
                side_effect=lambda preferred_year=None, program_data_dir=None: orig_detect(
                    preferred_year=preferred_year,
                    program_data_dir=program_data_dir or pd,
                ),
            ):
                loaded = AppConfig.load()
                self.assertEqual(loaded.part_template, str(tpl_2026 / "gb_part.prtdot"))
                self.assertEqual(loaded.drawing_a3_template, custom_a3)
                self.assertEqual(loaded.drawing_a4_template, str(tpl_2026 / "gb_a4.drwdot"))
                # load() must be read-only / side-effect-free on disk
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), original_text)

                # Calling heal_missing_templates again returns False (already healed / custom untouched)
                self.assertFalse(loaded.heal_missing_templates(program_data_dir=pd))

    def test_resolve_template_fallbacks(self):
        from unittest.mock import MagicMock
        import bp2sw.sw_engine as sw_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pd = root / "ProgramData"
            tpl_2025 = self._create_sw_templates(
                pd, 2025, ("gb_part.prtdot", "gb_a3.drwdot")
            )
            tpl_2026 = self._create_sw_templates(
                pd, 2026, ("gb_part.prtdot", "gb_a3.drwdot", "gb_a4.drwdot")
            )

            custom_existing = root / "custom.prtdot"
            custom_existing.write_text("ok", encoding="utf-8")
            eng = sw_mod.SolidWorksEngine(AppConfig())

            # 1) Existing configured path returned verbatim
            self.assertEqual(eng._resolve_template(str(custom_existing), "part"), str(custom_existing))

            # 2) Missing 2025 path resolves via connected_year=2026
            eng.connected_year = 2026
            logs = []
            orig_detect = sw_mod.detect_solidworks_templates
            with patch.object(
                sw_mod,
                "detect_solidworks_templates",
                side_effect=lambda preferred_year=None: orig_detect(
                    preferred_year=preferred_year, program_data_dir=pd
                ),
            ):
                resolved = eng._resolve_template(
                    r"C:\NonExistent\SOLIDWORKS 2025\templates\gb_part.prtdot",
                    "part",
                    logs=logs,
                )
                self.assertEqual(resolved, str(tpl_2026 / "gb_part.prtdot"))
                self.assertTrue(any("已自动切换为本机 SolidWorks 模板" in line for line in logs))

                # Alternate drawing role fallback when preferred_year=2025 lacks a4
                eng.connected_year = 2025
                resolved_a4 = eng._resolve_template(
                    r"C:\NonExistent\gb_a4.drwdot",
                    "a4",
                    logs=[],
                )
                self.assertEqual(Path(resolved_a4), tpl_2025 / "gb_a3.drwdot")

            # 3) Fallback to live COM GetUserPreferenceStringValue(8 / 10)
            com_part = root / "com_part.prtdot"
            com_drw = root / "com_drw.drwdot"
            com_part.write_text("p", encoding="utf-8")
            com_drw.write_text("d", encoding="utf-8")
            eng.sw = MagicMock()
            eng.sw.GetUserPreferenceStringValue.side_effect = lambda pid: {
                8: str(com_part),
                10: str(com_drw),
            }.get(pid, "")
            with patch.object(sw_mod, "detect_solidworks_templates", return_value={"year": ""}):
                self.assertEqual(eng._resolve_template(r"C:\Missing\p.prtdot", "part"), str(com_part))
                self.assertEqual(eng._resolve_template(r"C:\Missing\a3.drwdot", "a3"), str(com_drw))

            # 4) Raises FileNotFoundError when nothing exists
            eng.sw.GetUserPreferenceStringValue.side_effect = lambda _pid: ""
            with patch.object(sw_mod, "detect_solidworks_templates", return_value={"year": ""}):
                with self.assertRaises(FileNotFoundError):
                    eng._resolve_template(r"C:\Missing\nope.prtdot", "part")

    def test_connect_multi_version_and_progid_fallback(self):
        from unittest.mock import MagicMock
        import bp2sw.sw_engine as sw_mod

        fake_app = MagicMock()
        fake_app.RevisionNumber = "34.0.0"

        def fake_get_object(Class):
            if Class == "SldWorks.Application.34":
                return fake_app
            raise RuntimeError(f"Not running: {Class}")

        def fake_dispatch(prog_id):
            if prog_id == "SldWorks.Application.34":
                return fake_app
            raise RuntimeError(f"Cannot dispatch: {prog_id}")

        eng = sw_mod.SolidWorksEngine(AppConfig())
        with patch.object(sw_mod.pythoncom, "CoInitialize"), patch.object(
            sw_mod.win32com.client, "VARIANT", return_value=None
        ), patch.object(
            sw_mod.win32com.client, "GetObject", side_effect=fake_get_object
        ), patch.object(
            sw_mod.win32com.client, "Dispatch", side_effect=fake_dispatch
        ):
            ok, msg = eng.connect()
            self.assertTrue(ok)
            self.assertEqual(msg, "已连接 SolidWorks 2026 (v34.0.0)")
            self.assertEqual(eng.connected_version, "34.0.0")
            self.assertEqual(eng.connected_year, 2026)

    def test_settings_dialog_detect_button_populates_fields(self):
        from PySide6.QtWidgets import QMessageBox
        from bp2sw.gui.settings_dialog import SettingsDialog

        dlg = SettingsDialog(AppConfig())
        try:
            self.assertTrue(hasattr(dlg, "btn_detect_sw_tpl"))
            self.assertEqual(dlg.btn_detect_sw_tpl.text(), "自动探测本机模板")
            detected = {
                "year": "2026",
                "part": r"C:\ProgramData\SOLIDWORKS\SOLIDWORKS 2026\templates\gb_part.prtdot",
                "a3": r"C:\ProgramData\SOLIDWORKS\SOLIDWORKS 2026\templates\gb_a3.drwdot",
                "a4": r"C:\ProgramData\SOLIDWORKS\SOLIDWORKS 2026\templates\gb_a4.drwdot",
            }
            with patch(
                "bp2sw.gui.settings_dialog.detect_solidworks_templates",
                return_value=detected,
            ), patch.object(QMessageBox, "information") as mock_info:
                dlg._detect_sw_templates()
                self.assertEqual(dlg.ed_part_tpl.text(), detected["part"])
                self.assertEqual(dlg.ed_a3_tpl.text(), detected["a3"])
                self.assertEqual(dlg.ed_a4_tpl.text(), detected["a4"])
                mock_info.assert_called_once()

            with patch(
                "bp2sw.gui.settings_dialog.detect_solidworks_templates",
                return_value={"year": ""},
            ), patch.object(QMessageBox, "warning") as mock_warn:
                dlg._detect_sw_templates()
                mock_warn.assert_called_once()
        finally:
            dlg.close()


class TestAgyAgentSelection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        with AntigravityCLIAgent._agents_lock:
            AntigravityCLIAgent._agents_cache.clear()

    def tearDown(self):
        with AntigravityCLIAgent._agents_lock:
            AntigravityCLIAgent._agents_cache.clear()

    def test_app_config_persists_agy_agents_and_legacy_defaults(self):
        import bp2sw.config as cfg_mod

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path):
                cfg = AppConfig(
                    agy_agent="custom-reader",
                    agy_qa_agent="custom-qa",
                    agy_script_agent="custom-scripter",
                )
                cfg.save()
                loaded = AppConfig.load()
                self.assertEqual(loaded.agy_agent, "custom-reader")
                self.assertEqual(loaded.agy_qa_agent, "custom-qa")
                self.assertEqual(loaded.agy_script_agent, "custom-scripter")

                cfg_path.write_text(json.dumps({"ai_engine": "antigravity_cli"}), encoding="utf-8")
                legacy = AppConfig.load()
                self.assertEqual(legacy.agy_agent, "blueprint-reader")
                self.assertEqual(legacy.agy_qa_agent, "drawing-qa-critic")
                self.assertEqual(legacy.agy_script_agent, "sw-script-generator")

    def test_list_available_agents_handles_errors_and_caches_success(self):
        import subprocess
        from unittest.mock import MagicMock

        agent = AntigravityCLIAgent(AppConfig())
        with patch.object(agent, "resolve_cli", return_value=None):
            self.assertEqual(agent.list_available_agents(), [])

        with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"):
            with patch("bp2sw.antigravity_agent.subprocess.run", side_effect=OSError("boom")):
                self.assertEqual(agent.list_available_agents(), [])
            with patch(
                "bp2sw.antigravity_agent.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="agy agent", timeout=10),
            ):
                self.assertEqual(agent.list_available_agents(), [])

            fail_res = MagicMock(returncode=1, stdout="blueprint-reader\n")
            with patch("bp2sw.antigravity_agent.subprocess.run", return_value=fail_res):
                self.assertEqual(agent.list_available_agents(), [])

            ok_res = MagicMock(returncode=0, stdout="blueprint-reader\n\n  drawing-qa-critic  \n")
            with patch("bp2sw.antigravity_agent.subprocess.run", return_value=ok_res) as mock_run:
                self.assertEqual(
                    agent.list_available_agents(),
                    ["blueprint-reader", "drawing-qa-critic"],
                )
                # Cached on second call
                self.assertEqual(
                    agent.list_available_agents(),
                    ["blueprint-reader", "drawing-qa-critic"],
                )
                self.assertEqual(mock_run.call_count, 1)
                # Refreshed when requested
                self.assertEqual(
                    agent.list_available_agents(force_refresh=True),
                    ["blueprint-reader", "drawing-qa-critic"],
                )
                self.assertEqual(mock_run.call_count, 2)

    def test_run_agy_agent_flag_and_fallback(self):
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td))

            def fake_popen(cmd, **kwargs):
                p = MagicMock()
                p.returncode = 0
                p.communicate.return_value = (json.dumps({"status": "SUCCESS", "response": "{}"}), "")
                fake_popen.last_cmd = cmd
                return p

            fake_popen.last_cmd = []
            with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent, "ensure_server_started"), \
                 patch.object(agent, "list_available_agents", return_value=["blueprint-reader", "drawing-qa-critic"]), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=fake_popen):
                agent._run_agy("hi", schema, [td], agent_name="blueprint-reader")
                self.assertIn("--agent", fake_popen.last_cmd)
                idx = fake_popen.last_cmd.index("--agent")
                self.assertEqual(fake_popen.last_cmd[idx + 1], "blueprint-reader")

                agent._run_agy("hi", schema, [td], agent_name="nonexistent-agent")
                self.assertNotIn("--agent", fake_popen.last_cmd)

                agent._run_agy("hi", schema, [td], agent_name=None)
                self.assertNotIn("--agent", fake_popen.last_cmd)

                agent._run_agy("hi", schema, [td], agent_name="   ")
                self.assertNotIn("--agent", fake_popen.last_cmd)

    def test_analyze_qa_and_custom_script_agent_routing(self):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "orig.png"
            drw = Path(td) / "drw.png"
            img.write_bytes(b"png")
            drw.write_bytes(b"png")

            cfg = AppConfig(
                output_dir=td,
                agy_agent="blueprint-reader",
                agy_qa_agent="drawing-qa-critic",
                agy_script_agent="sw-script-generator",
            )
            agent = AntigravityCLIAgent(cfg)
            spec = BlueprintSpec(
                drawing_number="T-01",
                part_name="测试件",
                material="Q235-A",
                category="plate_with_holes",
                plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
            )
            calls = []
            prompts = {}

            def fake_run_agy(prompt, schema_path, add_dirs, progress_cb=None, agent_name=None, cancel_event=None):
                calls.append(agent_name)
                if "custom_script_schema" in str(schema_path):
                    prompts["script"] = prompt
                    return {"explanation": "ok", "python_code": "pass"}
                if "qa_report_schema" in str(schema_path):
                    prompts["qa"] = prompt
                    return {"passed": True, "score": 95, "summary": "ok", "issues": []}
                prompts["analyze"] = prompt
                return spec.model_dump()

            save_calls = []

            def fake_save_oriented(src, dst, rotation_cw_deg=0, max_side=None):
                save_calls.append((Path(src).name, rotation_cw_deg, max_side))
                Path(dst).write_bytes(b"png")
                return dst

            with patch("bp2sw.antigravity_agent.save_oriented_copy", side_effect=fake_save_oriented), \
                 patch.object(agent, "_run_agy", side_effect=fake_run_agy):
                agent.analyze_blueprint(str(img), auto_retry_upright=False)
                agent.qa_compare_drawing(str(img), 0, str(drw), spec=spec)
                agent.generate_custom_sw_script(
                    spec,
                    image_path=str(img),
                    rotation_deg=90,
                    vector_summary="3 arcs, 2 splines",
                )

            self.assertEqual(calls, ["blueprint-reader", "drawing-qa-critic", "sw-script-generator"])
            self.assertIn("勿传 null", prompts["analyze"])
            self.assertIn("3 arcs, 2 splines", prompts["script"])
            self.assertIn("严禁调用任何终端命令", prompts["script"])
            for tok in ("VARIANT", "make_variant(vt, val)", "VT_ARRAY", "VT_DISPATCH", "VT_R8", "VT_I4", "VT_BSTR", "VT_BYREF"):
                self.assertIn(tok, prompts["script"])
            self.assertIn("严禁 import 或引用 win32com/pythoncom", prompts["script"])
            self.assertEqual(
                save_calls,
                [
                    ("orig.png", 0, 3200),
                    ("orig.png", 0, 2400),
                    ("orig.png", 90, 2400),
                ],
            )

    def test_settings_dialog_agy_agent_comboboxes_persist(self):
        import bp2sw.config as cfg_mod
        from bp2sw.gui.settings_dialog import SettingsDialog

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path):
                cfg = AppConfig(
                    agy_agent="blueprint-reader",
                    agy_qa_agent="drawing-qa-critic",
                    agy_script_agent="sw-script-generator",
                    export_sldprt=True,
                )
                dlg = SettingsDialog(cfg)
                try:
                    self.assertTrue(hasattr(dlg, "cb_agy_agent"))
                    self.assertTrue(hasattr(dlg, "cb_agy_script_agent"))
                    self.assertTrue(hasattr(dlg, "cb_agy_qa_agent"))
                    self.assertTrue(dlg.cb_agy_agent.isEditable())
                    self.assertTrue(dlg.cb_agy_script_agent.isEditable())
                    self.assertTrue(dlg.cb_agy_qa_agent.isEditable())
                    self.assertEqual(dlg.cb_agy_agent.currentText(), "blueprint-reader")
                    self.assertEqual(dlg.cb_agy_script_agent.currentText(), "sw-script-generator")
                    self.assertEqual(dlg.cb_agy_qa_agent.currentText(), "drawing-qa-critic")

                    dlg.cb_agy_agent.setCurrentText("  my-reader  ")
                    dlg.cb_agy_script_agent.setCurrentText("  my-scripter  ")
                    dlg.cb_agy_qa_agent.setCurrentText("  ")
                    dlg._on_accept()
                    self.assertEqual(cfg.agy_agent, "my-reader")
                    self.assertEqual(cfg.agy_script_agent, "my-scripter")
                    self.assertEqual(cfg.agy_qa_agent, "")

                    reloaded = AppConfig.load()
                    self.assertEqual(reloaded.agy_agent, "my-reader")
                    self.assertEqual(reloaded.agy_script_agent, "my-scripter")
                    self.assertEqual(reloaded.agy_qa_agent, "")
                finally:
                    dlg.close()
                    dlg.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_is_transient_cli_error_and_run_agy_retry_behavior(self):
        import subprocess
        import threading
        from bp2sw.antigravity_agent import is_transient_cli_error

        # Classification checks
        for err in (
            "Post https://example.com/fetchUserInfo: EOF",
            "EOF",
            "connection reset by peer",
            "HTTP 502",
            "status 503",
            "502 Bad Gateway",
            "503 Service Unavailable",
            "504 Gateway Timeout",
            "agy CLI 返回空结构化响应（未提交结果）",
            "agy CLI 调用超时（>180s）",
        ):
            self.assertTrue(is_transient_cli_error(err), f"expected transient: {err}")

        for err in (
            "code 429 rate limit exceeded",
            "HTTP 429: EOF while reading body",
            "RESOURCE_EXHAUSTED: quota exceeded",
            "Individual quota reached",
            "任务已被用户取消。",
            "schema validation error: missing drawing_number",
            "schema error: dimension 502 invalid",
            "failed on part P-1503",
            "syntax error at line 504",
            "offset 502mm out of range",
            "bad geofence parameter",
        ):
            self.assertFalse(is_transient_cli_error(err), f"expected non-transient: {err}")

        def _make_proc(returncode=0, stdout="", stderr="", side_effect=None):
            p = MagicMock()
            p.returncode = returncode
            if side_effect is not None:
                p.communicate.side_effect = [side_effect, ("", "")]
            else:
                p.communicate.return_value = (stdout, stderr)
            return p

        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            cfg = AppConfig(
                output_dir=td,
                agy_agent="blueprint-reader",
                agy_script_agent="sw-script-generator",
            )
            agent = AntigravityCLIAgent(cfg)
            ok_out = json.dumps({"status": "SUCCESS", "response": '{"ok": true}'})
            empty_out = json.dumps({"status": "SUCCESS", "conversation_id": "c-1", "response": ""})

            with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent, "ensure_server_started"), \
                 patch.object(agent, "_sleep_interruptible", return_value=True):

                # 1. fetchUserInfo EOF once -> succeeds on retry 1
                msgs = []
                with patch(
                    "bp2sw.antigravity_agent.subprocess.Popen",
                    side_effect=[
                        _make_proc(returncode=1, stderr="fetchUserInfo: EOF"),
                        _make_proc(returncode=0, stdout=ok_out),
                    ],
                ) as mock_popen:
                    res = agent._run_agy("hi", schema, [td], progress_cb=msgs.append)
                self.assertEqual(res, {"ok": True})
                self.assertEqual(mock_popen.call_count, 2)
                self.assertTrue(any("自动重试 (1/2)" in m for m in msgs))

                # 2. Empty CLI envelope once -> succeeds on retry 1
                with patch(
                    "bp2sw.antigravity_agent.subprocess.Popen",
                    side_effect=[
                        _make_proc(returncode=0, stdout=empty_out),
                        _make_proc(returncode=0, stdout=ok_out),
                    ],
                ) as mock_popen:
                    res = agent._run_agy("hi", schema, [td])
                self.assertEqual(res, {"ok": True})
                self.assertEqual(mock_popen.call_count, 2)

                # 3. Quota 429 -> fails immediately with NO retry
                with patch(
                    "bp2sw.antigravity_agent.subprocess.Popen",
                    side_effect=[
                        _make_proc(returncode=1, stderr="code 429 individual quota reached"),
                        _make_proc(returncode=0, stdout=ok_out),
                    ],
                ) as mock_popen:
                    with self.assertRaisesRegex(RuntimeError, "429"):
                        agent._run_agy("hi", schema, [td])
                self.assertEqual(mock_popen.call_count, 1)

                # 4. Timeout error -> retries at most once (2 total attempts max, NOT 3)
                with patch(
                    "bp2sw.antigravity_agent.subprocess.Popen",
                    side_effect=[
                        _make_proc(side_effect=subprocess.TimeoutExpired(cmd="agy", timeout=180)),
                        _make_proc(side_effect=subprocess.TimeoutExpired(cmd="agy", timeout=180)),
                        _make_proc(returncode=0, stdout=ok_out),
                    ],
                ) as mock_popen:
                    with self.assertRaisesRegex(RuntimeError, "agy CLI 调用超时"):
                        agent._run_agy("hi", schema, [td])
                self.assertEqual(mock_popen.call_count, 2)

                # 5. Cancellation during _sleep_interruptible aborts immediately without retry
                cancel_ev = threading.Event()
                with patch.object(
                    agent,
                    "_sleep_interruptible",
                    side_effect=lambda _s, cancel_event=None: (cancel_ev.set(), False)[1],
                ), patch(
                    "bp2sw.antigravity_agent.subprocess.Popen",
                    side_effect=[
                        _make_proc(returncode=1, stderr="fetchUserInfo: EOF"),
                        _make_proc(returncode=0, stdout=ok_out),
                    ],
                ) as mock_popen:
                    with self.assertRaisesRegex(RuntimeError, "任务已被用户取消"):
                        agent._run_agy("hi", schema, [td], cancel_event=cancel_ev)
                self.assertEqual(mock_popen.call_count, 1)

                # 6. Missing sw-script-generator falls back to installed read-only blueprint-reader
                seen_cmds = []
                def _capture_popen(cmd, **kwargs):
                    seen_cmds.append(cmd)
                    return _make_proc(returncode=0, stdout=ok_out)

                fb_msgs = []
                with patch.object(agent, "list_available_agents", return_value=["blueprint-reader"]), \
                     patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=_capture_popen):
                    res = agent._run_agy(
                        "hi",
                        schema,
                        [td],
                        progress_cb=fb_msgs.append,
                        agent_name="sw-script-generator",
                    )
                self.assertEqual(res, {"ok": True})
                self.assertEqual(len(seen_cmds), 1)
                idx = seen_cmds[0].index("--agent")
                self.assertEqual(seen_cmds[0][idx + 1], "blueprint-reader")
                self.assertIn(
                    "未检测到脚本智能体 sw-script-generator，回退只读智能体 blueprint-reader...",
                    fb_msgs,
                )


class TestWorkerCancelAndShutdownSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        AntigravityCLIAgent.reset_cancel()

    def tearDown(self):
        AntigravityCLIAgent.reset_cancel()

    def test_pre_cancelled_runnables_exit_without_calling_agent_or_emitting(self):
        import threading
        from bp2sw.workers import GeminiAnalyzeRunnable, GeminiQARunnable

        cfg = AppConfig(ai_engine="antigravity_cli")
        task = TaskRecord(task_id="c1", drawing_number="C-01", image_path="fake.png")

        # Per-batch cancel event
        cancel_ev = threading.Event()
        cancel_ev.set()

        for runnable in (
            GeminiAnalyzeRunnable(cfg, task, cancel_event=cancel_ev),
            GeminiQARunnable(cfg, task, cancel_event=cancel_ev),
        ):
            events = []
            runnable.signals.started.connect(lambda *a: events.append(("started", a)))
            runnable.signals.progress.connect(lambda *a: events.append(("progress", a)))
            runnable.signals.finished.connect(lambda *a: events.append(("finished", a)))
            runnable.signals.failed.connect(lambda *a: events.append(("failed", a)))

            with patch("bp2sw.workers._make_agent") as mock_make:
                runnable.run()
                mock_make.assert_not_called()
            self.assertEqual(events, [])

        # Global AntigravityCLIAgent cancel event for antigravity_cli engine
        AntigravityCLIAgent._cancel_event.set()
        runnable_cli = GeminiAnalyzeRunnable(cfg, task)
        events_cli = []
        runnable_cli.signals.started.connect(lambda *a: events_cli.append(("started", a)))
        runnable_cli.signals.finished.connect(lambda *a: events_cli.append(("finished", a)))
        runnable_cli.signals.failed.connect(lambda *a: events_cli.append(("failed", a)))
        with patch("bp2sw.workers._make_agent") as mock_make:
            runnable_cli.run()
            mock_make.assert_not_called()
        self.assertEqual(events_cli, [])

    def test_in_flight_cancellation_suppresses_failed_emission(self):
        import threading
        from unittest.mock import MagicMock
        from bp2sw.workers import GeminiAnalyzeRunnable, GeminiQARunnable

        cfg = AppConfig(ai_engine="gemini_api")
        task = TaskRecord(task_id="c2", drawing_number="C-02", image_path="fake.png")

        cancel_analyze = threading.Event()
        analyze_run = GeminiAnalyzeRunnable(cfg, task, cancel_event=cancel_analyze)
        analyze_events = []
        analyze_run.signals.progress.connect(lambda tid, msg: analyze_events.append(("progress", msg)))
        analyze_run.signals.failed.connect(lambda tid, err: analyze_events.append(("failed", err)))
        analyze_run.signals.finished.connect(lambda *a: analyze_events.append(("finished", a)))

        def fake_analyze(*args, progress_cb=None, **kwargs):
            cancel_analyze.set()
            if progress_cb:
                progress_cb("should be skipped")
            raise RuntimeError("任务已被用户取消。")

        fake_agent_a = MagicMock()
        fake_agent_a.analyze_blueprint.side_effect = fake_analyze
        with patch("bp2sw.workers._make_agent", return_value=fake_agent_a):
            analyze_run.run()
        self.assertEqual(analyze_events, [])

        cancel_qa = threading.Event()
        qa_run = GeminiQARunnable(cfg, task, cancel_event=cancel_qa)
        qa_events = []
        qa_run.signals.progress.connect(lambda tid, msg: qa_events.append(("progress", msg)))
        qa_run.signals.failed.connect(lambda tid, err: qa_events.append(("failed", err)))
        qa_run.signals.finished.connect(lambda *a: qa_events.append(("finished", a)))

        def fake_qa(*args, progress_cb=None, **kwargs):
            cancel_qa.set()
            if progress_cb:
                progress_cb("should be skipped")
            raise RuntimeError("任务已被用户取消。")

        fake_agent_q = MagicMock()
        fake_agent_q.qa_compare_drawing.side_effect = fake_qa
        with patch("bp2sw.workers._make_agent", return_value=fake_agent_q):
            qa_run.run()
        self.assertEqual(qa_events, [])

    def test_safe_emit_and_deleted_signals_do_not_raise(self):
        from unittest.mock import MagicMock
        import shiboken6
        from bp2sw.workers import GeminiAnalyzeRunnable, GeminiQARunnable, _safe_emit

        cfg = AppConfig(ai_engine="gemini_api")
        task = TaskRecord(task_id="d1", drawing_number="D-01", image_path="fake.png")
        spec = BlueprintSpec(
            drawing_number="D-01",
            part_name="测试块",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        )

        # Valid emission returns True
        r_valid = GeminiAnalyzeRunnable(cfg, task)
        received = []
        r_valid.signals.started.connect(lambda tid: received.append(tid))
        self.assertTrue(_safe_emit(r_valid.signals, r_valid.signals.started, "d1"))
        self.assertEqual(received, ["d1"])

        # Deleted signals object returns False and runnable.run() does not raise RuntimeError
        r_del_a = GeminiAnalyzeRunnable(cfg, task)
        shiboken6.delete(r_del_a.signals)
        self.assertFalse(_safe_emit(r_del_a.signals, r_del_a.signals.started, "d1"))
        fake_agent_a = MagicMock()
        fake_agent_a.analyze_blueprint.side_effect = lambda *a, progress_cb=None, **kw: (
            progress_cb("step") if progress_cb else None,
            (spec, 0),
        )[1]
        with patch("bp2sw.workers._make_agent", return_value=fake_agent_a):
            r_del_a.run()

        r_del_q = GeminiQARunnable(cfg, task)
        shiboken6.delete(r_del_q.signals)
        fake_agent_q = MagicMock()
        fake_agent_q.qa_compare_drawing.side_effect = RuntimeError("boom")
        with patch("bp2sw.workers._make_agent", return_value=fake_agent_q):
            r_del_q.run()

    def test_mainwindow_stop_queues_and_close_event_cancel_and_drain(self):
        import threading
        from PySide6.QtCore import QObject, Signal
        from PySide6.QtGui import QCloseEvent
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod

        class FakeSWWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg
                self.order = []

            def start(self):
                pass

            def shutdown(self):
                self.order.append("sw_shutdown")

            def clear_pending_builds(self):
                self.order.append("sw_clear")

            def enqueue_check_connection(self):
                pass

            def update_config(self, cfg):
                self.cfg = cfg

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            cfg = AppConfig(output_dir=str(Path(td) / "out"), auto_check_updates=False, ai_engine="antigravity_cli")
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", FakeSWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                cfg.save()
                win = mw_mod.MainWindow()
                try:
                    ev_stop = threading.Event()
                    win._batch_cancel_events.append(ev_stop)
                    stop_calls = []
                    with patch.object(win.thread_pool, "clear", side_effect=lambda: stop_calls.append("tp_clear")), \
                         patch.object(
                             AntigravityCLIAgent,
                             "cancel_all_running",
                             side_effect=lambda: stop_calls.append("cancel_all_running"),
                         ):
                        win._stop_queues()
                    self.assertTrue(ev_stop.is_set())
                    self.assertEqual(win._batch_cancel_events, [])
                    self.assertEqual(stop_calls, ["tp_clear", "cancel_all_running"])

                    ev_close = threading.Event()
                    win._batch_cancel_events.append(ev_close)
                    win._active_runnables.append(object())
                    win.sw_worker.order.clear()
                    call_order = []
                    with patch.object(win.thread_pool, "clear", side_effect=lambda: call_order.append("tp_clear")), \
                         patch.object(
                             AntigravityCLIAgent,
                             "cancel_all_running",
                             side_effect=lambda: call_order.append("cancel_all_running"),
                         ), \
                         patch.object(
                             win.thread_pool,
                             "waitForDone",
                             side_effect=lambda ms=-1: (call_order.append(("tp_wait", ms)), False)[1],
                         ), \
                         patch.object(win, "_save_state", side_effect=lambda: call_order.append("save_state")), \
                         patch.object(
                             win.sw_worker,
                             "shutdown",
                             side_effect=lambda _ms=4000: call_order.append("sw_shutdown"),
                         ):
                        win.closeEvent(QCloseEvent())
                    self.assertTrue(ev_close.is_set())
                    self.assertEqual(win._batch_cancel_events, [])
                    self.assertEqual(
                        call_order,
                        ["tp_clear", "cancel_all_running", ("tp_wait", 3000), "save_state", "sw_shutdown"],
                    )
                    # waitForDone returned False -> do not drop still-running refs
                    self.assertEqual(len(win._active_runnables), 1)

                    with patch.object(win.thread_pool, "clear"), \
                         patch.object(AntigravityCLIAgent, "cancel_all_running"), \
                         patch.object(win.thread_pool, "waitForDone", return_value=True), \
                         patch.object(win, "_save_state"), \
                         patch.object(win.sw_worker, "shutdown"):
                        win.closeEvent(QCloseEvent())
                    self.assertEqual(win._active_runnables, [])
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.deleteLater()

    def test_dispatch_attaches_batch_cancel_and_settled_or_trytake_releases_runnables(self):
        import threading
        from PySide6.QtCore import QObject, Signal
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod

        class FakeSWWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg

            def start(self):
                pass

            def shutdown(self):
                pass

            def clear_pending_builds(self):
                pass

            def enqueue_check_connection(self):
                pass

            def update_config(self, cfg):
                self.cfg = cfg

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "orig.png"
            drw = Path(td) / "drw.png"
            img.write_bytes(b"png")
            drw.write_bytes(b"png")
            cfg_path = Path(td) / "cfg.json"
            cfg = AppConfig(output_dir=str(Path(td) / "out"), auto_check_updates=False, ai_engine="antigravity_cli")
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", FakeSWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None), \
                 patch.object(AntigravityCLIAgent, "is_available", return_value=(True, r"C:\fake\agy.exe")):
                cfg.save()
                win = mw_mod.MainWindow()
                try:
                    t1 = TaskRecord(task_id="r1", drawing_number="R-01", image_path=str(img), preview_drw_path=str(drw))
                    t2 = TaskRecord(task_id="r2", drawing_number="R-02", image_path=str(img), preview_drw_path=str(drw))
                    win.tasks = [t1, t2]
                    win.task_map = {t1.task_id: t1, t2.task_id: t2}
                    win._rebuild_table()

                    started_ai = []
                    with patch.object(win.thread_pool, "start", side_effect=started_ai.append):
                        win._dispatch_analyze([t1, t2])
                    self.assertEqual(len(win._batch_cancel_events), 1)
                    ai_ev = win._batch_cancel_events[0]
                    self.assertIsInstance(ai_ev, threading.Event)
                    self.assertEqual(len(started_ai), 2)
                    self.assertIs(started_ai[0]._cancel_event, ai_ev)
                    self.assertIs(started_ai[1]._cancel_event, ai_ev)
                    self.assertEqual(win._active_runnables, started_ai)

                    # Simulate stop: tryTake pops queued r2, while cancelled in-flight r1 cleans up via settled
                    with patch.object(win.thread_pool, "tryTake", side_effect=lambda r: r is started_ai[1]), \
                         patch.object(win.thread_pool, "clear"), \
                         patch.object(AntigravityCLIAgent, "cancel_all_running"):
                        win._stop_queues()
                    self.assertTrue(ai_ev.is_set())
                    self.assertEqual(win._active_runnables, [started_ai[0]])

                    with patch("bp2sw.workers._make_agent") as mock_make:
                        started_ai[0].run()
                        mock_make.assert_not_called()
                    self.app.processEvents()
                    self.assertEqual(win._active_runnables, [])

                    started_qa = []
                    with patch.object(win.thread_pool, "start", side_effect=started_qa.append):
                        win._dispatch_qa([t1, t2])
                    self.assertEqual(len(win._batch_cancel_events), 1)
                    qa_ev = win._batch_cancel_events[0]
                    self.assertIsNot(qa_ev, ai_ev)
                    self.assertEqual(len(started_qa), 2)
                    self.assertIs(started_qa[0]._cancel_event, qa_ev)
                    self.assertIs(started_qa[1]._cancel_event, qa_ev)

                    qa_ev.set()
                    with patch("bp2sw.workers._make_agent") as mock_make:
                        for r in started_qa:
                            r.run()
                        mock_make.assert_not_called()
                    self.app.processEvents()
                    self.assertEqual(win._active_runnables, [])
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.deleteLater()

    def test_stop_queues_handles_finished_and_deleted_runnable_wrappers(self):
        from unittest.mock import MagicMock
        import shiboken6
        from PySide6.QtCore import QObject, Signal
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.workers import GeminiAnalyzeRunnable

        class FakeSWWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg

            def start(self):
                pass

            def shutdown(self):
                pass

            def clear_pending_builds(self):
                pass

            def enqueue_check_connection(self):
                pass

            def update_config(self, cfg):
                self.cfg = cfg

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "orig.png"
            img.write_bytes(b"png")
            cfg_path = Path(td) / "cfg.json"
            cfg = AppConfig(output_dir=str(Path(td) / "out"), auto_check_updates=False, ai_engine="antigravity_cli")
            spec = BlueprintSpec(
                drawing_number="LT-01",
                part_name="生命周期测试件",
                material="Q235-A",
                category="plate_with_holes",
                plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
            )
            fake_agent = MagicMock()
            fake_agent.analyze_blueprint.return_value = (spec, 0)

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", FakeSWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None), \
                 patch.object(AntigravityCLIAgent, "is_available", return_value=(True, r"C:\fake\agy.exe")), \
                 patch("bp2sw.workers._make_agent", return_value=fake_agent):
                cfg.save()
                win = mw_mod.MainWindow()
                try:
                    t1 = TaskRecord(task_id="lt1", drawing_number="LT-01", image_path=str(img))
                    win.tasks = [t1]
                    win.task_map = {t1.task_id: t1}
                    win._rebuild_table()

                    # 1. Real QThreadPool run -> waitForDone WITHOUT processEvents -> _stop_queues()
                    win._dispatch_analyze([t1])
                    self.assertEqual(len(win._active_runnables), 1)
                    self.assertFalse(win._active_runnables[0].autoDelete())
                    self.assertTrue(win.thread_pool.waitForDone(2000))

                    with patch.object(AntigravityCLIAgent, "cancel_all_running") as mock_cancel:
                        win._stop_queues()
                        mock_cancel.assert_called_once()
                    self.app.processEvents()
                    self.assertEqual(win._active_runnables, [])

                    # 2. Explicitly deleted QRunnable wrapper in _active_runnables
                    r_deleted = GeminiAnalyzeRunnable(cfg, t1)
                    shiboken6.delete(r_deleted)
                    win._active_runnables.append(r_deleted)
                    with patch.object(win.thread_pool, "clear") as mock_clear, \
                         patch.object(AntigravityCLIAgent, "cancel_all_running") as mock_cancel:
                        win._stop_queues()
                        mock_clear.assert_called_once()
                        mock_cancel.assert_called_once()
                    self.assertEqual(win._active_runnables, [])
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.deleteLater()

    def test_run_agy_cancels_before_popen_during_warmup_or_agent_lookup(self):
        import threading

        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td))

            # Cancelled during ensure_server_started()
            ev_warmup = threading.Event()
            with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent, "ensure_server_started", side_effect=lambda progress_cb=None: ev_warmup.set()), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen") as mock_popen:
                with self.assertRaisesRegex(RuntimeError, "任务已被用户取消"):
                    agent._run_agy("hi", schema, [td], cancel_event=ev_warmup)
                mock_popen.assert_not_called()

            # Cancelled during list_available_agents()
            ev_lookup = threading.Event()
            with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent, "ensure_server_started"), \
                 patch.object(
                     agent,
                     "list_available_agents",
                     side_effect=lambda: (ev_lookup.set(), ["blueprint-reader"])[1],
                 ), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen") as mock_popen:
                with self.assertRaisesRegex(RuntimeError, "任务已被用户取消"):
                    agent._run_agy("hi", schema, [td], agent_name="blueprint-reader", cancel_event=ev_lookup)
                mock_popen.assert_not_called()

    def test_run_agy_logs_resolved_and_missing_agent(self):
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td))

            def fake_popen(cmd, **kwargs):
                p = MagicMock()
                p.returncode = 0
                p.communicate.return_value = (json.dumps({"status": "SUCCESS", "response": "{}"}), "")
                return p

            with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent, "ensure_server_started"), \
                 patch.object(agent, "list_available_agents", return_value=["blueprint-reader"]), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=fake_popen):
                msgs_found = []
                agent._run_agy("hi", schema, [td], progress_cb=msgs_found.append, agent_name="blueprint-reader")
                self.assertIn("调用智能体 blueprint-reader 执行中...", msgs_found)

                msgs_missing = []
                agent._run_agy("hi", schema, [td], progress_cb=msgs_missing.append, agent_name="missing-agent")
                self.assertIn("未检测到智能体 missing-agent，回退默认引擎...", msgs_missing)


class TestOversizedScanAndQuotaGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _make_win(self, td: str):
        from PySide6.QtCore import QObject, Signal
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod

        class FakeSWWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg

            def start(self):
                pass

            def shutdown(self):
                pass

            def clear_pending_builds(self):
                pass

            def enqueue_check_connection(self):
                pass

            def update_config(self, cfg):
                self.cfg = cfg

        cfg_path = Path(td) / "cfg.json"
        cfg = AppConfig(output_dir=str(Path(td) / "out"), auto_check_updates=False, ai_engine="antigravity_cli")
        p_cfg = patch.object(cfg_mod, "CONFIG_PATH", cfg_path)
        p_sw = patch.object(mw_mod, "SolidWorksQueueWorker", FakeSWWorker)
        p_upd = patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None)
        p_cfg.start()
        cfg.save()
        p_sw.start()
        p_upd.start()
        win = mw_mod.MainWindow()
        return win, (p_upd, p_sw, p_cfg)

    def _cleanup_win(self, win, patches):
        win.bridge_timer.stop()
        win.activity_timer.stop()
        win.close()
        win.deleteLater()
        self.app.processEvents()
        for p in patches:
            p.stop()

    def test_image_utils_oversized_downscale_rotation_and_no_upscale(self):
        from PIL import Image
        import bp2sw.image_utils as img_mod

        self.assertGreaterEqual(img_mod.SAFE_MAX_IMAGE_PIXELS, 500_000_000)
        self.assertGreaterEqual(Image.MAX_IMAGE_PIXELS or 0, 500_000_000)

        with tempfile.TemporaryDirectory() as td:
            big_path = Path(td) / "big.png"
            small_path = Path(td) / "small.png"
            out_path = Path(td) / "out.png"

            Image.new("RGB", (6000, 4000), (200, 200, 200)).save(big_path, format="PNG")
            Image.new("RGB", (800, 500), (120, 140, 160)).save(small_path, format="PNG")

            # Proportional downscale with 90 deg CW rotation: (6000, 4000) -> (4000, 6000) -> (2000, 3000)
            oriented = img_mod.load_oriented_pil_image(str(big_path), rotation_cw_deg=90, max_side=3000)
            self.assertEqual(oriented.mode, "RGB")
            self.assertEqual(oriented.size, (2000, 3000))

            # save_oriented_copy default max_side=3200
            saved = img_mod.save_oriented_copy(str(big_path), str(out_path), rotation_cw_deg=0)
            self.assertEqual(saved, str(out_path))
            with Image.open(out_path) as check_img:
                self.assertEqual(check_img.size, (3200, 2133))

            # Small image is never upscaled
            small_loaded = img_mod.load_oriented_pil_image(str(small_path), rotation_cw_deg=0, max_side=3200)
            self.assertEqual(small_loaded.size, (800, 500))

    def test_image_viewer_uses_max_side_4096(self):
        from PIL import Image
        from bp2sw.gui.image_viewer import ImageViewerWidget

        with tempfile.TemporaryDirectory() as td:
            img_path = Path(td) / "scan.png"
            Image.new("RGB", (100, 60), (255, 255, 255)).save(img_path, format="PNG")
            viewer = ImageViewerWidget(allow_rotate=True)
            try:
                with patch(
                    "bp2sw.gui.image_viewer.load_oriented_pil_image",
                    return_value=Image.new("RGB", (100, 60)),
                ) as mock_load:
                    viewer.set_image(str(img_path), rotation_deg=90)
                    mock_load.assert_called_once_with(str(img_path), 90, max_side=4096)
            finally:
                viewer.close()

    def test_is_quota_exhausted_error_detection(self):
        from bp2sw.antigravity_agent import is_quota_exhausted_error

        self.assertTrue(is_quota_exhausted_error("Individual quota reached for this account"))
        self.assertTrue(is_quota_exhausted_error("RESOURCE_EXHAUSTED (code 429): retry later"))
        self.assertTrue(is_quota_exhausted_error("Quota exceeded for model"))
        self.assertTrue(is_quota_exhausted_error("Rate limit hit"))
        self.assertTrue(is_quota_exhausted_error("HTTP error CODE 429"))
        self.assertFalse(is_quota_exhausted_error("JSON decode error near line 3"))
        self.assertFalse(is_quota_exhausted_error("agy CLI 调用超时（>180s）"))
        self.assertFalse(is_quota_exhausted_error(""))

    def test_batch_analyze_skip_already_analyzed_and_single_bypass(self):
        from PySide6.QtWidgets import QMessageBox
        import bp2sw.gui.main_window as mw_mod

        valid_spec = BlueprintSpec(
            drawing_number="DONE-1",
            part_name="已完成件",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        ).model_dump_json()

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "bp.png"
            img.write_bytes(b"png")
            win, patches = self._make_win(td)
            try:
                t_done = TaskRecord(
                    task_id="d1",
                    drawing_number="DONE-1",
                    image_path=str(img),
                    spec_json=valid_spec,
                    analyze_status="完成",
                )
                t_todo = TaskRecord(
                    task_id="t1",
                    drawing_number="TODO-1",
                    image_path=str(img),
                    analyze_status="待识图",
                )
                win.tasks = [t_done, t_todo]
                win.task_map = {t_done.task_id: t_done, t_todo.task_id: t_todo}
                win._rebuild_table()

                self.assertTrue(mw_mod.is_task_analyzed_complete(t_done))
                self.assertFalse(mw_mod.is_task_analyzed_complete(t_todo))

                dispatched = []

                def _make_fake_box(pick_index: int):
                    class _FakeBox:
                        Icon = QMessageBox.Icon
                        ButtonRole = QMessageBox.ButtonRole

                        def __init__(self, parent=None):
                            self._buttons = []
                            self._clicked = None

                        def setIcon(self, _icon):
                            pass

                        def setWindowTitle(self, _title):
                            pass

                        def setText(self, _text):
                            pass

                        def addButton(self, label, _role):
                            btn = object()
                            self._buttons.append((label, btn))
                            return btn

                        def setDefaultButton(self, _btn):
                            pass

                        def setEscapeButton(self, _btn):
                            pass

                        def exec(self):
                            self._clicked = self._buttons[pick_index][1]
                            return 0

                        def clickedButton(self):
                            return self._clicked

                    return _FakeBox

                with patch.object(win, "_dispatch_analyze", side_effect=lambda lst: dispatched.append([x.task_id for x in lst])):
                    # Mixed: pick "仅识别未完成" (index 0)
                    with patch.object(mw_mod, "QMessageBox", _make_fake_box(0)):
                        win._run_batch_analyze()
                    self.assertEqual(dispatched[-1], ["t1"])

                    # Mixed: pick "全部重新识图" (index 1)
                    with patch.object(mw_mod, "QMessageBox", _make_fake_box(1)):
                        win._run_batch_analyze()
                    self.assertEqual(dispatched[-1], ["d1", "t1"])

                    # Mixed: pick "取消" (index 2)
                    dispatched.clear()
                    with patch.object(mw_mod, "QMessageBox", _make_fake_box(2)):
                        win._run_batch_analyze()
                    self.assertEqual(dispatched, [])

                    # All done: Yes dispatches all, No aborts
                    t_todo.spec_json = valid_spec
                    t_todo.analyze_status = "已核对"
                    with patch.object(mw_mod.QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as mock_q:
                        win._run_batch_analyze()
                        mock_q.assert_called_once()
                    self.assertEqual(dispatched, [])

                    with patch.object(mw_mod.QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as mock_q:
                        win._run_batch_analyze()
                        mock_q.assert_called_once()
                    self.assertEqual(dispatched[-1], ["d1", "t1"])

                    # Single-item analyze bypasses prompt completely
                    dispatched.clear()
                    win.current_task_id = "d1"
                    with patch.object(mw_mod.QMessageBox, "question") as mock_q:
                        win._run_single_analyze()
                        mock_q.assert_not_called()
                    self.assertEqual(dispatched, [["d1"]])
            finally:
                self._cleanup_win(win, patches)

    def test_quota_circuit_breaker_trips_once_and_preserves_valid_specs(self):
        with tempfile.TemporaryDirectory() as td:
            win, patches = self._make_win(td)
            try:
                valid_spec = BlueprintSpec(
                    drawing_number="QK-1",
                    part_name="保留件",
                    material="Q235-A",
                    category="plate_with_holes",
                    plate=PlateSpec(length_mm=80, width_mm=60, thickness_mm=8),
                ).model_dump_json()

                t1 = TaskRecord(task_id="q1", drawing_number="QK-1", image_path="", spec_json=valid_spec, analyze_status="识图中...")
                t2 = TaskRecord(task_id="q2", drawing_number="QK-2", image_path="", spec_json=valid_spec, analyze_status="排队中")
                t3 = TaskRecord(task_id="q3", drawing_number="QK-3", image_path="", spec_json="", analyze_status="排队中")
                t4 = TaskRecord(task_id="q4", drawing_number="QK-4", image_path="", spec_json="", analyze_status="识图中...")
                win.tasks = [t1, t2, t3, t4]
                win.task_map = {t.task_id: t for t in win.tasks}
                win._rebuild_table()

                stop_reasons = []
                orig_stop = win._stop_queues

                def spy_stop(reason=None):
                    stop_reasons.append(reason)
                    return orig_stop(reason=reason)

                with patch.object(win, "_stop_queues", side_effect=spy_stop), \
                     patch.object(AntigravityCLIAgent, "cancel_all_running"):
                    win._on_ai_failed("q1", "RESOURCE_EXHAUSTED (code 429): Individual quota reached")
                    # Second concurrent quota failure must NOT re-trip _stop_queues
                    win._on_ai_failed("q4", "Quota exceeded")

                self.assertTrue(win._quota_breaker_tripped)
                self.assertEqual(len(stop_reasons), 1)
                self.assertIn("配额", stop_reasons[0])
                self.assertEqual(t1.analyze_status, "完成")
                self.assertEqual(t2.analyze_status, "完成")
                self.assertEqual(t3.analyze_status, "待识图")
                self.assertEqual(t4.analyze_status, "失败")

                # QA quota failure also respects breaker
                win._quota_breaker_tripped = False
                stop_reasons.clear()
                with patch.object(win, "_stop_queues", side_effect=spy_stop), \
                     patch.object(AntigravityCLIAgent, "cancel_all_running"):
                    win._on_qa_failed("q1", "Rate limit exceeded (code 429)")
                    win._on_qa_failed("q2", "Quota exceeded")
                self.assertEqual(len(stop_reasons), 1)
                self.assertIn("质检", stop_reasons[0])
            finally:
                self._cleanup_win(win, patches)

    def test_load_saved_state_recovers_quota_clobbered_tasks(self):
        with tempfile.TemporaryDirectory() as td:
            win, patches = self._make_win(td)
            try:
                clean_spec = BlueprintSpec(
                    drawing_number="REC-1",
                    part_name="底板",
                    material="Q235-A",
                    category="plate_with_holes",
                    plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
                ).model_dump_json()
                warn_spec = BlueprintSpec(
                    drawing_number="REC-2",
                    part_name="支架",
                    material="Q235-A",
                    category="plate_with_holes",
                    plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
                    warnings=["孔距待确认"],
                ).model_dump_json()
                custom_spec = BlueprintSpec(
                    drawing_number="REC-3",
                    part_name="异形件",
                    material="45",
                    category="custom_script",
                ).model_dump_json()
                unreadable_spec = BlueprintSpec(
                    drawing_number="UNREADABLE_IMAGE_TOO_LARGE",
                    part_name="不可读",
                    material="未知",
                    category="custom_script",
                ).model_dump_json()

                bad_plate_spec = BlueprintSpec(
                    drawing_number="REC-PHYS",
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
                    warnings=[],
                ).model_dump_json()

                quota_note = "agy 执行失败 (exit 1): Individual quota reached"
                records = [
                    TaskRecord(task_id="r1", drawing_number="REC-1", image_path="", spec_json=clean_spec, analyze_status="失败", notes=quota_note).model_dump(),
                    TaskRecord(task_id="r2", drawing_number="REC-2", image_path="", spec_json=warn_spec, analyze_status="失败", notes=quota_note).model_dump(),
                    TaskRecord(task_id="r3", drawing_number="REC-3", image_path="", spec_json=custom_spec, custom_script="pass", analyze_status="失败", notes=quota_note).model_dump(),
                    TaskRecord(task_id="r4", drawing_number="REC-4", image_path="", spec_json=custom_spec, custom_script="", analyze_status="失败", notes=quota_note).model_dump(),
                    TaskRecord(task_id="r5", drawing_number="UNREADABLE", image_path="", spec_json=unreadable_spec, custom_script="pass", analyze_status="失败", notes=quota_note).model_dump(),
                    TaskRecord(task_id="r6", drawing_number="NO-SPEC", image_path="", spec_json="", analyze_status="失败", notes=quota_note).model_dump(),
                    TaskRecord(task_id="r7", drawing_number="OTHER-ERR", image_path="", spec_json=clean_spec, analyze_status="失败", notes="syntax error").model_dump(),
                    TaskRecord(task_id="r8", drawing_number="REC-PHYS", image_path="", spec_json=bad_plate_spec, analyze_status="失败", notes=quota_note).model_dump(),
                ]
                win._state_file().write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")

                win.tasks.clear()
                win.task_map.clear()
                win._load_saved_state()
                self.app.processEvents()

                self.assertEqual(win.task_map["r1"].analyze_status, "完成")
                self.assertEqual(win.task_map["r1"].notes, "识别成功(plate_with_holes)")
                self.assertEqual(win.task_map["r2"].analyze_status, "完成(待复核)")
                self.assertEqual(win.task_map["r2"].notes, "孔距待确认")
                self.assertEqual(win.task_map["r3"].analyze_status, "完成")
                self.assertEqual(win.task_map["r4"].analyze_status, "失败")
                self.assertEqual(win.task_map["r5"].analyze_status, "失败")
                self.assertEqual(win.task_map["r6"].analyze_status, "失败")
                self.assertEqual(win.task_map["r7"].analyze_status, "失败")
                self.assertEqual(win.task_map["r8"].analyze_status, "完成(待复核)")
                self.assertIn("超出板件外轮廓", win.task_map["r8"].notes)
            finally:
                self._cleanup_win(win, patches)

    def test_reanalyze_step2_quota_and_stop_rollback_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            win, patches = self._make_win(td)
            try:
                old_spec = BlueprintSpec(
                    drawing_number="CS-OLD",
                    part_name="旧异形件",
                    material="45",
                    category="custom_script",
                )
                old_spec_json = old_spec.model_dump_json()
                old_script = "# old valid script\npass\n"
                old_notes = "识别成功(custom_script)"

                new_spec = BlueprintSpec(
                    drawing_number="CS-NEW",
                    part_name="新异形件",
                    material="HT250",
                    category="custom_script",
                )
                new_spec_json = new_spec.model_dump_json()
                new_val = validate_blueprint_spec(new_spec)

                t = TaskRecord(
                    task_id="cs1",
                    drawing_number="CS-OLD",
                    part_name="旧异形件",
                    material="45",
                    image_path="",
                    rotation_deg=90,
                    spec_json=old_spec_json,
                    custom_script=old_script,
                    analyze_status="完成",
                    notes=old_notes,
                )
                win.tasks = [t]
                win.task_map = {t.task_id: t}
                win._rebuild_table()

                # Case 1: Step 1 updates task -> Step 2 fails with quota error -> rolls back atomically
                win._on_ai_started("cs1")
                win._on_ai_spec_ready("cs1", new_spec_json, 180, new_val)
                self.assertEqual(t.spec_json, new_spec_json)
                self.assertIn("正在生成", t.notes)
                self.assertIn("cs1", win._pending_reanalyze_snapshots)

                with patch.object(AntigravityCLIAgent, "cancel_all_running"):
                    win._on_ai_failed("cs1", "RESOURCE_EXHAUSTED (code 429): Individual quota reached")

                self.assertNotIn("cs1", win._pending_reanalyze_snapshots)
                self.assertEqual(t.spec_json, old_spec_json)
                self.assertEqual(t.custom_script, old_script)
                self.assertEqual(t.drawing_number, "CS-OLD")
                self.assertEqual(t.part_name, "旧异形件")
                self.assertEqual(t.material, "45")
                self.assertEqual(t.rotation_deg, 90)
                self.assertEqual(t.analyze_status, "完成")
                self.assertEqual(t.notes, old_notes)
                self.assertNotIn("正在生成", t.notes)

                # Case 2: Step 1 updates task -> _stop_queues() rolls back atomically
                win._quota_breaker_tripped = False
                win._on_ai_started("cs1")
                win._on_ai_spec_ready("cs1", new_spec_json, 270, new_val)
                self.assertIn("cs1", win._pending_reanalyze_snapshots)
                with patch.object(AntigravityCLIAgent, "cancel_all_running"):
                    win._stop_queues(reason="手动中止测试")

                self.assertNotIn("cs1", win._pending_reanalyze_snapshots)
                self.assertEqual(t.spec_json, old_spec_json)
                self.assertEqual(t.custom_script, old_script)
                self.assertEqual(t.drawing_number, "CS-OLD")
                self.assertEqual(t.rotation_deg, 90)
                self.assertEqual(t.analyze_status, "完成")
                self.assertEqual(t.notes, old_notes)
                self.assertNotIn("正在生成", t.notes)

                # Case 3: Successful finish discards snapshot and commits new spec + script
                win._on_ai_started("cs1")
                win._on_ai_spec_ready("cs1", new_spec_json, 180, new_val)
                new_script = "# new valid script\npass\n"
                win._on_ai_finished("cs1", new_spec_json, 180, new_val, new_script)
                self.assertNotIn("cs1", win._pending_reanalyze_snapshots)
                self.assertEqual(t.spec_json, new_spec_json)
                self.assertEqual(t.custom_script, new_script)
                self.assertEqual(t.drawing_number, "CS-NEW")
                self.assertEqual(t.rotation_deg, 180)
                self.assertEqual(t.analyze_status, "完成")
            finally:
                self._cleanup_win(win, patches)


class TestSolidWorksQueuePriority(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _make_task(task_id: str, length_mm: float = 100.0) -> TaskRecord:
        spec = BlueprintSpec(
            drawing_number=task_id.upper(),
            part_name=f"零件-{task_id}",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=length_mm, width_mm=80.0, thickness_mm=10.0),
        )
        return TaskRecord(
            task_id=task_id,
            drawing_number=task_id.upper(),
            image_path="",
            spec_json=spec.model_dump_json(),
        )

    @staticmethod
    def _make_output(task_id: str) -> "object":
        from bp2sw.sw_engine import BuildOutput

        return BuildOutput(
            part_path=f"C:/tmp/{task_id}.SLDPRT",
            drawing_path=f"C:/tmp/{task_id}.SLDDRW",
            pdf_path="",
            preview_3d_path="",
            preview_drw_path="",
            calculated_mass_kg=1.0,
            features=["boss"],
            log_lines=[],
        )

    def test_priority_ordering_and_open_log(self):
        import threading
        import bp2sw.workers as workers_mod
        from bp2sw.workers import SolidWorksQueueWorker

        order = []
        logs = []
        t1_entered = threading.Event()
        release_t1 = threading.Event()
        connect_calls = 0

        class FakeEngine:
            def __init__(self, cfg):
                self.cfg = cfg

            def connect(self):
                nonlocal connect_calls
                connect_calls += 1
                if connect_calls > 1:
                    order.append("check")
                return True, "mock connected"

            def open_document_in_ui(self, filepath: str):
                order.append(f"open:{filepath}")

            def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                tid = spec.drawing_number.lower()
                order.append(f"build:{tid}")
                if tid == "t1":
                    t1_entered.set()
                    assert release_t1.wait(timeout=3.0)
                return TestSolidWorksQueuePriority._make_output(tid)

        worker = SolidWorksQueueWorker(AppConfig(ai_engine="antigravity_cli"))
        worker.task_log.connect(lambda tid, msg: logs.append((tid, msg)))

        with patch.object(workers_mod, "SolidWorksEngine", FakeEngine):
            worker.start()
            try:
                worker.enqueue_build(self._make_task("t1"))
                self.assertTrue(t1_entered.wait(timeout=3.0))
                self.assertTrue(worker.is_building())
                self.assertEqual(worker.active_build_task_id(), "t1")

                self.assertTrue(worker.enqueue_build(self._make_task("t2")))
                self.assertTrue(worker.enqueue_build(self._make_task("t3")))
                self.assertTrue(worker.enqueue_open_file("a.SLDPRT"))
                self.assertTrue(worker.enqueue_check_connection())
                self.assertTrue(worker.enqueue_build(self._make_task("t_single"), high_priority=True))
                self.assertEqual(worker.pending_build_count(), 3)
                self.assertTrue(worker.is_busy_with_builds())

                release_t1.set()

                deadline = time.monotonic() + 3.0
                while len(order) < 6 and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
                self.app.processEvents()
            finally:
                release_t1.set()
                worker.shutdown()
                worker.deleteLater()

        self.assertEqual(
            order,
            ["build:t1", "open:a.SLDPRT", "check", "build:t_single", "build:t2", "build:t3"],
        )
        self.assertTrue(any("已在 SolidWorks 中打开: a.SLDPRT" in msg for _, msg in logs))

    def test_deduplication_and_promotion(self):
        import threading
        import bp2sw.workers as workers_mod
        from bp2sw.workers import SolidWorksQueueWorker

        order = []
        lengths = {}
        t1_entered = threading.Event()
        release_t1 = threading.Event()
        connect_calls = 0

        class FakeEngine:
            def __init__(self, cfg):
                self.cfg = cfg

            def connect(self):
                nonlocal connect_calls
                connect_calls += 1
                if connect_calls > 1:
                    order.append("check")
                return True, "ok"

            def open_document_in_ui(self, filepath: str):
                order.append(f"open:{os.path.basename(filepath).lower()}")

            def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                tid = spec.drawing_number.lower()
                order.append(f"build:{tid}")
                lengths[tid] = spec.plate.length_mm
                if tid == "t1":
                    t1_entered.set()
                    assert release_t1.wait(timeout=3.0)
                return TestSolidWorksQueuePriority._make_output(tid)

        worker = SolidWorksQueueWorker(AppConfig(ai_engine="antigravity_cli"))
        with patch.object(workers_mod, "SolidWorksEngine", FakeEngine):
            worker.start()
            try:
                worker.enqueue_build(self._make_task("t1"))
                self.assertTrue(t1_entered.wait(timeout=3.0))

                # Duplicate open (same path, different case)
                p1 = os.path.join("C:\\Temp", "Demo.SLDPRT")
                p2 = os.path.join("c:\\temp", "demo.sldprt")
                self.assertTrue(worker.enqueue_open_file(p1))
                self.assertFalse(worker.enqueue_open_file(p2))

                # Duplicate check
                self.assertTrue(worker.enqueue_check_connection())
                self.assertFalse(worker.enqueue_check_connection())

                # Batch enqueue t2, t3 then promote t3 with updated payload
                self.assertTrue(worker.enqueue_build(self._make_task("t2", length_mm=100.0)))
                self.assertTrue(worker.enqueue_build(self._make_task("t3", length_mm=120.0)))
                self.assertFalse(worker.enqueue_build(self._make_task("t3", length_mm=250.0), high_priority=True))
                self.assertEqual(worker.pending_build_count(), 2)

                release_t1.set()
                deadline = time.monotonic() + 3.0
                while len(order) < 5 and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
            finally:
                release_t1.set()
                worker.shutdown()
                worker.deleteLater()

        self.assertEqual(order, ["build:t1", "open:demo.sldprt", "check", "build:t3", "build:t2"])
        self.assertEqual(lengths["t3"], 250.0)

    def test_lower_priority_duplicate_preserves_high_priority_seq_and_refreshes_payload(self):
        import threading
        import bp2sw.workers as workers_mod
        from bp2sw.workers import SolidWorksQueueWorker

        order = []
        lengths = {}
        t1_entered = threading.Event()
        release_t1 = threading.Event()

        class FakeEngine:
            def __init__(self, cfg):
                self.cfg = cfg

            def connect(self):
                return True, "ok"

            def open_document_in_ui(self, filepath: str):
                order.append(f"open:{filepath}")

            def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                tid = spec.drawing_number.lower()
                order.append(f"build:{tid}")
                lengths[tid] = spec.plate.length_mm
                if tid == "t1":
                    t1_entered.set()
                    assert release_t1.wait(timeout=3.0)
                return TestSolidWorksQueuePriority._make_output(tid)

        worker = SolidWorksQueueWorker(AppConfig(ai_engine="antigravity_cli"))
        with patch.object(workers_mod, "SolidWorksEngine", FakeEngine):
            worker.start()
            try:
                worker.enqueue_build(self._make_task("t1"))
                self.assertTrue(t1_entered.wait(timeout=3.0))

                # High-priority t_a enqueued first, then t_b high-priority, then batch duplicate of t_a
                self.assertTrue(worker.enqueue_build(self._make_task("t_a", length_mm=100.0), high_priority=True))
                self.assertTrue(worker.enqueue_build(self._make_task("t_b", length_mm=110.0), high_priority=True))
                self.assertFalse(worker.enqueue_build(self._make_task("t_a", length_mm=333.0), high_priority=False))
                self.assertEqual(worker.pending_build_count(), 2)

                release_t1.set()
                deadline = time.monotonic() + 3.0
                while len(order) < 3 and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
            finally:
                release_t1.set()
                worker.shutdown()
                worker.deleteLater()

        # t_a must stay at priority 20 with original seq ahead of t_b, with refreshed payload 333.0
        self.assertEqual(order, ["build:t1", "build:t_a", "build:t_b"])
        self.assertEqual(lengths["t_a"], 333.0)

    def test_clear_pending_builds_preserves_open_and_check_and_bumps_generation(self):
        import threading
        import bp2sw.workers as workers_mod
        from bp2sw.workers import SolidWorksQueueWorker

        order = []
        t1_entered = threading.Event()
        release_t1 = threading.Event()
        connect_calls = 0

        class FakeEngine:
            def __init__(self, cfg):
                self.cfg = cfg

            def connect(self):
                nonlocal connect_calls
                connect_calls += 1
                if connect_calls > 1:
                    order.append("check")
                return True, "ok"

            def open_document_in_ui(self, filepath: str):
                order.append(f"open:{filepath}")

            def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                tid = spec.drawing_number.lower()
                order.append(f"build:{tid}")
                if tid == "t1":
                    t1_entered.set()
                    assert release_t1.wait(timeout=3.0)
                return TestSolidWorksQueuePriority._make_output(tid)

        worker = SolidWorksQueueWorker(AppConfig(ai_engine="antigravity_cli"))
        with patch.object(workers_mod, "SolidWorksEngine", FakeEngine):
            worker.start()
            try:
                worker.enqueue_build(self._make_task("t1"))
                self.assertTrue(t1_entered.wait(timeout=3.0))

                worker.enqueue_build(self._make_task("t_stale1"))
                worker.enqueue_build(self._make_task("t_stale2"))
                worker.enqueue_open_file("keep.SLDPRT")
                worker.enqueue_check_connection()

                removed = worker.clear_pending_builds()
                self.assertEqual(removed, 2)
                self.assertEqual(worker.pending_build_count(), 0)

                # New build enqueued after clear must still execute
                worker.enqueue_build(self._make_task("t_new"))
                self.assertEqual(worker.pending_build_count(), 1)

                release_t1.set()
                deadline = time.monotonic() + 3.0
                while len(order) < 4 and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
            finally:
                release_t1.set()
                worker.shutdown()
                worker.deleteLater()

        self.assertEqual(order, ["build:t1", "open:keep.SLDPRT", "check", "build:t_new"])

    def test_open_document_in_ui_none_raises_and_worker_logs_failure(self):
        import bp2sw.workers as workers_mod
        from bp2sw.sw_engine import SolidWorksEngine
        from bp2sw.workers import SolidWorksQueueWorker

        # Direct unit check on SolidWorksEngine.open_document_in_ui
        eng = SolidWorksEngine(AppConfig(ai_engine="antigravity_cli"))
        fake_sw = MagicMock()
        fake_sw.RevisionNumber = "34.0.0"
        fake_sw.OpenDoc6.return_value = None
        eng.sw = fake_sw
        with self.assertRaises(RuntimeError) as ctx:
            eng.open_document_in_ui("C:/missing/part.SLDPRT")
        self.assertIn("SolidWorks 未能打开文件", str(ctx.exception))
        fake_sw.ActivateDoc3.assert_not_called()

        # errs as plain object without .value attribute
        import bp2sw.sw_engine as sw_mod
        with patch.object(sw_mod.win32com.client, "VARIANT", return_value=object()):
            with self.assertRaises(RuntimeError) as ctx_plain:
                eng.open_document_in_ui("C:/missing/plain.SLDPRT")
        self.assertIn("SolidWorks 未能打开文件", str(ctx_plain.exception))

        # Worker emits "打开文件失败:" log when engine raises
        logs = []

        class FailingOpenEngine:
            def __init__(self, cfg):
                self.cfg = cfg

            def connect(self):
                return True, "ok"

            def open_document_in_ui(self, filepath: str):
                raise RuntimeError(f"SolidWorks 未能打开文件 (err=2): {filepath}")

        worker = SolidWorksQueueWorker(AppConfig(ai_engine="antigravity_cli"))
        worker.task_log.connect(lambda tid, msg: logs.append((tid, msg)))
        with patch.object(workers_mod, "SolidWorksEngine", FailingOpenEngine):
            worker.start()
            try:
                worker.enqueue_open_file("missing.SLDPRT")
                deadline = time.monotonic() + 3.0
                while not any("打开文件失败:" in m for _, m in logs) and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
            finally:
                worker.shutdown()
                worker.deleteLater()

        self.assertTrue(any("打开文件失败:" in m for _, m in logs))


class TestHeadlessSolidWorksEngine(unittest.TestCase):
    def _plate_spec(self, dno: str = "HL-01", name: str = "无头测试板") -> BlueprintSpec:
        return BlueprintSpec(
            drawing_number=dno,
            part_name=name,
            material="Q235-A",
            category="plate_with_holes",
            recommended_sheet_size="A4",
            recommended_scale="1:1",
            plate=PlateSpec(length_mm=120.0, width_mm=80.0, thickness_mm=10.0),
        )

    def _make_mock_part_and_drawing(
        self,
        *,
        create_png_bytes: bytes = b"\x89PNG\r\n\x1a\nfakepng",
        save_as3_mode: str = "ok",
        png_raises: bool = False,
    ):
        """Create offline mocked SW app, part doc, and drawing doc with zero real COM."""
        sw_app = MagicMock()
        sw_app.RevisionNumber = "33.0.0.5050"
        sw_app.GetUserPreferenceToggle.return_value = True

        saved_calls = []

        def _make_doc(title: str, is_drawing: bool = False):
            doc = MagicMock()
            doc.GetTitle = title
            doc.EditRebuild3 = True
            doc.ViewZoomtofit2 = True
            doc.GetModelViewNames = ["*前视", "*左视", "*右视", "*上视", "*等轴测"]
            doc.GetPartBox.return_value = [0.0, 0.0, 0.0, 0.12, 0.08, 0.01]

            feat_sk = MagicMock()
            feat_sk.GetTypeName2 = "ProfileFeature"
            feat_sk.Name = "草图1"
            feat_ext = MagicMock()
            feat_ext.GetTypeName2 = "Extrusion"
            feat_ext.Name = "板主体_120x80x10"
            feat_ext.GetNextFeature = None
            feat_sk.GetNextFeature = feat_ext
            doc.FirstFeature = feat_sk

            mp = MagicMock()
            mp.Recalculate = True
            mp.Mass = 0.754
            doc.Extension.CreateMassProperty2 = mp
            doc.Extension.SelectByID2.return_value = True
            doc.FeatureManager.FeatureExtrusion2.return_value = feat_ext

            if is_drawing:
                sheet = MagicMock()
                sheet.GetProperties2 = [0, 0, 0, 0, 0, 0.297, 0.210]
                doc.GetCurrentSheet = sheet
                doc.CreateDrawViewFromModelView3.return_value = None
                doc.CreateUnfoldedViewAt3.return_value = None
                doc.InsertNote.return_value = None

            def _write_target(path: str):
                if path.lower().endswith(".png"):
                    if png_raises:
                        raise RuntimeError("Headless graphics context unavailable")
                    if create_png_bytes is not None:
                        Path(path).parent.mkdir(parents=True, exist_ok=True)
                        Path(path).write_bytes(create_png_bytes)
                else:
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                    Path(path).write_bytes(b"CAD_DATA")

            def _save_as3(path, version, options, export_data, adv_opts, errs, warns):
                saved_calls.append(("SaveAs3", path, options))
                if save_as3_mode == "raise":
                    raise AttributeError("SaveAs3 unsupported")
                if save_as3_mode == "false":
                    return False
                _write_target(path)
                return True

            def _save_as(path):
                saved_calls.append(("SaveAs", path, None))
                _write_target(path)
                return 0

            if save_as3_mode == "missing":
                doc.Extension.SaveAs3 = None
            else:
                doc.Extension.SaveAs3.side_effect = _save_as3
            doc.SaveAs.side_effect = _save_as
            return doc

        part_doc = _make_doc("Part1.SLDPRT", is_drawing=False)
        drw_doc = _make_doc("Drawing1.SLDDRW", is_drawing=True)

        def _new_doc(tpl_path, *_args):
            if str(tpl_path).lower().endswith(".drwdot"):
                return drw_doc
            return part_doc

        sw_app.NewDocument.side_effect = _new_doc
        return sw_app, part_doc, drw_doc, saved_calls

    def test_app_config_persists_all_headless_fields_and_legacy_defaults(self):
        import bp2sw.config as cfg_mod
        from bp2sw.config import SW_LAUNCH_POLICIES

        self.assertIn("attach_or_spawn", SW_LAUNCH_POLICIES)
        self.assertIn("spawn_dedicated", SW_LAUNCH_POLICIES)

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path):
                cfg = AppConfig(
                    sw_headless_mode=True,
                    sw_launch_policy="spawn_dedicated",
                    sw_hide_documents=False,
                    sw_suppress_dialogs=False,
                    sw_export_previews_in_headless=False,
                    sw_close_on_exit=True,
                )
                cfg.save()
                loaded = AppConfig.load()
                self.assertTrue(loaded.sw_headless_mode)
                self.assertEqual(loaded.sw_launch_policy, "spawn_dedicated")
                self.assertFalse(loaded.sw_hide_documents)
                self.assertFalse(loaded.sw_suppress_dialogs)
                self.assertFalse(loaded.sw_export_previews_in_headless)
                self.assertTrue(loaded.sw_close_on_exit)

                # Legacy config without headless keys loads safe backward-compatible defaults
                cfg_path.write_text(json.dumps({"ai_engine": "antigravity_cli"}), encoding="utf-8")
                legacy = AppConfig.load()
                self.assertFalse(legacy.sw_headless_mode)
                self.assertEqual(legacy.sw_launch_policy, "attach_or_spawn")
                self.assertTrue(legacy.sw_hide_documents)
                self.assertTrue(legacy.sw_suppress_dialogs)
                self.assertTrue(legacy.sw_export_previews_in_headless)
                self.assertFalse(legacy.sw_close_on_exit)

                # Invalid launch policy normalizes safely
                cfg_path.write_text(json.dumps({"sw_launch_policy": "invalid_policy"}), encoding="utf-8")
                sanitized = AppConfig.load()
                self.assertEqual(sanitized.sw_launch_policy, "attach_or_spawn")

    def test_connect_and_shutdown_modes_and_safety_invariants(self):
        import bp2sw.sw_engine as sw_mod

        # 1) Interactive mode: attaches to existing SW -> Visible=True, _owns_sw_process=False
        interactive_app = MagicMock()
        interactive_app.RevisionNumber = "33.0.0.5050"
        interactive_app.Visible = True
        eng1 = sw_mod.SolidWorksEngine(AppConfig(sw_headless_mode=False))
        with patch.object(sw_mod.pythoncom, "CoInitialize") as mock_coinit, \
             patch.object(sw_mod.pythoncom, "CoUninitialize") as mock_couninit, \
             patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
             patch.object(sw_mod.win32com.client, "GetObject", return_value=interactive_app):
            ok, msg = eng1.connect()
            self.assertTrue(ok)
            self.assertFalse(eng1.is_headless)
            self.assertFalse(eng1._owns_sw_process)
            self.assertTrue(interactive_app.Visible)
            self.assertNotIn("无头", msg)
            mock_coinit.assert_called_once()
            eng1.shutdown(close_owned_sw=True)
            interactive_app.ExitApp.assert_not_called()
            mock_couninit.assert_called_once()
            # Idempotent second shutdown does not double-CoUninitialize
            eng1.shutdown(close_owned_sw=True)
            mock_couninit.assert_called_once()

        # 2) Headless attach_or_spawn attaching to existing desktop SW:
        #    MUST NOT set Visible=False and MUST NEVER call ExitApp() even if sw_close_on_exit=True!
        user_desktop_app = MagicMock()
        user_desktop_app.RevisionNumber = "33.0.0.5050"
        user_desktop_app.Visible = True
        eng2 = sw_mod.SolidWorksEngine(
            AppConfig(
                sw_headless_mode=True,
                sw_launch_policy="attach_or_spawn",
                sw_close_on_exit=True,
            )
        )
        with patch.object(sw_mod.pythoncom, "CoInitialize"), \
             patch.object(sw_mod.pythoncom, "CoUninitialize"), \
             patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
             patch.object(sw_mod.win32com.client, "GetObject", return_value=user_desktop_app), \
             patch.object(sw_mod.win32com.client, "Dispatch") as mock_disp:
            ok, msg = eng2.connect()
            self.assertTrue(ok)
            self.assertTrue(eng2.is_headless)
            self.assertFalse(eng2._owns_sw_process)
            self.assertTrue(user_desktop_app.Visible)
            self.assertIn("[无头模式-静默文档]", msg)
            mock_disp.assert_not_called()
            eng2.shutdown(close_owned_sw=True)
            user_desktop_app.ExitApp.assert_not_called()

        # 3) Headless attach_or_spawn when no SW running -> spawns via Dispatch, Visible=False, owns process
        spawned_app = MagicMock()
        spawned_app.RevisionNumber = "34.0.0"
        eng3 = sw_mod.SolidWorksEngine(
            AppConfig(
                sw_headless_mode=True,
                sw_launch_policy="attach_or_spawn",
                sw_close_on_exit=True,
            )
        )
        with patch.object(sw_mod.pythoncom, "CoInitialize"), \
             patch.object(sw_mod.pythoncom, "CoUninitialize"), \
             patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
             patch.object(sw_mod.win32com.client, "GetObject", side_effect=RuntimeError("no sw")), \
             patch.object(sw_mod.win32com.client, "Dispatch", return_value=spawned_app):
            ok, msg = eng3.connect()
            self.assertTrue(ok)
            self.assertTrue(eng3._owns_sw_process)
            self.assertFalse(spawned_app.Visible)
            self.assertFalse(spawned_app.UserControl)
            self.assertEqual(spawned_app.FrameState, 1)
            self.assertIn("[无头模式-独立实例]", msg)
            eng3.shutdown()
            spawned_app.ExitApp.assert_called_once()

        # 4) Headless spawn_dedicated -> uses DispatchEx, Visible=False, UserControl=False, ExitApp on shutdown
        dedicated_app = MagicMock()
        dedicated_app.RevisionNumber = "33.0.0.5050"
        eng4 = sw_mod.SolidWorksEngine(
            AppConfig(
                sw_headless_mode=True,
                sw_launch_policy="spawn_dedicated",
                sw_close_on_exit=False,
            )
        )
        with patch.object(sw_mod.pythoncom, "CoInitialize"), \
             patch.object(sw_mod.pythoncom, "CoUninitialize"), \
             patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
             patch.object(sw_mod.win32com.client, "GetObject") as mock_get, \
             patch.object(sw_mod.win32com.client, "DispatchEx", return_value=dedicated_app) as mock_dispatchex:
            ok, msg = eng4.connect()
            self.assertTrue(ok)
            self.assertTrue(eng4._owns_sw_process)
            self.assertFalse(dedicated_app.Visible)
            self.assertFalse(dedicated_app.UserControl)
            self.assertEqual(dedicated_app.FrameState, 1)
            self.assertIn("[无头模式-独立实例]", msg)
            mock_get.assert_not_called()
            mock_dispatchex.assert_called()
            eng4.shutdown(close_owned_sw=True)
            dedicated_app.ExitApp.assert_called_once()

        # 5) Headless spawn_dedicated falls back cleanly from DispatchEx to Dispatch
        fallback_app = MagicMock()
        fallback_app.RevisionNumber = "33.0.0.5050"
        eng5 = sw_mod.SolidWorksEngine(
            AppConfig(sw_headless_mode=True, sw_launch_policy="spawn_dedicated")
        )
        with patch.object(sw_mod.pythoncom, "CoInitialize"), \
             patch.object(sw_mod.pythoncom, "CoUninitialize"), \
             patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
             patch.object(sw_mod.win32com.client, "DispatchEx", side_effect=RuntimeError("no dispatchex")), \
             patch.object(sw_mod.win32com.client, "Dispatch", return_value=fallback_app):
            ok, _msg = eng5.connect()
            self.assertTrue(ok)
            self.assertTrue(eng5._owns_sw_process)
            self.assertFalse(fallback_app.Visible)
            eng5.shutdown(close_owned_sw=False)
            fallback_app.ExitApp.assert_not_called()

    def test_headless_build_guard_restores_state_even_on_exception(self):
        import bp2sw.sw_engine as sw_mod

        fake_sw = MagicMock()
        fake_sw.GetUserPreferenceToggle.return_value = True
        fake_sw.CommandInProgress = False
        eng = sw_mod.SolidWorksEngine(
            AppConfig(
                sw_headless_mode=True,
                sw_hide_documents=True,
                sw_suppress_dialogs=True,
            )
        )
        eng.sw = fake_sw

        with self.assertRaises(RuntimeError):
            with eng._headless_build_guard([]):
                fake_sw.SetUserPreferenceToggle.assert_called_with(10, False)
                self.assertTrue(fake_sw.CommandInProgress)
                for doc_type in (1, 2, 3):
                    fake_sw.DocumentVisible.assert_any_call(False, doc_type)
                raise RuntimeError("simulated mid-build crash")

        # Restoration MUST happen in finally
        for doc_type in (1, 2, 3):
            fake_sw.DocumentVisible.assert_any_call(True, doc_type)
        fake_sw.SetUserPreferenceToggle.assert_called_with(10, True)
        self.assertFalse(fake_sw.CommandInProgress)

    def test_silent_saveas3_fallback_and_headless_preview_policies(self):
        import bp2sw.sw_engine as sw_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            part_tpl = root / "gb_part.prtdot"
            a3_tpl = root / "gb_a3.drwdot"
            a4_tpl = root / "gb_a4.drwdot"
            part_tpl.write_text("tpl", encoding="utf-8")
            a3_tpl.write_text("tpl", encoding="utf-8")
            a4_tpl.write_text("tpl", encoding="utf-8")
            spec = self._plate_spec()

            # A) Headless with SaveAs3 + previews skipped
            sw_a, _p_a, _d_a, calls_a = self._make_mock_part_and_drawing(save_as3_mode="ok")
            cfg_a = AppConfig(
                output_dir=str(root / "out_a"),
                part_template=str(part_tpl),
                drawing_a3_template=str(a3_tpl),
                drawing_a4_template=str(a4_tpl),
                export_sldprt=True,
                export_step=True,
                export_slddrw=True,
                export_pdf=True,
                export_dwg=True,
                sw_headless_mode=True,
                sw_suppress_dialogs=True,
                sw_export_previews_in_headless=False,
            )
            eng_a = sw_mod.SolidWorksEngine(cfg_a)
            eng_a.sw = sw_a
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
                out_a = eng_a.build_part_and_drawing(spec)
            self.assertEqual(out_a.preview_3d_path, "")
            self.assertEqual(out_a.preview_drw_path, "")
            self.assertTrue(any(m == "SaveAs3" and opt == 1 and p.endswith(".SLDPRT") for m, p, opt in calls_a))
            self.assertTrue(any(m == "SaveAs3" and opt == 1 and p.endswith(".STEP") for m, p, opt in calls_a))
            self.assertTrue(any(m == "SaveAs3" and opt == 1 and p.endswith(".SLDDRW") for m, p, opt in calls_a))
            self.assertTrue(any(m == "SaveAs3" and opt == 1 and p.endswith(".pdf") for m, p, opt in calls_a))
            self.assertTrue(any(m == "SaveAs3" and opt == 1 and p.endswith(".dwg") for m, p, opt in calls_a))
            self.assertFalse(any(p.endswith(".png") for _, p, _ in calls_a))

            # B) Headless with SaveAs3 raising -> falls back cleanly to SaveAs, and 0-byte PNG is non-fatal
            sw_b, _p_b, _d_b, calls_b = self._make_mock_part_and_drawing(
                create_png_bytes=b"",
                save_as3_mode="raise",
            )
            cfg_b = AppConfig(
                output_dir=str(root / "out_b"),
                part_template=str(part_tpl),
                drawing_a3_template=str(a3_tpl),
                drawing_a4_template=str(a4_tpl),
                export_sldprt=True,
                export_slddrw=True,
                export_pdf=False,
                sw_headless_mode=True,
                sw_suppress_dialogs=True,
                sw_export_previews_in_headless=True,
            )
            eng_b = sw_mod.SolidWorksEngine(cfg_b)
            eng_b.sw = sw_b
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
                out_b = eng_b.build_part_and_drawing(spec)
            self.assertTrue(any(m == "SaveAs" and p.endswith(".SLDPRT") for m, p, _ in calls_b))
            self.assertEqual(out_b.preview_3d_path, "")
            self.assertEqual(out_b.preview_drw_path, "")
            self.assertTrue(any("0 字节" in line or "警告" in line for line in out_b.log_lines))

            # C) Headless with PNG save exception -> non-fatal warning, CAD build still succeeds
            sw_c, _p_c, _d_c, _calls_c = self._make_mock_part_and_drawing(
                png_raises=True,
                save_as3_mode="ok",
            )
            cfg_c = AppConfig(
                output_dir=str(root / "out_c"),
                part_template=str(part_tpl),
                drawing_a3_template=str(a3_tpl),
                drawing_a4_template=str(a4_tpl),
                export_sldprt=True,
                export_slddrw=False,
                export_pdf=False,
                sw_headless_mode=True,
                sw_export_previews_in_headless=True,
            )
            eng_c = sw_mod.SolidWorksEngine(cfg_c)
            eng_c.sw = sw_c
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
                out_c = eng_c.build_part_and_drawing(spec)
            self.assertTrue(out_c.part_path.endswith(".SLDPRT"))
            self.assertEqual(out_c.preview_3d_path, "")
            self.assertTrue(any("警告" in line for line in out_c.log_lines))

    def test_open_document_in_ui_restores_visibility_before_opendoc6(self):
        import bp2sw.sw_engine as sw_mod

        fake_sw = MagicMock()
        fake_sw.RevisionNumber = "33.0.0.5050"
        fake_sw.Visible = False
        fake_sw.UserControl = False
        fake_doc = MagicMock()
        fake_doc.GetTitle = "Part1.SLDPRT"

        events = []
        fake_sw.DocumentVisible.side_effect = lambda vis, dt: events.append(("DocumentVisible", vis, dt))

        def _open_doc6(path, dt, *_args):
            events.append(("OpenDoc6", fake_sw.Visible, fake_sw.UserControl, dt))
            return fake_doc

        fake_sw.OpenDoc6.side_effect = _open_doc6

        eng = sw_mod.SolidWorksEngine(AppConfig(sw_headless_mode=True))
        eng.sw = fake_sw
        with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
            eng.open_document_in_ui(r"C:\parts\demo.SLDDRW")

        self.assertTrue(fake_sw.Visible)
        self.assertTrue(fake_sw.UserControl)
        self.assertEqual(events[0], ("DocumentVisible", True, 3))
        self.assertEqual(events[1], ("OpenDoc6", True, True, 3))
        fake_sw.ActivateDoc3.assert_called_once()

    def test_connect_reconnect_and_mode_switch_preserve_ownership_and_prevent_leaks(self):
        import bp2sw.sw_engine as sw_mod

        # (a) Repeated connect() in spawn_dedicated reuses live owned instance without second DispatchEx
        ded_app = MagicMock()
        ded_app.RevisionNumber = "33.0.0.5050"
        eng_a = sw_mod.SolidWorksEngine(
            AppConfig(sw_headless_mode=True, sw_launch_policy="spawn_dedicated", sw_close_on_exit=True)
        )
        with patch.object(sw_mod.pythoncom, "CoInitialize"), \
             patch.object(sw_mod.pythoncom, "CoUninitialize"), \
             patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
             patch.object(sw_mod.win32com.client, "DispatchEx", return_value=ded_app) as mock_dispatchex:
            ok1, msg1 = eng_a.connect()
            ok2, msg2 = eng_a.connect()
            self.assertTrue(ok1 and ok2)
            self.assertEqual(mock_dispatchex.call_count, 1)
            self.assertTrue(eng_a._owns_sw_process)
            self.assertIn("[无头模式-独立实例]", msg1)
            self.assertIn("[无头模式-独立实例]", msg2)
            eng_a.shutdown()
            ded_app.ExitApp.assert_called_once()

        # (b) Repeated connect() after self-spawn in attach_or_spawn preserves _owns_sw_process=True
        self_spawned = MagicMock()
        self_spawned.RevisionNumber = "34.0.0"
        eng_b = sw_mod.SolidWorksEngine(
            AppConfig(sw_headless_mode=True, sw_launch_policy="attach_or_spawn", sw_close_on_exit=True)
        )
        with patch.object(sw_mod.pythoncom, "CoInitialize"), \
             patch.object(sw_mod.pythoncom, "CoUninitialize"), \
             patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
             patch.object(sw_mod.win32com.client, "GetObject", side_effect=RuntimeError("not running")) as mock_get, \
             patch.object(sw_mod.win32com.client, "Dispatch", return_value=self_spawned) as mock_disp:
            ok1, _ = eng_b.connect()
            self.assertTrue(ok1)
            self.assertTrue(eng_b._owns_sw_process)
            # Now simulate ROT returning the same app on GetObject during a subsequent reconnect
            mock_get.side_effect = None
            mock_get.return_value = self_spawned
            ok2, msg2 = eng_b.connect()
            self.assertTrue(ok2)
            self.assertTrue(eng_b._owns_sw_process)
            self.assertIn("[无头模式-独立实例]", msg2)
            self.assertEqual(mock_disp.call_count, 1)
            eng_b.shutdown()
            self_spawned.ExitApp.assert_called_once()

        # (c) Switching owned headless -> interactive reveals owned app (no hidden orphan)
        owned_app = MagicMock()
        owned_app.RevisionNumber = "33.0.0.5050"
        eng_c = sw_mod.SolidWorksEngine(
            AppConfig(sw_headless_mode=True, sw_launch_policy="spawn_dedicated", sw_close_on_exit=True)
        )
        with patch.object(sw_mod.pythoncom, "CoInitialize"), \
             patch.object(sw_mod.pythoncom, "CoUninitialize"), \
             patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
             patch.object(sw_mod.win32com.client, "DispatchEx", return_value=owned_app), \
             patch.object(sw_mod.win32com.client, "GetObject") as mock_get_c:
            ok1, _ = eng_c.connect()
            self.assertTrue(ok1)
            self.assertFalse(owned_app.Visible)
            eng_c.cfg = AppConfig(sw_headless_mode=False, sw_close_on_exit=True)
            ok2, msg2 = eng_c.connect()
            self.assertTrue(ok2)
            self.assertIs(eng_c.sw, owned_app)
            self.assertTrue(owned_app.Visible)
            self.assertTrue(owned_app.UserControl)
            self.assertTrue(eng_c._owns_sw_process)
            self.assertNotIn("无头", msg2)
            mock_get_c.assert_not_called()
            eng_c.shutdown()
            owned_app.ExitApp.assert_called_once()

        # (d) Partial spawn failure exits broken spawned instance before trying next ProgID
        broken_app = MagicMock()
        type(broken_app).RevisionNumber = property(lambda _self: (_ for _ in ()).throw(RuntimeError("COM init broken")))
        good_app = MagicMock()
        good_app.RevisionNumber = "34.0.0"

        def _dispatchex_side(pid):
            if pid == "SldWorks.Application":
                return broken_app
            if pid == "SldWorks.Application.34":
                return good_app
            raise RuntimeError("unused")

        eng_d = sw_mod.SolidWorksEngine(AppConfig(sw_headless_mode=True, sw_launch_policy="spawn_dedicated"))
        with patch.object(sw_mod.pythoncom, "CoInitialize"), \
             patch.object(sw_mod.pythoncom, "CoUninitialize"), \
             patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
             patch.object(sw_mod.win32com.client, "DispatchEx", side_effect=_dispatchex_side):
            ok, _ = eng_d.connect()
            self.assertTrue(ok)
            self.assertIs(eng_d.sw, good_app)
            broken_app.ExitApp.assert_called_once()
            eng_d.shutdown(close_owned_sw=True)
            good_app.ExitApp.assert_called_once()

    def test_save_doc_silent_raises_on_required_failure_and_rejects_stale_headless_png(self):
        import bp2sw.sw_engine as sw_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            part_tpl = root / "gb_part.prtdot"
            a3_tpl = root / "gb_a3.drwdot"
            a4_tpl = root / "gb_a4.drwdot"
            part_tpl.write_text("tpl", encoding="utf-8")
            a3_tpl.write_text("tpl", encoding="utf-8")
            a4_tpl.write_text("tpl", encoding="utf-8")
            spec = self._plate_spec("FAILSAVE-01", "保存失败测试")

            # 1) Both SaveAs3 (False) and SaveAs (non-zero error code 2) fail -> raises RuntimeError
            sw_fail, part_fail, _drw_fail, _calls = self._make_mock_part_and_drawing(save_as3_mode="false")
            part_fail.SaveAs.side_effect = lambda _path: 2  # non-zero swFileSaveError_e
            cfg_fail = AppConfig(
                output_dir=str(root / "out_fail"),
                part_template=str(part_tpl),
                drawing_a3_template=str(a3_tpl),
                drawing_a4_template=str(a4_tpl),
                export_sldprt=True,
                export_step=True,
                export_slddrw=False,
                export_pdf=False,
                sw_headless_mode=True,
                sw_suppress_dialogs=True,
                sw_export_previews_in_headless=False,
            )
            eng_fail = sw_mod.SolidWorksEngine(cfg_fail)
            eng_fail.sw = sw_fail
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
                with self.assertRaises(RuntimeError) as ctx:
                    eng_fail.build_part_and_drawing(spec)
            self.assertIn("保存文件失败", str(ctx.exception))

            # 2) Failed headless PNG save over an existing stale PNG on disk MUST return "" (not reuse stale PNG)
            out_stale = root / "out_stale"
            prev_dir = out_stale / "_previews"
            prev_dir.mkdir(parents=True, exist_ok=True)
            stale_png = prev_dir / "FAILSAVE-01_保存失败测试_3d.png"
            stale_png.write_bytes(b"\x89PNG\r\n\x1a\nOLD_STALE_BYTES")

            sw_stale, part_stale, _drw_stale, _calls_stale = self._make_mock_part_and_drawing(save_as3_mode="ok")

            def _save_as3_fail_png(path, version, options, export_data, adv_opts, errs, warns):
                if str(path).lower().endswith(".png"):
                    return False
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_bytes(b"CAD_DATA")
                return True

            def _save_as_fail_png(path):
                if str(path).lower().endswith(".png"):
                    return 1  # failed
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_bytes(b"CAD_DATA")
                return 0

            part_stale.Extension.SaveAs3.side_effect = _save_as3_fail_png
            part_stale.SaveAs.side_effect = _save_as_fail_png

            cfg_stale = AppConfig(
                output_dir=str(out_stale),
                part_template=str(part_tpl),
                drawing_a3_template=str(a3_tpl),
                drawing_a4_template=str(a4_tpl),
                export_sldprt=True,
                export_slddrw=False,
                export_pdf=False,
                sw_headless_mode=True,
                sw_suppress_dialogs=True,
                sw_export_previews_in_headless=True,
            )
            eng_stale = sw_mod.SolidWorksEngine(cfg_stale)
            eng_stale.sw = sw_stale
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
                out = eng_stale.build_part_and_drawing(spec)
            self.assertTrue(out.part_path.endswith(".SLDPRT"))
            self.assertEqual(out.preview_3d_path, "")
            self.assertFalse(stale_png.exists())


class TestHeadlessRunnerAndCLI(unittest.TestCase):
    def _plate_spec(self, dno: str = "SAAS-01", name: str = "法兰底板") -> BlueprintSpec:
        return BlueprintSpec(
            drawing_number=dno,
            part_name=name,
            material="Q235-A",
            category="plate_with_holes",
            recommended_sheet_size="A4",
            recommended_scale="1:1",
            plate=PlateSpec(length_mm=150.0, width_mm=90.0, thickness_mm=12.0),
        )

    def test_headless_runner_zero_pyside6_import_in_fresh_subprocess(self):
        import subprocess

        code = (
            "import sys; "
            "import bp2sw.headless_runner as hr; "
            "assert 'PySide6' not in sys.modules, 'PySide6 leaked on import'; "
            "rc = hr.run_headless_cli(['--headless', '--help']); "
            "assert rc == 0, f'expected 0 got {rc}'; "
            "assert 'PySide6' not in sys.modules, 'PySide6 leaked after --help'; "
            "print('ZERO_QT_OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("ZERO_QT_OK", proc.stdout)

    def test_headless_cli_cp1252_and_none_stdio_resilience(self):
        import io
        import subprocess
        from bp2sw.headless_runner import HeadlessCADRunner, run_headless_cli
        from bp2sw.sw_engine import BuildOutput

        # 1) --help under strict cp1252 stdout/stderr streams
        raw_out = io.BytesIO()
        raw_err = io.BytesIO()
        cp_out = io.TextIOWrapper(raw_out, encoding="cp1252", errors="strict")
        cp_err = io.TextIOWrapper(raw_err, encoding="cp1252", errors="strict")
        with patch("sys.stdout", cp_out), patch("sys.stderr", cp_err):
            rc_help = run_headless_cli(["--help"])
        cp_out.flush()
        cp_err.flush()
        self.assertEqual(rc_help, 0)
        self.assertIn("usage: bp2sw --headless", raw_out.getvalue().decode("cp1252"))

        # 2) --help under None stdio streams (PyInstaller console=False)
        with patch("sys.stdout", None), patch("sys.stderr", None):
            self.assertEqual(run_headless_cli(["--headless", "--help"]), 0)

        # 3) Invalid flag under strict cp1252 stderr
        raw_bad_err = io.BytesIO()
        cp_bad_err = io.TextIOWrapper(raw_bad_err, encoding="cp1252", errors="strict")
        with patch("sys.stderr", cp_bad_err):
            rc_unknown = run_headless_cli(["--headless", "--definitely-unknown-flag"])
        cp_bad_err.flush()
        self.assertEqual(rc_unknown, 1)
        self.assertIn("usage: bp2sw --headless", raw_bad_err.getvalue().decode("cp1252"))

        # 4) Chinese JSON response & Chinese progress logs under strict cp1252 streams
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec_file = root / "cn_part.json"
            spec_file.write_text(
                self._plate_spec("CN-01", "中文底板部件").model_dump_json(),
                encoding="utf-8",
            )

            class ChineseStubEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    self.connected_version = "33.0.0.5050"

                def connect(self):
                    return True, "已连接 SolidWorks 2025 [无头模式-独立实例]"

                def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                    if log_cb:
                        log_cb("正在生成中文工程图与模型")
                    return BuildOutput(
                        part_path=str(root / "CN-01_中文底板部件.SLDPRT"),
                        drawing_path="",
                        pdf_path="",
                        preview_3d_path="",
                        preview_drw_path="",
                        calculated_mass_kg=1.5,
                        features=["板主体(Extrusion)"],
                        log_lines=["完成中文建模"],
                    )

                def shutdown(self):
                    pass

            runner = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out")),
                engine_factory=ChineseStubEngine,
            )
            raw_json_out = io.BytesIO()
            raw_prog_err = io.BytesIO()
            cp_json_out = io.TextIOWrapper(raw_json_out, encoding="cp1252", errors="strict")
            cp_prog_err = io.TextIOWrapper(raw_prog_err, encoding="cp1252", errors="strict")
            with patch("sys.stdout", cp_json_out), patch("sys.stderr", cp_prog_err):
                rc_spec = run_headless_cli(["--headless", "--spec", str(spec_file)], runner=runner)
            cp_json_out.flush()
            cp_prog_err.flush()
            self.assertEqual(rc_spec, 0)
            parsed = json.loads(raw_json_out.getvalue().decode("cp1252"))
            self.assertEqual(parsed["status"], "ok")
            self.assertEqual(parsed["results"][0]["part_name"], "中文底板部件")
            self.assertIn("[bp2sw-headless]", raw_prog_err.getvalue().decode("cp1252"))

        # 5) Fresh subprocess simulating English Windows CI (PYTHONUTF8=0, PYTHONIOENCODING=cp1252)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "0"
        env["PYTHONIOENCODING"] = "cp1252"
        proc_cp = subprocess.run(
            [sys.executable, "main.py", "--headless", "--help"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="cp1252",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc_cp.returncode, 0, msg=proc_cp.stderr + proc_cp.stdout)
        self.assertIn("usage: bp2sw --headless", proc_cp.stdout)
        self.assertNotIn("UnicodeEncodeError", proc_cp.stderr)

    def test_health_check_connected_and_disconnected_always_shuts_down(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest

        shutdown_calls = []

        class OkEngine:
            def __init__(self, cfg):
                self.cfg = cfg
                self.connected_version = "33.0.0.5050"

            def connect(self):
                return True, "已连接 SolidWorks 2025 (v33.0.0.5050) [无头模式-独立实例]"

            def shutdown(self, close_owned_sw=None):
                shutdown_calls.append(("ok", close_owned_sw))

        class FailEngine:
            def __init__(self, cfg):
                self.cfg = cfg
                self.connected_version = ""

            def connect(self):
                return False, "无法连接 SolidWorks"

            def shutdown(self, close_owned_sw=None):
                shutdown_calls.append(("fail", close_owned_sw))

        runner_ok = HeadlessCADRunner(base_cfg=AppConfig(), engine_factory=OkEngine)
        resp_ok = runner_ok.run_job(HeadlessJobRequest(mode="health_check"))
        self.assertEqual(resp_ok.status, "ok")
        self.assertTrue(resp_ok.sw_connected)
        self.assertEqual(resp_ok.sw_version, "33.0.0.5050")
        self.assertTrue(resp_ok.sw_headless)
        self.assertEqual(len(shutdown_calls), 1)

        runner_fail = HeadlessCADRunner(base_cfg=AppConfig(), engine_factory=FailEngine)
        resp_fail = runner_fail.run_job(HeadlessJobRequest(mode="health_check"))
        self.assertEqual(resp_fail.status, "failed")
        self.assertFalse(resp_fail.sw_connected)
        self.assertIn("无法连接 SolidWorks", resp_fail.error)
        self.assertEqual(len(shutdown_calls), 2)

    def test_build_from_spec_inline_and_file_with_overrides_and_non_mutation(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest
        from bp2sw.sw_engine import BuildOutput

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec_file = root / "part_a.json"
            spec_file.write_text(self._plate_spec("F-01", "文件板").model_dump_json(indent=2), encoding="utf-8")
            base_cfg = AppConfig(output_dir=str(root / "base_out"), export_step=False, sw_headless_mode=False)
            seen_cfgs = []
            shutdown_count = 0

            class StubEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    seen_cfgs.append(cfg)
                    self.connected_version = "34.0.0"

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                    if log_cb:
                        log_cb(f"building {spec.drawing_number}")
                    return BuildOutput(
                        part_path=str(Path(self.cfg.output_dir) / f"{spec.drawing_number}.SLDPRT"),
                        step_path=str(Path(self.cfg.output_dir) / f"{spec.drawing_number}.STEP") if self.cfg.export_step else "",
                        drawing_path="",
                        pdf_path="",
                        dwg_path="",
                        preview_3d_path="",
                        preview_drw_path="",
                        calculated_mass_kg=1.25,
                        features=["板主体(Extrusion)"],
                        log_lines=[f"built {spec.drawing_number}"],
                    )

                def shutdown(self):
                    nonlocal shutdown_count
                    shutdown_count += 1

            runner = HeadlessCADRunner(base_cfg=base_cfg, engine_factory=StubEngine)
            req = HeadlessJobRequest(
                mode="build_from_spec",
                spec_inline=self._plate_spec("INL-01", "内联板"),
                input_files=[str(spec_file)],
                output_dir=str(root / "job_out"),
                export_step=True,
                sw_launch_policy="spawn_dedicated",
                sw_close_on_exit=True,
            )
            resp = runner.run_job(req)

            self.assertEqual(resp.status, "ok")
            self.assertEqual(resp.total, 2)
            self.assertEqual(resp.succeeded, 2)
            self.assertEqual(resp.failed, 0)
            self.assertEqual(shutdown_count, 1)
            self.assertTrue(seen_cfgs[0].export_step)
            self.assertEqual(seen_cfgs[0].sw_launch_policy, "spawn_dedicated")
            self.assertTrue(seen_cfgs[0].sw_close_on_exit)
            # base_cfg must never be mutated
            self.assertFalse(base_cfg.export_step)
            self.assertFalse(base_cfg.sw_headless_mode)
            # Resolved spec_json persisted
            self.assertTrue(resp.results[0].artifacts.spec_json)
            self.assertTrue(Path(resp.results[0].artifacts.spec_json).is_file())
            self.assertTrue(resp.results[1].artifacts.step.endswith(".STEP"))

    def test_batch_specs_partial_failure_continues_and_shuts_down_once(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest
        from bp2sw.sw_engine import BuildOutput

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            specs_dir = root / "specs"
            specs_dir.mkdir()
            (specs_dir / "01_ok.json").write_text(self._plate_spec("OK-01", "正常件").model_dump_json(), encoding="utf-8")
            (specs_dir / "02_boom.json").write_text(self._plate_spec("BOOM-02", "失败件").model_dump_json(), encoding="utf-8")

            shutdown_calls = []

            class PartialEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    self.connected_version = "33.0.0"

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                    if spec.drawing_number == "BOOM-02":
                        raise RuntimeError("zero mass solid")
                    return BuildOutput(
                        part_path="ok.SLDPRT",
                        drawing_path="",
                        pdf_path="",
                        preview_3d_path="",
                        preview_drw_path="",
                        calculated_mass_kg=0.9,
                        features=["板主体(Extrusion)"],
                        log_lines=["done"],
                    )

                def shutdown(self):
                    shutdown_calls.append(1)

            runner = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out")),
                engine_factory=PartialEngine,
            )
            resp = runner.run_job(HeadlessJobRequest(mode="batch_specs", input_files=[str(specs_dir)]))
            self.assertEqual(resp.status, "partial")
            self.assertEqual(resp.total, 2)
            self.assertEqual(resp.succeeded, 1)
            self.assertEqual(resp.failed, 1)
            self.assertEqual(len(shutdown_calls), 1)
            self.assertEqual(resp.results[0].status, "ok")
            self.assertEqual(resp.results[1].status, "failed")
            self.assertIn("zero mass solid", resp.results[1].error)

    def test_full_pipeline_with_mocked_agent_script_repair_and_qa(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest
        from bp2sw.schemas import CustomScriptResponse
        from bp2sw.sw_engine import BuildOutput

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "bp01.png"
            drw_png = root / "bp01_drw.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\norig")
            drw_png.write_bytes(b"\x89PNG\r\n\x1a\ndrw")

            custom_spec = BlueprintSpec(
                drawing_number="C-99",
                part_name="异形支架",
                material="Q235-A",
                category="custom_script",
                custom_geometry_summary="L-bracket",
            )
            agent_calls = []

            class FakeAgent:
                def analyze_blueprint(self, image_path, **kwargs):
                    agent_calls.append("analyze")
                    return custom_spec, 90

                def generate_custom_sw_script(self, spec, previous_error="", **kwargs):
                    if previous_error:
                        agent_calls.append("repair")
                        return CustomScriptResponse(explanation="fixed", python_code="GOOD_SCRIPT")
                    agent_calls.append("script")
                    return CustomScriptResponse(explanation="v1", python_code="BAD_SCRIPT")

                def qa_compare_drawing(self, orig_image_path, orig_rotation_deg, generated_drw_png_path, spec=None, **kwargs):
                    agent_calls.append("qa")
                    return QAReport(passed=True, score=94, summary="尺寸一致", issues=[])

            shutdown_calls = []

            class RepairEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    self.connected_version = "33.0.0"

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                    if custom_script == "BAD_SCRIPT":
                        raise RuntimeError("sketch unclosed")
                    return BuildOutput(
                        part_path=str(root / "C-99.SLDPRT"),
                        drawing_path=str(root / "C-99.SLDDRW"),
                        pdf_path=str(root / "C-99.pdf"),
                        preview_3d_path="",
                        preview_drw_path=str(drw_png),
                        calculated_mass_kg=2.1,
                        features=["Extrusion1(Extrusion)"],
                        log_lines=["repaired ok"],
                    )

                def shutdown(self):
                    shutdown_calls.append(1)

            runner = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out"), auto_repair_script_retries=2),
                engine_factory=RepairEngine,
                agent_factory=lambda _cfg: FakeAgent(),
            )
            resp = runner.run_job(
                HeadlessJobRequest(mode="full_pipeline", input_files=[str(img)], run_qa=True)
            )
            self.assertEqual(resp.status, "ok")
            self.assertEqual(agent_calls, ["analyze", "script", "repair", "qa"])
            self.assertEqual(resp.results[0].qa_passed, True)
            self.assertEqual(resp.results[0].qa_score, 94)
            self.assertEqual(len(shutdown_calls), 1)

    def test_run_headless_cli_exit_codes_job_stdin_and_result_json(self):
        import io
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest, run_headless_cli
        from bp2sw.sw_engine import BuildOutput

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s_ok = root / "ok.json"
            s_bad = root / "bad.json"
            s_ok.write_text(self._plate_spec("CLI-1", "件1").model_dump_json(), encoding="utf-8")
            s_bad.write_text(self._plate_spec("CLI-BAD", "件2").model_dump_json(), encoding="utf-8")

            class CliEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    self.connected_version = "34.0.0"

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                    if spec.drawing_number == "CLI-BAD":
                        raise RuntimeError("boom")
                    return BuildOutput(
                        part_path="p.SLDPRT",
                        drawing_path="",
                        pdf_path="",
                        preview_3d_path="",
                        preview_drw_path="",
                        calculated_mass_kg=0.5,
                        features=[],
                        log_lines=[],
                    )

                def shutdown(self):
                    pass

            runner = HeadlessCADRunner(base_cfg=AppConfig(output_dir=str(root / "out")), engine_factory=CliEngine)

            # 1) --health -> exit 0
            out_buf = io.StringIO()
            with patch("sys.stdout", out_buf):
                rc_h = run_headless_cli(["--headless", "--health"], runner=runner)
            self.assertEqual(rc_h, 0)
            self.assertEqual(json.loads(out_buf.getvalue())["status"], "ok")

            # 2) --spec + --result-json -> exit 0
            res_json = root / "res_ok.json"
            with patch("sys.stdout", io.StringIO()):
                rc_ok = run_headless_cli(
                    ["--headless", "--spec", str(s_ok), "--step", "--no-previews", "--spawn-isolated", "--close-sw", "--result-json", str(res_json)],
                    runner=runner,
                )
            self.assertEqual(rc_ok, 0)
            self.assertTrue(res_json.is_file())
            parsed_ok = json.loads(res_json.read_text(encoding="utf-8"))
            self.assertEqual(parsed_ok["status"], "ok")
            self.assertEqual(parsed_ok["succeeded"], 1)

            # 3) --batch-specs with 1 ok + 1 bad -> partial exit 2
            batch_dir = root / "batch"
            batch_dir.mkdir()
            (batch_dir / "a.json").write_text(s_ok.read_text(encoding="utf-8"), encoding="utf-8")
            (batch_dir / "b.json").write_text(s_bad.read_text(encoding="utf-8"), encoding="utf-8")
            with patch("sys.stdout", io.StringIO()):
                rc_part = run_headless_cli(["--headless", "--batch-specs", str(batch_dir)], runner=runner)
            self.assertEqual(rc_part, 2)

            # 4) --job - (stdin) -> exit 0
            job_payload = HeadlessJobRequest(mode="build_from_spec", input_files=[str(s_ok)]).model_dump_json()
            out_stdin = io.StringIO()
            with patch("sys.stdin", io.StringIO(job_payload)), patch("sys.stdout", out_stdin):
                rc_stdin = run_headless_cli(["--headless", "--job", "-"], runner=runner)
            self.assertEqual(rc_stdin, 0)
            self.assertEqual(json.loads(out_stdin.getvalue())["status"], "ok")

            # 5) Missing mode -> bad CLI input exit 1
            with patch("sys.stderr", io.StringIO()):
                rc_bad = run_headless_cli(["--headless"], runner=runner)
            self.assertEqual(rc_bad, 1)

    def test_build_job_config_isolates_parts_and_drawings_dirs_and_ignores_blank_output_dir(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_cfg = AppConfig(
                output_dir=str(root / "desktop_out"),
                parts_output_dir=str(root / "custom_desktop_parts"),
                drawings_output_dir=str(root / "custom_desktop_drawings"),
                use_type_subfolders=True,
            )
            runner = HeadlessCADRunner(base_cfg=base_cfg)

            job_out = root / "saas_job_001"
            cfg_override = runner._build_job_config(
                HeadlessJobRequest(mode="build_from_spec", output_dir=f"  {job_out}  ")
            )
            self.assertEqual(cfg_override.output_dir, str(job_out))
            self.assertEqual(cfg_override.parts_output_dir, "")
            self.assertEqual(cfg_override.drawings_output_dir, "")
            self.assertEqual(cfg_override.resolve_parts_dir(), job_out / "01_零件_Parts")
            self.assertEqual(cfg_override.resolve_drawings_dir(), job_out / "03_工程图_Drawings")
            # base_cfg remains completely unmutated
            self.assertEqual(base_cfg.parts_output_dir, str(root / "custom_desktop_parts"))
            self.assertEqual(base_cfg.drawings_output_dir, str(root / "custom_desktop_drawings"))

            # Whitespace/empty output_dir does not clobber base_cfg.output_dir
            cfg_blank = runner._build_job_config(
                HeadlessJobRequest(mode="build_from_spec", output_dir="   ")
            )
            self.assertEqual(cfg_blank.output_dir, str(root / "desktop_out"))
            self.assertEqual(cfg_blank.parts_output_dir, str(root / "custom_desktop_parts"))

    def test_connect_and_agent_factory_exceptions_return_structured_json_and_shutdown(self):
        import io
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest, run_headless_cli

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec_file = root / "p1.json"
            spec_file.write_text(self._plate_spec("ERR-01", "异常测试").model_dump_json(), encoding="utf-8")
            img_file = root / "bp1.png"
            img_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")

            shutdown_calls = []

            class ExplodingConnectEngine:
                def __init__(self, cfg):
                    self.cfg = cfg

                def connect(self):
                    raise RuntimeError("CoInitialize COM failure 0x80010106")

                def shutdown(self):
                    shutdown_calls.append(1)

            # 1) build_from_spec connect() exception -> valid JSON, --result-json written, exit 1, shutdown called
            runner_spec = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out")),
                engine_factory=ExplodingConnectEngine,
            )
            res_path = root / "err_result.json"
            out_buf = io.StringIO()
            with patch("sys.stdout", out_buf), patch("sys.stderr", io.StringIO()):
                rc = run_headless_cli(
                    ["--headless", "--spec", str(spec_file), "--result-json", str(res_path)],
                    runner=runner_spec,
                )
            self.assertEqual(rc, 1)
            self.assertTrue(res_path.is_file())
            parsed = json.loads(out_buf.getvalue())
            self.assertEqual(parsed["status"], "failed")
            self.assertFalse(parsed["sw_connected"])
            self.assertIn("CoInitialize COM failure", parsed["error"])
            self.assertEqual(len(shutdown_calls), 1)
            self.assertEqual(json.loads(res_path.read_text(encoding="utf-8"))["status"], "failed")

            # 2) full_pipeline connect() exception -> structured response + shutdown called
            runner_pipe = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out")),
                engine_factory=ExplodingConnectEngine,
                agent_factory=lambda _cfg: MagicMock(),
            )
            resp_pipe = runner_pipe.run_job(
                HeadlessJobRequest(mode="full_pipeline", input_files=[str(img_file)])
            )
            self.assertEqual(resp_pipe.status, "failed")
            self.assertFalse(resp_pipe.sw_connected)
            self.assertIn("CoInitialize COM failure", resp_pipe.error)
            self.assertEqual(len(shutdown_calls), 2)

            # 3) _default_agent_factory rejects antigravity_bridge cleanly in full_pipeline
            runner_bridge = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out"), ai_engine="antigravity_bridge"),
                engine_factory=ExplodingConnectEngine,
            )
            resp_bridge = runner_bridge.run_job(
                HeadlessJobRequest(mode="full_pipeline", input_files=[str(img_file)])
            )
            self.assertEqual(resp_bridge.status, "failed")
            self.assertIn("antigravity_bridge", resp_bridge.error)
            # Engine was not even constructed/connected before agent factory rejected bridge mode
            self.assertEqual(len(shutdown_calls), 2)

    def test_headless_runner_passes_vector_summary_and_uses_atomic_writes_without_qt(self):
        import io
        from bp2sw.cad_ingest import IngestResult
        from bp2sw.headless_runner import HeadlessCADRunner, run_headless_cli
        from bp2sw.schemas import CustomScriptResponse
        from bp2sw.sw_engine import BuildOutput

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            dxf_file = root / "part_profile.dxf"
            dxf_file.write_text("0\nEOF\n", encoding="utf-8")
            render_png = root / "render.png"
            render_png.write_bytes(b"\x89PNG\r\n\x1a\nfake")

            custom_spec = BlueprintSpec(
                drawing_number="HZ-VEC-01",
                part_name="Cam",
                material="45#",
                category="custom_script",
            )
            seen_summaries = []

            class FakeVectorAgent:
                def analyze_blueprint(self, image_path, **kwargs):
                    return custom_spec, 0

                def generate_custom_sw_script(self, spec, previous_error="", vector_summary="", **kwargs):
                    seen_summaries.append(("repair" if previous_error else "initial", vector_summary))
                    return CustomScriptResponse(
                        explanation="ok",
                        python_code="GOOD" if previous_error else "BAD",
                    )

            class FakeOneShotFailEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    self.connected_version = "34.0.0"

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, spec, custom_script="", **kwargs):
                    if custom_script == "BAD":
                        raise RuntimeError("boom")
                    p3d = out_dir / "HZ-VEC-01.SLDPRT"
                    p3d.parent.mkdir(parents=True, exist_ok=True)
                    p3d.write_bytes(b"prt")
                    return BuildOutput(
                        part_path=str(p3d),
                        drawing_path="",
                        pdf_path="",
                        preview_3d_path="",
                        preview_drw_path="",
                        calculated_mass_kg=1.23,
                        features=["Cam"],
                        log_lines=["done"],
                    )

                def shutdown(self):
                    pass

            fake_ingest = IngestResult(
                source_path=str(dxf_file),
                source_kind="dxf",
                render_png_path=str(render_png),
                dxf_path=str(dxf_file),
                vector_summary="4 splines, 2 arcs",
            )
            runner = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(out_dir), auto_repair_script_retries=1),
                engine_factory=FakeOneShotFailEngine,
                agent_factory=lambda _cfg: FakeVectorAgent(),
            )
            res_path = root / "result_atomic.json"
            with patch("bp2sw.headless_runner.ingest_source_file", return_value=fake_ingest), \
                 patch("sys.stdout", io.StringIO()), \
                 patch("sys.stderr", io.StringIO()):
                rc = run_headless_cli(
                    [
                        "--headless",
                        "--blueprint",
                        str(dxf_file),
                        "--out",
                        str(out_dir),
                        "--result-json",
                        str(res_path),
                    ],
                    runner=runner,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(
                seen_summaries,
                [("initial", "4 splines, 2 arcs"), ("repair", "4 splines, 2 arcs")],
            )
            spec_files = list((out_dir / "_specs").glob("*.json"))
            self.assertEqual(len(spec_files), 1)
            self.assertTrue(res_path.is_file())
            self.assertEqual(list((out_dir / "_specs").glob("*.tmp")), [])
            self.assertEqual(list(root.glob("*.tmp")), [])

            # Confirm headless_runner module imports zero PySide6 in a fresh subprocess
            import subprocess
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; import bp2sw.headless_runner; assert not any(m.startswith('PySide6') for m in sys.modules)",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)


class TestHeadlessGUIAndWorker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_settings_dialog_headless_controls_persist(self):
        import bp2sw.config as cfg_mod
        from bp2sw.gui.settings_dialog import SettingsDialog

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path):
                cfg = AppConfig(export_sldprt=True)
                dlg = SettingsDialog(cfg)
                try:
                    self.assertFalse(dlg.chk_sw_headless.isChecked())
                    self.assertTrue(dlg.chk_sw_hide_docs.isChecked())
                    self.assertTrue(dlg.chk_sw_headless_previews.isChecked())
                    self.assertFalse(dlg.chk_sw_close_exit.isChecked())

                    dlg.chk_sw_headless.setChecked(True)
                    idx = dlg.cb_sw_launch_policy.findData("spawn_dedicated")
                    self.assertGreaterEqual(idx, 0)
                    dlg.cb_sw_launch_policy.setCurrentIndex(idx)
                    dlg.chk_sw_hide_docs.setChecked(False)
                    dlg.chk_sw_headless_previews.setChecked(False)
                    dlg.chk_sw_close_exit.setChecked(True)
                    dlg._on_accept()

                    reloaded = AppConfig.load()
                    self.assertTrue(reloaded.sw_headless_mode)
                    self.assertEqual(reloaded.sw_launch_policy, "spawn_dedicated")
                    self.assertFalse(reloaded.sw_hide_documents)
                    self.assertFalse(reloaded.sw_export_previews_in_headless)
                    self.assertTrue(reloaded.sw_close_on_exit)
                finally:
                    dlg.close()
                    dlg.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_mainwindow_headless_status_display_and_reconnect_on_settings_change(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from PySide6.QtCore import QObject, Signal

        class DummySWWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg
                self.check_calls = 0

            def start(self):
                pass

            def shutdown(self):
                pass

            def update_config(self, cfg):
                self.cfg = cfg

            def enqueue_check_connection(self):
                self.check_calls += 1
                return True

            def clear_pending_builds(self):
                return 0

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "cfg.json"
            base = AppConfig(output_dir=str(root / "out"), auto_check_updates=False, sw_headless_mode=False)
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", DummySWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                base.save()
                win = mw_mod.MainWindow()
                try:
                    # Simulate settings saving headless toggle ON
                    class FakeSettingsDialog:
                        def __init__(self, cfg, parent=None, palette=None):
                            self.cfg = cfg
                            self.tabs = MagicMock()
                            self.tabs.count.return_value = 3

                        def exec(self):
                            self.cfg.sw_headless_mode = True
                            self.cfg.sw_launch_policy = "spawn_dedicated"
                            return 1

                    with patch.object(mw_mod, "SettingsDialog", FakeSettingsDialog):
                        win._open_settings(tab_index=2)

                    self.assertEqual(win.sw_worker.check_calls, 1)
                    self.assertIn("无头", win.btn_sw_status.toolTip())

                    win._on_sw_connection_changed(True, "已连接 SolidWorks 2025 (v33.0.0)")
                    self.assertIn("无头", win.btn_sw_status.text())
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    self.app.processEvents()

    def test_sw_queue_worker_calls_engine_shutdown_in_finally(self):
        import bp2sw.workers as workers_mod
        from bp2sw.workers import SolidWorksQueueWorker

        shutdown_called = []

        class ShutdownTrackingEngine:
            def __init__(self, cfg):
                self.cfg = cfg

            def connect(self):
                return True, "ok"

            def shutdown(self):
                shutdown_called.append(self.cfg.sw_close_on_exit)

        worker = SolidWorksQueueWorker(AppConfig(sw_headless_mode=True, sw_close_on_exit=False))
        with patch.object(workers_mod, "SolidWorksEngine", ShutdownTrackingEngine):
            worker.start()
            time.sleep(0.05)
            worker.update_config(AppConfig(sw_headless_mode=True, sw_close_on_exit=True))
            worker.shutdown()
            worker.deleteLater()

        self.assertEqual(shutdown_called, [True])

    def test_mainwindow_auto_qa_skips_without_modal_dialog_when_headless_preview_missing(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from PySide6.QtCore import QObject, Signal
        from PySide6.QtWidgets import QMessageBox
        from bp2sw.sw_engine import BuildOutput

        class DummySWWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg

            def start(self):
                pass

            def shutdown(self):
                pass

            def update_config(self, cfg):
                self.cfg = cfg

            def enqueue_check_connection(self):
                return True

            def clear_pending_builds(self):
                return 0

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "cfg.json"
            img = root / "scan.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nscan")
            base = AppConfig(
                output_dir=str(root / "out"),
                auto_check_updates=False,
                auto_qa_after_sw=True,
                sw_headless_mode=True,
                sw_export_previews_in_headless=False,
                export_progress_xlsx=False,
            )
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", DummySWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                base.save()
                win = mw_mod.MainWindow()
                try:
                    t = TaskRecord(task_id="h1", drawing_number="HL-QA-01", image_path=str(img))
                    win.tasks = [t]
                    win.task_map = {t.task_id: t}
                    win._rebuild_table()

                    out = BuildOutput(
                        part_path=str(root / "HL-QA-01.SLDPRT"),
                        drawing_path=str(root / "HL-QA-01.SLDDRW"),
                        pdf_path=str(root / "HL-QA-01.pdf"),
                        preview_3d_path="",
                        preview_drw_path="",
                        calculated_mass_kg=1.2,
                        features=["板主体(Extrusion)"],
                        log_lines=[],
                    )
                    with patch.object(QMessageBox, "information") as mock_info, \
                         patch.object(win, "_check_engine_ready", return_value=True):
                        win._on_sw_finished("h1", out, "")
                        mock_info.assert_not_called()

                    self.assertIn("跳过自动视觉 QA", win.log_box.toPlainText())
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    self.app.processEvents()


class TestMultiFolderScanner(unittest.TestCase):
    def test_junk_filtering_and_counts(self):
        from bp2sw.folder_scanner import (
            is_bom_xlsx_name,
            is_ignored_dir_name,
            is_ignored_file_name,
            scan_folders,
        )

        self.assertTrue(is_ignored_dir_name("__MACOSX"))
        self.assertTrue(is_ignored_dir_name(".git"))
        self.assertTrue(is_ignored_dir_name("_cad_cache"))
        self.assertTrue(is_ignored_dir_name(".hidden"))
        self.assertFalse(is_ignored_dir_name("A4"))

        self.assertTrue(is_ignored_file_name("._part.dwg"))
        self.assertTrue(is_ignored_file_name("~$bom.xlsx"))
        self.assertTrue(is_ignored_file_name(".DS_Store"))
        self.assertTrue(is_ignored_file_name("Thumbs.db"))
        self.assertTrue(is_ignored_file_name("P1001-gigapixel-scale-4x.jpg"))
        self.assertFalse(is_ignored_file_name("P1001.dwg"))

        self.assertTrue(is_bom_xlsx_name("BOM.xlsx"))
        self.assertTrue(is_bom_xlsx_name("零件清单.xlsx"))
        self.assertFalse(is_bom_xlsx_name("~$BOM.xlsx"))
        self.assertFalse(is_bom_xlsx_name("建模与出图进度表.xlsx"))
        self.assertFalse(is_bom_xlsx_name("notes.xlsx"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "machine_set"
            (root / "sub").mkdir(parents=True)
            (root / "__MACOSX" / "sub").mkdir(parents=True)
            (root / ".git").mkdir(parents=True)
            (root / "empty_only").mkdir(parents=True)

            (root / "sub" / "P1001.dwg").write_bytes(b"dwg")
            (root / "sub" / "._P1001.dwg").write_bytes(b"junk")
            (root / "sub" / ".DS_Store").write_bytes(b"junk")
            (root / "sub" / "~$lock.xlsx").write_bytes(b"junk")
            (root / "sub" / "Thumbs.db").write_bytes(b"junk")
            (root / "sub" / "P1001-gigapixel.jpg").write_bytes(b"junk")
            (root / "__MACOSX" / "sub" / "ghost.dwg").write_bytes(b"junk")

            res = scan_folders([str(root)])
            self.assertEqual(res.skipped_junk_dirs, 2)  # __MACOSX, .git
            self.assertEqual(res.skipped_junk_files, 5)
            self.assertEqual(len(res.roots), 1)
            all_files = res.roots[0].iter_files()
            self.assertEqual([Path(f.path).name for f in all_files], ["P1001.dwg"])
            # empty_only branch is pruned
            self.assertEqual([c.name for c in res.roots[0].children], ["sub"])

    def test_normalize_roots_multi_root_and_source_groups(self):
        from bp2sw.folder_scanner import compute_source_group, normalize_root_folders, scan_folders

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            r1 = base / "ArchiveA"
            r1_child = r1 / "ArchiveA" / "Sub1"
            r2 = base / "ArchiveB"
            empty_root = base / "EmptyRoot"
            r1_child.mkdir(parents=True)
            r2.mkdir(parents=True)
            empty_root.mkdir(parents=True)
            (empty_root / "__MACOSX").mkdir()

            f1 = r1_child / "A-01.dwg"
            f2 = r2 / "B-01.png"
            f1.write_bytes(b"dwg")
            f2.write_bytes(b"png")

            # Nested child must be dropped when parent root is present
            norm = normalize_root_folders([str(r1), str(r1_child), str(r1), str(r2), str(base / "missing")])
            self.assertEqual(norm, [str(r1), str(r2)])

            # Single root cleans redundant wrapper folder name (ArchiveA/ArchiveA/Sub1 -> Sub1)
            self.assertEqual(compute_source_group(str(f1), [str(r1)]), "Sub1")
            # Single root file directly inside root returns root name
            root_direct = r1 / "top.dwg"
            self.assertEqual(compute_source_group(str(root_direct), [str(r1)]), "ArchiveA")
            # Multi-root prefixes with root name
            self.assertEqual(compute_source_group(str(f1), [str(r1), str(r2)]), "ArchiveA/ArchiveA/Sub1")
            self.assertEqual(compute_source_group(str(f2), [str(r1), str(r2)]), "ArchiveB")

            # Empty junk-only root is omitted from result.roots but junk count is preserved
            res = scan_folders([str(r1), str(r2), str(empty_root)])
            self.assertEqual([n.name for n in res.roots], ["ArchiveA", "ArchiveB"])
            self.assertGreaterEqual(res.skipped_junk_dirs, 1)

    def test_bom_discovery_priority_and_parent_a4_probe(self):
        from bp2sw.folder_scanner import scan_folders

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Case 1: Inside root prefers BOM name over fallback xlsx
            r1 = base / "proj1"
            r1.mkdir()
            (r1 / "P1001.dwg").write_bytes(b"dwg")
            (r1 / "aaa_other.xlsx").write_bytes(b"xlsx")
            (r1 / "zzz_BOM清单.xlsx").write_bytes(b"xlsx")
            (r1 / "建模进度表.xlsx").write_bytes(b"xlsx")
            res1 = scan_folders([str(r1)])
            self.assertEqual(Path(res1.bom_candidates[0]).name, "zzz_BOM清单.xlsx")
            self.assertIn("aaa_other.xlsx", [Path(p).name for p in res1.bom_candidates])
            self.assertNotIn("建模进度表.xlsx", [Path(p).name for p in res1.bom_candidates])

            # Case 2: Nothing inside root -> probes parent and parent/A4
            parent2 = base / "proj2"
            r2 = parent2 / "DWG_PACK"
            sibling_a4 = parent2 / "A4"
            r2.mkdir(parents=True)
            sibling_a4.mkdir(parents=True)
            (r2 / "P2001.dwg").write_bytes(b"dwg")
            (parent2 / "other.xlsx").write_bytes(b"xlsx")
            (sibling_a4 / "零件明细表.xlsx").write_bytes(b"xlsx")
            res2 = scan_folders([str(r2)])
            self.assertEqual(Path(res2.bom_candidates[0]).name, "零件明细表.xlsx")
            self.assertEqual(Path(res2.bom_candidates[1]).name, "other.xlsx")

    def test_same_dir_and_cross_folder_dedup(self):
        from bp2sw.folder_scanner import collect_selected_files, scan_folders

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "pack"
            d1 = root / "dir1"
            d2 = root / "dir2"
            d1.mkdir(parents=True)
            d2.mkdir(parents=True)

            # Same dir: P-1001 has DWG, WMF, PDF -> keep DWG only, skip 2
            (d1 / "P-1001.pdf").write_bytes(b"pdf")
            (d1 / "P-1001.wmf").write_bytes(b"wmf")
            (d1 / "P-1001.dwg").write_bytes(b"dwg")
            # Cross dir: P-1001/01 vs P-1001-1 (normalized drawing no differs from P-1001);
            # add P-1001.jpg in d2 and P-1002.pdf in d1 + P-1002.dxf in d2
            (d2 / "P-1001.jpg").write_bytes(b"jpg")
            (d1 / "P-1002.pdf").write_bytes(b"pdf")
            (d2 / "P-1002.dxf").write_bytes(b"dxf")

            res = scan_folders([str(root)])
            self.assertEqual(res.duplicate_same_dir_skipped, 2)
            all_keys = {
                os.path.normcase(os.path.abspath(str(p)))
                for p in (root, d1, d2)
            }

            no_dedup, rm0 = collect_selected_files(res.roots, all_keys, dedup_across_folders=False)
            self.assertEqual(rm0, 0)
            self.assertEqual(len(no_dedup), 4)

            with_dedup, rm1 = collect_selected_files(res.roots, all_keys, dedup_across_folders=True)
            self.assertEqual(rm1, 2)
            kept_names = sorted(Path(f.path).name for f in with_dedup)
            self.assertEqual(kept_names, ["P-1001.dwg", "P-1002.dxf"])

    def test_prefix_collision_and_cross_drive_value_error(self):
        from bp2sw.folder_scanner import compute_source_group, normalize_root_folders

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            foo = base / "foo"
            foobar = base / "foobar"
            foo.mkdir()
            foobar.mkdir()
            f_bar = foobar / "P-01.dwg"
            f_bar.write_bytes(b"dwg")

            # Prefix collision: "foobar" must NOT be treated as nested inside "foo"
            norm = normalize_root_folders([str(foo), str(foobar)])
            self.assertEqual(norm, [str(foo), str(foobar)])
            self.assertEqual(compute_source_group(str(f_bar), [str(foo), str(foobar)]), "foobar")

            # Cross-drive ValueError from os.path.commonpath must be handled safely
            with patch("os.path.commonpath", side_effect=ValueError("Paths don't have the same drive")):
                norm_cross = normalize_root_folders([str(foo), str(foobar)])
                self.assertEqual(norm_cross, [str(foo), str(foobar)])
                self.assertEqual(compute_source_group(str(f_bar), [str(foo), str(foobar)]), "foobar")


class TestMultiFolderImportDialogAndMainWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from bp2sw.gui.styles import DARK_CAD_QSS

        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyleSheet(DARK_CAD_QSS)

    def setUp(self):
        from PySide6.QtCore import QObject, Signal
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod

        self._td = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._td.name)
        self.cfg_path = self.tmp_dir / "test_config.json"

        class FakeSolidWorksWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg

            def start(self):
                pass

            def shutdown(self):
                pass

            def enqueue_check_connection(self):
                return True

            def enqueue_open_file(self, path: str):
                return True

            def enqueue_build(self, task, high_priority: bool = False):
                return True

            def clear_pending_builds(self):
                return 0

            def is_building(self) -> bool:
                return False

            def active_build_task_id(self):
                return None

            def pending_build_count(self) -> int:
                return 0

            def is_busy_with_builds(self) -> bool:
                return False

            def is_stopping(self) -> bool:
                return False

            def update_config(self, cfg):
                self.cfg = cfg

        test_cfg = AppConfig(
            output_dir=str(self.tmp_dir / "out"),
            auto_check_updates=False,
            ai_engine="antigravity_cli",
        )
        self._p_cfg = patch.object(cfg_mod, "CONFIG_PATH", self.cfg_path)
        self._p_sw = patch.object(mw_mod, "SolidWorksQueueWorker", FakeSolidWorksWorker)
        self._p_upd = patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None)
        self._p_cfg.start()
        test_cfg.save()
        self._p_sw.start()
        self._p_upd.start()

        self.win = mw_mod.MainWindow()
        self.win.resize(1280, 760)
        self.win.show()
        self.app.processEvents()

    def tearDown(self):
        self.win.bridge_timer.stop()
        self.win.activity_timer.stop()
        self.win.close()
        self.win.deleteLater()
        self.app.processEvents()
        _drain_qt_deletes(self.app)
        self.win = None
        self._p_upd.stop()
        self._p_sw.stop()
        self._p_cfg.stop()
        self._td.cleanup()

    def test_dialog_tree_filters_tristate_add_remove_and_bom(self):
        from PySide6.QtCore import Qt
        from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog

        r1 = self.tmp_dir / "RootA"
        s1 = r1 / "Plates"
        s2 = r1 / "Shafts"
        r2 = self.tmp_dir / "RootB"
        s1.mkdir(parents=True)
        s2.mkdir(parents=True)
        r2.mkdir(parents=True)

        (s1 / "P1001.dwg").write_bytes(b"dwg")
        (s1 / "P1002.pdf").write_bytes(b"pdf")
        (s2 / "S2001.jpg").write_bytes(b"jpg")
        (r1 / "BOM清单.xlsx").write_bytes(b"xlsx")
        (r2 / "B3001.wmf").write_bytes(b"wmf")

        dlg = MultiFolderImportDialog(initial_folders=[str(r1)], parent=self.win)
        try:
            self.assertEqual(dlg.tree.topLevelItemCount(), 1)
            self.assertEqual(len(dlg.selected_files()), 3)
            self.assertTrue(dlg.btn_confirm.isEnabled())
            self.assertIn("3", dlg.btn_confirm.text())
            self.assertEqual(Path(dlg.selected_bom_path()).name, "BOM清单.xlsx")

            # Format filter toggles update counts & selected files
            dlg.format_checks["doc"].setChecked(False)
            self.app.processEvents()
            self.assertEqual(len(dlg.selected_files()), 2)
            dlg.format_checks["doc"].setChecked(True)

            # Uncheck child "Shafts" -> parent becomes PartiallyChecked
            root_item = dlg.tree.topLevelItem(0)
            shafts_item = next(
                root_item.child(i)
                for i in range(root_item.childCount())
                if root_item.child(i).text(0) == "Shafts"
            )
            shafts_item.setCheckState(0, Qt.CheckState.Unchecked)
            self.app.processEvents()
            self.assertEqual(root_item.checkState(0), Qt.CheckState.PartiallyChecked)
            self.assertEqual(len(dlg.selected_files()), 2)

            # Dynamically add RootB -> previously unchecked Shafts stays unchecked
            dlg.add_folders([str(r2)])
            self.app.processEvents()
            self.assertEqual(dlg.tree.topLevelItemCount(), 2)
            self.assertEqual(len(dlg.selected_files()), 3)

            # Select RootB and remove it
            root_b_item = dlg.tree.topLevelItem(1)
            dlg.tree.setCurrentItem(root_b_item)
            self.app.processEvents()
            self.assertTrue(dlg.btn_remove_root.isEnabled())
            dlg._on_remove_selected_root()
            self.app.processEvents()
            self.assertEqual(dlg.tree.topLevelItemCount(), 1)
            self.assertEqual(len(dlg.selected_files()), 2)

            # Uncheck all disables confirm button
            dlg.btn_check_none.click()
            self.app.processEvents()
            self.assertEqual(len(dlg.selected_files()), 0)
            self.assertFalse(dlg.btn_confirm.isEnabled())
            self.assertEqual(dlg.btn_confirm.text(), "导入所选图纸 (0)")

            # Toggle BOM off -> selected_bom_path returns None
            dlg.chk_load_bom.setChecked(False)
            self.assertIsNone(dlg.selected_bom_path())
        finally:
            dlg.close()

    def test_filter_dropped_paths_skips_macos_junk(self):
        from bp2sw.gui.main_window import filter_dropped_paths

        junk_dir = self.tmp_dir / "__MACOSX"
        good_dir = self.tmp_dir / "Blueprints"
        junk_dir.mkdir()
        good_dir.mkdir()
        junk_file = self.tmp_dir / "._foo.dwg"
        good_file = self.tmp_dir / "foo.dwg"
        junk_file.write_bytes(b"junk")
        good_file.write_bytes(b"dwg")

        media, boms, dirs = filter_dropped_paths(
            [str(junk_dir), str(good_dir), str(junk_file), str(good_file)]
        )
        self.assertEqual(media, [str(good_file)])
        self.assertEqual(boms, [])
        self.assertEqual(dirs, [str(good_dir)])

    def test_async_import_worker_groups_failure_and_cancel(self):
        import threading
        import bp2sw.workers as workers_mod
        from bp2sw.cad_ingest import IngestResult

        dwg1 = self.tmp_dir / "A-01.dwg"
        dwg_bad = self.tmp_dir / "BAD-02.dwg"
        dwg3 = self.tmp_dir / "B-03.dwg"
        for f in (dwg1, dwg_bad, dwg3):
            f.write_bytes(b"fake")

        gui_thread = threading.get_ident()
        worker_threads = []

        def fake_ingest(src_path: str, output_dir: str):
            worker_threads.append(threading.get_ident())
            if "BAD-02" in src_path:
                raise RuntimeError("corrupt dwg")
            png = Path(output_dir) / f"{Path(src_path).stem}.png"
            png.parent.mkdir(parents=True, exist_ok=True)
            png.write_bytes(b"png")
            return IngestResult(
                source_path=src_path,
                render_png_path=str(png),
                source_kind="dwg",
                vector_summary="ok",
            )

        with patch.object(workers_mod, "ingest_source_file", side_effect=fake_ingest):
            self.win._add_image_paths(
                [str(dwg1), str(dwg_bad), str(dwg3), str(dwg1)],
                source_groups={
                    str(dwg1): "GroupA",
                    str(dwg_bad): "GroupA",
                    str(dwg3): "GroupB",
                },
            )
            deadline = time.monotonic() + 5.0
            while (self.win._import_worker is not None or self.win._pending_import_batches) and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()

        self.assertTrue(worker_threads)
        self.assertTrue(all(tid != gui_thread for tid in worker_threads))
        self.assertEqual(len(self.win.tasks), 2)
        self.assertIn("corrupt dwg", self.win.log_box.toPlainText())

        # Group filter is visible and filters accurately
        self.assertTrue(self.win.cb_group_filter.isVisible())
        self.assertEqual(self.win.cb_group_filter.count(), 3)  # All + GroupA + GroupB
        idx_a = self.win.cb_group_filter.findData("GroupA")
        self.win.cb_group_filter.setCurrentIndex(idx_a)
        self.app.processEvents()
        visible_dnos = [
            t.drawing_number
            for r, t in enumerate(self.win.tasks)
            if not self.win.tbl.isRowHidden(r)
        ]
        self.assertEqual(visible_dnos, ["A-01"])

        # Summary card shows group label
        self.win.tbl.selectRow(0)
        self.app.processEvents()
        self.assertIn("分组：", self.win.lbl_summary.text())
        self.assertIn("GroupA", self.win.lbl_summary.text())

        # Cancel path via _stop_queues()
        entered = threading.Event()
        release = threading.Event()
        c1 = self.tmp_dir / "C-01.dwg"
        c2 = self.tmp_dir / "C-02.dwg"
        c1.write_bytes(b"fake")
        c2.write_bytes(b"fake")

        def blocking_ingest(src_path: str, output_dir: str):
            entered.set()
            release.wait(timeout=3.0)
            png = Path(output_dir) / f"{Path(src_path).stem}.png"
            png.write_bytes(b"png")
            return IngestResult(source_path=src_path, render_png_path=str(png), source_kind="dwg")

        with patch.object(workers_mod, "ingest_source_file", side_effect=blocking_ingest):
            self.win._add_image_paths([str(c1), str(c2)], source_groups={str(c1): "GroupC", str(c2): "GroupC"})
            self.assertTrue(entered.wait(timeout=3.0))
            self.assertTrue(self.win._has_active_or_queued_jobs())
            self.win._stop_queues()
            release.set()
            deadline = time.monotonic() + 5.0
            while self.win._import_worker is not None and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()

        self.assertIn("已取消", self.win.log_box.toPlainText())
        self.assertFalse(any(t.drawing_number in ("C-01", "C-02") for t in self.win.tasks))

    def test_dialog_direct_files_leaf_independent_from_subfolders(self):
        from PySide6.QtCore import Qt
        from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog

        root = self.tmp_dir / "MixedRoot"
        sub_a = root / "SubA"
        sub_b = root / "SubB"
        extra = self.tmp_dir / "ExtraRoot"
        sub_a.mkdir(parents=True)
        sub_b.mkdir(parents=True)
        extra.mkdir(parents=True)

        (root / "top.dwg").write_bytes(b"dwg")
        (sub_a / "a.dwg").write_bytes(b"dwg")
        (sub_b / "b.dwg").write_bytes(b"dwg")
        (extra / "e.dwg").write_bytes(b"dwg")

        dlg = MultiFolderImportDialog(initial_folders=[str(root)], parent=self.win)
        try:
            root_item = dlg.tree.topLevelItem(0)
            children = {root_item.child(i).text(0): root_item.child(i) for i in range(root_item.childCount())}
            self.assertIn("（本目录文件）", children)
            self.assertEqual(children["（本目录文件）"].text(1), "1")
            self.assertEqual(root_item.text(1), "3")
            self.assertEqual(sorted(Path(f.path).name for f in dlg.selected_files()), ["a.dwg", "b.dwg", "top.dwg"])

            # Unchecking SubB keeps top.dwg and a.dwg selected
            children["SubB"].setCheckState(0, Qt.CheckState.Unchecked)
            self.app.processEvents()
            self.assertEqual(root_item.checkState(0), Qt.CheckState.PartiallyChecked)
            self.assertEqual(sorted(Path(f.path).name for f in dlg.selected_files()), ["a.dwg", "top.dwg"])

            # Re-check SubB, uncheck （本目录文件） -> drops only top.dwg
            children["SubB"].setCheckState(0, Qt.CheckState.Checked)
            children["（本目录文件）"].setCheckState(0, Qt.CheckState.Unchecked)
            self.app.processEvents()
            self.assertEqual(sorted(Path(f.path).name for f in dlg.selected_files()), ["a.dwg", "b.dwg"])

            # Unchecked （本目录文件） survives add_folders()
            dlg.add_folders([str(extra)])
            self.app.processEvents()
            self.assertEqual(sorted(Path(f.path).name for f in dlg.selected_files()), ["a.dwg", "b.dwg", "e.dwg"])
        finally:
            dlg.close()

    def test_dialog_direct_files_leaf_dedups_same_stem(self):
        from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog

        root = self.tmp_dir / "DedupMixedRoot"
        sub = root / "SubDir"
        sub.mkdir(parents=True)
        (root / "A.dwg").write_bytes(b"dwg")
        (root / "A.pdf").write_bytes(b"%PDF")
        (sub / "sub.png").write_bytes(b"png")

        dlg = MultiFolderImportDialog(initial_folders=[str(root)], parent=self.win)
        try:
            # Exclude image group so SubDir remains in tree while contributing 0 enabled files,
            # leaving both A.dwg (cad) and A.pdf (doc) eligible for same-dir dedup.
            dlg.format_checks["image"].setChecked(False)
            self.app.processEvents()
            root_item = dlg.tree.topLevelItem(0)
            children = {root_item.child(i).text(0): root_item.child(i) for i in range(root_item.childCount())}
            leaf = children["（本目录文件）"]
            self.assertEqual(leaf.text(1), "1")
            self.assertEqual(leaf.text(2), "DWG:1")
            self.assertEqual(root_item.text(1), "1")
            self.assertEqual(len(dlg.selected_files()), 1)
            self.assertEqual(Path(dlg.selected_files()[0].path).name, "A.dwg")
        finally:
            dlg.close()

    def test_post_stop_reimport_batch_runs_after_cancelled_worker_exits(self):
        import threading
        import bp2sw.workers as workers_mod
        from bp2sw.cad_ingest import IngestResult

        entered_1 = threading.Event()
        release_1 = threading.Event()
        b1 = self.tmp_dir / "STOP-01.dwg"
        b2 = self.tmp_dir / "NEXT-02.dwg"
        b1.write_bytes(b"fake")
        b2.write_bytes(b"fake")

        def staged_ingest(src_path: str, output_dir: str):
            if "STOP-01" in src_path:
                entered_1.set()
                release_1.wait(timeout=3.0)
            png = Path(output_dir) / f"{Path(src_path).stem}.png"
            png.parent.mkdir(parents=True, exist_ok=True)
            png.write_bytes(b"png")
            return IngestResult(source_path=src_path, render_png_path=str(png), source_kind="dwg")

        with patch.object(workers_mod, "ingest_source_file", side_effect=staged_ingest):
            self.win._add_image_paths([str(b1)], source_groups={str(b1): "G1"})
            self.assertTrue(entered_1.wait(timeout=3.0))

            self.win._stop_queues()
            # Immediately queue Batch 2 while cancelled Worker 1 is still finishing
            self.win._add_image_paths([str(b2)], source_groups={str(b2): "G2"})
            release_1.set()

            deadline = time.monotonic() + 5.0
            while (self.win._import_worker is not None or self.win._pending_import_batches) and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()

        dnos = [t.drawing_number for t in self.win.tasks]
        self.assertNotIn("STOP-01", dnos)
        self.assertIn("NEXT-02", dnos)
        self.assertFalse(self.win.btn_stop.isEnabled())

    def test_mid_async_bom_enrichment_and_escaped_group_summary(self):
        import threading
        import bp2sw.workers as workers_mod
        from bp2sw.cad_ingest import IngestResult

        entered = threading.Event()
        release = threading.Event()
        dwg = self.tmp_dir / "P-700.dwg"
        dwg.write_bytes(b"fake")
        xss_group = "A&B <Plates> \"1\""

        def wait_ingest(src_path: str, output_dir: str):
            entered.set()
            release.wait(timeout=3.0)
            png = Path(output_dir) / f"{Path(src_path).stem}.png"
            png.parent.mkdir(parents=True, exist_ok=True)
            png.write_bytes(b"png")
            return IngestResult(source_path=src_path, render_png_path=str(png), source_kind="dwg")

        with patch.object(workers_mod, "ingest_source_file", side_effect=wait_ingest):
            self.win._add_image_paths([str(dwg)], source_groups={str(dwg): xss_group})
            self.assertTrue(entered.wait(timeout=3.0))

            # BOM loaded mid-flight before task arrives via item_ready
            self.win.bom_data = {
                "P-700": {
                    "drawing_number": "P-700",
                    "part_name": "端盖",
                    "material": "45",
                    "qty": "4",
                    "weight_kg": 1.25,
                }
            }
            release.set()

            deadline = time.monotonic() + 5.0
            while (self.win._import_worker is not None or self.win._pending_import_batches) and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()

        self.assertEqual(len(self.win.tasks), 1)
        t = self.win.tasks[0]
        self.assertEqual(t.part_name, "端盖")
        self.assertEqual(t.material, "45")
        self.assertEqual(t.bom_qty, "4")
        self.assertAlmostEqual(t.bom_weight_kg, 1.25)

        self.win.tbl.selectRow(0)
        self.app.processEvents()
        summary = self.win.lbl_summary.text()
        self.assertIn("A&amp;B &lt;Plates&gt;", summary)
        self.assertNotIn("<Plates>", summary)

    def test_dialog_replace_outside_checkbox_visibility_and_live_count(self):
        from PySide6.QtCore import Qt
        from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog

        root = self.tmp_dir / "ReplaceRoot"
        sub_a = root / "SubA"
        sub_a.mkdir(parents=True)
        in_file = sub_a / "IN-01.dwg"
        in_file.write_bytes(b"dwg")
        in_key = os.path.normcase(os.path.abspath(str(in_file)))
        out_key = os.path.normcase(os.path.abspath(str(self.tmp_dir / "OUT-99.dwg")))

        # Empty existing_task_keys -> checkbox hidden, getter False
        dlg_empty = MultiFolderImportDialog(initial_folders=[str(root)], parent=self.win)
        try:
            self.assertTrue(dlg_empty.chk_replace_outside.isHidden())
            self.assertFalse(dlg_empty.replace_outside_tasks())
        finally:
            dlg_empty.close()

        # Non-empty with 1 in-scope + 1 outside -> checkbox visible, checked, live count updates
        dlg_mixed = MultiFolderImportDialog(
            initial_folders=[str(root)],
            parent=self.win,
            existing_task_keys=[in_key, out_key],
        )
        try:
            self.assertFalse(dlg_mixed.chk_replace_outside.isHidden())
            self.assertTrue(dlg_mixed.chk_replace_outside.isChecked())
            self.assertTrue(dlg_mixed.replace_outside_tasks())
            self.assertIn("将移除 1 项", dlg_mixed.chk_replace_outside.text())

            # Uncheck all -> outside count rises to 2
            dlg_mixed.btn_check_none.click()
            self.app.processEvents()
            self.assertIn("将移除 2 项", dlg_mixed.chk_replace_outside.text())

            # Re-check all, toggle off -> getter False
            dlg_mixed.btn_check_all.click()
            dlg_mixed.chk_replace_outside.setChecked(False)
            self.app.processEvents()
            self.assertFalse(dlg_mixed.replace_outside_tasks())
            self.assertIn("将移除 1 项", dlg_mixed.chk_replace_outside.text())

            # Uncheck format group to verify live count reacts to format filters too
            dlg_mixed.format_checks["cad"].setChecked(False)
            self.app.processEvents()
            self.assertIn("将移除 2 项", dlg_mixed.chk_replace_outside.text())
        finally:
            dlg_mixed.close()

        # All existing keys within selection -> shows in-scope text
        dlg_all_in = MultiFolderImportDialog(
            initial_folders=[str(root)],
            parent=self.win,
            existing_task_keys=[in_key],
        )
        try:
            self.assertFalse(dlg_all_in.chk_replace_outside.isHidden())
            self.assertIn("当前列表项均在本次所选范围内", dlg_all_in.chk_replace_outside.text())
        finally:
            dlg_all_in.close()

    def test_open_multi_folder_import_replaces_outside_preserves_in_scope_and_clears_stale_bom(self):
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.cad_ingest import IngestResult
        from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog

        old_dir = self.tmp_dir / "OldDir"
        keep_dir = self.tmp_dir / "KeepDir"
        new_dir = self.tmp_dir / "NewDir"
        sole_dir = self.tmp_dir / "SoleDir"
        for d in (old_dir, keep_dir, new_dir, sole_dir):
            d.mkdir(parents=True)

        old_png = old_dir / "OLD-01.png"
        keep_png = keep_dir / "KEEP-01.png"
        new_png = new_dir / "NEW-02.png"
        sole_png = sole_dir / "SOLE-03.png"
        for p in (old_png, keep_png, new_png, sole_png):
            p.write_bytes(b"png")

        new_bom = new_dir / "BOM清单.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["图号", "名称", "材料", "数量", "净重(kg)"])
        ws.append(["NEW-02", "新零件", "45", 2, 1.5])
        wb.save(str(new_bom))

        valid_spec = BlueprintSpec(
            drawing_number="KEEP-01",
            part_name="保留件",
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        ).model_dump_json()

        t_old = TaskRecord(
            task_id="t_old",
            drawing_number="OLD-01",
            part_name="旧零件",
            image_path=str(old_png),
            source_path=str(old_png),
            source_group="OldDir",
            analyze_status="完成",
        )
        t_keep = TaskRecord(
            task_id="t_keep",
            drawing_number="KEEP-01",
            part_name="保留件",
            image_path=str(keep_png),
            source_path=str(keep_png),
            source_group="OldStaleGroup",
            spec_json=valid_spec,
            analyze_status="完成",
        )
        self.win.tasks = [t_old, t_keep]
        self.win.task_map = {t.task_id: t for t in self.win.tasks}
        self.win.current_task_id = t_old.task_id
        self.win.bom_data = {
            "OLD-1": {"drawing_number": "OLD-01", "part_name": "旧BOM"},
            "KEEP-1": {"drawing_number": "KEEP-01", "part_name": "保留件"},
        }
        self.win._rebuild_table()

        def fake_ingest(src_path: str, output_dir: str):
            return IngestResult(
                source_path=src_path,
                render_png_path=src_path,
                source_kind="image",
            )

        # (a) Partial overlap with NO new BOM: stale OLD-1 BOM key evicted, KEEP-1 key preserved
        no_bom_new_dir = self.tmp_dir / "NoBomNewDir"
        no_bom_new_dir.mkdir()
        nb_png = no_bom_new_dir / "NB-02.png"
        nb_png.write_bytes(b"png")
        with (
            patch.object(mw_mod, "ingest_source_file", side_effect=fake_ingest),
            patch.object(MultiFolderImportDialog, "exec", return_value=1),
        ):
            ok_partial = self.win._open_multi_folder_import(
                initial_folders=[str(keep_dir), str(no_bom_new_dir)]
            )
            self.assertTrue(ok_partial)
        self.assertNotIn("OLD-1", self.win.bom_data)
        self.assertIn("KEEP-1", self.win.bom_data)
        self.assertEqual(sorted(t.drawing_number for t in self.win.tasks), ["KEEP-01", "NB-02"])

        # Re-seed t_old + t_keep (stale group) to test full replace + duplicate BOM dedup
        self.win.tasks = [t_old, t_keep]
        self.win.task_map = {t.task_id: t for t in self.win.tasks}
        t_keep.source_group = "OldStaleGroup"
        self.win.current_task_id = t_old.task_id
        self.win.bom_data = {"OLD-01": {"drawing_number": "OLD-01", "part_name": "旧BOM"}}
        self.win._rebuild_table()

        call_order: List[str] = []
        orig_prune = self.win._prune_tasks_outside
        orig_import_bom = self.win._import_bom_path

        def spy_prune(keep_keys):
            call_order.append("prune")
            return orig_prune(keep_keys)

        def spy_bom(xlsx, interactive=True):
            call_order.append(f"bom:{Path(xlsx).name}")
            return orig_import_bom(xlsx, interactive=interactive)

        # (c) Duplicate dropped_boms matching dlg.selected_bom_path() -> loaded only once
        with (
            patch.object(mw_mod, "ingest_source_file", side_effect=fake_ingest),
            patch.object(MultiFolderImportDialog, "exec", return_value=1),
            patch.object(MultiFolderImportDialog, "selected_bom_path", return_value=str(new_bom)),
            patch.object(self.win, "_prune_tasks_outside", side_effect=spy_prune),
            patch.object(self.win, "_import_bom_path", side_effect=spy_bom),
        ):
            ok = self.win._open_multi_folder_import(
                initial_folders=[str(keep_dir), str(new_dir)],
                dropped_boms=[str(new_bom)],
            )
            self.assertTrue(ok)

        self.assertEqual(call_order, ["prune", "bom:BOM清单.xlsx"])
        self.assertTrue(old_png.exists())
        self.assertNotIn("t_old", self.win.task_map)
        self.assertIn("t_keep", self.win.task_map)
        kept = self.win.task_map["t_keep"]
        self.assertEqual(kept.analyze_status, "完成")
        self.assertEqual(kept.spec_json, valid_spec)
        self.assertEqual(kept.source_group, "KeepDir")
        dnos = sorted(t.drawing_number for t in self.win.tasks)
        self.assertEqual(dnos, ["KEEP-01", "NEW-02"])
        new_task = next(t for t in self.win.tasks if t.drawing_number == "NEW-02")
        self.assertEqual(new_task.part_name, "新零件")
        self.assertIsNone(self.win.current_task_id)

        # Part B: replace all existing tasks with SoleDir (no BOM) -> stale bom_data cleared
        self.win.bom_data = {"STALE": {"drawing_number": "STALE", "part_name": "过期"}}
        with (
            patch.object(mw_mod, "ingest_source_file", side_effect=fake_ingest),
            patch.object(MultiFolderImportDialog, "exec", return_value=1),
        ):
            ok_sole = self.win._open_multi_folder_import(initial_folders=[str(sole_dir)])
            self.assertTrue(ok_sole)

        self.assertEqual([t.drawing_number for t in self.win.tasks], ["SOLE-03"])
        self.assertEqual(self.win.bom_data, {})

        # (b) Overlapping _import_folder_path with replace_outside=True reloads auto_bom even when surviving task kept bom_data non-empty
        auto_dir = self.tmp_dir / "AutoDir"
        auto_dir.mkdir()
        auto_keep_png = auto_dir / "KEEP-01.png"
        auto_new_png = auto_dir / "AUTO-04.png"
        auto_keep_png.write_bytes(b"png")
        auto_new_png.write_bytes(b"png")
        auto_bom = auto_dir / "BOM清单.xlsx"
        wb2 = openpyxl.Workbook()
        ws2 = wb2.active
        ws2.append(["图号", "名称", "材料", "数量", "净重(kg)"])
        ws2.append(["KEEP-01", "保留件", "Q235-A", 1, 1.0])
        ws2.append(["AUTO-04", "自动BOM件", "HT250", 1, 2.0])
        wb2.save(str(auto_bom))
        t_auto_keep = TaskRecord(
            task_id="t_ak",
            drawing_number="KEEP-01",
            part_name="保留件",
            image_path=str(auto_keep_png),
            source_path=str(auto_keep_png),
        )
        t_auto_drop = TaskRecord(
            task_id="t_ad",
            drawing_number="DROP-09",
            image_path=str(old_png),
            source_path=str(old_png),
        )
        self.win.tasks = [t_auto_keep, t_auto_drop]
        self.win.task_map = {t.task_id: t for t in self.win.tasks}
        self.win.bom_data = {
            "KEEP-1": {"drawing_number": "KEEP-01", "part_name": "旧保留BOM"},
            "DROP-9": {"drawing_number": "DROP-09", "part_name": "过期BOM"},
        }
        with patch.object(mw_mod, "ingest_source_file", side_effect=fake_ingest):
            self.win._import_folder_path(str(auto_dir), replace_outside=True)
        self.assertEqual(sorted(t.drawing_number for t in self.win.tasks), ["AUTO-04", "KEEP-01"])
        auto_task = next(t for t in self.win.tasks if t.drawing_number == "AUTO-04")
        self.assertEqual(auto_task.part_name, "自动BOM件")
        self.assertNotIn("DROP-9", self.win.bom_data)
        self.assertIn("AUTO-4", self.win.bom_data)

    def test_open_multi_folder_import_append_mode_and_active_job_guard(self):
        import bp2sw.gui.main_window as mw_mod
        from PySide6.QtWidgets import QMessageBox
        from bp2sw.cad_ingest import IngestResult
        from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog

        old_dir = self.tmp_dir / "OldA"
        new_dir = self.tmp_dir / "NewB"
        old_dir.mkdir()
        new_dir.mkdir()
        old_png = old_dir / "OLD-10.png"
        new_png = new_dir / "NEW-20.png"
        old_png.write_bytes(b"png")
        new_png.write_bytes(b"png")

        t_old = TaskRecord(
            task_id="t_old10",
            drawing_number="OLD-10",
            image_path=str(old_png),
            source_path=str(old_png),
            sw_status="待建模",
        )
        self.win.tasks = [t_old]
        self.win.task_map = {t_old.task_id: t_old}
        self.win._rebuild_table()

        def fake_ingest(src_path: str, output_dir: str):
            return IngestResult(
                source_path=src_path,
                render_png_path=src_path,
                source_kind="image",
            )

        def accept_append_mode(dlg_self):
            dlg_self.chk_replace_outside.setChecked(False)
            return 1

        # 1) Append mode keeps old task and merges new task
        with (
            patch.object(mw_mod, "ingest_source_file", side_effect=fake_ingest),
            patch.object(MultiFolderImportDialog, "exec", accept_append_mode),
        ):
            self.assertTrue(self.win._open_multi_folder_import(initial_folders=[str(new_dir)]))
        self.assertEqual(sorted(t.drawing_number for t in self.win.tasks), ["NEW-20", "OLD-10"])

        # 2) Active job guard: user clicks No -> aborts without stopping queues, removing old task, or overwriting last_import_dir
        self.win.cfg.last_import_dir = str(old_dir)
        self.win.tasks = [t_old]
        self.win.task_map = {t_old.task_id: t_old}
        t_old.sw_status = "排队中"
        self.win._rebuild_table()

        stop_mock = MagicMock(wraps=self.win._stop_queues)
        with (
            patch.object(mw_mod, "ingest_source_file", side_effect=fake_ingest),
            patch.object(MultiFolderImportDialog, "exec", return_value=1),
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as q_mock,
            patch.object(self.win, "_stop_queues", stop_mock),
        ):
            self.assertFalse(self.win._open_multi_folder_import(initial_folders=[str(new_dir)]))
        q_mock.assert_called_once()
        stop_mock.assert_not_called()
        self.assertEqual([t.drawing_number for t in self.win.tasks], ["OLD-10"])
        self.assertEqual(self.win.cfg.last_import_dir, str(old_dir))

        # 3) Active job guard: user clicks Yes -> stops queues, prunes old task, imports new task, updates last_import_dir
        with (
            patch.object(mw_mod, "ingest_source_file", side_effect=fake_ingest),
            patch.object(MultiFolderImportDialog, "exec", return_value=1),
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as q_mock,
            patch.object(self.win, "_stop_queues", stop_mock),
        ):
            self.assertTrue(self.win._open_multi_folder_import(initial_folders=[str(new_dir)]))
        q_mock.assert_called_once()
        stop_mock.assert_called_once()
        self.assertEqual([t.drawing_number for t in self.win.tasks], ["NEW-20"])
        self.assertEqual(self.win.cfg.last_import_dir, str(new_dir))

        # 4) _import_folder_path active job guard cancel also preserves last_import_dir
        self.win.cfg.last_import_dir = str(old_dir)
        t_old.sw_status = "排队中"
        self.win.tasks = [t_old]
        self.win.task_map = {t_old.task_id: t_old}
        with (
            patch.object(mw_mod, "ingest_source_file", side_effect=fake_ingest),
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No),
        ):
            self.win._import_folder_path(str(new_dir), replace_outside=True)
        self.assertEqual(self.win.cfg.last_import_dir, str(old_dir))
        self.assertEqual([t.drawing_number for t in self.win.tasks], ["OLD-10"])

    def test_on_import_item_ready_ignores_cancelled_or_missing_worker(self):
        late_task = TaskRecord(
            task_id="t_late",
            drawing_number="LATE-01",
            image_path="",
            source_path=str(self.tmp_dir / "LATE-01.dwg"),
            source_kind="dwg",
        )
        # Missing worker -> ignored
        self.win._import_worker = None
        self.win._on_import_item_ready(late_task)
        self.assertEqual(self.win.tasks, [])

        # Cancelled worker -> ignored
        cancelled_worker = MagicMock()
        cancelled_worker.is_cancelled.return_value = True
        self.win._import_worker = cancelled_worker
        self.win._on_import_item_ready(late_task)
        self.assertEqual(self.win.tasks, [])

        # Active non-cancelled worker -> accepted
        active_worker = MagicMock()
        active_worker.is_cancelled.return_value = False
        self.win._import_worker = active_worker
        self.win._on_import_item_ready(late_task)
        self.assertEqual([t.task_id for t in self.win.tasks], ["t_late"])
        self.win._import_worker = None


class TestHardeningRegressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_atomic_write_config_save_and_settings_empty_output_dir(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.settings_dialog as sd_mod
        from bp2sw.config import atomic_write_text

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "sub" / "state.json"
            atomic_write_text(target, '{"ok": true}', encoding="utf-8")
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})
            self.assertEqual(list(target.parent.glob("*.tmp")), [])

            # Error leaves original file intact and cleans up temp file
            with patch("os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    atomic_write_text(target, '{"ok": false}', encoding="utf-8")
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})
            self.assertEqual(list(target.parent.glob("*.tmp")), [])

            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path):
                cfg = AppConfig(output_dir=str(Path(td) / "out"))
                cfg.save()
                self.assertTrue(cfg_path.exists())
                self.assertEqual(list(Path(td).glob("*.tmp")), [])

                dlg = sd_mod.SettingsDialog(cfg)
                try:
                    dlg.ed_out_dir.setText("   ")
                    with patch.object(sd_mod.QMessageBox, "warning") as mock_warn:
                        dlg._on_accept()
                        mock_warn.assert_called_once()
                    self.assertEqual(dlg.cfg.output_dir, str(Path(td) / "out"))
                finally:
                    dlg.close()
                    dlg.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_cad_ingest_recover_wmf_env_ascii_stage_and_mpl_cleanup(self):
        import bp2sw.cad_ingest as ci_mod
        import ezdxf
        from ezdxf import recover as ezdxf_recover
        from ezdxf.addons.drawing import Frontend
        from matplotlib.figure import Figure

        with tempfile.TemporaryDirectory() as td:
            # 1) WMF PowerShell passes path with curly quote via env, zero interpolation
            src_wmf = Path(td) / "part’quote.wmf"
            out_png = Path(td) / "out’quote.png"
            src_wmf.write_bytes(b"fake-wmf")
            captured = {}

            def fake_run(cmd, **kw):
                captured["cmd"] = cmd
                captured["env"] = kw.get("env", {})
                out_png.write_bytes(b"png")
                return MagicMock(returncode=0, stderr="", stdout="")

            with patch("bp2sw.cad_ingest.Image.open", side_effect=OSError("pillow fail")), \
                 patch.object(ci_mod.subprocess, "run", side_effect=fake_run):
                ci_mod._render_wmf_emf(str(src_wmf), str(out_png))
            ps_script = captured["cmd"][3]
            self.assertNotIn("part’quote", ps_script)
            self.assertIn("$env:BP2SW_WMF_SRC", ps_script)
            self.assertIn("$env:BP2SW_WMF_OUT", ps_script)
            self.assertEqual(captured["env"]["BP2SW_WMF_SRC"], os.path.abspath(str(src_wmf)))
            self.assertEqual(captured["env"]["BP2SW_WMF_OUT"], os.path.abspath(str(out_png)))

            # 2) _convert_dwg_to_dxf uses ASCII staging dir outside non-ASCII output_dir
            non_ascii_dir = Path(td) / "中文缓存目录"
            non_ascii_dir.mkdir()
            src_dwg = non_ascii_dir / "图纸.dwg"
            src_dwg.write_bytes(b"dwg-data")
            out_dxf = non_ascii_dir / "图纸.dxf"
            stage_used = []

            def fake_acc_run(cmd, **kw):
                scr_path = Path(cmd[cmd.index("/s") + 1])
                stage_used.append(scr_path.parent)
                self.assertTrue(str(scr_path).isascii())
                self.assertTrue(str(cmd[cmd.index("/i") + 1]).isascii())
                tmp_dxf = scr_path.parent / "out_k1.dxf"
                tmp_dxf.write_text("0\nSECTION\n" + " " * 120 + "0\nEOF\n", encoding="ascii")
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch.object(ci_mod, "find_accoreconsole", return_value="accoreconsole.exe"), \
                 patch.object(ci_mod.subprocess, "run", side_effect=fake_acc_run):
                res_dxf = ci_mod._convert_dwg_to_dxf(str(src_dwg), str(out_dxf), non_ascii_dir, "k1")
            self.assertEqual(res_dxf, str(out_dxf))
            self.assertTrue(out_dxf.exists())
            self.assertTrue(stage_used and not stage_used[0].exists())

            # 3) ezdxf.recover fallback and matplotlib Figure.clear() cleanup on error
            dxf_file = Path(td) / "sample.dxf"
            dxf_doc = ezdxf.new()
            dxf_doc.modelspace().add_line((0, 0), (10, 0))
            dxf_doc.saveas(str(dxf_file))

            events = []
            orig_clear = Figure.clear

            def spy_clear(fig_self, *args, **kwargs):
                events.append("clear")
                return orig_clear(fig_self, *args, **kwargs)

            def fail_draw(*args, **kwargs):
                events.append("draw_fail")
                raise RuntimeError("render boom")

            with patch("ezdxf.readfile", side_effect=ValueError("corrupt")), \
                 patch.object(ezdxf_recover, "readfile", wraps=ezdxf_recover.readfile) as mock_rec, \
                 patch.object(Frontend, "draw_layout", side_effect=fail_draw), \
                 patch.object(Figure, "clear", spy_clear):
                with self.assertRaisesRegex(RuntimeError, "render boom"):
                    ci_mod._parse_and_render_dxf(str(dxf_file), str(Path(td) / "bad.png"))
                mock_rec.assert_called_once_with(str(dxf_file))
                self.assertIn("draw_fail", events)
                self.assertEqual(events[-1], "clear")

    def test_sw_engine_scale_ast_select_plane_save_and_subdir(self):
        from bp2sw.sw_engine import SolidWorksEngine, _validate_custom_script_ast, parse_scale

        # parse_scale rejects zero denominators/numerators
        self.assertEqual(parse_scale("1:0"), (1.0, 1.0))
        self.assertEqual(parse_scale("0:1"), (1.0, 1.0))
        self.assertEqual(parse_scale("2:5"), (2.0, 5.0))

        # AST validation
        _validate_custom_script_ast("import math\nfrom math import sin\nx = sin(1.0)\n")
        for bad in (
            "import os\n",
            "from subprocess import Popen\n",
            "x = ().__class__.__bases__[0].__subclasses__()\n",
            "open('a.txt', 'w')\n",
            "eval('1+1')\n",
            'win32com.client.Dispatch("WScript.Shell").Run("cmd.exe")\n',
            "pythoncom.CoInitialize()\n",
        ):
            with self.assertRaises(ValueError):
                _validate_custom_script_ast(bad)

        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(output_dir=td, export_sldprt=True, export_slddrw=False, export_pdf=False)
            eng = SolidWorksEngine(cfg, manage_com=False)

            # _save_doc failure detection
            bad_doc = MagicMock()
            bad_doc.SaveAs.return_value = False
            with self.assertRaisesRegex(RuntimeError, "保存 测试件 失败"):
                eng._save_doc(bad_doc, str(Path(td) / "f.SLDPRT"), "测试件")

            zero_doc = MagicMock()
            zero_path = Path(td) / "empty.SLDPRT"

            def write_empty(p):
                Path(p).write_bytes(b"")
                return 0

            zero_doc.SaveAs.side_effect = write_empty
            with self.assertRaisesRegex(RuntimeError, "缺失或为空"):
                eng._save_doc(zero_doc, str(zero_path), "空件")

            # select_plane helper in _run_custom_script accepts single string & lowercase
            fake_doc = MagicMock()
            selected_planes = []
            with patch.object(eng, "_select_plane", side_effect=lambda _d, k: selected_planes.append(k) or True):
                eng._run_custom_script(fake_doc, "select_plane(doc, 'Top Plane')\nselect_plane(doc, 'right plane')\n", [])
            self.assertEqual(selected_planes, ["top", "right"])
            with self.assertRaisesRegex(ValueError, "win32com"):
                eng._run_custom_script(
                    fake_doc,
                    'win32com.client.Dispatch("WScript.Shell").Run("cmd.exe")\n',
                    [],
                )
            # Confirm safe VARIANT helper works without exposing win32com/pythoncom modules
            eng._run_custom_script(fake_doc, "v = make_variant(VT_ARRAY | VT_R8, [0.0, 0.0, 0.0])\n", [])

            # output_subdir & preview_tag disambiguation
            saved_paths = []
            tpl_file = Path(td) / "part.prtdot"
            tpl_file.write_bytes(b"tpl")
            cfg.part_template = str(tpl_file)

            fake_part = MagicMock()
            fake_part.GetTitle.return_value = "Part1"
            fake_part.GetModelViewNames.return_value = ["*Isometric"]
            fake_part.FirstFeature = None
            fake_part.GetPartBox.return_value = [0, 0, 0, 0.1, 0.1, 0.01]
            mp = MagicMock()
            mp.Mass = 1.25
            fake_part.Extension.CreateMassProperty2 = mp

            def fake_save(p):
                saved_paths.append(p)
                Path(p).parent.mkdir(parents=True, exist_ok=True)
                Path(p).write_bytes(b"content")
                return True

            fake_part.SaveAs.side_effect = fake_save
            fake_sw = MagicMock()
            fake_sw.RevisionNumber = "34.0.0"
            fake_sw.NewDocument.return_value = fake_part
            eng.sw = fake_sw

            spec = BlueprintSpec(
                drawing_number="SUB-01",
                part_name="底板",
                material="Q235-A",
                category="custom_script",
            )
            out = eng.build_part_and_drawing(
                spec,
                custom_script="x = 1\n",
                output_subdir="GroupA/SubB",
                preview_tag="task99",
            )
            self.assertIn("GroupA_SubB", out.part_path)
            self.assertTrue(out.preview_3d_path.endswith("_task99_3d.png"))
            self.assertTrue(Path(out.part_path).exists())

            # output_subdir=".." must NOT escape parts_dir
            out_dotdot = eng.build_part_and_drawing(
                spec,
                custom_script="x = 1\n",
                output_subdir="..",
                preview_tag="dotdot",
            )
            self.assertTrue(
                Path(out_dotdot.part_path).resolve().is_relative_to(cfg.resolve_parts_dir().resolve())
            )
            self.assertEqual(Path(out_dotdot.part_path).parent.resolve(), cfg.resolve_parts_dir().resolve())

    def test_retire_qthread_prunes_on_finished(self):
        import bp2sw.gui.main_window as mw_mod
        from PySide6.QtCore import QThread

        class _SlowDoneThread(QThread):
            def run(self):
                time.sleep(0.05)

        t = _SlowDoneThread()
        mw_mod._retire_qthread(t)
        self.assertIn(t, mw_mod._RETIRING_QTHREADS)
        t.start()
        deadline = time.time() + 2.0
        while t in mw_mod._RETIRING_QTHREADS and time.time() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(t.wait(1000))
        self.app.processEvents()
        _drain_qt_deletes(self.app)
        self.assertNotIn(t, mw_mod._RETIRING_QTHREADS)

    def test_updater_safe_zip_sha256_asset_match_and_ps1(self):
        import zipfile
        from bp2sw.updater import (
            UpdateInfo,
            _safe_extract_zip,
            _verify_sha256,
            download_and_prepare_update,
            parse_release_payload,
        )

        # 1) _safe_extract_zip blocks traversal & absolute paths
        with tempfile.TemporaryDirectory() as td:
            extract_dir = Path(td) / "ext"
            extract_dir.mkdir()
            for bad_name in ("../escape.txt", "/abs.txt", "C:/win.txt", "a/../../escape.txt"):
                zp = Path(td) / "bad.zip"
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr(bad_name, "evil")
                with zipfile.ZipFile(zp, "r") as zf:
                    with self.assertRaises(RuntimeError, msg=f"Should reject {bad_name}"):
                        _safe_extract_zip(zf, extract_dir)

            ok_zip = Path(td) / "ok.zip"
            with zipfile.ZipFile(ok_zip, "w") as zf:
                zf.writestr("app/main.py", "print(1)")
            with zipfile.ZipFile(ok_zip, "r") as zf:
                _safe_extract_zip(zf, extract_dir)
            self.assertTrue((extract_dir / "app" / "main.py").exists())

            # 2) _verify_sha256 fails closed on empty / malformed hash
            sample = Path(td) / "pkg.zip"
            sample.write_bytes(b"abc")
            for bad_hash in (b"", b"not-a-hash", b"zzzz" * 16):
                with patch("bp2sw.updater._http_get_bytes", return_value=bad_hash):
                    with self.assertRaises(RuntimeError):
                        _verify_sha256(sample, "https://example.com/pkg.sha256")

            # 3) parse_release_payload matches .sha256 specifically to asset_name
            payload = {
                "tag_name": "v1.3.0",
                "assets": [
                    {"name": "other-tool.zip.sha256", "browser_download_url": "https://ex/other.sha256", "size": 64},
                    {"name": "Blueprint2SolidWorksStudio-v1.3.0-win64.zip", "browser_download_url": "https://ex/app.zip", "size": 100},
                    {"name": "Blueprint2SolidWorksStudio-v1.3.0-win64.zip.sha256", "browser_download_url": "https://ex/app.sha256", "size": 64},
                ],
            }
            info = parse_release_payload(payload)
            self.assertEqual(info.sha256_url, "https://ex/app.sha256")

            # 4) Frozen mode generates .ps1 with Wait-Process -Id and _internal /MIR
            def fake_dl(_url, dest, **_kw):
                with zipfile.ZipFile(dest, "w") as zf:
                    zf.writestr("pkg/Blueprint2SolidWorksStudio.exe", "exe")
                    zf.writestr("pkg/_internal/base.dll", "dll")
                return dest

            with patch("bp2sw.updater.is_frozen_app", return_value=True), \
                 patch("bp2sw.updater._download_file", side_effect=fake_dl), \
                 patch("bp2sw.updater._verify_sha256", return_value=None):
                mode, script_path = download_and_prepare_update(
                    UpdateInfo(
                        version="1.3.0",
                        tag_name="v1.3.0",
                        name="v1.3.0",
                        html_url="https://ex/rel",
                        release_notes="notes",
                        published_at="2026-12-28",
                        asset_name="Blueprint2SolidWorksStudio-v1.3.0-win64.zip",
                        asset_url="https://ex/app.zip",
                        sha256_url="https://ex/app.sha256",
                    )
                )
            self.assertEqual(mode, "frozen_ps1")
            self.assertTrue(script_path.endswith(".ps1"))
            ps1_txt = Path(script_path).read_text(encoding="utf-8-sig")
            self.assertIn(f"Wait-Process -Id {os.getpid()}", ps1_txt)
            self.assertIn("/MIR", ps1_txt)
            self.assertIn("_internal", ps1_txt)

            # 5) Frozen mode fails closed when sha256_url is missing
            with patch("bp2sw.updater.is_frozen_app", return_value=True):
                with self.assertRaisesRegex(RuntimeError, "缺少 .sha256"):
                    download_and_prepare_update(
                        UpdateInfo(
                            version="1.3.0",
                            tag_name="v1.3.0",
                            name="v1.3.0",
                            html_url="https://ex/rel",
                            release_notes="notes",
                            published_at="2026-12-28",
                            asset_name="Blueprint2SolidWorksStudio-v1.3.0-win64.zip",
                            asset_url="https://ex/app.zip",
                            sha256_url="",
                        )
                    )

            # 6) Traversal asset_name is sanitized strictly inside stage_root
            seen_dests = []

            def fake_dl_track(_url, dest, **_kw):
                seen_dests.append(Path(dest))
                with zipfile.ZipFile(dest, "w") as zf:
                    zf.writestr("pkg/Blueprint2SolidWorksStudio.exe", "exe")
                return dest

            with patch("bp2sw.updater.is_frozen_app", return_value=True), \
                 patch("bp2sw.updater._download_file", side_effect=fake_dl_track), \
                 patch("bp2sw.updater._verify_sha256", return_value=None):
                download_and_prepare_update(
                    UpdateInfo(
                        version="1.3.0",
                        tag_name="v1.3.0",
                        name="v1.3.0",
                        html_url="https://ex/rel",
                        release_notes="notes",
                        published_at="2026-12-28",
                        asset_name="../../evil.zip",
                        asset_url="https://ex/app.zip",
                        sha256_url="https://ex/app.sha256",
                    )
                )
            stage_root = (Path(tempfile.gettempdir()) / "bp2sw_auto_update").resolve()
            self.assertEqual(len(seen_dests), 1)
            self.assertTrue(seen_dests[0].resolve().is_relative_to(stage_root))
            self.assertEqual(seen_dests[0].name, "evil.zip")

            # 7) Source mode quotes $mainPy safely for paths with spaces
            def fake_src_dl(_url, dest, **_kw):
                with zipfile.ZipFile(dest, "w") as zf:
                    zf.writestr("repo/main.py", "print(1)")
                return dest

            with patch("bp2sw.updater.is_frozen_app", return_value=False), \
                 patch("bp2sw.updater._download_file", side_effect=fake_src_dl):
                src_mode, src_script = download_and_prepare_update(
                    UpdateInfo(
                        version="1.3.0",
                        tag_name="v1.3.0",
                        name="v1.3.0",
                        html_url="https://ex/rel",
                        release_notes="notes",
                        published_at="2026-12-28",
                        zipball_url="https://ex/src.zip",
                    )
                )
            self.assertEqual(src_mode, "source_ps1")
            src_ps1_txt = Path(src_script).read_text(encoding="utf-8-sig")
            self.assertIn("Start-Process -FilePath $pyExe -ArgumentList ('\"' + $mainPy + '\"') | Out-Null", src_ps1_txt)

    def test_folder_scanner_fallback_when_cad_group_unchecked(self):
        from bp2sw.folder_scanner import collect_selected_files, scan_folders

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "pack"
            root.mkdir()
            (root / "P-2001.dwg").write_bytes(b"dwg")
            (root / "P-2001.jpg").write_bytes(b"jpg")
            (root / "P-2001.wmf").write_bytes(b"wmf")

            res = scan_folders([str(root)])
            self.assertEqual(res.duplicate_same_dir_skipped, 2)
            keys = {os.path.normcase(os.path.abspath(str(root)))}

            # Default keeps DWG
            f_all, _ = collect_selected_files(res.roots, keys, enabled_groups=None)
            self.assertEqual([Path(f.path).name for f in f_all], ["P-2001.dwg"])

            # Unchecking CAD falls back to JPG (higher priority than WMF)
            f_no_cad, _ = collect_selected_files(res.roots, keys, enabled_groups={"image", "wmf", "doc"})
            self.assertEqual([Path(f.path).name for f in f_no_cad], ["P-2001.jpg"])
            self.assertEqual(res.roots[0].total_files({"image", "wmf", "doc"}), 1)

            # Unchecking both CAD and image falls back to WMF
            f_wmf, _ = collect_selected_files(res.roots, keys, enabled_groups={"wmf"})
            self.assertEqual([Path(f.path).name for f in f_wmf], ["P-2001.wmf"])

    def test_agents_workers_cancel_schema_quarantine_proxy_and_com_balance(self):
        import concurrent.futures
        from bp2sw.gemini_agent import GeminiBlueprintAgent
        from bp2sw.workers import SolidWorksQueueWorker

        with tempfile.TemporaryDirectory() as td:
            # 1) Sticky global cancel does NOT cancel ignore_global_cancel=True agent
            AntigravityCLIAgent.cancel_all_running()
            try:
                cfg = AppConfig(output_dir=td, ai_engine="antigravity_cli")
                global_agent = AntigravityCLIAgent(cfg)
                worker_agent = AntigravityCLIAgent(cfg, ignore_global_cancel=True)
                self.assertTrue(global_agent._is_cancelled())
                self.assertFalse(worker_agent._is_cancelled())
                ev = __import__("threading").Event()
                ev.set()
                self.assertTrue(worker_agent._is_cancelled(cancel_event=ev))
            finally:
                AntigravityCLIAgent.reset_cancel()

            # 2) Concurrent schema writes stay valid JSON
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                futs = [ex.submit(AntigravityBridgeManager.write_schemas, td) for _ in range(12)]
                for f in futs:
                    spec_p, qa_p = f.result()
                    self.assertIn("properties", json.loads(spec_p.read_text(encoding="utf-8")))
                    self.assertIn("properties", json.loads(qa_p.read_text(encoding="utf-8")))

            # 3) Malformed bridge JSON quarantined into results_failed/ and qa_results_failed/
            dirs = AntigravityBridgeManager.ensure_dirs(td)
            bad_spec = dirs["results"] / "bad.json"
            bad_qa = dirs["qa_results"] / "bad_qa.json"
            bad_spec.write_text("{not valid", encoding="utf-8")
            bad_qa.write_text("{not valid", encoding="utf-8")
            specs, qas, errs = AntigravityBridgeManager.poll_results(td)
            self.assertEqual((specs, qas), ([], []))
            self.assertEqual(len(errs), 2)
            self.assertFalse(bad_spec.exists())
            self.assertTrue((dirs["failed"] / "bad.json").exists())
            self.assertFalse(bad_qa.exists())
            self.assertTrue((dirs["qa_failed"] / "bad_qa.json").exists())
            # Second poll reports zero errors (no 1.5s spam)
            _s2, _q2, errs2 = AntigravityBridgeManager.poll_results(td)
            self.assertEqual(errs2, [])

            # 4) GeminiBlueprintAgent._build_client uses client_args proxy without mutating os.environ
            old_http = os.environ.pop("HTTP_PROXY", None)
            old_https = os.environ.pop("HTTPS_PROXY", None)
            try:
                g_cfg = AppConfig(gemini_api_key="test-key", http_proxy="http://127.0.0.1:7890")
                with patch("bp2sw.gemini_agent.genai.Client") as mock_client:
                    GeminiBlueprintAgent(g_cfg)._build_client()
                    _args, kwargs = mock_client.call_args
                    self.assertEqual(kwargs["http_options"]["client_args"], {"proxy": "http://127.0.0.1:7890"})
                self.assertNotIn("HTTP_PROXY", os.environ)
                self.assertNotIn("HTTPS_PROXY", os.environ)
            finally:
                if old_http is not None:
                    os.environ["HTTP_PROXY"] = old_http
                if old_https is not None:
                    os.environ["HTTPS_PROXY"] = old_https

            # 5) Balanced CoInitialize / CoUninitialize in SolidWorksQueueWorker.run()
            import pythoncom
            from bp2sw.sw_engine import SolidWorksEngine

            w_cfg = AppConfig(output_dir=td, ai_engine="gemini_api")
            worker = SolidWorksQueueWorker(w_cfg)
            com_events = []
            try:
                with patch.object(pythoncom, "CoInitialize", side_effect=lambda: com_events.append("init")), \
                     patch.object(pythoncom, "CoUninitialize", side_effect=lambda: com_events.append("uninit")), \
                     patch.object(SolidWorksEngine, "connect", return_value=(False, "mock")):
                    worker.start()
                    self.assertTrue(worker.shutdown(3000))
            finally:
                worker.shutdown(3000)
                worker.deleteLater()
                _drain_qt_deletes(self.app)
            self.assertEqual(com_events, ["init", "uninit"])

            # 6) enqueue_check_connection / enqueue_open_file after clear_pending_builds() must NOT
            # clear the in-flight build's cancel event, and build must be skipped after script gen returns.
            import threading
            from bp2sw.schemas import CustomScriptResponse

            started_gen = threading.Event()
            release_gen = threading.Event()
            observed_cancel_states = []
            build_called = []
            failed_msgs = []

            class _FakeCancelAgent(AntigravityCLIAgent):
                def __init__(self, cfg):
                    self.cfg = cfg

                def is_available(self):
                    return True, "ok"

                def generate_custom_sw_script(self, spec, cancel_event=None, **kwargs):
                    started_gen.set()
                    release_gen.wait(timeout=5.0)
                    observed_cancel_states.append(cancel_event.is_set() if cancel_event is not None else None)
                    return CustomScriptResponse(explanation="ok", python_code="pass")

            custom_spec = BlueprintSpec(
                drawing_number="CS-CANCEL-1",
                part_name="Bracket",
                material="Q235",
                category="custom_script",
            )
            t_cancel = TaskRecord(
                task_id="c1",
                drawing_number="CS-CANCEL-1",
                part_name="Bracket",
                image_path="",
                spec_json=custom_spec.model_dump_json(),
            )
            from PySide6.QtCore import Qt

            w_cfg_cancel = AppConfig(output_dir=td, ai_engine="antigravity_cli")
            w_cancel = SolidWorksQueueWorker(w_cfg_cancel)
            w_cancel.task_failed.connect(
                lambda _tid, err: failed_msgs.append(err),
                Qt.ConnectionType.DirectConnection,
            )
            fake_cli_agent = _FakeCancelAgent(w_cfg_cancel)
            try:
                with patch("bp2sw.workers._make_agent", return_value=fake_cli_agent), \
                     patch.object(AntigravityCLIAgent, "is_available", return_value=(True, "ok")), \
                     patch.object(SolidWorksEngine, "connect", return_value=(True, "ok")), \
                     patch.object(SolidWorksEngine, "open_document_in_ui"), \
                     patch.object(SolidWorksEngine, "build_part_and_drawing", side_effect=lambda *a, **kw: build_called.append(1)):
                    w_cancel.start()
                    self.assertTrue(w_cancel.enqueue_build(t_cancel))
                    self.assertTrue(started_gen.wait(timeout=5.0))
                    w_cancel.clear_pending_builds()
                    w_cancel.enqueue_check_connection()
                    w_cancel.enqueue_open_file(str(Path(td) / "dummy.SLDPRT"))
                    release_gen.set()
                    self.assertTrue(w_cancel.shutdown(4000))
            finally:
                release_gen.set()
                w_cancel.shutdown(4000)
                w_cancel.deleteLater()
                _drain_qt_deletes(self.app)
            self.assertEqual(observed_cancel_states, [True])
            self.assertEqual(build_called, [])
            self.assertTrue(any("取消" in m for m in failed_msgs), f"expected cancel failure, got {failed_msgs}")

    def test_mainwindow_cache_batch_save_autoqa_escape_and_bridge_timer(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from PySide6.QtCore import QObject, Signal
        from bp2sw.sw_engine import BuildOutput

        class _FakeSW(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg

            def start(self):
                pass

            def shutdown(self, timeout_ms=4000):
                return True

            def update_config(self, cfg):
                self.cfg = cfg

            def enqueue_build(self, task, high_priority=False):
                return True

            def clear_pending_builds(self):
                return 0

            def enqueue_check_connection(self):
                return True

            def is_busy_with_builds(self):
                return False

            def active_build_task_id(self):
                return None

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            out_dir = Path(td) / "out"
            out_dir.mkdir()
            img = Path(td) / "bp.png"
            img.write_bytes(b"png")

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", _FakeSW), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(out_dir), auto_check_updates=False, ai_engine="antigravity_cli").save()
                win = mw_mod.MainWindow()
                try:
                    # 1) bridge_timer paused when not in bridge mode, active when switched
                    self.assertFalse(win.bridge_timer.isActive())
                    win.cb_engine_bar.setCurrentIndex(win._engine_keys.index("antigravity_bridge"))
                    self.assertTrue(win.bridge_timer.isActive())
                    win.cb_engine_bar.setCurrentIndex(win._engine_keys.index("antigravity_cli"))
                    self.assertFalse(win.bridge_timer.isActive())

                    # 2) _has_valid_spec caches result across repeated refreshes
                    spec_json = BlueprintSpec(
                        drawing_number="C-01",
                        part_name="底板",
                        material="Q235-A",
                        category="plate_with_holes",
                        plate=PlateSpec(length_mm=50, width_mm=50, thickness_mm=5),
                    ).model_dump_json()
                    t1 = TaskRecord(task_id="c1", drawing_number="C-01", image_path=str(img), spec_json=spec_json)
                    t2 = TaskRecord(task_id="c2", drawing_number="C-02", image_path=str(img), spec_json=spec_json)
                    win.tasks = [t1, t2]
                    win.task_map = {t1.task_id: t1, t2.task_id: t2}
                    win._rebuild_table()
                    with patch.object(TaskRecord, "get_spec", wraps=t1.get_spec) as mock_get:
                        win._refresh_selection_and_pipeline_counts()
                        win._refresh_selection_and_pipeline_counts()
                        self.assertEqual(mock_get.call_count, 0)

                    # 3) Batch _dispatch_sw saves state once
                    with patch.object(win, "_save_state", wraps=win._save_state) as mock_save:
                        win._dispatch_sw([t1, t2])
                        self.assertEqual(mock_save.call_count, 1)

                    # 4) auto_qa_after_sw skipped silently in 3D-only mode without popup
                    win.cfg.auto_qa_after_sw = True
                    out_3d_only = BuildOutput(
                        part_path=str(out_dir / "a.SLDPRT"),
                        drawing_path="",
                        pdf_path="",
                        preview_3d_path="",
                        preview_drw_path="",
                        calculated_mass_kg=1.0,
                        features=[],
                        log_lines=[],
                    )
                    with patch.object(mw_mod.QMessageBox, "information") as mock_info:
                        win._on_sw_finished("c1", out_3d_only, "")
                        mock_info.assert_not_called()

                    # 5) lbl_summary escapes < and & in all dynamic fields
                    t_xss = TaskRecord(
                        task_id="x1",
                        drawing_number="<D1&2>",
                        part_name="<b>Part</b>",
                        material="A&B<C>",
                        source_group="G<1>&2",
                        notes="n<1>&2",
                        image_path="",
                    )
                    win._show_task_details(t_xss)
                    summary_html = win.lbl_summary.text()
                    self.assertIn("&lt;D1&amp;2&gt;", summary_html)
                    self.assertIn("&lt;b&gt;Part&lt;/b&gt;", summary_html)
                    self.assertIn("A&amp;B&lt;C&gt;", summary_html)
                    self.assertIn("G&lt;1&gt;&amp;2", summary_html)
                    self.assertIn("n&lt;1&gt;&amp;2", summary_html)
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)


def tearDownModule() -> None:
    """Deterministically destroy leftover Qt objects before Python/shiboken finalization."""
    if "PySide6.QtWidgets" not in sys.modules:
        return
    from PySide6.QtCore import QThreadPool
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return
    QThreadPool.globalInstance().waitForDone(5000)
    for widget in list(app.topLevelWidgets()):
        try:
            widget.close()
        except Exception:
            pass
        try:
            widget.deleteLater()
        except Exception:
            pass
    for _ in range(2):
        gc.collect()
        _drain_qt_deletes(app)


if __name__ == "__main__":
    unittest.main(verbosity=2)
