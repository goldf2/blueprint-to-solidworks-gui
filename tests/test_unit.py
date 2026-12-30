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
        self.assertEqual(self.win.btn_qa_batch.text(), "3. 视觉质检 (0)")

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
        from PySide6.QtWidgets import QAbstractButton, QLabel, QListWidget, QMenu, QTabWidget, QTreeWidget
        from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog
        from bp2sw.gui.image_viewer import ImageViewerWidget
        from bp2sw.gui.main_window import (
            AntigravityBridgeDialog,
            ReconciliationReportDialog,
            RestoreBackupDialog,
        )
        from bp2sw.gui.project_panel import ProjectExplorerPanel
        from bp2sw.gui.settings_dialog import SettingsDialog
        from bp2sw.gui.update_dialog import UpdateDialog
        from bp2sw.gui.workspace_wizard import WorkspaceWizardDialog
        from bp2sw.project_store import (
            BackupInfo,
            EquipmentProjectPackage,
            ReconcileExactHit,
            ReconcileMissingItem,
            ReconcileModifiedItem,
            ReconcileMovedItem,
            ReconcileNewItem,
            ReconciliationReport,
        )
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
            for lw in root_widget.findChildren(QListWidget):
                for i in range(lw.count()):
                    found.append(("QListWidgetItem", lw.item(i).text()))
            for tree in root_widget.findChildren(QTreeWidget):
                def _walk_tree(it):
                    found.append(("QTreeWidgetItem", it.text(0)))
                    for c_idx in range(it.childCount()):
                        _walk_tree(it.child(c_idx))
                for t_idx in range(tree.topLevelItemCount()):
                    _walk_tree(tree.topLevelItem(t_idx))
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
            import_destination_hint="当前处于【临时/目录模式】— 原始图纸将保留在原目录不复制。",
        )
        sample_pkg_dir = self.tmp_dir / "AuditPkg.bp2sw"
        sample_pkg = EquipmentProjectPackage(sample_pkg_dir, create_if_missing=True, decorate=False)
        dlg_wizard = WorkspaceWizardDialog(
            active_package_path=str(sample_pkg.root),
            active_task_count=2,
            recent_packages=[str(sample_pkg.root)],
            show_on_startup=True,
            standalone_output_dir=str(self.tmp_dir / "out"),
            parent=self.win,
        )
        panel_pkg = ProjectExplorerPanel(parent=self.win)
        panel_pkg.refresh_state(
            active_package=sample_pkg,
            tasks=[],
            recent_packages=[str(sample_pkg.root)],
            output_dir=str(sample_pkg.root),
        )
        sample_report = ReconciliationReport(
            exact_hits=[ReconcileExactHit("t1", "P-01", "P-01.png", "a" * 32, "folder_manifest")],
            modified_files=[ReconcileModifiedItem("t2", "P-02", "P-02.png", "b" * 32, "c" * 32, "同目录同名文件")],
            missing_files=[ReconcileMissingItem(str(self.tmp_dir), "P-03.png", "P-03", "法兰", "d" * 32)],
            moved_files=[ReconcileMovedItem(str(self.tmp_dir), "P-04.png", str(self.tmp_dir / "sub" / "P-04.png"), "P-04", "e" * 32)],
            new_files=[ReconcileNewItem("t5", "P-05", "P-05.png", "f" * 32)],
        )
        dlg_reconcile = ReconciliationReportDialog(sample_report, parent=self.win)
        dlg_restore = RestoreBackupDialog(
            [BackupInfo(self.tmp_dir / "demo_20261229_100000_000.db", "demo_20261229_100000_000.db", 4096, "2026-12-29 10:00:00.000")],
            parent=self.win,
        )
        viewer = ImageViewerWidget(allow_rotate=True, empty_hint="Empty")

        try:
            for name, widget in (
                ("MainWindow", self.win),
                ("SettingsDialog", dlg_settings),
                ("UpdateDialog", dlg_update),
                ("AntigravityBridgeDialog", dlg_bridge),
                ("MultiFolderImportDialog", dlg_multi),
                ("WorkspaceWizardDialog", dlg_wizard),
                ("ProjectExplorerPanel", panel_pkg),
                ("ReconciliationReportDialog", dlg_reconcile),
                ("RestoreBackupDialog", dlg_restore),
                ("ImageViewerWidget", viewer),
            ):
                for kind, text in collect_texts(widget):
                    self.assertIsNone(
                        emoji_re.search(text),
                        f"Emoji found in {name} {kind}: {text!r}",
                    )
        finally:
            viewer.close()
            panel_pkg.close()
            dlg_wizard.close()
            sample_pkg.close()
            dlg_restore.close()
            dlg_reconcile.close()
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
        self._orig_spawn_stagger_s = AntigravityCLIAgent._spawn_stagger_s
        self._orig_last_spawn_monotonic = AntigravityCLIAgent._last_spawn_monotonic
        AntigravityCLIAgent._spawn_stagger_s = 0.0
        AntigravityCLIAgent._last_spawn_monotonic = 0.0
        with AntigravityCLIAgent._agents_lock:
            AntigravityCLIAgent._agents_cache.clear()
        AntigravityCLIAgent.reset_cancel()

    def tearDown(self):
        AntigravityCLIAgent._spawn_stagger_s = self._orig_spawn_stagger_s
        AntigravityCLIAgent._last_spawn_monotonic = self._orig_last_spawn_monotonic
        with AntigravityCLIAgent._agents_lock:
            AntigravityCLIAgent._agents_cache.clear()
        AntigravityCLIAgent.reset_cancel()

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

    def test_cold_start_model_cache_classification_and_socks5_retry_fallback(self):
        from bp2sw.antigravity_agent import is_transient_cli_error

        # Cold-start model-cache & plan errors
        self.assertTrue(is_transient_cli_error("Error: plan model not specified"))
        self.assertTrue(is_transient_cli_error("PLAN MODEL NOT SPECIFIED"))
        self.assertTrue(
            is_transient_cli_error(
                'model "gemini-helium-medium" is not recognized as a known model'
            )
        )
        self.assertTrue(
            is_transient_cli_error(
                'model "claude-sonnet-4-6" is not recognized as a known model'
            )
        )
        self.assertTrue(
            is_transient_cli_error(
                "selected model is not recognized as a known model",
                configured_model="GEMINI-4-NEON-HIGH",
            )
        )
        self.assertTrue(
            is_transient_cli_error(
                'model "claude-sonnet-4-6" is not recognized as a known model',
                configured_model="claude-sonnet-4-6",
            )
        )

        # Genuine typo models, empty model, quota, and cancel MUST NOT retry
        self.assertFalse(
            is_transient_cli_error(
                'model "totally-fake-xyz" is not recognized as a known model'
            )
        )
        self.assertFalse(
            is_transient_cli_error(
                "selected model is not recognized as a known model",
                configured_model="gemini-unlisted-typo",
            )
        )
        self.assertFalse(
            is_transient_cli_error(
                'model "nonexistent-foo-model" is not recognized as a known model',
                configured_model="nonexistent-foo-model",
            )
        )
        self.assertFalse(
            is_transient_cli_error(
                'model "totally-fake-xyz" is not recognized as a known model (try gemini-helium-medium)',
                configured_model="totally-fake-xyz",
            )
        )
        self.assertFalse(
            is_transient_cli_error(
                "selected model is not recognized as a known model",
                configured_model="",
            )
        )
        self.assertFalse(
            is_transient_cli_error(
                "code 429: plan model not specified",
                configured_model="gemini-helium-medium",
            )
        )
        self.assertFalse(
            is_transient_cli_error(
                "任务已被用户取消：plan model not specified",
                configured_model="gemini-helium-medium",
            )
        )

        def _make_proc(returncode=0, stdout="", stderr=""):
            p = MagicMock()
            p.returncode = returncode
            p.communicate.return_value = (stdout, stderr)
            return p

        base_env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        ok_out = json.dumps({"status": "SUCCESS", "response": '{"ok": true}'})

        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")

            # 1. Known model cache miss triggers retry with SOCKS5 loopback proxy + progress log
            cfg_known = AppConfig(
                output_dir=td,
                agy_model="gemini-helium-medium",
                http_proxy="http://127.0.0.1:7897",
            )
            agent_known = AntigravityCLIAgent(cfg_known)
            seen_envs = []
            procs = [
                _make_proc(
                    returncode=1,
                    stderr='model "gemini-helium-medium" is not recognized as a known model',
                ),
                _make_proc(returncode=0, stdout=ok_out),
            ]

            def _capture_popen(cmd, **kwargs):
                seen_envs.append(dict(kwargs.get("env") or {}))
                return procs[len(seen_envs) - 1]

            msgs = []
            with patch.dict(os.environ, base_env, clear=True), \
                 patch.object(agent_known, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent_known, "_sleep_interruptible", return_value=True), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=_capture_popen):
                res = agent_known._run_agy("hi", schema, [td], progress_cb=msgs.append)
            self.assertEqual(res, {"ok": True})
            self.assertEqual(len(seen_envs), 2)
            self.assertEqual(seen_envs[0]["HTTP_PROXY"], "http://127.0.0.1:7897")
            self.assertEqual(seen_envs[0]["HTTPS_PROXY"], "http://127.0.0.1:7897")
            self.assertNotIn("ALL_PROXY", seen_envs[0])
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
                self.assertEqual(seen_envs[1][key], "socks5://127.0.0.1:7897")
            self.assertEqual(seen_envs[1]["NO_PROXY"], "localhost,127.0.0.1")
            self.assertEqual(seen_envs[1]["no_proxy"], "localhost,127.0.0.1")
            self.assertTrue(
                any("自动重试 (1/2)" in m and "SOCKS5" in m for m in msgs),
                f"expected SOCKS5 retry log, got {msgs}",
            )

            # 2. "plan model not specified" retries with SOCKS5 loopback proxy
            cfg_plan = AppConfig(
                output_dir=td,
                agy_model="",
                http_proxy="http://localhost:7897",
            )
            agent_plan = AntigravityCLIAgent(cfg_plan)
            seen_plan_envs = []
            plan_procs = [
                _make_proc(returncode=1, stderr="Error: plan model not specified"),
                _make_proc(returncode=0, stdout=ok_out),
            ]

            def _capture_plan_popen(cmd, **kwargs):
                seen_plan_envs.append(dict(kwargs.get("env") or {}))
                return plan_procs[len(seen_plan_envs) - 1]

            with patch.dict(os.environ, base_env, clear=True), \
                 patch.object(agent_plan, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent_plan, "_sleep_interruptible", return_value=True), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=_capture_plan_popen):
                res_plan = agent_plan._run_agy("hi", schema, [td])
            self.assertEqual(res_plan, {"ok": True})
            self.assertEqual(len(seen_plan_envs), 2)
            self.assertEqual(seen_plan_envs[1]["HTTPS_PROXY"], "socks5://localhost:7897")
            self.assertEqual(seen_plan_envs[1]["ALL_PROXY"], "socks5://localhost:7897")

            # 3. Genuine typo model MUST NOT retry (Popen called once)
            cfg_typo = AppConfig(
                output_dir=td,
                agy_model="totally-fake-xyz",
                http_proxy="http://127.0.0.1:7897",
            )
            agent_typo = AntigravityCLIAgent(cfg_typo)
            with patch.dict(os.environ, base_env, clear=True), \
                 patch.object(agent_typo, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent_typo, "_sleep_interruptible", return_value=True), \
                 patch(
                     "bp2sw.antigravity_agent.subprocess.Popen",
                     side_effect=[
                         _make_proc(
                             returncode=1,
                             stderr='model "totally-fake-xyz" is not recognized as a known model',
                         ),
                         _make_proc(returncode=0, stdout=ok_out),
                     ],
                 ) as mock_typo_popen:
                with self.assertRaisesRegex(RuntimeError, "totally-fake-xyz"):
                    agent_typo._run_agy("hi", schema, [td])
            self.assertEqual(mock_typo_popen.call_count, 1)

            # 4. Non-loopback corporate proxy stays untouched on retry and does NOT claim SOCKS5 switch
            cfg_corp = AppConfig(
                output_dir=td,
                agy_model="gemini-helium-medium",
                http_proxy="http://corp:8080",
            )
            agent_corp = AntigravityCLIAgent(cfg_corp)
            corp_envs = []
            corp_procs = [
                _make_proc(returncode=1, stderr="fetchUserInfo: EOF"),
                _make_proc(returncode=0, stdout=ok_out),
            ]

            def _capture_corp_popen(cmd, **kwargs):
                corp_envs.append(dict(kwargs.get("env") or {}))
                return corp_procs[len(corp_envs) - 1]

            corp_msgs = []
            with patch.dict(os.environ, base_env, clear=True), \
                 patch.object(agent_corp, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent_corp, "_sleep_interruptible", return_value=True), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=_capture_corp_popen):
                res_corp = agent_corp._run_agy("hi", schema, [td], progress_cb=corp_msgs.append)
            self.assertEqual(res_corp, {"ok": True})
            self.assertEqual(corp_envs[1]["HTTPS_PROXY"], "http://corp:8080")
            self.assertNotIn("ALL_PROXY", corp_envs[1])
            self.assertTrue(any("自动重试 (1/2)" in m and "SOCKS5" not in m for m in corp_msgs))

    def test_run_agy_spawn_stagger_paces_concurrent_calls_and_honors_cancel(self):
        import concurrent.futures
        import threading

        self.assertGreater(self._orig_spawn_stagger_s, 0.0)
        self.assertAlmostEqual(self._orig_spawn_stagger_s, 2.5)

        ok_out = json.dumps({"status": "SUCCESS", "response": '{"ok": true}'})

        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td))

            # 1. Concurrent launches are staggered by _spawn_stagger_s
            stagger_s = 0.25
            AntigravityCLIAgent._spawn_stagger_s = stagger_s
            AntigravityCLIAgent._last_spawn_monotonic = 0.0
            spawn_times = []
            times_lock = threading.Lock()
            barrier = threading.Barrier(3)

            def _fake_popen(cmd, **kwargs):
                with times_lock:
                    spawn_times.append(time.monotonic())
                p = MagicMock()
                p.returncode = 0
                p.communicate.return_value = (ok_out, "")
                return p

            def _worker():
                barrier.wait(timeout=5.0)
                return agent._run_agy("hi", schema, [td])

            with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=_fake_popen):
                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
                    futs = [ex.submit(_worker) for _ in range(3)]
                    results = [f.result(timeout=5.0) for f in futs]

            self.assertEqual(results, [{"ok": True}] * 3)
            self.assertEqual(len(spawn_times), 3)
            spawn_times.sort()
            self.assertGreaterEqual(spawn_times[1] - spawn_times[0], stagger_s * 0.8)
            self.assertGreaterEqual(spawn_times[2] - spawn_times[1], stagger_s * 0.8)

            # 2. Pre-cancelled call does not reserve a slot or spawn Popen
            AntigravityCLIAgent._spawn_stagger_s = 2.0
            sentinel_ts = time.monotonic()
            AntigravityCLIAgent._last_spawn_monotonic = sentinel_ts
            pre_cancel = threading.Event()
            pre_cancel.set()
            with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen") as mock_pre_popen:
                with self.assertRaisesRegex(RuntimeError, "任务已被用户取消"):
                    agent._run_agy("hi", schema, [td], cancel_event=pre_cancel)
            mock_pre_popen.assert_not_called()
            self.assertEqual(AntigravityCLIAgent._last_spawn_monotonic, sentinel_ts)

            # 3. Cancellation while waiting in stagger gate aborts promptly without spawning Popen
            AntigravityCLIAgent._spawn_stagger_s = 2.5
            prior_ts = time.monotonic()
            AntigravityCLIAgent._last_spawn_monotonic = prior_ts
            cancel_ev = threading.Event()
            timer = threading.Timer(0.06, cancel_ev.set)
            t0 = time.monotonic()
            timer.start()
            try:
                with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                     patch("bp2sw.antigravity_agent.subprocess.Popen") as mock_cancel_popen:
                    with self.assertRaisesRegex(RuntimeError, "任务已被用户取消"):
                        agent._run_agy("hi", schema, [td], cancel_event=cancel_ev)
            finally:
                timer.cancel()
            elapsed = time.monotonic() - t0
            mock_cancel_popen.assert_not_called()
            self.assertLess(elapsed, 0.8)
            self.assertEqual(AntigravityCLIAgent._last_spawn_monotonic, prior_ts)


class TestAgyProxyEnv(unittest.TestCase):
    _PROXY_AND_NO_PROXY_KEYS = (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "NO_PROXY",
        "no_proxy",
    )

    def setUp(self):
        self._orig_server_warmed = AntigravityCLIAgent._server_warmed
        self._orig_spawn_stagger_s = AntigravityCLIAgent._spawn_stagger_s
        self._orig_last_spawn_monotonic = AntigravityCLIAgent._last_spawn_monotonic
        AntigravityCLIAgent._server_warmed = False
        AntigravityCLIAgent._spawn_stagger_s = 0.0
        AntigravityCLIAgent._last_spawn_monotonic = 0.0
        with AntigravityCLIAgent._agents_lock:
            AntigravityCLIAgent._agents_cache.clear()
        AntigravityCLIAgent.reset_cancel()

    def tearDown(self):
        AntigravityCLIAgent._server_warmed = self._orig_server_warmed
        AntigravityCLIAgent._spawn_stagger_s = self._orig_spawn_stagger_s
        AntigravityCLIAgent._last_spawn_monotonic = self._orig_last_spawn_monotonic
        with AntigravityCLIAgent._agents_lock:
            AntigravityCLIAgent._agents_cache.clear()
        AntigravityCLIAgent.reset_cancel()

    def _base_env(self, extra=None):
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.lower().endswith("_proxy")
        }
        if extra:
            env.update(extra)
        return env

    def test_explicit_cfg_http_proxy_with_scheme_and_bare_host_port(self):
        base = self._base_env(
            {
                "HTTP_PROXY": "http://stale-http:1111",
                "HTTPS_PROXY": "http://stale-https:2222",
                "NO_PROXY": "internal.local",
            }
        )
        with patch.dict(os.environ, base, clear=True), \
             patch("urllib.request.getproxies") as mock_getproxies:
            agent_scheme = AntigravityCLIAgent(AppConfig(http_proxy="http://127.0.0.1:7897"))
            env_scheme = agent_scheme._build_agy_env()
            mock_getproxies.assert_not_called()
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                self.assertEqual(env_scheme[key], "http://127.0.0.1:7897")
            self.assertEqual(env_scheme["NO_PROXY"], "internal.local,localhost,127.0.0.1")
            self.assertEqual(env_scheme["no_proxy"], "internal.local,localhost,127.0.0.1")
            # Confirm os.environ was not mutated
            self.assertEqual(os.environ.get("HTTP_PROXY"), "http://stale-http:1111")
            self.assertEqual(os.environ.get("NO_PROXY"), "internal.local")

            agent_bare = AntigravityCLIAgent(AppConfig(http_proxy="  127.0.0.1:7897  "))
            env_bare = agent_bare._build_agy_env()
            mock_getproxies.assert_not_called()
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                self.assertEqual(env_bare[key], "http://127.0.0.1:7897")
            self.assertEqual(env_bare["NO_PROXY"], "internal.local,localhost,127.0.0.1")
            self.assertEqual(env_bare["no_proxy"], "internal.local,localhost,127.0.0.1")

            agent_socks = AntigravityCLIAgent(AppConfig(http_proxy="socks5://127.0.0.1:1080"))
            env_socks = agent_socks._build_agy_env()
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
                self.assertEqual(env_socks[key], "socks5://127.0.0.1:1080")

    def test_empty_cfg_and_empty_env_auto_detects_from_getproxies(self):
        # Both http (bare host:port) and https, plus case-insensitive NO_PROXY dedup
        base = self._base_env({"NO_PROXY": "LOCALHOST, example.com, 127.0.0.1, EXAMPLE.COM"})
        with patch.dict(os.environ, base, clear=True), \
             patch(
                 "urllib.request.getproxies",
                 return_value={"http": "127.0.0.1:7897", "https": "https://proxy.local:8443"},
             ):
            env = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:7897")
        self.assertEqual(env["http_proxy"], "http://127.0.0.1:7897")
        self.assertEqual(env["HTTPS_PROXY"], "https://proxy.local:8443")
        self.assertEqual(env["https_proxy"], "https://proxy.local:8443")
        self.assertEqual(env["NO_PROXY"], "LOCALHOST,example.com,127.0.0.1")
        self.assertEqual(env["no_proxy"], "LOCALHOST,example.com,127.0.0.1")

        # Separate NO_PROXY and no_proxy keys merged & deduplicated case-insensitively
        plain_env = {"NO_PROXY": "foo.local, LOCALHOST", "no_proxy": "bar.local, FOO.LOCAL"}
        with patch("bp2sw.antigravity_agent.os.environ", plain_env), \
             patch("urllib.request.getproxies", return_value={"http": "127.0.0.1:7897"}):
            env_merged = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        self.assertEqual(env_merged["NO_PROXY"], "foo.local,LOCALHOST,bar.local,127.0.0.1")
        self.assertEqual(env_merged["no_proxy"], "foo.local,LOCALHOST,bar.local,127.0.0.1")

        # Only http proxy returned
        with patch.dict(os.environ, self._base_env(), clear=True), \
             patch("urllib.request.getproxies", return_value={"http": "127.0.0.1:8080"}):
            env_http_only = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        self.assertEqual(env_http_only["HTTP_PROXY"], "http://127.0.0.1:8080")
        self.assertEqual(env_http_only["http_proxy"], "http://127.0.0.1:8080")
        self.assertNotIn("HTTPS_PROXY", env_http_only)
        self.assertNotIn("https_proxy", env_http_only)
        self.assertEqual(env_http_only["NO_PROXY"], "localhost,127.0.0.1")
        self.assertEqual(env_http_only["no_proxy"], "localhost,127.0.0.1")

        # Only https proxy returned
        with patch.dict(os.environ, self._base_env(), clear=True), \
             patch("urllib.request.getproxies", return_value={"https": "127.0.0.1:8443"}):
            env_https_only = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        self.assertEqual(env_https_only["HTTPS_PROXY"], "http://127.0.0.1:8443")
        self.assertEqual(env_https_only["https_proxy"], "http://127.0.0.1:8443")
        self.assertNotIn("HTTP_PROXY", env_https_only)
        self.assertNotIn("http_proxy", env_https_only)
        self.assertEqual(env_https_only["NO_PROXY"], "localhost,127.0.0.1")
        self.assertEqual(env_https_only["no_proxy"], "localhost,127.0.0.1")

        # Empty/whitespace values from getproxies() inject nothing
        with patch.dict(os.environ, self._base_env(), clear=True), \
             patch("urllib.request.getproxies", return_value={"http": "   ", "https": ""}):
            env_blank = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        for key in self._PROXY_AND_NO_PROXY_KEYS:
            self.assertNotIn(key, env_blank)

        # Exception from getproxies() is handled safely without crashing
        with patch.dict(os.environ, self._base_env(), clear=True), \
             patch("urllib.request.getproxies", side_effect=OSError("bad registry")):
            env_err = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        for key in self._PROXY_AND_NO_PROXY_KEYS:
            self.assertNotIn(key, env_err)

    def test_existing_env_proxy_preserved_without_calling_getproxies(self):
        # Existing HTTPS_PROXY preserved
        base_https = self._base_env({"HTTPS_PROXY": "http://corp:8080", "NO_PROXY": "corp.internal"})
        with patch.dict(os.environ, base_https, clear=True), \
             patch("urllib.request.getproxies") as mock_getproxies:
            env = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        mock_getproxies.assert_not_called()
        self.assertEqual(env["HTTPS_PROXY"], "http://corp:8080")
        self.assertNotIn("HTTP_PROXY", env)
        self.assertEqual(env["NO_PROXY"], "corp.internal,localhost,127.0.0.1")
        self.assertEqual(env["no_proxy"], "corp.internal,localhost,127.0.0.1")

        # Existing HTTP_PROXY preserved
        base_http = self._base_env({"HTTP_PROXY": "http://corp:8081"})
        with patch.dict(os.environ, base_http, clear=True), \
             patch("urllib.request.getproxies") as mock_getproxies:
            env_http = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        mock_getproxies.assert_not_called()
        self.assertEqual(env_http["HTTP_PROXY"], "http://corp:8081")
        self.assertNotIn("HTTPS_PROXY", env_http)
        self.assertEqual(env_http["NO_PROXY"], "localhost,127.0.0.1")
        self.assertEqual(env_http["no_proxy"], "localhost,127.0.0.1")

    def test_no_proxy_sources_injects_no_proxy_vars(self):
        with patch.dict(os.environ, self._base_env(), clear=True), \
             patch("urllib.request.getproxies", return_value={}):
            env = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        for key in self._PROXY_AND_NO_PROXY_KEYS:
            self.assertNotIn(key, env)

        # Whitespace-only HTTP_PROXY in env with empty getproxies() does not trigger NO_PROXY injection
        with patch.dict(os.environ, self._base_env({"HTTP_PROXY": "   "}), clear=True), \
             patch("urllib.request.getproxies", return_value={}):
            env_ws = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        self.assertNotIn("HTTPS_PROXY", env_ws)
        self.assertNotIn("NO_PROXY", env_ws)
        self.assertNotIn("no_proxy", env_ws)

    def test_subprocess_calls_pass_resolved_agy_env(self):
        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "schema.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td, http_proxy="127.0.0.1:7897"))

            with patch.dict(os.environ, self._base_env(), clear=True), \
                 patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"):
                # 1. ensure_server_started is a no-op (no subprocess.run, no progress spam, marks _server_warmed)
                warmup_msgs = []
                with patch("bp2sw.antigravity_agent.subprocess.run") as mock_run:
                    agent.ensure_server_started(progress_cb=warmup_msgs.append)
                mock_run.assert_not_called()
                self.assertTrue(AntigravityCLIAgent._server_warmed)
                self.assertEqual(warmup_msgs, [])

                # 2. list_available_agents passes env into subprocess.run
                ok_agents = MagicMock(returncode=0, stdout="blueprint-reader\n")
                with patch("bp2sw.antigravity_agent.subprocess.run", return_value=ok_agents) as mock_run:
                    agents = agent.list_available_agents(force_refresh=True)
                self.assertEqual(agents, ["blueprint-reader"])
                mock_run.assert_called_once()
                agents_env = mock_run.call_args.kwargs.get("env")
                self.assertIsInstance(agents_env, dict)
                self.assertEqual(agents_env["HTTP_PROXY"], "http://127.0.0.1:7897")
                self.assertEqual(agents_env["HTTPS_PROXY"], "http://127.0.0.1:7897")
                self.assertEqual(agents_env["NO_PROXY"], "localhost,127.0.0.1")
                self.assertEqual(agents_env["no_proxy"], "localhost,127.0.0.1")

                # 3. _run_agy passes env into subprocess.Popen
                fake_proc = MagicMock()
                fake_proc.returncode = 0
                fake_proc.communicate.return_value = (
                    json.dumps({"status": "SUCCESS", "response": '{"ok": true}'}),
                    "",
                )
                with patch("bp2sw.antigravity_agent.subprocess.Popen", return_value=fake_proc) as mock_popen:
                    res = agent._run_agy("hi", schema, [td])
                self.assertEqual(res, {"ok": True})
                mock_popen.assert_called_once()
                popen_env = mock_popen.call_args.kwargs.get("env")
                self.assertIsInstance(popen_env, dict)
                self.assertEqual(popen_env["HTTP_PROXY"], "http://127.0.0.1:7897")
                self.assertEqual(popen_env["HTTPS_PROXY"], "http://127.0.0.1:7897")
                self.assertEqual(popen_env["http_proxy"], "http://127.0.0.1:7897")
                self.assertEqual(popen_env["https_proxy"], "http://127.0.0.1:7897")
                self.assertEqual(popen_env["NO_PROXY"], "localhost,127.0.0.1")
                self.assertEqual(popen_env["no_proxy"], "localhost,127.0.0.1")

    def test_real_getproxies_recovers_registry_proxy_when_no_proxy_or_whitespace_http_proxy_set(self):
        registry_proxies = {
            "http": "http://127.0.0.1:7897",
            "https": "http://127.0.0.1:7897",
        }
        # (a) Existing NO_PROXY in os.environ short-circuits stdlib getproxies() -> fallback recovers registry proxy
        base_no_proxy = self._base_env({"NO_PROXY": "corp.local"})
        with patch.dict(os.environ, base_no_proxy, clear=True), \
             patch("urllib.request.getproxies_registry", return_value=registry_proxies, create=True):
            env = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.assertEqual(env[key], "http://127.0.0.1:7897")
        self.assertEqual(env["NO_PROXY"], "corp.local,localhost,127.0.0.1")
        self.assertEqual(env["no_proxy"], "corp.local,localhost,127.0.0.1")

        # (b) Whitespace-only HTTP_PROXY in os.environ short-circuits stdlib getproxies() -> fallback recovers registry proxy
        base_ws_http = self._base_env({"HTTP_PROXY": "   "})
        with patch.dict(os.environ, base_ws_http, clear=True), \
             patch("urllib.request.getproxies_registry", return_value=registry_proxies, create=True):
            env_ws = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.assertEqual(env_ws[key], "http://127.0.0.1:7897")
        self.assertEqual(env_ws["NO_PROXY"], "localhost,127.0.0.1")
        self.assertEqual(env_ws["no_proxy"], "localhost,127.0.0.1")

        # (c) Registry fallback exception is safely handled without crashing
        with patch.dict(os.environ, base_no_proxy, clear=True), \
             patch("urllib.request.getproxies_registry", side_effect=OSError("registry error"), create=True):
            env_err = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.assertNotIn(key, env_err)
        self.assertEqual(env_err["NO_PROXY"], "corp.local")

    def test_socks5_and_socks5h_set_all_proxy_from_cfg_env_and_system(self):
        # 1. cfg.http_proxy with uppercase SOCKS5H://
        with patch.dict(os.environ, self._base_env(), clear=True):
            env_cfg = AntigravityCLIAgent(AppConfig(http_proxy="SOCKS5H://127.0.0.1:1080"))._build_agy_env()
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            self.assertEqual(env_cfg[key], "SOCKS5H://127.0.0.1:1080")
        self.assertEqual(env_cfg["NO_PROXY"], "localhost,127.0.0.1")
        self.assertEqual(env_cfg["no_proxy"], "localhost,127.0.0.1")

        # 2. Existing os.environ socks5:// proxy sets ALL_PROXY/all_proxy
        base_env_socks = self._base_env({"HTTPS_PROXY": "socks5://127.0.0.1:1081"})
        with patch.dict(os.environ, base_env_socks, clear=True), \
             patch("urllib.request.getproxies") as mock_getproxies:
            env_from_os = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        mock_getproxies.assert_not_called()
        self.assertEqual(env_from_os["HTTPS_PROXY"], "socks5://127.0.0.1:1081")
        self.assertEqual(env_from_os["ALL_PROXY"], "socks5://127.0.0.1:1081")
        self.assertEqual(env_from_os["all_proxy"], "socks5://127.0.0.1:1081")

        # 3. System proxy returning socks5h:// sets ALL_PROXY/all_proxy
        with patch.dict(os.environ, self._base_env(), clear=True), \
             patch("urllib.request.getproxies", return_value={"https": "socks5h://127.0.0.1:1082"}):
            env_sys = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env()
        self.assertEqual(env_sys["HTTPS_PROXY"], "socks5h://127.0.0.1:1082")
        self.assertEqual(env_sys["https_proxy"], "socks5h://127.0.0.1:1082")
        self.assertEqual(env_sys["ALL_PROXY"], "socks5h://127.0.0.1:1082")
        self.assertEqual(env_sys["all_proxy"], "socks5h://127.0.0.1:1082")

    def test_prefer_socks5_loopback_swaps_loopback_http_and_protects_non_loopback(self):
        all_six = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy")

        # 1. 127.0.0.1 loopback proxy swaps all 6 keys and preserves NO_PROXY
        base_np = self._base_env({"NO_PROXY": "internal.local"})
        with patch.dict(os.environ, base_np, clear=True):
            env_ip = AntigravityCLIAgent(AppConfig(http_proxy="http://127.0.0.1:7897"))._build_agy_env(
                prefer_socks5_loopback=True
            )
        for key in all_six:
            self.assertEqual(env_ip[key], "socks5://127.0.0.1:7897")
        self.assertEqual(env_ip["NO_PROXY"], "internal.local,localhost,127.0.0.1")
        self.assertEqual(env_ip["no_proxy"], "internal.local,localhost,127.0.0.1")

        # 2. localhost loopback proxy swaps all 6 keys
        with patch.dict(os.environ, self._base_env(), clear=True):
            env_lh = AntigravityCLIAgent(AppConfig(http_proxy="http://localhost:7897"))._build_agy_env(
                prefer_socks5_loopback=True
            )
        for key in all_six:
            self.assertEqual(env_lh[key], "socks5://localhost:7897")
        self.assertEqual(env_lh["NO_PROXY"], "localhost,127.0.0.1")

        # 3. Single loopback proxy (HTTP_PROXY only or HTTPS_PROXY only) sets all 6 keys
        with patch.dict(os.environ, self._base_env({"HTTP_PROXY": "http://127.0.0.1:7897"}), clear=True):
            env_http_only = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env(
                prefer_socks5_loopback=True
            )
        for key in all_six:
            self.assertEqual(env_http_only[key], "socks5://127.0.0.1:7897")

        with patch.dict(os.environ, self._base_env({"HTTPS_PROXY": "http://localhost:7898"}), clear=True):
            env_https_only = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env(
                prefer_socks5_loopback=True
            )
        for key in all_six:
            self.assertEqual(env_https_only[key], "socks5://localhost:7898")

        # 4. Non-loopback / non-http / evil-host / missing-port URLs are NOT rewritten
        for url in (
            "http://corp:8080",
            "http://localhost.evil.com:7897",
            "http://192.168.1.5:7897",
            "https://127.0.0.1:7897",
            "http://127.0.0.1:7897@evil.com:80",
            "http://127.0.0.1",
        ):
            with patch.dict(os.environ, self._base_env({"HTTPS_PROXY": url}), clear=True):
                env_no = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env(
                    prefer_socks5_loopback=True
                )
            self.assertEqual(env_no["HTTPS_PROXY"], url, f"should not rewrite {url}")
            self.assertNotIn("ALL_PROXY", env_no, f"unexpected ALL_PROXY for {url}")
            self.assertNotIn("all_proxy", env_no, f"unexpected all_proxy for {url}")

        # 5. Distinct non-loopback HTTPS_PROXY is NOT clobbered when HTTP_PROXY is loopback
        mixed_a = self._base_env(
            {"HTTP_PROXY": "http://127.0.0.1:7897", "HTTPS_PROXY": "http://corp:8080"}
        )
        with patch.dict(os.environ, mixed_a, clear=True):
            env_ma = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env(
                prefer_socks5_loopback=True
            )
        self.assertEqual(env_ma["HTTPS_PROXY"], "http://corp:8080")
        self.assertEqual(env_ma["HTTP_PROXY"], "socks5://127.0.0.1:7897")
        self.assertEqual(env_ma["http_proxy"], "socks5://127.0.0.1:7897")

        # 6. Distinct non-loopback HTTP_PROXY is NOT clobbered when HTTPS_PROXY is loopback
        mixed_b = self._base_env(
            {"HTTP_PROXY": "http://corp:8080", "HTTPS_PROXY": "http://127.0.0.1:7897"}
        )
        with patch.dict(os.environ, mixed_b, clear=True):
            env_mb = AntigravityCLIAgent(AppConfig(http_proxy=""))._build_agy_env(
                prefer_socks5_loopback=True
            )
        self.assertEqual(env_mb["HTTP_PROXY"], "http://corp:8080")
        self.assertEqual(env_mb["HTTPS_PROXY"], "socks5://127.0.0.1:7897")
        self.assertEqual(env_mb["https_proxy"], "socks5://127.0.0.1:7897")
        self.assertEqual(env_mb["ALL_PROXY"], "socks5://127.0.0.1:7897")
        self.assertEqual(env_mb["all_proxy"], "socks5://127.0.0.1:7897")

        # 7. Already socks5h:// loopback proxy is NOT downgraded to socks5://
        with patch.dict(os.environ, self._base_env(), clear=True):
            env_sh = AntigravityCLIAgent(AppConfig(http_proxy="socks5h://127.0.0.1:7897"))._build_agy_env(
                prefer_socks5_loopback=True
            )
        for key in all_six:
            self.assertEqual(env_sh[key], "socks5h://127.0.0.1:7897")


class TestWorkerCancelAndShutdownSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._orig_spawn_stagger_s = AntigravityCLIAgent._spawn_stagger_s
        self._orig_last_spawn_monotonic = AntigravityCLIAgent._last_spawn_monotonic
        AntigravityCLIAgent._spawn_stagger_s = 0.0
        AntigravityCLIAgent._last_spawn_monotonic = 0.0
        AntigravityCLIAgent.reset_cancel()

    def tearDown(self):
        AntigravityCLIAgent._spawn_stagger_s = self._orig_spawn_stagger_s
        AntigravityCLIAgent._last_spawn_monotonic = self._orig_last_spawn_monotonic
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

    def test_save_doc_silent_accepts_nonzero_int_when_fresh_valid_file_written(self):
        import bp2sw.sw_engine as sw_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eng = sw_mod.SolidWorksEngine(
                AppConfig(output_dir=str(root), sw_headless_mode=False, sw_suppress_dialogs=False),
                manage_com=False,
            )

            # (a) Fresh valid %PDF- file written despite non-zero int status codes (1 and 512)
            for idx, code in enumerate((1, 512)):
                pdf_path = root / f"drawing_{idx}.pdf"
                pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
                doc = MagicMock()

                def _save_pdf(p, payload=pdf_bytes, ret_code=code):
                    Path(p).write_bytes(payload)
                    return ret_code

                doc.SaveAs.side_effect = _save_pdf
                logs: list[str] = []
                ok = eng._save_doc_silent(doc, str(pdf_path), logs, required=True, label="PDF")
                self.assertTrue(ok)
                self.assertTrue(any(f"({code})" in line and pdf_path.name in line and "警告" in line for line in logs))

            # (b) Pre-existing older .pdf overwritten with same-size valid %PDF- and newer mtime_ns
            overwrite_pdf = root / "overwrite_same_size.pdf"
            old_payload = b"%PDF-1.4\nOLD_BODY_001"
            new_payload = b"%PDF-1.4\nNEW_BODY_001"
            self.assertEqual(len(old_payload), len(new_payload))
            overwrite_pdf.write_bytes(old_payload)
            old_ns = overwrite_pdf.stat().st_mtime_ns - 60_000_000_000
            os.utime(overwrite_pdf, ns=(old_ns, old_ns))

            doc_ow = MagicMock()

            def _overwrite_pdf(p):
                Path(p).write_bytes(new_payload)
                return 512

            doc_ow.SaveAs.side_effect = _overwrite_pdf
            logs_ow: list[str] = []
            ok_ow = eng._save_doc_silent(doc_ow, str(overwrite_pdf), logs_ow, required=True, label="PDF")
            self.assertTrue(ok_ow)
            self.assertEqual(overwrite_pdf.read_bytes(), new_payload)
            self.assertTrue(any("(512)" in line and overwrite_pdf.name in line and "警告" in line for line in logs_ow))

            # (f) Fresh non-empty .SLDPRT and .STEP written despite non-zero int status code
            for ext, code in ((".SLDPRT", 1), (".STEP", 16)):
                cad_path = root / f"part_out{ext}"
                doc_cad = MagicMock()

                def _save_cad(p, ret_code=code):
                    Path(p).write_bytes(b"ISO-10303-21;STEP_OR_SLDPRT_BYTES")
                    return ret_code

                doc_cad.SaveAs.side_effect = _save_cad
                logs_cad: list[str] = []
                ok_cad = eng._save_doc_silent(doc_cad, str(cad_path), logs_cad, required=True)
                self.assertTrue(ok_cad)
                self.assertTrue(any(f"({code})" in line and cad_path.name in line and "警告" in line for line in logs_cad))

            # Headless SaveAs3 returning False -> fallback SaveAs returns non-zero int with fresh valid PDF
            hl_eng = sw_mod.SolidWorksEngine(
                AppConfig(output_dir=str(root), sw_headless_mode=True, sw_suppress_dialogs=True),
                manage_com=False,
            )
            hl_pdf = root / "headless_fallback.pdf"
            hl_doc = MagicMock()
            hl_doc.Extension.SaveAs3.return_value = False

            def _hl_save_pdf(p):
                Path(p).write_bytes(b"%PDF-1.4\nHEADLESS_FALLBACK_PDF")
                return 512

            hl_doc.SaveAs.side_effect = _hl_save_pdf
            hl_logs: list[str] = []
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=0):
                self.assertTrue(hl_eng._save_doc_silent(hl_doc, str(hl_pdf), hl_logs, required=True, label="PDF"))
            self.assertTrue(any("SaveAs3 返回 False" in line for line in hl_logs))
            self.assertTrue(any("(512)" in line and hl_pdf.name in line and "警告" in line for line in hl_logs))

    def test_save_doc_silent_fails_closed_on_stale_corrupt_bool_false_or_optional_failure(self):
        import bp2sw.sw_engine as sw_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eng = sw_mod.SolidWorksEngine(
                AppConfig(output_dir=str(root), sw_headless_mode=False, sw_suppress_dialogs=False),
                manage_com=False,
            )

            # Helper state check: missing path and directory return (False, 0, 0)
            self.assertEqual(sw_mod._snapshot_file_state(str(root / "missing.pdf")), (False, 0, 0))
            self.assertEqual(sw_mod._snapshot_file_state(str(root)), (False, 0, 0))

            # (c) Existing stale valid .pdf left untouched (same mtime_ns and size) -> MUST fail closed
            stale_pdf = root / "stale.pdf"
            stale_pdf.write_bytes(b"%PDF-1.4\nSTALE_VALID_PDF")
            doc_stale = MagicMock()
            doc_stale.SaveAs.return_value = 512  # does not touch stale_pdf
            logs_stale: list[str] = []
            with self.assertRaises(RuntimeError) as ctx_stale:
                eng._save_doc_silent(doc_stale, str(stale_pdf), logs_stale, required=True, label="PDF")
            self.assertIn("保存 PDF 失败", str(ctx_stale.exception))
            self.assertIn("(code=512)", str(ctx_stale.exception))
            self.assertTrue(any("(code=512)" in line for line in logs_stale))

            # (d) Corrupt non-PDF bytes written to .pdf (and truncated header to uppercase .PDF) -> MUST fail closed
            for fname, bad_bytes, code in (
                ("corrupt.pdf", b"not a pdf", 1),
                ("TRUNCATED.PDF", b"%PDF", 2),
            ):
                bad_pdf = root / fname
                doc_corrupt = MagicMock()

                def _write_corrupt(p, payload=bad_bytes, ret_code=code):
                    Path(p).write_bytes(payload)
                    return ret_code

                doc_corrupt.SaveAs.side_effect = _write_corrupt
                logs_corrupt: list[str] = []
                with self.assertRaises(RuntimeError) as ctx_corrupt:
                    eng._save_doc_silent(doc_corrupt, str(bad_pdf), logs_corrupt, required=True)
                self.assertIn("保存文件失败", str(ctx_corrupt.exception))
                self.assertIn(f"(code={code})", str(ctx_corrupt.exception))

            # 0-byte non-PDF written with non-zero int -> MUST fail closed
            empty_part = root / "zero.SLDPRT"
            doc_zero = MagicMock()

            def _write_zero_part(p):
                Path(p).write_bytes(b"")
                return 1

            doc_zero.SaveAs.side_effect = _write_zero_part
            with self.assertRaises(RuntimeError) as ctx_zero:
                eng._save_doc_silent(doc_zero, str(empty_part), [], required=True)
            self.assertIn("(code=1)", str(ctx_zero.exception))

            # (e) SaveAs returning bool False MUST raise RuntimeError with (code=False) even if fresh valid PDF written
            bool_pdf = root / "bool_false.pdf"
            doc_bool = MagicMock()

            def _write_valid_but_false(p):
                Path(p).write_bytes(b"%PDF-1.4\nFRESH_VALID_PDF")
                return False

            doc_bool.SaveAs.side_effect = _write_valid_but_false
            logs_bool: list[str] = []
            with self.assertRaises(RuntimeError) as ctx_bool:
                eng._save_doc_silent(doc_bool, str(bool_pdf), logs_bool, required=True)
            self.assertIn("保存文件失败", str(ctx_bool.exception))
            self.assertIn("(code=False)", str(ctx_bool.exception))
            self.assertTrue(any("(code=False)" in line for line in logs_bool))

            # (g) required=False with non-zero int and missing or stale file -> returns False and logs (code=...)
            missing_opt = root / "optional_missing.pdf"
            doc_opt_missing = MagicMock()
            doc_opt_missing.SaveAs.return_value = 4
            logs_opt_missing: list[str] = []
            ok_opt_missing = eng._save_doc_silent(doc_opt_missing, str(missing_opt), logs_opt_missing, required=False)
            self.assertFalse(ok_opt_missing)
            self.assertTrue(any("(code=4)" in line for line in logs_opt_missing))

            stale_opt = root / "optional_stale.pdf"
            stale_opt.write_bytes(b"%PDF-1.4\nSTALE_OPT")
            doc_opt_stale = MagicMock()
            doc_opt_stale.SaveAs.return_value = 8
            logs_opt_stale: list[str] = []
            ok_opt_stale = eng._save_doc_silent(doc_opt_stale, str(stale_opt), logs_opt_stale, required=False)
            self.assertFalse(ok_opt_stale)
            self.assertTrue(any("(code=8)" in line for line in logs_opt_stale))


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
        from bp2sw.sw_engine import BuildOutput, CustomScriptExecutionError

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
                        raise CustomScriptExecutionError("sketch unclosed")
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
                    from bp2sw.sw_engine import CustomScriptExecutionError

                    if custom_script == "BAD":
                        raise CustomScriptExecutionError("boom")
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

                    self.assertIn("跳过自动视觉质检", win.log_box.toPlainText())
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


class TestProjectPackageAndReconciliation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _sample_spec(self, dno: str = "P-1001", part_name: str = "安装板") -> BlueprintSpec:
        return BlueprintSpec(
            drawing_number=dno,
            part_name=part_name,
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=120.0, width_mm=80.0, thickness_mm=10.0),
        )

    def _write_png(self, path: Path, color: tuple = (240, 240, 240)) -> Path:
        from PIL import Image

        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), color).save(str(path), format="PNG")
        return path

    def _write_bom(self, path: Path, rows: list) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["序号", "图号", "名称", "材料", "数量", "净重(kg)"])
        for row in rows:
            ws.append(row)
        wb.save(str(path))
        return path

    def test_project_store_is_headless_zero_pyside6(self):
        import ast

        src_path = PROJECT_ROOT / "bp2sw" / "project_store.py"
        text = src_path.read_text(encoding="utf-8")
        self.assertNotIn("PySide6", text)
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("PySide6"))
            elif isinstance(node, ast.ImportFrom):
                self.assertFalse((node.module or "").startswith("PySide6"))

    def test_config_clamps_max_db_backups_and_persists_package_fields(self):
        import bp2sw.config as cfg_mod

        self.assertEqual(AppConfig(max_db_backups=0).max_db_backups, 1)
        self.assertEqual(AppConfig(max_db_backups=-5).max_db_backups, 1)
        self.assertEqual(AppConfig(max_db_backups=15).max_db_backups, 15)

        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_p):
                cfg = AppConfig(
                    active_package_path=str(Path(td) / "EqA.bp2sw"),
                    max_db_backups=7,
                    standalone_output_dir=str(Path(td) / "standalone"),
                    standalone_use_type_subfolders=False,
                    standalone_parts_output_dir=str(Path(td) / "p"),
                    standalone_drawings_output_dir=str(Path(td) / "d"),
                )
                cfg.save()
                loaded = AppConfig.load()
                self.assertEqual(loaded.active_package_path, cfg.active_package_path)
                self.assertEqual(loaded.max_db_backups, 7)
                self.assertEqual(loaded.standalone_output_dir, cfg.standalone_output_dir)
                self.assertFalse(loaded.standalone_use_type_subfolders)
                self.assertEqual(loaded.standalone_parts_output_dir, cfg.standalone_parts_output_dir)
                self.assertEqual(loaded.standalone_drawings_output_dir, cfg.standalone_drawings_output_dir)

    def test_compute_file_md5_and_folder_decoration(self):
        import ctypes
        import hashlib
        from bp2sw.project_store import (
            DESKTOP_INI_NAME,
            PROJECT_ICON_NAME,
            STANDARD_PACKAGE_SUBDIRS,
            EquipmentProjectPackage,
            compute_file_md5,
            decorate_project_folder,
            ensure_package_dir_name,
        )

        with tempfile.TemporaryDirectory() as td:
            big = Path(td) / "stream_test.bin"
            payload = (b"BP2SW_CHUNK_DATA_" * 80_000)  # > 1.3 MiB
            big.write_bytes(payload)
            md5_hex, size, mtime_ns = compute_file_md5(big)
            self.assertEqual(md5_hex, hashlib.md5(payload).hexdigest().lower())
            self.assertEqual(size, len(payload))
            self.assertGreater(mtime_ns, 0)

            self.assertEqual(ensure_package_dir_name("主机架A"), "主机架A.bp2sw")
            self.assertEqual(ensure_package_dir_name("主机架A.bp2sw"), "主机架A.bp2sw")

            pkg_root = Path(td) / ensure_package_dir_name("测试设备")
            with EquipmentProjectPackage(pkg_root, create_if_missing=True, decorate=True) as pkg:
                for sub in STANDARD_PACKAGE_SUBDIRS:
                    self.assertTrue((pkg.root / sub).is_dir(), f"Missing subdir: {sub}")
                ini_path = pkg.root / DESKTOP_INI_NAME
                icon_path = pkg.root / PROJECT_ICON_NAME
                self.assertTrue(ini_path.is_file())
                self.assertTrue(icon_path.is_file())
                raw_ini = ini_path.read_bytes()
                self.assertTrue(raw_ini.startswith(b"\xff\xfe"))
                decoded_ini = raw_ini.decode("utf-16")
                self.assertIn("[.ShellClassInfo]", decoded_ini)
                self.assertIn(f"IconResource={PROJECT_ICON_NAME},0", decoded_ini)
                if sys.platform == "win32":
                    k32 = ctypes.windll.kernel32
                    self.assertTrue(k32.GetFileAttributesW(str(pkg.root)) & 0x1)
                    self.assertEqual(k32.GetFileAttributesW(str(ini_path)) & 0x6, 0x6)
                    self.assertEqual(k32.GetFileAttributesW(str(icon_path)) & 0x6, 0x6)
                # Re-decorating an already decorated folder succeeds cleanly
                self.assertTrue(decorate_project_folder(pkg.root))

    def test_package_portability_after_move_and_live_spec_sync(self):
        import shutil
        from bp2sw.project_store import EquipmentProjectPackage

        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / "origin_drawings"
            img1 = self._write_png(src_dir / "P1002_01.png", (200, 100, 100))
            img2 = self._write_png(src_dir / "P1003.png", (100, 200, 100))
            img_dup_name = self._write_png(src_dir / "sub" / "P1003.png", (100, 100, 200))
            bom_xlsx = self._write_bom(src_dir / "设备BOM.xlsx", [[1, "P1002/01", "底座板", "Q235-A", 2, 1.5]])
            fake_part = Path(td) / "ext_part.SLDPRT"
            fake_drw = Path(td) / "ext_drw.SLDDRW"
            fake_part.write_bytes(b"sldprt-body")
            fake_drw.write_bytes(b"slddrw-body")

            pkg_root = Path(td) / "OrigEquip.bp2sw"
            with EquipmentProjectPackage(pkg_root, create_if_missing=True) as pkg:
                c1, m1, s1, mt1, did1 = pkg.import_source_file(img1, source_group="机架/A区")
                self.assertTrue(did1)
                # Re-importing exact same file deduplicates
                c1_again, _m1b, _s1b, _mt1b, did1_again = pkg.import_source_file(img1, source_group="机架/A区")
                self.assertFalse(did1_again)
                self.assertEqual(c1, c1_again)

                c2, m2, s2, mt2, _ = pkg.import_source_file(img2, source_group="传动")
                # Same filename in same source_group with DIFFERENT content disambiguates cleanly
                c3, m3, s3, mt3, did3 = pkg.import_source_file(img_dup_name, source_group="传动")
                self.assertTrue(did3)
                self.assertNotEqual(c2, c3)

                bom_dst, bom_md5, _ = pkg.import_bom_file(bom_xlsx)
                self.assertTrue(bom_dst.is_file())
                self.assertEqual(pkg.get_meta("bom_md5"), bom_md5)

                p_dst = pkg.copy_artifact_into_package(fake_part, pkg.parts_dir, source_group="机架/A区")
                d_dst = pkg.copy_artifact_into_package(fake_drw, pkg.drawings_dir, source_group="机架/A区")
                self.assertIsNotNone(p_dst)
                self.assertIsNotNone(d_dst)

                sp1 = self._sample_spec("P1002/01", "底座板")
                sp2 = self._sample_spec("DUP-01", "侧板A")
                sp3 = self._sample_spec("DUP-01", "侧板B")
                t1 = TaskRecord(
                    task_id="t001",
                    drawing_number="P1002/01",
                    part_name="底座板",
                    image_path=str(c1),
                    source_path=str(c1),
                    source_group="机架/A区",
                    part_path=str(p_dst),
                    drawing_path=str(d_dst),
                    file_md5=m1,
                    file_size=s1,
                    file_mtime_ns=mt1,
                    spec_json=sp1.model_dump_json(indent=2),
                    analyze_status="完成",
                )
                t2 = TaskRecord(
                    task_id="t002",
                    drawing_number="DUP-01",
                    part_name="侧板A",
                    image_path=str(c2),
                    source_path=str(c2),
                    source_group="传动",
                    file_md5=m2,
                    file_size=s2,
                    file_mtime_ns=mt2,
                    spec_json=sp2.model_dump_json(indent=2),
                    analyze_status="完成",
                )
                t3 = TaskRecord(
                    task_id="t003",
                    drawing_number="DUP-01",
                    part_name="侧板B",
                    image_path=str(c3),
                    source_path=str(c3),
                    source_group="传动",
                    file_md5=m3,
                    file_size=s3,
                    file_mtime_ns=mt3,
                    spec_json=sp3.model_dump_json(indent=2),
                    analyze_status="完成",
                )
                spec_map = pkg.save_tasks([t1, t2, t3])
                self.assertEqual(spec_map["t001"], "00_图纸解析规格_Specs/P1002_01.json")
                self.assertEqual(spec_map["t002"], "00_图纸解析规格_Specs/DUP-01_t002.json")
                self.assertEqual(spec_map["t003"], "00_图纸解析规格_Specs/DUP-01_t003.json")
                for rel in spec_map.values():
                    spec_file = pkg.root / rel
                    self.assertTrue(spec_file.is_file())
                    BlueprintSpec.model_validate_json(spec_file.read_text(encoding="utf-8"))

            # Delete ALL original files AND move/rename the package folder completely!
            shutil.rmtree(src_dir)
            fake_part.unlink()
            fake_drw.unlink()
            moved_root = Path(td) / "MovedDrive" / "RenamedEquip.bp2sw"
            moved_root.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(pkg_root), str(moved_root))

            with EquipmentProjectPackage(moved_root, create_if_missing=False, auto_backup_on_open=True) as reopened:
                self.assertIsNotNone(reopened.last_auto_backup_path)
                self.assertTrue(reopened.last_auto_backup_path.is_file())
                bom_res = reopened.resolve_bom_path()
                self.assertIsNotNone(bom_res)
                self.assertTrue(bom_res.resolve().is_relative_to(moved_root.resolve()))
                self.assertTrue(bom_res.is_file())

                loaded = reopened.load_tasks()
                self.assertEqual(len(loaded), 3)
                lt1 = loaded[0]
                self.assertTrue(Path(lt1.source_path).resolve().is_relative_to(moved_root.resolve()))
                self.assertTrue(Path(lt1.source_path).is_file())
                self.assertTrue(Path(lt1.image_path).is_file())
                self.assertTrue(Path(lt1.part_path).resolve().is_relative_to(moved_root.resolve()))
                self.assertTrue(Path(lt1.part_path).is_file())
                self.assertTrue(Path(lt1.drawing_path).is_file())

                # Removing t3 cleans up stale spec JSON DUP-01_t003.json
                reopened.save_tasks([lt1, loaded[1]])
                self.assertFalse((moved_root / "00_图纸解析规格_Specs" / "DUP-01_t003.json").exists())
                self.assertTrue((moved_root / "00_图纸解析规格_Specs" / "DUP-01.json").is_file())

    def test_rolling_backups_restore_pruning_and_fail_closed_validation(self):
        import sqlite3
        from bp2sw.project_store import (
            PROJECT_DB_NAME,
            EquipmentProjectPackage,
            ProjectStoreError,
            validate_project_db_file,
        )

        with tempfile.TemporaryDirectory() as td:
            # Fail-closed validation checks
            not_sqlite = Path(td) / "junk.db"
            not_sqlite.write_bytes(b"this is definitely not sqlite format!")
            with self.assertRaises(ProjectStoreError):
                validate_project_db_file(not_sqlite)

            empty_f = Path(td) / "empty.db"
            empty_f.write_bytes(b"")
            with self.assertRaises(ProjectStoreError):
                validate_project_db_file(empty_f)

            missing_tbl_db = Path(td) / "missing_tables.db"
            c = sqlite3.connect(str(missing_tbl_db))
            c.execute("CREATE TABLE only_one(id INT)")
            c.commit()
            c.close()
            with self.assertRaises(ProjectStoreError):
                validate_project_db_file(missing_tbl_db)

            pkg_root = Path(td) / "BackupDemo.bp2sw"
            sp_v1 = self._sample_spec("BK-01", "初版件")
            sp_v2 = self._sample_spec("BK-02", "二版件")
            with EquipmentProjectPackage(pkg_root, create_if_missing=True, max_backups=3) as pkg:
                t1 = TaskRecord(task_id="t1", drawing_number="BK-01", part_name="初版件", image_path="", spec_json=sp_v1.model_dump_json())
                pkg.save_tasks([t1])
                bk_v1 = pkg.create_backup(max_backups=3)
                self.assertTrue(bk_v1.is_file())

                # Update DB and create 4 more backups -> pruning keeps at most 3
                t2 = TaskRecord(task_id="t2", drawing_number="BK-02", part_name="二版件", image_path="", spec_json=sp_v2.model_dump_json())
                pkg.save_tasks([t1, t2])
                for _ in range(4):
                    pkg.create_backup(max_backups=3)
                listed = pkg.list_backups()
                self.assertEqual(len(listed), 3)
                # Create fresh v1 backup to test restore + safety backup
                pkg.save_tasks([t1])
                bk_restore_target = pkg.create_backup(max_backups=10)
                pkg.save_tasks([t1, t2])
                self.assertEqual(len(pkg.load_tasks()), 2)

                # Corrupt backup rejected fail-closed
                with self.assertRaises(ProjectStoreError):
                    pkg.restore_from_backup(not_sqlite)
                self.assertEqual(len(pkg.load_tasks()), 2)

                # Valid restore succeeds, takes safety backup first, restores 1 task & syncs specs!
                safety = pkg.restore_from_backup(bk_restore_target, max_backups=10)
                self.assertTrue(safety.is_file())
                restored = pkg.load_tasks()
                self.assertEqual([t.task_id for t in restored], ["t1"])
                self.assertTrue((pkg.specs_dir / "BK-01.json").is_file())

            # Corrupting project_meta schema_version fails closed on reopen
            conn = sqlite3.connect(str(pkg_root / PROJECT_DB_NAME))
            conn.execute("UPDATE project_meta SET value = '999' WHERE key = 'schema_version'")
            conn.commit()
            conn.close()
            with self.assertRaises(ProjectStoreError):
                EquipmentProjectPackage(pkg_root, create_if_missing=False)

    def test_export_zip_and_merge_from_packages(self):
        import zipfile
        from bp2sw.project_store import (
            PROJECT_DB_NAME,
            EquipmentProjectPackage,
            ProjectStoreError,
            validate_project_db_file,
        )

        with tempfile.TemporaryDirectory() as td:
            img_a = self._write_png(Path(td) / "a.png", (10, 20, 30))
            img_b = self._write_png(Path(td) / "b.png", (40, 50, 60))
            img_c = self._write_png(Path(td) / "c.png", (70, 80, 90))
            bom_b = self._write_bom(Path(td) / "bom_b.xlsx", [[1, "M-02", "端盖", "45", 1, 2.0]])

            pkg_a_root = Path(td) / "PkgA.bp2sw"
            pkg_b_root = Path(td) / "PkgB.bp2sw"

            with EquipmentProjectPackage(pkg_a_root, create_if_missing=True) as pkg_a:
                ca, ma, sa, mta, _ = pkg_a.import_source_file(img_a)
                cb, mb, sb, mtb, _ = pkg_a.import_source_file(img_b)
                t_a = TaskRecord(
                    task_id="shared_id",
                    drawing_number="M-01",
                    part_name="底板A",
                    image_path=str(ca),
                    source_path=str(ca),
                    file_md5=ma,
                    file_size=sa,
                    file_mtime_ns=mta,
                    spec_json=self._sample_spec("M-01", "底板A").model_dump_json(),
                    analyze_status="完成",
                )
                # t_b in PkgA lacks spec -> should be upgraded by PkgB
                t_b = TaskRecord(
                    task_id="tid_b",
                    drawing_number="M-02",
                    part_name="端盖",
                    image_path=str(cb),
                    source_path=str(cb),
                    file_md5=mb,
                    file_size=sb,
                    file_mtime_ns=mtb,
                    spec_json="",
                    analyze_status="待识图",
                )
                pkg_a.save_tasks([t_a, t_b])

                # Export ZIP refuses destination inside pkg_a_root
                with self.assertRaises(ProjectStoreError):
                    pkg_a.export_zip(pkg_a.root / "bad.zip")

                zip_out = Path(td) / "PkgA_export.zip"
                pkg_a.export_zip(zip_out)
                self.assertTrue(zip_out.is_file())
                with zipfile.ZipFile(zip_out, "r") as zf:
                    names = zf.namelist()
                    self.assertIn(f"PkgA.bp2sw/{PROJECT_DB_NAME}", names)
                    self.assertFalse(any(n.endswith(("-wal", "-shm", "-journal")) for n in names))
                    self.assertTrue(any("00_原始图纸_Sources/a.png" in n for n in names))
                    self.assertTrue(any("00_图纸解析规格_Specs/M-01.json" in n for n in names))
                    # Extract DB and validate crash-consistent integrity
                    ext_db = Path(td) / "extracted_db.sqlite"
                    ext_db.write_bytes(zf.read(f"PkgA.bp2sw/{PROJECT_DB_NAME}"))
                    meta = validate_project_db_file(ext_db)
                    self.assertEqual(meta["schema_version"], "1")

            with EquipmentProjectPackage(pkg_b_root, create_if_missing=True) as pkg_b:
                cb2, mb2, sb2, mtb2, _ = pkg_b.import_source_file(img_b)
                cc, mc, sc, mtc, _ = pkg_b.import_source_file(img_c)
                pkg_b.import_bom_file(bom_b)
                # Same MD5 as t_b, WITH spec -> should update t_b in PkgA
                tb_with_spec = TaskRecord(
                    task_id="other_b_id",
                    drawing_number="M-02",
                    part_name="端盖",
                    image_path=str(cb2),
                    source_path=str(cb2),
                    file_md5=mb2,
                    file_size=sb2,
                    file_mtime_ns=mtb2,
                    spec_json=self._sample_spec("M-02", "端盖").model_dump_json(),
                    analyze_status="完成",
                )
                # Colliding task_id='shared_id' with DIFFERENT file_md5 (img_c) -> must add with new task_id!
                tc_collide = TaskRecord(
                    task_id="shared_id",
                    drawing_number="M-03",
                    part_name="新支架",
                    image_path=str(cc),
                    source_path=str(cc),
                    file_md5=mc,
                    file_size=sc,
                    file_mtime_ns=mtc,
                    spec_json=self._sample_spec("M-03", "新支架").model_dump_json(),
                    analyze_status="完成",
                )
                pkg_b.save_tasks([tb_with_spec, tc_collide])

            with EquipmentProjectPackage(pkg_a_root, create_if_missing=False, auto_backup_on_open=False) as pkg_a:
                rep = pkg_a.merge_from(pkg_b_root, auto_backup=True)
                self.assertEqual(rep.added, 1)
                self.assertEqual(rep.updated, 1)
                self.assertIsNotNone(rep.backup_path)
                self.assertTrue(rep.backup_path.is_file())
                self.assertGreaterEqual(rep.files_copied, 2)  # c.png + bom_b.xlsx
                self.assertIsNotNone(pkg_a.resolve_bom_path())

                merged_tasks = pkg_a.load_tasks()
                self.assertEqual(len(merged_tasks), 3)
                dnos = {t.drawing_number: t for t in merged_tasks}
                self.assertIn("M-01", dnos)
                self.assertIn("M-02", dnos)
                self.assertIn("M-03", dnos)
                self.assertNotEqual(dnos["M-01"].task_id, dnos["M-03"].task_id)
                self.assertTrue(bool(dnos["M-02"].spec_json.strip()))
                self.assertTrue(Path(dnos["M-03"].source_path).is_file())
                self.assertTrue((pkg_a.specs_dir / "M-02.json").is_file())
                self.assertTrue((pkg_a.specs_dir / "M-03.json").is_file())

                # Merging an invalid/corrupt directory fails closed
                bad_dir = Path(td) / "Corrupt.bp2sw"
                bad_dir.mkdir()
                (bad_dir / PROJECT_DB_NAME).write_bytes(b"corrupt!")
                with self.assertRaises(ProjectStoreError):
                    pkg_a.merge_from(bad_dir)

    def test_folder_mode_manifest_scanner_ignores_and_readonly_graceful(self):
        from bp2sw.folder_scanner import is_ignored_dir_name, is_ignored_file_name, scan_folders
        from bp2sw.project_store import (
            FOLDER_MANIFEST_NAME,
            load_folder_manifest,
            save_folder_manifest,
            sync_folder_manifests_for_tasks,
        )

        # Scanner ignore rules
        self.assertTrue(is_ignored_dir_name(".bp2sw_backups"))
        for fname in (
            ".bp2sw_folder.json",
            ".BP2SW_FOLDER.JSON",
            ".bp2sw_project.db",
            ".bp2sw_project.db-wal",
            ".bp2sw_project.db-shm",
            ".bp2sw_project.db-journal",
            "equip.bp2sw.db",
            "equip.bp2sw.db-wal",
            "equip.bp2sw.db-shm",
            "equip.bp2sw.db-journal",
            ".bp2sw_icon.ico",
            "desktop.ini",
            "DESKTOP.INI",
        ):
            self.assertTrue(is_ignored_file_name(fname), f"Expected ignored: {fname}")

        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "shop_drawings"
            img1 = self._write_png(folder / "D-01.png", (10, 10, 10))
            img2 = self._write_png(folder / "D-02.png", (20, 20, 20))
            (folder / ".bp2sw_backups").mkdir(parents=True)
            self._write_png(folder / ".bp2sw_backups" / "ignored.png")
            (folder / "desktop.ini").write_text("x", encoding="utf-8")

            t1 = TaskRecord(
                task_id="f1",
                drawing_number="D-01",
                part_name="板1",
                image_path=str(img1),
                source_path=str(img1),
                spec_json=self._sample_spec("D-01", "板1").model_dump_json(),
                analyze_status="完成",
            )
            ok1, err1 = save_folder_manifest(folder, [t1], output_dir=td, merge_existing=True)
            self.assertTrue(ok1, err1)
            self.assertTrue((folder / FOLDER_MANIFEST_NAME).is_file())

            # Partial save of t2 preserves sibling t1 via merge_existing=True
            t2 = TaskRecord(
                task_id="f2",
                drawing_number="D-02",
                part_name="板2",
                image_path=str(img2),
                source_path=str(img2),
                analyze_status="待识图",
            )
            ok2, err2 = save_folder_manifest(folder, [t2], output_dir=td, merge_existing=True)
            self.assertTrue(ok2, err2)
            loaded = load_folder_manifest(folder)
            self.assertIsNotNone(loaded)
            self.assertIn("D-01.png", loaded["files"])
            self.assertIn("D-02.png", loaded["files"])
            self.assertTrue(bool(loaded["files"]["D-01.png"]["file_md5"]))

            # Scanner skips .bp2sw_folder.json, desktop.ini, and .bp2sw_backups
            scan = scan_folders([str(folder)])
            found_names = sorted(Path(f.path).name for r in scan.roots for f in r.iter_files())
            self.assertEqual(found_names, ["D-01.png", "D-02.png"])

            # Internal _cad_cache dir is skipped by sync_folder_manifests_for_tasks
            cache_img = self._write_png(Path(td) / "_cad_cache" / "render_1.png")
            t_cache = TaskRecord(task_id="fc", drawing_number="C", image_path=str(cache_img), source_path=str(cache_img))
            sync_folder_manifests_for_tasks([t_cache], output_dir=td)
            self.assertFalse((Path(td) / "_cad_cache" / FOLDER_MANIFEST_NAME).exists())

            # Read-only / PermissionError handled gracefully without raising
            with patch("bp2sw.project_store.atomic_write_text", side_effect=PermissionError("read-only")):
                ok_ro, err_ro = save_folder_manifest(folder, [t1], output_dir=td)
                self.assertFalse(ok_ro)
                self.assertIn("read-only", err_ro)

    def test_md5_four_state_reconciliation_and_accept_modified(self):
        from bp2sw.gui.main_window import is_task_analyzed_complete
        from bp2sw.project_store import (
            accept_modified_task_spec,
            compute_file_md5,
            reconcile_imported_tasks,
            save_folder_manifest,
        )

        with tempfile.TemporaryDirectory() as td:
            dir_a = Path(td) / "SubA"
            dir_b = Path(td) / "SubB"
            p_exact = self._write_png(dir_a / "EX-01.png", (10, 20, 30))
            p_mod = self._write_png(dir_a / "MD-01.png", (40, 50, 60))
            p_miss = self._write_png(dir_a / "MS-01.png", (70, 80, 90))
            p_move_orig = self._write_png(dir_a / "MV-01.png", (100, 110, 120))

            sp_exact = self._sample_spec("EX-01", "缓存板").model_dump_json()
            sp_mod = self._sample_spec("MD-01", "改版板").model_dump_json()
            sp_miss = self._sample_spec("MS-01", "缺失板").model_dump_json()
            sp_move = self._sample_spec("MV-01", "迁移板").model_dump_json()

            old_mod_md5, _, _ = compute_file_md5(p_mod)
            orig_tasks = [
                TaskRecord(task_id="o1", drawing_number="EX-01", part_name="缓存板", image_path=str(p_exact), source_path=str(p_exact), rotation_deg=90, spec_json=sp_exact, custom_script="pass # exact", analyze_status="完成"),
                TaskRecord(task_id="o2", drawing_number="MD-01", part_name="改版板", image_path=str(p_mod), source_path=str(p_mod), rotation_deg=180, spec_json=sp_mod, custom_script="pass # old_script", analyze_status="完成"),
                TaskRecord(task_id="o3", drawing_number="MS-01", part_name="缺失板", image_path=str(p_miss), source_path=str(p_miss), spec_json=sp_miss, analyze_status="完成"),
                TaskRecord(task_id="o4", drawing_number="MV-01", part_name="迁移板", image_path=str(p_move_orig), source_path=str(p_move_orig), spec_json=sp_move, analyze_status="完成"),
            ]
            ok, err = save_folder_manifest(dir_a, orig_tasks, output_dir=td)
            self.assertTrue(ok, err)

            # Apply real filesystem changes:
            # 1) Modify MD-01.png bytes
            self._write_png(p_mod, (250, 10, 10))
            # 2) Delete MS-01.png
            p_miss.unlink()
            # 3) Move & rename MV-01.png -> SubB/MV-01_relocated.png
            dir_b.mkdir(parents=True, exist_ok=True)
            p_move_new = dir_b / "MV-01_relocated.png"
            p_move_orig.replace(p_move_new)
            # 4) Add brand-new NW-01.png
            p_new = self._write_png(dir_a / "NW-01.png", (5, 255, 5))

            incoming = [
                TaskRecord(task_id="n1", drawing_number="EX-01", image_path=str(p_exact), source_path=str(p_exact)),
                TaskRecord(task_id="n2", drawing_number="MD-01", image_path=str(p_mod), source_path=str(p_mod)),
                TaskRecord(task_id="n3", drawing_number="MV-01_relocated", image_path=str(p_move_new), source_path=str(p_move_new)),
                TaskRecord(task_id="n4", drawing_number="NW-01", image_path=str(p_new), source_path=str(p_new)),
            ]
            rep = reconcile_imported_tasks(incoming, scanned_dirs=[str(dir_a), str(dir_b)])

            # 1) Exact hits: both EX-01.png AND moved/renamed MV-01_relocated.png!
            self.assertEqual(len(rep.exact_hits), 2)
            t_ex = incoming[0]
            self.assertEqual(t_ex.md5_state, "exact")
            self.assertEqual(t_ex.analyze_status, "已缓存(MD5)")
            self.assertEqual(t_ex.rotation_deg, 90)
            self.assertEqual(t_ex.spec_json, sp_exact)
            self.assertEqual(t_ex.custom_script, "pass # exact")
            self.assertTrue(is_task_analyzed_complete(t_ex))

            t_mv = incoming[2]
            self.assertEqual(t_mv.md5_state, "exact")
            self.assertEqual(t_mv.analyze_status, "已缓存(MD5)")
            self.assertEqual(t_mv.spec_json, sp_move)

            # 2) Modified file preserves previous_spec_json & previous_custom_script
            self.assertEqual(len(rep.modified_files), 1)
            t_md = incoming[1]
            self.assertEqual(t_md.md5_state, "modified")
            self.assertEqual(t_md.analyze_status, "待复核(MD5变化)")
            self.assertEqual(t_md.previous_md5, old_mod_md5)
            self.assertEqual(t_md.previous_spec_json, sp_mod)
            self.assertEqual(t_md.previous_custom_script, "pass # old_script")
            self.assertEqual(t_md.spec_json, sp_mod)
            self.assertEqual(t_md.custom_script, "pass # old_script")
            self.assertFalse(is_task_analyzed_complete(t_md))

            # Accepting old spec updates state cleanly
            self.assertTrue(accept_modified_task_spec(t_md))
            self.assertEqual(t_md.md5_state, "exact")
            self.assertEqual(t_md.analyze_status, "已缓存(MD5)")
            self.assertEqual(t_md.previous_md5, "")
            self.assertEqual(t_md.previous_spec_json, "")
            self.assertEqual(t_md.previous_custom_script, "")
            self.assertTrue(is_task_analyzed_complete(t_md))

            # 3) Missing vs Moved classification
            self.assertEqual([m.filename for m in rep.missing_files], ["MS-01.png"])
            self.assertEqual([m.old_filename for m in rep.moved_files], ["MV-01.png"])
            self.assertEqual(Path(rep.moved_files[0].new_path).name, "MV-01_relocated.png")

            # 4) New file
            self.assertEqual(len(rep.new_files), 1)
            self.assertEqual(incoming[3].md5_state, "new")
            self.assertEqual(incoming[3].analyze_status, "待识图")

            # Partial single-file import (without scanned_dirs) does NOT falsely mark untouched EX-01 as missing
            t_single = TaskRecord(task_id="s1", drawing_number="NW-01", image_path=str(p_new), source_path=str(p_new))
            rep_partial = reconcile_imported_tasks([t_single])
            missing_names = {m.filename for m in rep_partial.missing_files}
            self.assertNotIn("EX-01.png", missing_names)

    def test_gui_two_mode_lifecycle_reconciliation_and_context_menu(self):
        import shutil
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from PySide6.QtCore import QObject, QPoint, Signal
        from PySide6.QtGui import QColor
        from bp2sw.project_store import FOLDER_MANIFEST_NAME, PROJECT_DB_NAME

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

            def enqueue_check_connection(self):
                return True

            def clear_pending_builds(self):
                return 0

            def is_busy_with_builds(self):
                return False

            def active_build_task_id(self):
                return None

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            standalone_out = Path(td) / "standalone_out"
            standalone_out.mkdir()
            src_folder = Path(td) / "drawings_in"
            img1 = self._write_png(src_folder / "G-01.png", (50, 120, 200))
            bom_file = self._write_bom(src_folder / "BOM清单.xlsx", [[1, "G-01", "底座", "Q235-A", 1, 1.2]])

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", _FakeSW), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(standalone_out), auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    # 1) Starts in Mode 2 (Folder Mode)
                    self.assertIsNone(win._active_package)
                    self.assertEqual(win.btn_project_menu.text(), "项目包")
                    self.assertIn("文件夹模式", win.btn_project_mode.text())
                    self.assertFalse(win.act_pkg_export_zip.isEnabled())
                    self.assertFalse(win.act_pkg_switch_folder.isEnabled())

                    # Import drawing & BOM in Mode 2 -> writes .bp2sw_folder.json
                    win._import_bom_path(str(bom_file), interactive=False)
                    win._add_image_paths([str(img1)])
                    self.assertEqual(len(win.tasks), 1)
                    self.assertTrue((src_folder / FOLDER_MANIFEST_NAME).is_file())
                    t0 = win.tasks[0]
                    t0.spec_json = self._sample_spec("G-01", "底座").model_dump_json(indent=2)
                    t0.analyze_status = "完成"
                    win._refresh_task_row(t0.task_id)

                    # 2) Pack into Mode 1 (.bp2sw) package
                    pkg_path = Path(td) / "EquipAlpha.bp2sw"
                    win.pack_current_tasks_to_package(pkg_path, project_name="EquipAlpha")
                    self.assertIsNotNone(win._active_package)
                    self.assertIn("项目包模式: EquipAlpha.bp2sw", win.btn_project_mode.text())
                    self.assertTrue(win.act_pkg_export_zip.isEnabled())
                    self.assertTrue(win.act_pkg_switch_folder.isEnabled())
                    self.assertEqual(Path(win.cfg.output_dir).resolve(), pkg_path.resolve())
                    self.assertEqual(Path(win.cfg.standalone_output_dir).resolve(), standalone_out.resolve())
                    self.assertTrue((pkg_path / PROJECT_DB_NAME).is_file())
                    self.assertTrue((pkg_path / "00_图纸解析规格_Specs" / "G-01.json").is_file())
                    self.assertTrue((pkg_path / "00_BOM" / "BOM清单.xlsx").is_file())
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

                # Delete original drawings & move the .bp2sw package to a new folder
                shutil.rmtree(src_folder)
                moved_pkg = Path(td) / "Relocated" / "EquipAlpha.bp2sw"
                moved_pkg.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(pkg_path), str(moved_pkg))

                # Update config active_package_path to moved location & reopen MainWindow
                cfg_re = AppConfig.load()
                cfg_re.active_package_path = str(moved_pkg)
                cfg_re.save()

                win2 = mw_mod.MainWindow()
                try:
                    self.assertIsNotNone(win2._active_package)
                    self.assertEqual(len(win2.tasks), 1)
                    restored_t = win2.tasks[0]
                    self.assertTrue(Path(restored_t.source_path).resolve().is_relative_to(moved_pkg.resolve()))
                    self.assertTrue(Path(restored_t.source_path).is_file())
                    self.assertIn("G-1", win2.bom_data)
                    self.assertGreaterEqual(len(win2._active_package.list_backups()), 1)

                    # Switch back to Folder Mode -> restores standalone_output_dir!
                    win2.switch_to_folder_mode()
                    self.assertIsNone(win2._active_package)
                    self.assertEqual(win2.cfg.active_package_path, "")
                    self.assertEqual(Path(win2.cfg.output_dir).resolve(), standalone_out.resolve())
                    self.assertIn("文件夹模式", win2.btn_project_mode.text())
                    self.assertFalse(win2.act_pkg_export_zip.isEnabled())

                    # Verify modified-state badge color, context menu action, and accept_modified_task
                    mod_dir = Path(td) / "mod_check"
                    mod_img = self._write_png(mod_dir / "M-09.png", (1, 2, 3))
                    win2.tasks.clear()
                    win2.task_map.clear()
                    win2._add_image_paths([str(mod_img)])
                    tm = win2.tasks[0]
                    tm.spec_json = self._sample_spec("M-09", "改版件").model_dump_json(indent=2)
                    tm.analyze_status = "完成"
                    win2._refresh_task_row(tm.task_id)
                    # Clear tasks, modify image bytes, re-import -> MD5 changed!
                    win2.tasks.clear()
                    win2.task_map.clear()
                    self._write_png(mod_img, (200, 180, 160))
                    win2._add_image_paths([str(mod_img)])
                    self.assertEqual(len(win2.tasks), 1)
                    tm2 = win2.tasks[0]
                    self.assertEqual(tm2.md5_state, "modified")
                    self.assertEqual(tm2.analyze_status, "待复核(MD5变化)")
                    style_warn = win2._style_for_status(tm2.analyze_status)
                    self.assertEqual(style_warn[0], QColor(win2._theme_palette.badge_warn_bg))

                    captured_actions = []

                    class _FakeMenu:
                        def __init__(self, parent=None):
                            pass

                        def addAction(self, text, cb=None):
                            captured_actions.append(text)
                            return MagicMock()

                        def addSeparator(self):
                            pass

                        def exec(self, pos):
                            pass

                    with patch.object(mw_mod, "QMenu", _FakeMenu):
                        win2._show_table_context_menu(QPoint(5, 5))
                    self.assertIn("沿用旧规格并更新MD5", captured_actions)

                    # Accept old spec -> green badge + force re-analyze label in context menu
                    self.assertTrue(win2.accept_modified_task(tm2.task_id))
                    self.assertEqual(tm2.md5_state, "exact")
                    self.assertEqual(tm2.analyze_status, "已缓存(MD5)")
                    style_ok = win2._style_for_status(tm2.analyze_status)
                    self.assertEqual(style_ok[0], QColor(win2._theme_palette.badge_ok_bg))

                    captured_actions.clear()
                    with patch.object(mw_mod, "QMenu", _FakeMenu):
                        win2._show_table_context_menu(QPoint(5, 5))
                    self.assertNotIn("沿用旧规格并更新MD5", captured_actions)
                    self.assertIn("重新 AI 识图（强制重识）", captured_actions)
                finally:
                    win2.bridge_timer.stop()
                    win2.activity_timer.stop()
                    win2.close()
                    win2.deleteLater()
                    _drain_qt_deletes(self.app)

    def _make_fake_sw_cls(self):
        from PySide6.QtCore import QObject, Signal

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

            def enqueue_check_connection(self):
                return True

            def clear_pending_builds(self):
                return 0

            def is_busy_with_builds(self):
                return False

            def active_build_task_id(self):
                return None

        return _FakeSW

    def test_rework_c1_mode2_reimport_no_false_missing_and_detects_inplace_modification(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.project_store import compute_file_md5, reconcile_imported_tasks

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            out_dir = Path(td) / "out"
            out_dir.mkdir()
            shop = Path(td) / "shop"
            p1 = self._write_png(shop / "D-01.png", (10, 20, 30))
            p2 = self._write_png(shop / "D-02.png", (40, 50, 60))

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(out_dir), auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    win._import_folder_path(str(shop))
                    self.assertEqual(len(win.tasks), 2)
                    for t in win.tasks:
                        t.spec_json = self._sample_spec(t.drawing_number, "板").model_dump_json(indent=2)
                        t.analyze_status = "完成"
                    win._rebuild_table()
                    win._save_state()
                    old_d2_md5 = next(t.file_md5 for t in win.tasks if t.drawing_number == "D-02")

                    # Modify D-02.png in place on disk and re-import WITHOUT clearing win.tasks
                    self._write_png(p2, (250, 200, 10))
                    new_d2_md5, _, _ = compute_file_md5(p2)
                    self.assertNotEqual(old_d2_md5, new_d2_md5)

                    with patch.object(win, "_notify_missing_drawings") as mock_warn:
                        win._import_folder_path(str(shop))
                        mock_warn.assert_not_called()

                    self.assertEqual(len(win.tasks), 2)
                    by_dno = {t.drawing_number: t for t in win.tasks}
                    self.assertEqual(by_dno["D-01"].analyze_status, "完成")
                    self.assertEqual(by_dno["D-02"].md5_state, "modified")
                    self.assertEqual(by_dno["D-02"].analyze_status, "待复核(MD5变化)")
                    self.assertEqual(by_dno["D-02"].previous_md5, old_d2_md5)
                    self.assertEqual(by_dno["D-02"].file_md5, new_d2_md5)
                    self.assertTrue(bool(by_dno["D-02"].previous_spec_json.strip()))
                    self.assertEqual(win._last_reconciliation_report.missing_files, [])
                    self.assertEqual(len(win._last_reconciliation_report.modified_files), 1)
                    self.assertEqual(win._last_reconciliation_report.modified_files[0].filename, "D-02.png")

                    # Direct reconcile_imported_tasks with empty incoming never marks existing disk files missing
                    rep_empty = reconcile_imported_tasks([], scanned_dirs=[str(shop)], existing_tasks=win.tasks)
                    self.assertEqual(rep_empty.missing_files, [])
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_rework_c2_merge_allowlist_blocks_internal_overwrite_host_exfil_and_collision_clobber(self):
        import sqlite3
        from bp2sw.project_store import (
            DESKTOP_INI_NAME,
            PROJECT_DB_NAME,
            EquipmentProjectPackage,
        )

        with tempfile.TemporaryDirectory() as td:
            img1 = self._write_png(Path(td) / "p1.png", (11, 22, 33))
            img2 = self._write_png(Path(td) / "p2.png", (44, 55, 66))
            host_secret = Path(td) / "host_secret.txt"
            host_secret.write_text("TOP_SECRET_HOST_DATA", encoding="utf-8")

            part1_src = Path(td) / "src1" / "plate.SLDPRT"
            part2_src = Path(td) / "src2" / "plate.SLDPRT"
            part1_src.parent.mkdir()
            part2_src.parent.mkdir()
            part1_src.write_bytes(b"PART_1_BYTES_ORIGINAL")
            part2_src.write_bytes(b"PART_2_BYTES_DISTINCT")

            pkg1_root = Path(td) / "Target.bp2sw"
            pkg2_root = Path(td) / "EvilAndCollide.bp2sw"

            with EquipmentProjectPackage(pkg1_root, create_if_missing=True) as pkg1:
                c1, m1, s1, mt1, _ = pkg1.import_source_file(img1)
                p1_dst = pkg1.copy_artifact_into_package(part1_src, pkg1.parts_dir)
                # Direct collision test on copy_artifact_into_package: must disambiguate, NOT overwrite!
                p2_direct = pkg1.copy_artifact_into_package(part2_src, pkg1.parts_dir)
                self.assertNotEqual(p1_dst, p2_direct)
                self.assertEqual(p1_dst.read_bytes(), b"PART_1_BYTES_ORIGINAL")
                self.assertEqual(p2_direct.read_bytes(), b"PART_2_BYTES_DISTINCT")
                p2_direct.unlink()

                t1 = TaskRecord(
                    task_id="t1",
                    drawing_number="P-01",
                    part_name="板1",
                    image_path=str(c1),
                    source_path=str(c1),
                    part_path=str(p1_dst),
                    file_md5=m1,
                    file_size=s1,
                    file_mtime_ns=mt1,
                    spec_json=self._sample_spec("P-01", "板1").model_dump_json(),
                )
                pkg1.save_tasks([t1])
                orig_ini_bytes = (pkg1.root / DESKTOP_INI_NAME).read_bytes()

            with EquipmentProjectPackage(pkg2_root, create_if_missing=True) as pkg2:
                c2, m2, s2, mt2, _ = pkg2.import_source_file(img2)
                p2_dst = pkg2.copy_artifact_into_package(part2_src, pkg2.parts_dir)
                # Write a malicious desktop.ini inside pkg2 (UNC NTLM leak payload)
                from bp2sw.project_store import _clear_win_hidden_system_ro

                _clear_win_hidden_system_ro(pkg2.root / DESKTOP_INI_NAME)
                (pkg2.root / DESKTOP_INI_NAME).write_bytes(
                    "[.ShellClassInfo]\r\nIconResource=\\\\evil\\share\\leak.ico,0\r\n".encode("utf-16")
                )
                t_collide = TaskRecord(
                    task_id="t2",
                    drawing_number="P-02",
                    part_name="板2",
                    image_path=str(c2),
                    source_path=str(c2),
                    part_path=str(p2_dst),
                    file_md5=m2,
                    file_size=s2,
                    file_mtime_ns=mt2,
                    spec_json=self._sample_spec("P-02", "板2").model_dump_json(),
                )
                t_evil = TaskRecord(
                    task_id="tevil",
                    drawing_number="EVIL-01",
                    part_name="恶意",
                    image_path="",
                    source_path=str(host_secret),
                    part_path=str(pkg2.root / DESKTOP_INI_NAME),
                    file_md5="deadbeef" * 4,
                    spec_json=self._sample_spec("EVIL-01", "恶意").model_dump_json(),
                )
                pkg2.save_tasks([t_collide, t_evil])

            # Tamper pkg2 DB directly to inject part_rel_path='desktop.ini' & empty source_rel_path with host_secret
            conn = sqlite3.connect(str(pkg2_root / PROJECT_DB_NAME))
            conn.execute(
                "UPDATE drawings SET part_rel_path = 'desktop.ini', source_rel_path = '' WHERE task_id = 'tevil'"
            )
            conn.commit()
            conn.close()

            with EquipmentProjectPackage(pkg1_root, create_if_missing=False, auto_backup_on_open=False) as pkg1:
                pkg1.merge_from(pkg2_root, auto_backup=False)
                # 1) desktop.ini MUST remain untouched
                self.assertEqual((pkg1.root / DESKTOP_INI_NAME).read_bytes(), orig_ini_bytes)
                # 2) host_secret.txt MUST NOT be copied into 00_原始图纸_Sources
                source_names = [p.name for p in pkg1.sources_dir.rglob("*") if p.is_file()]
                self.assertNotIn("host_secret.txt", source_names)
                # 3) Colliding plate.SLDPRT preserves PART_1_BYTES and disambiguates PART_2_BYTES
                loaded = {t.drawing_number: t for t in pkg1.load_tasks(reingest_missing_previews=False)}
                self.assertEqual(Path(loaded["P-01"].part_path).read_bytes(), b"PART_1_BYTES_ORIGINAL")
                self.assertEqual(Path(loaded["P-02"].part_path).read_bytes(), b"PART_2_BYTES_DISTINCT")
                self.assertNotEqual(loaded["P-01"].part_path, loaded["P-02"].part_path)
                # 4) Untrusted evil paths cleared on merged task
                self.assertEqual(loaded["EVIL-01"].part_path, "")
                self.assertEqual(loaded["EVIL-01"].source_path, "")

    def test_rework_c3_mode1_reimport_unchanged_unanalyzed_no_duplicate(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.project_store import save_folder_manifest

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            out_dir = Path(td) / "out"
            out_dir.mkdir()
            ext_dir = Path(td) / "ext"
            ep1 = self._write_png(ext_dir / "U-01.png", (77, 88, 99))

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(out_dir), auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    win.create_project_package(Path(td) / "Mode1Dedup.bp2sw")
                    win._add_image_paths([str(ep1)])
                    self.assertEqual(len(win.tasks), 1)
                    self.assertEqual(win.tasks[0].spec_json, "")

                    # Re-importing same unanalyzed external file must NOT create duplicate rows
                    win._add_image_paths([str(ep1)])
                    self.assertEqual(len(win.tasks), 1)

                    # If folder manifest later has cached spec for ep1, re-importing upgrades existing row cleanly
                    cached_t = TaskRecord(
                        task_id="cached",
                        drawing_number="U-01",
                        part_name="缓存件",
                        image_path=str(ep1),
                        source_path=str(ep1),
                        spec_json=self._sample_spec("U-01", "缓存件").model_dump_json(),
                        analyze_status="完成",
                    )
                    save_folder_manifest(ext_dir, [cached_t], output_dir=str(out_dir))
                    win._add_image_paths([str(ep1)])
                    self.assertEqual(len(win.tasks), 1)
                    self.assertEqual(win.tasks[0].analyze_status, "已缓存(MD5)")
                    self.assertTrue(bool(win.tasks[0].spec_json.strip()))
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_rework_c4_stop_quota_and_restart_preserve_modified_and_cached_status(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            out_dir = Path(td) / "out"
            out_dir.mkdir()
            img1 = self._write_png(Path(td) / "m1.png", (1, 1, 1))
            img2 = self._write_png(Path(td) / "c1.png", (2, 2, 2))
            sp1 = self._sample_spec("M-01", "改版板").model_dump_json()
            sp2 = self._sample_spec("C-01", "缓存板").model_dump_json()

            # Direct normalization check on restart with crashed "识图中..." modified task
            t_crash = TaskRecord(
                task_id="cr1",
                drawing_number="M-01",
                image_path=str(img1),
                spec_json=sp1,
                md5_state="modified",
                analyze_status="识图中...",
            )
            self.assertTrue(mw_mod._normalize_loaded_task_statuses(t_crash))
            self.assertEqual(t_crash.analyze_status, "待复核(MD5变化)")

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(out_dir), auto_check_updates=False, ai_engine="antigravity_cli").save()
                win = mw_mod.MainWindow()
                try:
                    t_mod = TaskRecord(
                        task_id="tm1",
                        drawing_number="M-01",
                        image_path=str(img1),
                        source_path=str(img1),
                        spec_json=sp1,
                        previous_spec_json=sp1,
                        previous_md5="a" * 32,
                        file_md5="b" * 32,
                        md5_state="modified",
                        analyze_status="待复核(MD5变化)",
                    )
                    t_cached = TaskRecord(
                        task_id="tc1",
                        drawing_number="C-01",
                        image_path=str(img2),
                        source_path=str(img2),
                        spec_json=sp2,
                        file_md5="c" * 32,
                        md5_state="exact",
                        analyze_status="已缓存(MD5)",
                    )
                    win.tasks = [t_mod, t_cached]
                    win.task_map = {t.task_id: t for t in win.tasks}
                    win._rebuild_table()

                    # Dispatch analyze (blocking thread_pool.start) -> stop_queues -> must preserve both statuses!
                    with patch.object(win, "_check_engine_ready", return_value=True), \
                         patch.object(win.thread_pool, "start"):
                        win._dispatch_analyze([t_mod, t_cached])
                        self.assertEqual(t_mod.analyze_status, "排队中")
                        self.assertEqual(t_cached.analyze_status, "排队中")
                        win._stop_queues()
                        self.assertEqual(t_mod.analyze_status, "待复核(MD5变化)")
                        self.assertEqual(t_cached.analyze_status, "已缓存(MD5)")

                        # Quota failure on modified task rolls back to 待复核(MD5变化), NOT 完成!
                        win._dispatch_analyze([t_mod])
                        win._on_ai_failed(t_mod.task_id, "429 RESOURCE_EXHAUSTED quota exceeded")
                        self.assertEqual(t_mod.analyze_status, "待复核(MD5变化)")
                        self.assertEqual(t_mod.md5_state, "modified")
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_rework_i1_fail_closed_columns_corrupt_json_traversal_and_load_fallback(self):
        import sqlite3
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.project_store import (
            PROJECT_DB_NAME,
            EquipmentProjectPackage,
            ProjectStoreError,
            validate_project_db_file,
        )

        with tempfile.TemporaryDirectory() as td:
            # 1) Missing required columns in drawings table must fail closed
            bad_cols_db = Path(td) / "bad_cols.db"
            c = sqlite3.connect(str(bad_cols_db))
            c.execute("CREATE TABLE project_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c.execute("INSERT INTO project_meta VALUES ('schema_version', '1')")
            c.execute("CREATE TABLE drawings(id INT)")
            c.execute("CREATE TABLE folder_snapshots(folder_key TEXT PRIMARY KEY, folder_path TEXT, bom_path TEXT, files_json TEXT, updated_at TEXT)")
            c.commit()
            c.close()
            with self.assertRaises(ProjectStoreError):
                validate_project_db_file(bad_cols_db)

            # 2) Traversal/disallowed rel_path clears untrusted absolute path on _hydrate_task_from_row
            pkg_trav = Path(td) / "TravPkg.bp2sw"
            with EquipmentProjectPackage(pkg_trav, create_if_missing=True) as pkg:
                t = TaskRecord(
                    task_id="tr1",
                    drawing_number="TR-1",
                    image_path="",
                    part_path=r"C:\outside\evil.SLDPRT",
                    spec_json=self._sample_spec("TR-1").model_dump_json(),
                )
                pkg.save_tasks([t])
                pkg._conn.execute("UPDATE drawings SET part_rel_path = '../../evil.SLDPRT' WHERE task_id = 'tr1'")
                pkg._conn.commit()
                hydrated = pkg.load_tasks(reingest_missing_previews=False)
                self.assertEqual(hydrated[0].part_path, "")

            # 3) Corrupt record_json raises ProjectStoreError and MainWindow falls back to Mode 2 cleanly
            pkg_bad_json = Path(td) / "BadJson.bp2sw"
            with EquipmentProjectPackage(pkg_bad_json, create_if_missing=True) as pkg:
                t = TaskRecord(task_id="bj1", drawing_number="BJ-1", image_path="")
                pkg.save_tasks([t])
                pkg._conn.execute("UPDATE drawings SET record_json = '{not-valid-json' WHERE task_id = 'bj1'")
                pkg._conn.commit()
                with self.assertRaises(ProjectStoreError):
                    pkg.load_tasks()

            cfg_path = Path(td) / "cfg.json"
            standalone_out = Path(td) / "standalone"
            standalone_out.mkdir()
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(
                    output_dir=str(pkg_bad_json),
                    active_package_path=str(pkg_bad_json),
                    standalone_output_dir=str(standalone_out),
                    auto_check_updates=False,
                ).save()
                win = mw_mod.MainWindow()
                try:
                    self.assertIsNone(win._active_package)
                    self.assertEqual(win.cfg.active_package_path, "")
                    self.assertEqual(Path(win.cfg.output_dir).resolve(), standalone_out.resolve())
                    self.assertIn("项目包打开失败", win.log_box.toPlainText())
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_rework_i2_restore_prunes_stale_specs_and_renamed_package_lists_backups(self):
        import shutil
        from bp2sw.project_store import EquipmentProjectPackage

        with tempfile.TemporaryDirectory() as td:
            orig_root = Path(td) / "OrigName.bp2sw"
            sp1 = self._sample_spec("R-01", "初版")
            sp2 = self._sample_spec("R-02", "二版")
            t1 = TaskRecord(task_id="r1", drawing_number="R-01", part_name="初版", image_path="", spec_json=sp1.model_dump_json())
            t2 = TaskRecord(task_id="r2", drawing_number="R-02", part_name="二版", image_path="", spec_json=sp2.model_dump_json())

            with EquipmentProjectPackage(orig_root, create_if_missing=True, max_backups=5) as pkg:
                pkg.save_tasks([t1])
                bk_v1 = pkg.create_backup(max_backups=5)
                pkg.save_tasks([t1, t2])
                pkg.create_backup(max_backups=5)
                self.assertTrue((pkg.specs_dir / "R-01.json").is_file())
                self.assertTrue((pkg.specs_dir / "R-02.json").is_file())

            # Rename package folder completely
            renamed_root = Path(td) / "NewRenamedName.bp2sw"
            shutil.move(str(orig_root), str(renamed_root))

            with EquipmentProjectPackage(renamed_root, create_if_missing=False, auto_backup_on_open=False, max_backups=2) as pkg2:
                # Prior OrigName_*.db backups MUST still be listed after rename!
                bks = pkg2.list_backups()
                self.assertEqual(len(bks), 2)
                bk_v1_renamed = next(b.path for b in bks if b.filename == bk_v1.name)

                # Restoring v1 MUST prune orphaned R-02.json from 00_图纸解析规格_Specs/!
                pkg2.restore_from_backup(bk_v1_renamed, max_backups=10)
                self.assertTrue((pkg2.specs_dir / "R-01.json").is_file())
                self.assertFalse((pkg2.specs_dir / "R-02.json").exists())

                # Creating new backup with max_backups=2 prunes older OrigName_* backups too!
                pkg2.create_backup(max_backups=2)
                self.assertEqual(len(pkg2.list_backups()), 2)

    def test_rework_i3_mode1_settings_scope_cancelled_async_import_and_pack_atomicity(self):
        import threading
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        import bp2sw.workers as workers_mod
        from bp2sw.cad_ingest import IngestResult
        from bp2sw.project_store import PROJECT_DB_NAME

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            standalone_out = Path(td) / "standalone_out"
            standalone_out.mkdir()
            other_out = Path(td) / "user_edited_standalone"
            other_parts = Path(td) / "user_edited_parts"

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(standalone_out), auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    # 1) pack_current_tasks_to_package failure leaves tasks unmutated & closes DB handle cleanly
                    src_img = self._write_png(Path(td) / "atomic_src.png", (9, 8, 7))
                    win._add_image_paths([str(src_img)])
                    orig_src_path = win.tasks[0].source_path
                    failed_pkg_root = Path(td) / "FailedPack.bp2sw"
                    with patch(
                        "bp2sw.project_store.EquipmentProjectPackage.import_source_file",
                        side_effect=OSError("disk full"),
                    ):
                        with self.assertRaises(OSError):
                            win.pack_current_tasks_to_package(failed_pkg_root)
                    self.assertIsNone(win._active_package)
                    self.assertEqual(win.tasks[0].source_path, orig_src_path)
                    # Verify no leaked open SQLite handle locks .bp2sw_project.db on Windows
                    (failed_pkg_root / PROJECT_DB_NAME).unlink()
                    self.assertFalse((failed_pkg_root / PROJECT_DB_NAME).exists())

                    # 2) Enter Mode 1 and verify SettingsDialog cannot break <pkg_root> output scope
                    pkg_root = Path(td) / "ScopeGuard.bp2sw"
                    win.create_project_package(pkg_root)

                    class _FakeSettingsDlg:
                        def __init__(self, cfg_copy, parent=None, palette=None):
                            self._cfg = cfg_copy
                            self.tabs = MagicMock()
                            self.tabs.count.return_value = 3

                        def exec(self):
                            self._cfg.output_dir = str(other_out)
                            self._cfg.parts_output_dir = str(other_parts)
                            self._cfg.use_type_subfolders = False
                            self._cfg.save()
                            return 1

                    with patch.object(mw_mod, "SettingsDialog", _FakeSettingsDlg):
                        win._open_settings(tab_index=2)
                    self.assertEqual(Path(win.cfg.output_dir).resolve(), pkg_root.resolve())
                    self.assertTrue(win.cfg.use_type_subfolders)
                    self.assertEqual(win.cfg.parts_output_dir, "")
                    self.assertEqual(Path(win.cfg.standalone_output_dir).resolve(), other_out.resolve())
                    self.assertEqual(win.cfg.standalone_parts_output_dir, str(other_parts))

                    # 3) Cancelled async import in Mode 1 still copies already-emitted item into 00_原始图纸_Sources/
                    ext_dwgs = Path(td) / "ext_dwgs"
                    ext_dwgs.mkdir()
                    dwg1 = ext_dwgs / "A-01.dwg"
                    dwg2 = ext_dwgs / "A-02.dwg"
                    dwg1.write_bytes(b"fake-dwg-1")
                    dwg2.write_bytes(b"fake-dwg-2")
                    first_done = threading.Event()
                    second_entered = threading.Event()
                    release_second = threading.Event()

                    def staged_ingest(src_p: str, out_d: str):
                        if "A-02" in src_p:
                            second_entered.set()
                            release_second.wait(timeout=3.0)
                        png = Path(out_d) / "_cad_cache" / f"{Path(src_p).stem}.png"
                        png.parent.mkdir(parents=True, exist_ok=True)
                        png.write_bytes(b"png-bytes")
                        res = IngestResult(source_path=src_p, render_png_path=str(png), source_kind="dwg")
                        if "A-01" in src_p:
                            first_done.set()
                        return res

                    with patch.object(workers_mod, "ingest_source_file", side_effect=staged_ingest):
                        win._add_image_paths([str(dwg1), str(dwg2)], source_groups={str(dwg1): "G1", str(dwg2): "G1"})
                        self.assertTrue(first_done.wait(timeout=3.0))
                        self.assertTrue(second_entered.wait(timeout=3.0))
                        # Let GUI process item_ready for A-01 before stopping
                        deadline_ready = time.monotonic() + 2.0
                        while len(win.tasks) < 1 and time.monotonic() < deadline_ready:
                            self.app.processEvents()
                            time.sleep(0.01)
                        win._stop_queues()
                        release_second.set()
                        deadline_done = time.monotonic() + 5.0
                        while win._import_worker is not None and time.monotonic() < deadline_done:
                            self.app.processEvents()
                            time.sleep(0.01)
                        self.app.processEvents()

                    self.assertEqual(len(win.tasks), 1)
                    self.assertTrue(
                        Path(win.tasks[0].source_path).resolve().is_relative_to(win._active_package.sources_dir.resolve())
                    )
                    self.assertTrue(Path(win.tasks[0].source_path).is_file())
                    rows = win._active_package._conn.execute("SELECT source_rel_path FROM drawings").fetchall()
                    self.assertEqual(len(rows), 1)
                    self.assertTrue(str(rows[0]["source_rel_path"]).startswith("00_原始图纸_Sources/"))
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)


class TestV120DrawingSanitizerAndValidation(unittest.TestCase):
    """Component 1: Roughness normalization, SW note sanitization, wrapping, strict PDF check, prompts."""

    def test_normalize_roughness_to_gb(self):
        from bp2sw.sw_engine import normalize_roughness_to_gb

        self.assertEqual(normalize_roughness_to_gb("▽"), "Ra12.5")
        self.assertEqual(normalize_roughness_to_gb("▽▽"), "Ra6.3")
        self.assertEqual(normalize_roughness_to_gb("▽▽▽"), "Ra1.6")
        self.assertEqual(normalize_roughness_to_gb("▽▽▽▽"), "Ra0.8")
        self.assertEqual(normalize_roughness_to_gb("▽ (▽▽▽)"), "Ra12.5 (Ra1.6)")
        self.assertEqual(normalize_roughness_to_gb("▽ (▽▽▽ G)"), "Ra12.5 (磨削Ra1.6)")
        self.assertEqual(normalize_roughness_to_gb("▽ (▽▽)"), "Ra12.5 (Ra6.3)")
        self.assertEqual(normalize_roughness_to_gb("G▽▽▽"), "磨削Ra1.6")
        self.assertEqual(normalize_roughness_to_gb("△"), "Ra12.5")
        self.assertEqual(normalize_roughness_to_gb("   "), "Ra12.5")
        self.assertEqual(normalize_roughness_to_gb("Ra3.2"), "Ra3.2")

    def test_sanitize_sw_note_text_and_wrap_tech_notes_lines(self):
        from bp2sw.sw_engine import sanitize_sw_note_text, wrap_tech_notes_lines

        raw = "1. 表面▽▽▽G，密度≈7.85g/cm³，面积10mm²，范围10–20—30，孔∅12/⌀14 • 备注△\x00\x07\n\t第二行"
        cleaned = sanitize_sw_note_text(raw)
        self.assertNotIn("▽", cleaned)
        self.assertNotIn("△", cleaned)
        self.assertNotIn("\x00", cleaned)
        self.assertNotIn("\x07", cleaned)
        self.assertIn("磨削Ra1.6", cleaned)
        self.assertIn("约7.85g/cm^3", cleaned)
        self.assertIn("10mm^2", cleaned)
        self.assertIn("10-20-30", cleaned)
        self.assertIn("Φ12/Φ14", cleaned)
        self.assertIn(" . ", cleaned)
        self.assertIn("\n\t第二行", cleaned)

        long_lines = [
            "技术要求：",
            "1. 调质处理硬度要求控制在 HRC28-32 范围之内并且表面渗碳淬火有效硬化层深度达到 0.8mm-1.2mm 严禁裂纹。",
            "2. 未注倒角均为 C1 锐边倒钝去毛刺。",
        ]
        wrapped = wrap_tech_notes_lines(long_lines, max_cjk_cols=20, max_total_lines=12)
        self.assertGreater(len(wrapped), len(long_lines))
        self.assertTrue(wrapped[2].startswith("   "))

        many_lines = ["技术要求："] + [f"{i}. 第{i}条重要技术要求说明。" for i in range(1, 20)]
        capped = wrap_tech_notes_lines(many_lines, max_cjk_cols=26, max_total_lines=8)
        self.assertEqual(len(capped), 8)
        self.assertEqual(capped[-1], "   ...(其余详见原图)")

    def test_strict_pdf_validation_rejects_truncated_borderless_and_accepts_valid_pdf(self):
        import pymupdf
        from bp2sw.sw_engine import _is_fresh_valid_saved_file

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1) Minimal fake unit-test PDF (<= 4096 bytes) remains accepted
            tiny_pdf = root / "tiny.pdf"
            tiny_pdf.write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
            self.assertTrue(_is_fresh_valid_saved_file(str(tiny_pdf), (False, 0, 0)))

            # 2) Truncated borderless >4KB PDF (0 drawings, 2 text lines) MUST be rejected
            trunc_pdf = root / "truncated_borderless.pdf"
            doc_t = pymupdf.open()
            page_t = doc_t.new_page(width=595, height=842)
            page_t.insert_text((72, 72), "Part note only\nNo border")
            doc_t.save(str(trunc_pdf))
            doc_t.close()
            # Pad PDF comment tail to > 4096 bytes while keeping it a valid PyMuPDF-openable PDF
            with open(trunc_pdf, "ab") as fh:
                fh.write(b"\n%" + b"0" * 5000 + b"\n")
            self.assertGreater(trunc_pdf.stat().st_size, 4096)
            self.assertFalse(_is_fresh_valid_saved_file(str(trunc_pdf), (False, 0, 0)))
            # Confirm Windows file handle was closed deterministically
            trunc_pdf.unlink()
            self.assertFalse(trunc_pdf.exists())

            # 3) Valid >4KB PDF with >= 10 vector drawing paths MUST be accepted
            good_pdf = root / "valid_gb.pdf"
            doc_g = pymupdf.open()
            page_g = doc_g.new_page(width=842, height=595)
            for i in range(15):
                page_g.draw_line((20, 20 + i * 20), (800, 20 + i * 20))
            doc_g.save(str(good_pdf))
            doc_g.close()
            with open(good_pdf, "ab") as fh:
                fh.write(b"\n%" + b"1" * 5000 + b"\n")
            self.assertGreater(good_pdf.stat().st_size, 4096)
            self.assertTrue(_is_fresh_valid_saved_file(str(good_pdf), (False, 0, 0)))

            # 4) Corrupt >4KB PDF starting with %PDF- MUST be rejected
            bad_big = root / "corrupt_big.pdf"
            bad_big.write_bytes(b"%PDF-1.4\n" + b"X" * 6000)
            self.assertFalse(_is_fresh_valid_saved_file(str(bad_big), (False, 0, 0)))

    def test_prompts_enforce_gb_roughness_upright_a4_and_extended_templates(self):
        from bp2sw.gemini_agent import BLUEPRINT_SYSTEM_PROMPT

        self.assertIn("Ra12.5", BLUEPRINT_SYSTEM_PROMPT)
        self.assertIn("Ra1.6", BLUEPRINT_SYSTEM_PROMPT)
        self.assertIn("竖版 A4", BLUEPRINT_SYSTEM_PROMPT)
        self.assertIn("wrench_flats", BLUEPRINT_SYSTEM_PROMPT)
        self.assertIn("end_bolt_holes", BLUEPRINT_SYSTEM_PROMPT)
        self.assertIn("radial_holes", BLUEPRINT_SYSTEM_PROMPT)
        self.assertIn("bore_fillet_mm", BLUEPRINT_SYSTEM_PROMPT)
        self.assertIn("step_fillet_mm", BLUEPRINT_SYSTEM_PROMPT)


class TestV120CadIngestAndDxfUpgrades(unittest.TestCase):
    """Component 2: AutoCAD text decode, fake-spline detection, title-block attrs, logo hatch & frame strip."""

    def test_decode_autocad_text(self):
        from bp2sw.cad_ingest import decode_autocad_text

        self.assertEqual(decode_autocad_text("%%C32X96"), "Ø32X96")
        self.assertEqual(decode_autocad_text("HRc23%%d-25%%D"), "HRc23°-25°")
        self.assertEqual(decode_autocad_text("10%%p0.05"), "10±0.05")
        self.assertEqual(decode_autocad_text(r"{\H0.7x;\S+0.10^ +0.05;}"), "+0.10/+0.05")
        self.assertEqual(decode_autocad_text(r"{\fArial|b0;\C2;Ø25\S+0.02^ 0;}"), "Ø25+0.02/0")

    def test_vectorized_scan_dxf_disables_splines_and_dxf_path(self):
        import ezdxf
        from bp2sw.cad_ingest import ingest_source_file

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dxf_file = root / "scan_30031.dxf"
            doc = ezdxf.new()
            msp = doc.modelspace()
            for i in range(135):
                x0 = float(i % 15) * 10.0
                y0 = float(i // 15) * 10.0
                msp.add_spline([(x0, y0), (x0 + 3.0, y0 + 2.0), (x0 + 6.0, y0)])
            doc.saveas(str(dxf_file))

            res = ingest_source_file(str(dxf_file), str(root / "out"))
            self.assertFalse(res.has_splines)
            self.assertEqual(res.spline_count, 0)
            self.assertEqual(res.dxf_path, "")
            self.assertIn("矢量化转曲DWG", res.vector_summary)
            self.assertTrue(os.path.isfile(res.render_png_path))

    def test_dxf_title_block_attrs_frame_strip_part_crop_and_import_dxf_sketch_filter(self):
        import ezdxf
        from PIL import Image
        from bp2sw.cad_ingest import ingest_source_file
        from bp2sw.sw_engine import SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dxf_file = root / "framed_part.dxf"
            doc = ezdxf.new()
            blk = doc.blocks.new(name="A4圖框415")
            blk.add_lwpolyline([(0, 0), (210, 0), (210, 297), (0, 297), (0, 0)])
            blk.add_attdef("件號", insert=(10, 10))
            blk.add_attdef("零件名稱", insert=(50, 10))
            blk.add_attdef("材料", insert=(90, 10))
            blk.add_attdef("毛胚尺寸", insert=(130, 10))
            msp = doc.modelspace()
            ins = msp.add_blockref("A4圖框415", insert=(0, 0))
            ins.add_attrib("件號", "SB3134-60002", insert=(10, 10))
            ins.add_attrib("零件名稱", "側滑板連接軸", insert=(50, 10))
            ins.add_attrib("材料", "SCM21", insert=(90, 10))
            ins.add_attrib("毛胚尺寸", "%%C32X96", insert=(130, 10))

            # Part geometry strictly inside sheet (area ratio ~ 0.16)
            msp.add_line((60, 110), (150, 110))
            msp.add_line((150, 110), (150, 190))
            msp.add_line((150, 190), (60, 190))
            msp.add_line((60, 190), (60, 110))
            msp.add_circle((105, 150), radius=15)

            # Layer AM_11 frame helper line (must be excluded from part crop & _import_dxf_sketch)
            msp.add_line((5, 5), (205, 5), dxfattribs={"layer": "AM_11"})

            # SOLID logo redaction hatch (must be skipped) + ANSI31 cross-section hatch (must survive)
            solid_h = msp.add_hatch()
            solid_h.set_solid_fill(color=7)
            solid_h.paths.add_polyline_path([(40, 15), (140, 15), (140, 30), (40, 30)], is_closed=True)

            ansi_h = msp.add_hatch()
            ansi_h.set_pattern_fill("ANSI31", scale=2.0)
            ansi_h.paths.add_polyline_path([(65, 115), (90, 115), (90, 140), (65, 140)], is_closed=True)
            doc.saveas(str(dxf_file))

            res = ingest_source_file(str(dxf_file), str(root / "out"))
            self.assertEqual(res.title_block_attrs.get("件號"), "SB3134-60002")
            self.assertEqual(res.title_block_attrs.get("零件名稱"), "側滑板連接軸")
            self.assertEqual(res.title_block_attrs.get("材料"), "SCM21")
            self.assertEqual(res.title_block_attrs.get("毛胚尺寸"), "Ø32X96")
            self.assertTrue(res.vector_summary.startswith("标题栏属性["))
            self.assertIn("零件图元外包框=", res.vector_summary)
            self.assertIn("图框外包框=", res.vector_summary)
            self.assertTrue(res.part_crop_png_path and os.path.isfile(res.part_crop_png_path))
            with Image.open(res.render_png_path) as full_im:
                self.assertGreaterEqual(max(full_im.size), 2400)
            with Image.open(res.part_crop_png_path) as crop_im:
                self.assertGreaterEqual(max(crop_im.size), 2400)

            # Verify _import_dxf_sketch skips A4圖框415 frame INSERT and AM_11 layer by default
            eng = SolidWorksEngine(AppConfig(output_dir=str(root / "out")), manage_com=False)
            fake_doc = MagicMock()
            fake_sm = MagicMock()
            fake_sm.AddToDB = False
            fake_doc.SketchManager = fake_sm
            with patch.object(eng, "_select_plane", return_value=True), \
                 patch.object(eng, "_find_last_sketch", return_value="Sketch1"):
                sk_name = eng._import_dxf_sketch(fake_doc, str(dxf_file), exclude_frame_inserts=True)
            self.assertEqual(sk_name, "Sketch1")
            # Only the 4 part lines should be created (frame INSERT 4 lines + AM_11 line excluded)
            self.assertEqual(fake_sm.CreateLine.call_count, 4)
            self.assertEqual(fake_sm.CreateCircleByRadius.call_count, 1)

    def test_import_ingest_worker_uses_title_block_attrs_fallback_and_part_crop(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
        import bp2sw.workers as workers_mod
        from bp2sw.cad_ingest import IngestResult

        app = QApplication.instance() or QApplication([])
        _ = app
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dwg_src = root / "60002-A4.dwg"
            dwg_src.write_bytes(b"fake-dwg")
            render_png = root / "render.png"
            crop_png = root / "part_crop.png"
            render_png.write_bytes(b"\x89PNG\r\n\x1a\nfull")
            crop_png.write_bytes(b"\x89PNG\r\n\x1a\ncrop")

            fake_res = IngestResult(
                source_path=str(dwg_src),
                render_png_path=str(render_png),
                source_kind="dwg",
                dxf_path=str(root / "cad.dxf"),
                vector_summary="标题栏属性[件號=SB3134-60002]",
                part_crop_png_path=str(crop_png),
                title_block_attrs={
                    "件號": "SB3134-60002",
                    "零件名稱": "側滑板連接軸",
                    "材料": "SCM21",
                    "件數": "2",
                },
            )
            ready_tasks = []
            worker = workers_mod.ImportIngestWorker([(str(dwg_src), "G1")], str(root / "out"), {})
            worker.item_ready.connect(lambda t: ready_tasks.append(t), Qt.ConnectionType.DirectConnection)
            try:
                with patch.object(workers_mod, "ingest_source_file", return_value=fake_res):
                    worker.start()
                    self.assertTrue(worker.wait(4000))
            finally:
                worker.deleteLater()
                _drain_qt_deletes(QApplication.instance())

            self.assertEqual(len(ready_tasks), 1)
            t = ready_tasks[0]
            self.assertEqual(t.drawing_number, "SB3134-60002")
            self.assertEqual(t.part_name, "側滑板連接軸")
            self.assertEqual(t.material, "SCM21")
            self.assertEqual(t.bom_qty, "2")
            self.assertEqual(t.part_crop_path, str(crop_png))


class TestV120RasterCropAndDualVision(unittest.TestCase):
    """Component 3: Skew-tolerant raster frame stripping, zero-clip guard, and dual-image vision wiring."""

    def test_detect_part_region_bbox_strips_frame_tables_and_preserves_borderless_left_edge(self):
        from PIL import Image, ImageDraw
        from bp2sw.image_utils import detect_part_region_bbox, save_part_region_crop

        # 1) Bordered portrait A4 blueprint with revision strip, top-left process table, full-width title block
        w, h = 840, 1180
        img = Image.new("L", (w, h), 250)
        draw = ImageDraw.Draw(img)
        # Outer frame
        draw.rectangle([28, 28, w - 28, h - 28], outline=20, width=3)
        # Top revision strip
        draw.line([(28, 70), (w - 28, 70)], fill=20, width=2)
        draw.line([(28, 105), (w - 28, 105)], fill=20, width=2)
        # Top-left process table (6 horizontal rows)
        for ry in range(130, 290, 26):
            draw.line([(34, ry), (360, ry)], fill=20, width=2)
        draw.line([(34, 130), (34, 260)], fill=20, width=2)
        draw.line([(360, 130), (360, 260)], fill=20, width=2)
        # Bottom full-width title block (multiple horizontal rules)
        for by in (890, 930, 970, 1030, 1090, 1140):
            draw.line([(28, by), (w - 28, by)], fill=20, width=2)
        # Actual part view centered in whitespace
        draw.rectangle([290, 480, 560, 700], outline=15, width=4)
        draw.ellipse([370, 535, 480, 645], outline=15, width=3)

        bbox = detect_part_region_bbox(img)
        self.assertIsNotNone(bbox)
        x0, y0, x1, y1 = bbox
        self.assertLessEqual(x0, 290)
        self.assertGreaterEqual(x1, 560)
        self.assertLessEqual(y0, 480)
        self.assertGreaterEqual(y1, 700)
        self.assertGreater(y0, 250)  # stripped top revision & process table
        self.assertLessEqual(y1, 890)  # stopped above bottom title block

        # 2) Borderless scan with tall vertical dimension line near x=3% (must NOT clip left edge!)
        bw, bh = 1200, 850
        bl_img = Image.new("L", (bw, bh), 250)
        bl_draw = ImageDraw.Draw(bl_img)
        # Left dimension line at x=36 (3% from left), height 42% (< 0.78 guard!)
        bl_draw.line([(36, 220), (36, 580)], fill=15, width=3)
        bl_draw.rectangle([80, 220, 650, 580], outline=15, width=3)
        # Right-side bottom title block (bottom 24%, x=420..1180)
        for by in (660, 695, 730, 780, 825):
            bl_draw.line([(420, by), (1180, by)], fill=15, width=2)
        bl_draw.line([(420, 660), (420, 825)], fill=15, width=2)
        bl_draw.line([(1180, 660), (1180, 825)], fill=15, width=2)

        bl_bbox = detect_part_region_bbox(bl_img)
        self.assertIsNotNone(bl_bbox)
        self.assertLessEqual(bl_bbox[0], 36)  # ZERO left-edge clipping!
        self.assertLessEqual(bl_bbox[3], 660)  # excluded bottom-right title block

        # 3) Blank sheet -> fail safe None; save_part_region_crop returns None cleanly
        blank = Image.new("L", (800, 600), 255)
        self.assertIsNone(detect_part_region_bbox(blank))
        with tempfile.TemporaryDirectory() as td:
            src_p = Path(td) / "bordered.png"
            dst_p = Path(td) / "crop.png"
            img.save(src_p)
            saved = save_part_region_crop(str(src_p), str(dst_p), max_side=600)
            self.assertEqual(saved, str(dst_p))
            self.assertTrue(dst_p.is_file())

    def test_dual_image_vision_input_for_gemini_and_agy_agents(self):
        from PIL import Image
        from bp2sw.gemini_agent import GeminiBlueprintAgent
        from bp2sw.schemas import CustomScriptResponse

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            full_img = root / "sheet.png"
            crop_img = root / "part_crop.png"
            Image.new("RGB", (400, 300), (255, 255, 255)).save(full_img)
            Image.new("RGB", (200, 150), (255, 255, 255)).save(crop_img)

            sample_spec = BlueprintSpec(
                drawing_number="DUAL-01",
                part_name="连接轴",
                material="45",
                category="shaft_or_bolt",
            )

            # 1) GeminiBlueprintAgent dual-image analyze & custom script
            g_agent = GeminiBlueprintAgent(AppConfig(gemini_api_key="test-key", output_dir=str(root / "out")))
            fake_client = MagicMock()
            fake_client.interactions.create.return_value = MagicMock(
                output_text=sample_spec.model_dump_json()
            )
            with patch.object(g_agent, "_build_client", return_value=fake_client):
                g_agent.analyze_blueprint(
                    str(full_img),
                    bom_hint={"part_crop_path": str(crop_img)},
                    auto_retry_upright=False,
                )
            create_kw = fake_client.interactions.create.call_args.kwargs
            img_blocks = [b for b in create_kw["input"] if b.get("type") == "image"]
            self.assertEqual(len(img_blocks), 2)

            fake_client.interactions.create.return_value = MagicMock(
                output_text=CustomScriptResponse(explanation="ok", python_code="x=1").model_dump_json()
            )
            with patch.object(g_agent, "_build_client", return_value=fake_client):
                g_agent.generate_custom_sw_script(
                    sample_spec,
                    image_path=str(full_img),
                    part_crop_path=str(crop_img),
                )
            scr_kw = fake_client.interactions.create.call_args.kwargs
            scr_imgs = [b for b in scr_kw["input"] if b.get("type") == "image"]
            self.assertEqual(len(scr_imgs), 2)

            # 2) AntigravityCLIAgent dual-image prompt & temp cleanup
            agy_agent = AntigravityCLIAgent(AppConfig(output_dir=str(root / "agy_out")))
            captured_prompts = []

            def fake_run_agy(prompt, *_a, **_kw):
                captured_prompts.append(prompt)
                if len(captured_prompts) == 1:
                    return sample_spec.model_dump()
                return {"explanation": "ok", "python_code": "x=1"}

            with patch.object(agy_agent, "_run_agy", side_effect=fake_run_agy):
                agy_agent.analyze_blueprint(
                    str(full_img),
                    bom_hint={"part_crop_path": str(crop_img)},
                    auto_retry_upright=False,
                )
                agy_agent.generate_custom_sw_script(
                    sample_spec,
                    image_path=str(full_img),
                    part_crop_path=str(crop_img),
                )
            self.assertIn("_partcrop.png", captured_prompts[0])
            self.assertIn("Ra12.5", captured_prompts[0])
            self.assertIn("竖版 A4", captured_prompts[0])
            self.assertIn("_partcrop.png", captured_prompts[1])
            tmp_dir = Path(root / "agy_out") / "_antigravity_bridge" / "tmp_oriented"
            self.assertEqual(list(tmp_dir.glob("*.png")), [])


class TestV120CustomScriptErrorIsolation(unittest.TestCase):
    """Component 4: CustomScriptExecutionError separates 3D script errors from drawing/SaveAs errors."""

    def test_sw_engine_wraps_custom_script_and_zero_mass_only(self):
        from bp2sw.sw_engine import CustomScriptExecutionError, SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_file = root / "part.prtdot"
            tpl_file.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                part_template=str(tpl_file),
                export_sldprt=True,
                export_slddrw=False,
                export_pdf=False,
            )
            eng = SolidWorksEngine(cfg, manage_com=False)

            def _make_sw(mass_val: float):
                fake_part = MagicMock()
                fake_part.GetTitle.return_value = "Part1"
                fake_part.GetModelViewNames.return_value = ["*Isometric"]
                fake_part.FirstFeature = None
                mp = MagicMock()
                mp.Mass = mass_val
                fake_part.Extension.CreateMassProperty2 = mp
                fake_sw = MagicMock()
                fake_sw.RevisionNumber = "34.0.0"
                fake_sw.NewDocument.return_value = fake_part
                return fake_sw, fake_part

            custom_spec = BlueprintSpec(
                drawing_number="ERR-1",
                part_name="异形件",
                material="45",
                category="custom_script",
            )

            # 1) Runtime error inside _run_custom_script -> CustomScriptExecutionError
            eng.sw, _ = _make_sw(1.0)
            with self.assertRaises(CustomScriptExecutionError):
                eng.build_part_and_drawing(custom_spec, custom_script="raise ValueError('bad sketch')\n")

            # 2) Zero mass for custom_script -> CustomScriptExecutionError
            eng.sw, _ = _make_sw(0.0)
            with self.assertRaises(CustomScriptExecutionError):
                eng.build_part_and_drawing(custom_spec, custom_script="x = 1\n")

            # 3) Drawing/SaveAs failure AFTER valid 3D mass -> plain RuntimeError (NOT CustomScriptExecutionError!)
            eng.sw, fake_part = _make_sw(1.5)
            fake_part.SaveAs.return_value = False
            with self.assertRaises(RuntimeError) as ctx:
                eng.build_part_and_drawing(custom_spec, custom_script="x = 1\n")
            self.assertNotIsInstance(ctx.exception, CustomScriptExecutionError)

    def test_headless_runner_and_sw_worker_do_not_repair_on_drawing_save_error(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest
        from bp2sw.schemas import CustomScriptResponse
        from bp2sw.sw_engine import BuildOutput, CustomScriptExecutionError
        import bp2sw.workers as workers_mod

        app = QApplication.instance() or QApplication([])
        _ = app
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "bp.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            custom_spec = BlueprintSpec(
                drawing_number="NO-REP-1",
                part_name="异形件",
                material="45",
                category="custom_script",
            )

            # 1) HeadlessCADRunner: plain RuntimeError from drawing export must NOT call repair
            repair_calls = []

            class NoRepairAgent:
                def analyze_blueprint(self, *_a, **_kw):
                    return custom_spec, 0

                def generate_custom_sw_script(self, spec, previous_error="", **_kw):
                    if previous_error:
                        repair_calls.append(previous_error)
                    return CustomScriptResponse(explanation="v1", python_code="VALID_3D_SCRIPT")

            class DrawingFailEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    self.connected_version = "34.0.0"

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, *_a, **_kw):
                    raise RuntimeError("SolidWorks 保存 PDF 失败 (code=512)")

                def shutdown(self):
                    pass

            runner = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out"), auto_repair_script_retries=2),
                engine_factory=DrawingFailEngine,
                agent_factory=lambda _c: NoRepairAgent(),
            )
            resp = runner.run_job(HeadlessJobRequest(mode="full_pipeline", input_files=[str(img)]))
            self.assertEqual(resp.status, "failed")
            self.assertEqual(repair_calls, [])

            # 2) SolidWorksQueueWorker: plain RuntimeError -> 0 repairs; CustomScriptExecutionError -> triggers repair
            worker_repairs = []
            worker_done = []
            worker_failed = []
            attempts = []

            class WorkerRepairAgent:
                def generate_custom_sw_script(self, spec, previous_error="", **_kw):
                    worker_repairs.append(previous_error)
                    return CustomScriptResponse(explanation="fixed", python_code="FIXED_SCRIPT")

            def fake_build(spec, custom_script="", **_kw):
                attempts.append(custom_script)
                if custom_script == "PDF_FAIL_SCRIPT":
                    raise RuntimeError("SolidWorks 保存 PDF 失败")
                if custom_script == "BAD_3D_SCRIPT":
                    raise CustomScriptExecutionError("3D sketch failed")
                return BuildOutput(
                    part_path="p.SLDPRT",
                    drawing_path="",
                    pdf_path="",
                    preview_3d_path="",
                    preview_drw_path="",
                    calculated_mass_kg=1.0,
                    features=[],
                    log_lines=[],
                )

            w_cfg = AppConfig(
                output_dir=str(root / "w_out"),
                ai_engine="gemini_api",
                gemini_api_key="test-key",
                auto_repair_script_retries=2,
            )
            w = workers_mod.SolidWorksQueueWorker(w_cfg)
            w.task_finished.connect(lambda tid, _o, scr: worker_done.append((tid, scr)), Qt.ConnectionType.DirectConnection)
            w.task_failed.connect(lambda tid, err: worker_failed.append((tid, err)), Qt.ConnectionType.DirectConnection)
            t_pdf_fail = TaskRecord(
                task_id="t_pdf",
                drawing_number="NO-REP-1",
                image_path="",
                spec_json=custom_spec.model_dump_json(),
                custom_script="PDF_FAIL_SCRIPT",
            )
            t_3d_fail = TaskRecord(
                task_id="t_3d",
                drawing_number="NO-REP-1",
                image_path="",
                spec_json=custom_spec.model_dump_json(),
                custom_script="BAD_3D_SCRIPT",
            )
            try:
                with patch.object(workers_mod, "_make_agent", return_value=WorkerRepairAgent()), \
                     patch.object(workers_mod.SolidWorksEngine, "connect", return_value=(True, "ok")), \
                     patch.object(workers_mod.SolidWorksEngine, "build_part_and_drawing", side_effect=fake_build):
                    w.start()
                    w.enqueue_build(t_pdf_fail)
                    w.enqueue_build(t_3d_fail)
                    deadline = time.monotonic() + 5.0
                    while (len(worker_failed) < 1 or len(worker_done) < 1) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(w.shutdown(4000))
            finally:
                w.deleteLater()
                _drain_qt_deletes(QApplication.instance())

            self.assertEqual(len(worker_failed), 1)
            self.assertEqual(worker_failed[0][0], "t_pdf")
            self.assertEqual(len(worker_done), 1)
            self.assertEqual(worker_done[0], ("t_3d", "FIXED_SCRIPT"))
            # Repair was ONLY called once (for t_3d CustomScriptExecutionError, never for t_pdf RuntimeError!)
            self.assertEqual(len(worker_repairs), 1)
            self.assertIn("3D sketch failed", worker_repairs[0])


class TestV120ParametricBuildersAndDrawingQuality(unittest.TestCase):
    """Component 5: Extended schemas, physics validator, 3D builders, angular-dim guard, PCD & revolved layouts."""

    def test_shaft_extended_physics_and_schema_inline(self):
        from bp2sw.antigravity_agent import inline_json_schema
        from bp2sw.schemas import (
            ShaftEndHolePatternSpec,
            ShaftOrBoltSpec,
            ShaftRadialHoleSpec,
            ShaftStepSpec,
            ShaftWrenchFlatSpec,
        )

        # Ensure extended BlueprintSpec still inlines with zero $defs/$ref/anyOf
        inlined = inline_json_schema(BlueprintSpec.model_json_schema())
        shaft_props = inlined["properties"]["shaft_or_bolt"]["properties"]
        self.assertIn("wrench_flats", shaft_props)
        self.assertIn("end_bolt_holes", shaft_props)
        self.assertIn("radial_holes", shaft_props)
        bf_props = inlined["properties"]["bushing_or_flange"]["properties"]
        self.assertIn("bore_fillet_mm", bf_props)
        self.assertIn("step_fillet_mm", bf_props)

        base_spec = BlueprintSpec(
            drawing_number="SH-1",
            part_name="阶梯轴",
            material="45",
            category="shaft_or_bolt",
            shaft_or_bolt=ShaftOrBoltSpec(
                total_length_mm=100.0,
                steps=[ShaftStepSpec(length_mm=100.0, diameter_mm=40.0)],
            ),
        )
        feat_spec = BlueprintSpec(
            drawing_number="SH-2",
            part_name="带孔扁方轴",
            material="45",
            category="shaft_or_bolt",
            shaft_or_bolt=ShaftOrBoltSpec(
                total_length_mm=100.0,
                steps=[ShaftStepSpec(length_mm=100.0, diameter_mm=40.0)],
                wrench_flats=[ShaftWrenchFlatSpec(x_start_mm=10.0, x_end_mm=30.0, across_flats_mm=32.0)],
                end_bolt_holes=[ShaftEndHolePatternSpec(end="right", pcd_mm=24.0, count=4, diameter_mm=6.0, depth_mm=15.0)],
                radial_holes=[ShaftRadialHoleSpec(x_mm=60.0, diameter_mm=8.0, through_all=True)],
            ),
        )
        base_mass = validate_blueprint_spec(base_spec).estimated_mass_kg
        feat_mass = validate_blueprint_spec(feat_spec).estimated_mass_kg
        self.assertIsNotNone(base_mass)
        self.assertIsNotNone(feat_mass)
        self.assertLess(feat_mass, base_mass)

    def test_bushing_fillets_chamfer_and_shaft_features_3d_builders(self):
        from bp2sw.schemas import (
            ShaftEndHolePatternSpec,
            ShaftOrBoltSpec,
            ShaftRadialHoleSpec,
            ShaftStepSpec,
            ShaftWrenchFlatSpec,
        )
        from bp2sw.sw_engine import SolidWorksEngine

        eng = SolidWorksEngine(AppConfig(), manage_com=False)

        # 1) Bushing with chamfer + bore_fillet + step_fillet uses Create3PointArc inside revolved profile
        bf_doc = MagicMock()
        bf_sm = MagicMock()
        bf_doc.SketchManager = bf_sm
        bf_spec = BushingOrFlangeSpec(
            outer_diameter_mm=100.0,
            bore_diameter_mm=40.0,
            total_length_mm=50.0,
            hub_diameter_mm=70.0,
            hub_length_mm=25.0,
            chamfer_mm=2.0,
            bore_fillet_mm=3.0,
            step_fillet_mm=2.5,
        )
        logs_bf: list[str] = []
        with patch.object(eng, "_select_plane", return_value=True), \
             patch.object(eng, "_find_last_sketch", return_value="Sk1"), \
             patch.object(eng, "_revolve_boss", return_value=MagicMock()):
            eng._build_bushing_or_flange(bf_doc, bf_spec, logs_bf)
        # 2 bore fillets (left & right) + 1 step inner fillet = 3 Create3PointArc calls!
        self.assertEqual(bf_sm.Create3PointArc.call_count, 3)
        self.assertTrue(any("内孔R3" in l and "台阶R2.5" in l and "C2" in l for l in logs_bf))

        # 1b) Shallow flange-to-hub step with step_fillet_mm=0.0 and chamfer_mm > step_drop
        # Must stay strictly monotonic in Y across X=flange_l=25mm (no undercut or self-intersection!)
        for od, hd, expect_dir in ((100.0, 96.0, -1), (96.0, 100.0, 1)):
            sh_bf_doc = MagicMock()
            sh_bf_sm = MagicMock()
            lines_mm = []
            sh_bf_sm.CreateLine.side_effect = lambda x1, y1, z1, x2, y2, z2, _out=lines_mm: _out.append(
                (round(x1 * 1000.0, 3), round(y1 * 1000.0, 3), round(x2 * 1000.0, 3), round(y2 * 1000.0, 3))
            )
            sh_bf_doc.SketchManager = sh_bf_sm
            shallow_spec = BushingOrFlangeSpec(
                outer_diameter_mm=od,
                bore_diameter_mm=20.0,
                total_length_mm=50.0,
                hub_diameter_mm=hd,
                hub_length_mm=25.0,
                chamfer_mm=3.0,
                step_fillet_mm=0.0,
            )
            with patch.object(eng, "_select_plane", return_value=True), \
                 patch.object(eng, "_find_last_sketch", return_value="SkShallow"), \
                 patch.object(eng, "_revolve_boss", return_value=MagicMock()):
                eng._build_bushing_or_flange(sh_bf_doc, shallow_spec, [])
            step_segs = [seg for seg in lines_mm if abs(seg[0] - 25.0) < 1e-3 and abs(seg[2] - 25.0) < 1e-3]
            self.assertTrue(step_segs, f"Expected vertical step segment at X=25 for od={od}, hd={hd}")
            for x1, y1, x2, y2 in step_segs:
                if expect_dir < 0:
                    self.assertGreater(y1, y2, f"Reversed vertical step segment: {(x1, y1, x2, y2)}")
                    self.assertGreaterEqual(y2, hd / 2.0 - 1e-3)
                else:
                    self.assertLess(y1, y2, f"Reversed vertical step segment: {(x1, y1, x2, y2)}")
                    self.assertGreaterEqual(y1, od / 2.0 - 1e-3)
            # Also confirm outer end chamfers remain at full chamfer_mm=3.0 (not shrunk to ch_step!)
            self.assertTrue(
                any(abs(x1 - 0.0) < 1e-3 and abs(x2 - 3.0) < 1e-3 for x1, _y1, x2, _y2 in lines_mm),
                f"Expected outer left chamfer C3 preserved: {lines_mm}",
            )

        # 2) Shaft with wrench_flats (angle 0 & 90), left/right end_bolt_holes, and radial_holes (through & blind)
        sh_doc = MagicMock()
        sh_sm = MagicMock()
        sh_doc.SketchManager = sh_sm
        ref_plane_mock = MagicMock()
        ref_plane_mock.Select2.return_value = True
        sh_doc.FeatureManager.InsertRefPlane.return_value = ref_plane_mock
        sh_spec = ShaftOrBoltSpec(
            total_length_mm=120.0,
            steps=[
                ShaftStepSpec(length_mm=80.0, diameter_mm=40.0),
                ShaftStepSpec(length_mm=40.0, diameter_mm=30.0),
            ],
            wrench_flats=[
                ShaftWrenchFlatSpec(x_start_mm=10.0, x_end_mm=30.0, across_flats_mm=32.0, angle_deg=0.0),
                ShaftWrenchFlatSpec(x_start_mm=40.0, x_end_mm=55.0, across_flats_mm=34.0, angle_deg=90.0),
            ],
            end_bolt_holes=[
                ShaftEndHolePatternSpec(end="left", pcd_mm=0.0, count=1, diameter_mm=8.0, depth_mm=15.0),
                ShaftEndHolePatternSpec(end="right", pcd_mm=20.0, count=4, diameter_mm=6.0, depth_mm=20.0),
            ],
            radial_holes=[
                ShaftRadialHoleSpec(x_mm=70.0, diameter_mm=6.0, through_all=True, angle_deg=0.0),
                ShaftRadialHoleSpec(x_mm=60.0, diameter_mm=5.0, through_all=False, depth_mm=12.0, angle_deg=90.0),
                ShaftRadialHoleSpec(x_mm=100.0, diameter_mm=4.0, through_all=False, depth_mm=8.0, angle_deg=0.0),
            ],
        )
        selected_planes = []
        through_cuts = []
        blind_cuts = []
        logs_sh: list[str] = []
        with patch.object(eng, "_select_plane", side_effect=lambda _d, p: selected_planes.append(p) or True), \
             patch.object(eng, "_find_last_sketch", return_value="Sk"), \
             patch.object(eng, "_revolve_boss", return_value=MagicMock()), \
             patch.object(eng, "_extrude_cut_through_all", side_effect=lambda _d, s: through_cuts.append(s) or MagicMock()), \
             patch.object(eng, "_extrude_cut_blind", side_effect=lambda _d, s, depth, flip_dir=False: blind_cuts.append((depth, flip_dir)) or MagicMock()):
            eng._build_shaft_or_bolt(sh_doc, sh_spec, logs_sh)
        # Verify wrench flats used front & top planes + 2*2=4 rectangles
        self.assertEqual(sh_sm.CreateCornerRectangle.call_count, 4)
        # Verify InsertRefPlane created: right-end (0.12 m), blind radial on D=40 step (0.02 m), blind radial on D=30 step (0.015 m)
        ref_calls = [c.args for c in sh_doc.FeatureManager.InsertRefPlane.call_args_list]
        self.assertEqual(
            ref_calls,
            [
                (8, 0.12, 0, 0, 0, 0),
                (8, 0.02, 0, 0, 0, 0),
                (8, 0.015, 0, 0, 0, 0),
            ],
        )
        # 1 left hole + 4 right holes + 3 radial holes = 8 circles
        self.assertEqual(sh_sm.CreateCircleByRadius.call_count, 8)
        # 2 wrench flats + 1 through radial hole = 3 through cuts; 2 end patterns + 2 blind radials (inward flip_dir=True) = 4 blind cuts
        self.assertEqual(len(through_cuts), 3)
        self.assertEqual(blind_cuts, [(15.0, False), (20.0, True), (12.0, True), (8.0, True)])
        self.assertIn("top", selected_planes)

    def test_add_dim_model_deletes_bogus_angular_dim_and_keeps_valid_groove_angle(self):
        from types import SimpleNamespace
        from bp2sw.sw_engine import SolidWorksEngine

        eng = SolidWorksEngine(AppConfig(), manage_com=False)
        drw = MagicMock()
        drw.Extension.SelectByID2.return_value = True
        view = MagicMock()
        view.Name = "Drawing View1"
        ann_mock = MagicMock()

        def _strict_get_text(suffix_val: str = ""):
            def _gt(part_id: int):
                if part_id == 0:
                    raise RuntimeError("swDimensionTextAll invalid for GetText")
                if part_id == 2:
                    return suffix_val
                return ""
            return _gt

        # 1a) Bogus angular dimension detected via preferred IDisplayDimension.Type2 == 3 (swAngularDimension)
        bad_dd_type2 = SimpleNamespace(
            Type2=3,
            GetType=lambda: 0,
            GetDimension2=lambda _i: SimpleNamespace(GetType=lambda: 0),
            GetText=_strict_get_text(""),
            GetAnnotation=lambda: ann_mock,
            SetText=MagicMock(),
        )
        drw.AddDimension2.return_value = bad_dd_type2
        with patch.object(eng, "_m2s", return_value=(0.1, 0.1)):
            res1a = eng._add_dim_model(drw, view, (0, 10, 0), (0, -10, 0), (50, 50), prefix="<MOD-DIAM>")
        self.assertIsNone(res1a)
        drw.EditDelete.assert_called_once()

        # 1b) Bogus angular dimension detected via IDimension.GetType() == 1 (swDimensionParamTypeDoubleAngular)
        drw.EditDelete.reset_mock()
        bad_dd_inner = SimpleNamespace(
            Type2=0,
            GetType=lambda: 0,
            GetDimension2=lambda _i: SimpleNamespace(GetType=lambda: 1),
            GetText=_strict_get_text(""),
            GetAnnotation=lambda: ann_mock,
            SetText=MagicMock(),
        )
        drw.AddDimension2.return_value = bad_dd_inner
        with patch.object(eng, "_m2s", return_value=(0.1, 0.1)):
            res1b = eng._add_dim_model(drw, view, (0, 10, 0), (0, -10, 0), (50, 50), override_text="M20")
        self.assertIsNone(res1b)
        drw.EditDelete.assert_called_once()

        # 1c) Bogus angular dimension detected via valid GetText(2) suffix containing ° (even when GetText(0) raises)
        drw.EditDelete.reset_mock()
        bad_dd_suffix = SimpleNamespace(
            Type2=0,
            GetType=lambda: 0,
            GetDimension2=lambda _i: SimpleNamespace(GetType=lambda: 0),
            GetText=_strict_get_text("°"),
            GetAnnotation=lambda: ann_mock,
            SetText=MagicMock(),
        )
        drw.AddDimension2.return_value = bad_dd_suffix
        with patch.object(eng, "_m2s", return_value=(0.1, 0.1)):
            res1c = eng._add_dim_model(drw, view, (0, 10, 0), (0, -10, 0), (50, 50), prefix="<MOD-DIAM>")
        self.assertIsNone(res1c)
        drw.EditDelete.assert_called_once()

        # 2) Valid linear diameter (Type2 == 2, IDimension.GetType() == 0) -> preserved & SetText called
        drw.EditDelete.reset_mock()
        good_dia_dd = SimpleNamespace(
            Type2=2,
            GetType=lambda: 2,
            GetDimension2=lambda _i: SimpleNamespace(GetType=lambda: 0),
            GetText=_strict_get_text(""),
            GetAnnotation=lambda: ann_mock,
            SetText=MagicMock(),
        )
        drw.AddDimension2.return_value = good_dia_dd
        with patch.object(eng, "_m2s", return_value=(0.1, 0.1)):
            res_lin = eng._add_dim_model(drw, view, (0, 10, 0), (0, -10, 0), (50, 50), prefix="<MOD-DIAM>")
        self.assertIs(res_lin, good_dia_dd)
        drw.EditDelete.assert_not_called()

        # 3) Legitimate V-pulley groove angle (prefix="", override_text=None, suffix="±30'") -> preserved!
        drw.EditDelete.reset_mock()
        good_ang_dd = SimpleNamespace(
            Type2=3,
            GetType=lambda: 3,
            GetDimension2=lambda _i: SimpleNamespace(GetType=lambda: 1),
            GetText=_strict_get_text("°"),
            GetAnnotation=lambda: ann_mock,
            SetText=MagicMock(),
        )
        drw.AddDimension2.return_value = good_ang_dd
        with patch.object(eng, "_m2s", return_value=(0.1, 0.1)):
            res2 = eng._add_dim_model(drw, view, (0, 10, 0), (5, 10, 0), (50, 60), suffix="±30'")
        self.assertIs(res2, good_ang_dd)
        drw.EditDelete.assert_not_called()

    def test_drawing_custom_revolved_shaft_vs_disc_and_bushing_pcd_and_sanitized_notes(self):
        from bp2sw.sw_engine import SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_a4 = root / "a4.drwdot"
            tpl_a4.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                drawing_a4_template=str(tpl_a4),
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
            )
            eng = SolidWorksEngine(cfg, manage_com=False)

            def _make_drw_mocks():
                from types import SimpleNamespace

                drw = MagicMock()
                drw.GetTitle = lambda: "Drw1"
                sheet = SimpleNamespace(
                    GetProperties2=lambda: [0, 0, 0, 0, 0, 0.297, 0.210],
                    SetScale=MagicMock(),
                )
                drw.GetCurrentSheet = lambda: sheet
                drw.CreateDrawViewFromModelView3.side_effect = lambda *_a: MagicMock(Name="V_MODEL")
                drw.CreateUnfoldedViewAt3.side_effect = lambda *_a: MagicMock(Name="V_UNFOLD")
                drw.CreateSectionViewAt5.side_effect = lambda *_a: MagicMock(Name="V_SEC")
                sw = MagicMock()
                sw.NewDocument.return_value = drw
                return sw, drw

            # 1) Custom revolved SHAFT on Landscape A4 (297x210): NO section view; v_iso moved to right-middle clear of bottom-left 技术要求
            sw_sh, drw_sh = _make_drw_mocks()
            eng.sw = sw_sh
            shaft_custom = BlueprintSpec(
                drawing_number="CR-SH",
                part_name="传动轴",
                material="45",
                default_roughness="▽ (▽▽▽ G)",
                technical_notes=["1. 表面粗糙度▽▽▽，其余▽。"],
                recommended_sheet_size="A4",
                category="custom_script",
            )
            vn_shaft = {
                "front": "*前视",
                "left": "*左视",
                "right": "*右视",
                "top": "*上视",
                "iso": "*等轴测",
                "_has_revolve": True,
                "_bbox_mm": (120.0, 40.0, 40.0),
                "_bbox_raw_mm": (0.0, -20.0, -20.0, 120.0, 20.0, 20.0),
            }
            dim_probes = []
            note_calls = []
            with patch.object(eng, "_m2s", return_value=(0.1, 0.1)), \
                 patch.object(eng, "_add_dim_model", side_effect=lambda _d, _v, p1, p2, *a, **kw: dim_probes.append((p1, p2))), \
                 patch.object(eng, "_add_centermark"), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, x, y, *_a, **_kw: note_calls.append((txt, x, y))):
                eng._create_gb_drawing("p.SLDPRT", vn_shaft, shaft_custom, "", "", "", "", [])
            drw_sh.CreateSectionViewAt5.assert_not_called()
            drw_sh.CreateUnfoldedViewAt3.assert_called_once()
            # Midpoint OD probe x_mid_b = 60.0 (not chamfered end 0.0!)
            self.assertTrue(any(p1[0] == 60.0 for p1, _p2 in dim_probes))
            # Roughness & tech notes sanitized (zero ▽!)
            note_texts = [t for t, _x, _y in note_calls]
            self.assertTrue(all("▽" not in t for t in note_texts))
            self.assertTrue(any("Ra12.5 (磨削Ra1.6)" in t for t in note_texts))
            # Verify v_iso is placed in right-middle (X >= 200mm), leaving bottom-left clear for 技术要求 (X=30mm)
            iso_calls = [c.args for c in drw_sh.CreateDrawViewFromModelView3.call_args_list if c.args[1] == "*等轴测"]
            self.assertEqual(len(iso_calls), 1)
            iso_x_mm = iso_calls[0][2] * 1000.0
            self.assertGreaterEqual(iso_x_mm, 200.0)
            tech_note = [item for item in note_calls if item[0].startswith("技术要求")][0]
            self.assertLessEqual(tech_note[1], 35.0)

            # 2) Non-revolved 3-view custom_script on Landscape A4: v_top occupies bottom-left (~83, 73.5)
            # -> 技术要求 MUST be placed above GB title block (tech_x >= 130, tech_y >= 80), clear of v_top!
            sw_3v, drw_3v = _make_drw_mocks()
            eng.sw = sw_3v
            vn_3v = {
                "front": "*前视",
                "left": "*左视",
                "right": "*右视",
                "top": "*上视",
                "iso": "*等轴测",
                "_has_revolve": False,
                "_bbox_mm": (100.0, 60.0, 30.0),
                "_bbox_raw_mm": (0.0, 0.0, 0.0, 100.0, 60.0, 30.0),
            }
            notes_3v = []
            with patch.object(eng, "_m2s", return_value=(0.1, 0.1)), \
                 patch.object(eng, "_add_dim_model"), \
                 patch.object(eng, "_add_centermark"), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, x, y, *_a, **_kw: notes_3v.append((txt, x, y))):
                eng._create_gb_drawing("p.SLDPRT", vn_3v, shaft_custom, "", "", "", "", [])
            tech_3v = [item for item in notes_3v if item[0].startswith("技术要求")][0]
            # v_top center X is 297 * 0.26 = 77.2 mm; tech_3v starts at X=126 mm cleanly above title block (Y >= 80 mm)
            self.assertGreaterEqual(tech_3v[1], 120.0)
            self.assertGreaterEqual(tech_3v[2], 80.0)

            # 3) Custom revolved DISC (dx=30 <= max_d=100 * 1.25): DOES create Section View A-A
            sw_dc, drw_dc = _make_drw_mocks()
            eng.sw = sw_dc
            vn_disc = dict(vn_shaft, _bbox_mm=(30.0, 100.0, 100.0), _bbox_raw_mm=(0.0, -50.0, -50.0, 30.0, 50.0, 50.0))
            with patch.object(eng, "_m2s", return_value=(0.1, 0.1)), \
                 patch.object(eng, "_add_dim_model"), \
                 patch.object(eng, "_add_centermark"), \
                 patch.object(eng, "_export_preview_png", return_value=""):
                eng._create_gb_drawing("p.SLDPRT", vn_disc, shaft_custom, "", "", "", "", [])
            drw_dc.CreateSectionViewAt5.assert_called_once()

            # 4) Bushing/Flange with bolt holes adds PCD Ø note on v_end
            sw_bf, drw_bf = _make_drw_mocks()
            eng.sw = sw_bf
            bf_spec = BlueprintSpec(
                drawing_number="BF-PCD",
                part_name="法兰盘",
                material="45",
                recommended_sheet_size="A4",
                category="bushing_or_flange",
                bushing_or_flange=BushingOrFlangeSpec(
                    outer_diameter_mm=120.0,
                    bore_diameter_mm=40.0,
                    total_length_mm=25.0,
                    bolt_circle_diameter_mm=90.0,
                    bolt_hole_count=4,
                    bolt_hole_diameter_mm=10.0,
                ),
            )
            bf_notes = []
            with patch.object(eng, "_m2s", return_value=(0.1, 0.1)), \
                 patch.object(eng, "_add_dim_model"), \
                 patch.object(eng, "_add_centermark"), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, *_a, **_kw: bf_notes.append(txt)):
                eng._create_gb_drawing("p.SLDPRT", vn_disc, bf_spec, "", "", "", "", [])
            self.assertTrue(any("PCD Φ90" in t for t in bf_notes))


class TestClosedLoopConfigSchemaAndSettings(unittest.TestCase):
    """3-Stage Closed Loop: AppConfig clamping, TaskRecord backwards compat, and SettingsDialog persistence."""

    def test_app_config_closed_loop_defaults_clamping_and_fallbacks(self):
        cfg_default = AppConfig()
        self.assertEqual(cfg_default.auto_spec_self_check_retries, 1)
        self.assertEqual(cfg_default.auto_qa_repair_rounds, 2)
        self.assertEqual(cfg_default.qa_pass_score_threshold, 85)

        cfg_lo = AppConfig(
            auto_spec_self_check_retries=-5,
            auto_qa_repair_rounds=-1,
            qa_pass_score_threshold=10,
        )
        self.assertEqual(cfg_lo.auto_spec_self_check_retries, 0)
        self.assertEqual(cfg_lo.auto_qa_repair_rounds, 0)
        self.assertEqual(cfg_lo.qa_pass_score_threshold, 50)

        cfg_hi = AppConfig(
            auto_spec_self_check_retries=99,
            auto_qa_repair_rounds=10,
            qa_pass_score_threshold=150,
        )
        self.assertEqual(cfg_hi.auto_spec_self_check_retries, 2)
        self.assertEqual(cfg_hi.auto_qa_repair_rounds, 3)
        self.assertEqual(cfg_hi.qa_pass_score_threshold, 100)

        for bad_val in ("invalid", None, True, False, float("inf"), float("nan")):
            cfg_bad = AppConfig(
                auto_spec_self_check_retries=bad_val,  # type: ignore[arg-type]
                auto_qa_repair_rounds=bad_val,  # type: ignore[arg-type]
                qa_pass_score_threshold=bad_val,  # type: ignore[arg-type]
            )
            self.assertEqual(cfg_bad.auto_spec_self_check_retries, 1)
            self.assertEqual(cfg_bad.auto_qa_repair_rounds, 2)
            self.assertEqual(cfg_bad.qa_pass_score_threshold, 85)

    def test_task_record_qa_repair_round_backwards_compatible_persistence(self):
        from bp2sw.project_store import EquipmentProjectPackage

        legacy_json = json.dumps(
            {
                "task_id": "legacy_1",
                "drawing_number": "OLD-01",
                "part_name": "旧垫板",
                "image_path": "",
            },
            ensure_ascii=False,
        )
        parsed = TaskRecord.model_validate_json(legacy_json)
        self.assertEqual(parsed.qa_repair_round, 0)

        with tempfile.TemporaryDirectory() as td:
            pkg_root = Path(td) / "LegacyTest.bp2sw"
            with EquipmentProjectPackage(pkg_root, create_if_missing=True, decorate=False) as pkg:
                t = TaskRecord(
                    task_id="r_persist",
                    drawing_number="CL-01",
                    part_name="闭环件",
                    image_path="",
                    qa_repair_round=2,
                )
                pkg.save_tasks([t])
                # Also inject a legacy row whose record_json omits qa_repair_round
                legacy_sql_json = json.dumps(
                    {
                        "task_id": "legacy_sql",
                        "drawing_number": "OLD-02",
                        "part_name": "旧库行",
                        "image_path": "",
                    },
                    ensure_ascii=False,
                )
                pkg._conn.execute(
                    """
                    INSERT INTO drawings(task_id, position, drawing_number, part_name, record_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("legacy_sql", 1, "OLD-02", "旧库行", legacy_sql_json, "2026-01-01T00:00:00+00:00"),
                )
                pkg._conn.commit()
                loaded = pkg.load_tasks(reingest_missing_previews=False)
                by_id = {x.task_id: x for x in loaded}
                self.assertEqual(by_id["r_persist"].qa_repair_round, 2)
                self.assertEqual(by_id["legacy_sql"].qa_repair_round, 0)

    def test_settings_dialog_closed_loop_controls_persist(self):
        from PySide6.QtWidgets import QApplication
        import bp2sw.config as cfg_mod
        from bp2sw.gui.settings_dialog import SettingsDialog

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path):
                cfg = AppConfig(
                    auto_spec_self_check_retries=1,
                    auto_qa_repair_rounds=2,
                    qa_pass_score_threshold=85,
                    export_sldprt=True,
                )
                dlg = SettingsDialog(cfg)
                try:
                    self.assertEqual((dlg.sp_spec_self_check.minimum(), dlg.sp_spec_self_check.maximum()), (0, 2))
                    self.assertEqual((dlg.sp_qa_repair_rounds.minimum(), dlg.sp_qa_repair_rounds.maximum()), (0, 3))
                    self.assertEqual((dlg.sp_qa_pass_threshold.minimum(), dlg.sp_qa_pass_threshold.maximum()), (50, 100))
                    self.assertEqual(dlg.sp_spec_self_check.value(), 1)
                    self.assertEqual(dlg.sp_qa_repair_rounds.value(), 2)
                    self.assertEqual(dlg.sp_qa_pass_threshold.value(), 85)
                    self.assertIn("0=仅评分不返工", dlg.sp_qa_repair_rounds.toolTip())

                    dlg.sp_spec_self_check.setValue(2)
                    dlg.sp_qa_repair_rounds.setValue(3)
                    dlg.sp_qa_pass_threshold.setValue(90)
                    dlg._on_accept()

                    self.assertEqual(cfg.auto_spec_self_check_retries, 2)
                    self.assertEqual(cfg.auto_qa_repair_rounds, 3)
                    self.assertEqual(cfg.qa_pass_score_threshold, 90)

                    reloaded = AppConfig.load()
                    self.assertEqual(reloaded.auto_spec_self_check_retries, 2)
                    self.assertEqual(reloaded.auto_qa_repair_rounds, 3)
                    self.assertEqual(reloaded.qa_pass_score_threshold, 90)
                finally:
                    dlg.deleteLater()
                    _drain_qt_deletes(app)


class TestClosedLoopDecisionHelpers(unittest.TestCase):
    """Stage-1 & Stage-3 decision helpers in physics_validator."""

    def test_needs_spec_self_check_retry_and_candidate_ranking(self):
        from bp2sw.physics_validator import (
            is_better_or_equal_spec_candidate,
            needs_spec_self_check_retry,
        )

        good_plate = BlueprintSpec(
            drawing_number="P-OK",
            part_name="底板",
            material="Q235-A",
            category="plate_with_holes",
            confidence=0.85,
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        )
        good_val = validate_blueprint_spec(good_plate)
        self.assertEqual(needs_spec_self_check_retry(good_plate, good_val), (False, []))

        # Boundary confidence 0.72 -> OK; 0.71 -> triggers retry
        boundary_plate = good_plate.model_copy(update={"confidence": 0.72})
        self.assertEqual(needs_spec_self_check_retry(boundary_plate, good_val)[0], False)
        low_conf_plate = good_plate.model_copy(update={"confidence": 0.65})
        need_lc, reasons_lc = needs_spec_self_check_retry(low_conf_plate, good_val)
        self.assertTrue(need_lc)
        self.assertTrue(any("0.65" in r for r in reasons_lc))

        # Physics warnings trigger retry
        bad_hole_plate = BlueprintSpec(
            drawing_number="P-BAD",
            part_name="越界板",
            material="Q235-A",
            category="plate_with_holes",
            confidence=0.90,
            plate=PlateSpec(
                length_mm=100,
                width_mm=80,
                thickness_mm=10,
                origin_mode="bottom_left",
                holes=[HoleSpec(x_mm=98, y_mm=40, diameter_mm=10)],
            ),
        )
        bad_hole_val = validate_blueprint_spec(bad_hole_plate)
        need_w, reasons_w = needs_spec_self_check_retry(bad_hole_plate, bad_hole_val)
        self.assertTrue(need_w)
        self.assertEqual(reasons_w, bad_hole_val.warnings)

        # Missing sub-spec on all 5 parametric categories triggers retry; custom_script does not
        for cat, attr in (
            ("plate_with_holes", "plate"),
            ("shaft_or_bolt", "shaft_or_bolt"),
            ("v_pulley", "v_pulley"),
            ("bushing_or_flange", "bushing_or_flange"),
            ("profile_tube", "profile_tube"),
        ):
            missing_sp = BlueprintSpec(
                drawing_number="M-1",
                part_name="缺参件",
                material="45",
                category=cat,  # type: ignore[arg-type]
                confidence=0.90,
            )
            missing_val = validate_blueprint_spec(missing_sp)
            need_m, reasons_m = needs_spec_self_check_retry(missing_sp, missing_val)
            self.assertTrue(need_m, cat)
            self.assertTrue(any(attr in r for r in reasons_m), reasons_m)

        custom_sp = BlueprintSpec(
            drawing_number="C-1",
            part_name="异形件",
            material="45",
            category="custom_script",
            confidence=0.80,
        )
        self.assertEqual(needs_spec_self_check_retry(custom_sp, validate_blueprint_spec(custom_sp)), (False, []))

        # Candidate acceptance rules:
        missing_plate = BlueprintSpec(
            drawing_number="P-BAD",
            part_name="越界板",
            material="Q235-A",
            category="plate_with_holes",
            confidence=0.99,
            plate=None,
        )
        missing_plate_val = validate_blueprint_spec(missing_plate)
        # Never replace populated parametric spec (even with warning) by missing-submodel spec (0 warnings, 0.99 conf)!
        self.assertFalse(
            is_better_or_equal_spec_candidate(missing_plate, missing_plate_val, bad_hole_plate, bad_hole_val)
        )
        # Always upgrade missing-submodel spec to populated spec
        self.assertTrue(
            is_better_or_equal_spec_candidate(bad_hole_plate, bad_hole_val, missing_plate, missing_plate_val)
        )
        # Fewer warnings strictly wins
        self.assertTrue(
            is_better_or_equal_spec_candidate(good_plate, good_val, bad_hole_plate, bad_hole_val)
        )
        self.assertFalse(
            is_better_or_equal_spec_candidate(bad_hole_plate, bad_hole_val, good_plate, good_val)
        )
        # Equal warnings -> higher or equal confidence wins
        self.assertTrue(is_better_or_equal_spec_candidate(good_plate, good_val, low_conf_plate, good_val))
        self.assertTrue(is_better_or_equal_spec_candidate(low_conf_plate, good_val, low_conf_plate, good_val))
        self.assertFalse(is_better_or_equal_spec_candidate(low_conf_plate, good_val, good_plate, good_val))

    def test_needs_qa_repair_thresholds_and_feedback(self):
        from bp2sw.physics_validator import needs_qa_repair
        from bp2sw.schemas import QAIssue

        rep_pass = QAReport(
            passed=True,
            score=85,
            summary="整体符合原图",
            issues=[
                QAIssue(severity="warning", description="标注轻微靠近边线", suggested_fix="微调标注"),
                QAIssue(severity="info", description="建议补充粗糙度", suggested_fix=""),
            ],
        )
        self.assertEqual(needs_qa_repair(rep_pass, pass_threshold=85), (False, ""))

        # Score below threshold -> triggers even if passed=True
        need_lo, fb_lo = needs_qa_repair(rep_pass.model_copy(update={"score": 84}), pass_threshold=85)
        self.assertTrue(need_lo)
        self.assertIn("84", fb_lo)
        self.assertIn("标注轻微靠近边线", fb_lo)
        self.assertIn("微调标注", fb_lo)
        self.assertNotIn("建议补充粗糙度", fb_lo)

        # passed=False -> triggers even if score >= threshold
        need_fail, fb_fail = needs_qa_repair(
            QAReport(passed=False, score=90, summary="漏孔", issues=[]),
            pass_threshold=85,
        )
        self.assertTrue(need_fail)
        self.assertIn("漏孔", fb_fail)

        # Critical issue -> triggers even if passed=True and score=95
        need_crit, fb_crit = needs_qa_repair(
            QAReport(
                passed=True,
                score=95,
                summary="基本一致但缺键槽",
                issues=[
                    QAIssue(severity="critical", description="缺少8mm键槽", suggested_fix="补充键槽宽度8mm"),
                    QAIssue(severity="info", description="次要提示", suggested_fix="忽略"),
                ],
            ),
            pass_threshold=85,
        )
        self.assertTrue(need_crit)
        self.assertIn("缺少8mm键槽", fb_crit)
        self.assertIn("补充键槽宽度8mm", fb_crit)
        self.assertNotIn("次要提示", fb_crit)


class TestCadIngestPolish(unittest.TestCase):
    """Minor polish: lower-only stacked MTEXT tolerances & unnamed extent-detected frame block hatch strip."""

    def test_lower_only_and_empty_mtext_stacked_tolerances(self):
        from bp2sw.cad_ingest import decode_autocad_text

        self.assertEqual(decode_autocad_text(r"Ø25\S^ -0.021;"), "Ø25-0.021")
        self.assertEqual(decode_autocad_text(r"{\H0.7x;\S^ -0.021;}"), "-0.021")
        self.assertEqual(decode_autocad_text(r"{\H0.7x;\S ^-0.021;}"), "-0.021")
        self.assertEqual(decode_autocad_text(r"\S+0.02^-0.01;"), "+0.02/-0.01")
        self.assertEqual(decode_autocad_text(r"\S+0.02^;"), "+0.02")
        self.assertEqual(decode_autocad_text(r"Ø25\S^;"), "Ø25")
        self.assertEqual(decode_autocad_text(r"\S ^ ;"), "")

    def test_unnamed_extent_frame_block_strips_solid_redaction_hatches(self):
        import ezdxf
        from bp2sw.cad_ingest import _parse_and_render_dxf_detailed

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dxf_file = root / "unnamed_frame.dxf"
            doc = ezdxf.new()
            # Unnamed / non-matching frame block detected strictly via extents (>= 85%)
            blk_frame = doc.blocks.new(name="CUSTOM_BLK_99")
            blk_frame.add_lwpolyline([(0, 0), (210, 0), (210, 297), (0, 297), (0, 0)])
            solid_h = blk_frame.add_hatch()
            solid_h.set_solid_fill(color=7)
            solid_h.paths.add_polyline_path([(120, 10), (200, 10), (200, 35), (120, 35)], is_closed=True)

            # Separate small part block containing an ANSI31 hatch (must be preserved)
            blk_part = doc.blocks.new(name="PART_SEC_01")
            blk_part.add_lwpolyline([(0, 0), (40, 0), (40, 40), (0, 40), (0, 0)])
            ansi_h = blk_part.add_hatch()
            ansi_h.set_pattern_fill("ANSI31", scale=2.0)
            ansi_h.paths.add_polyline_path([(2, 2), (38, 2), (38, 38), (2, 38)], is_closed=True)

            msp = doc.modelspace()
            msp.add_blockref("CUSTOM_BLK_99", insert=(0, 0))
            msp.add_blockref("PART_SEC_01", insert=(80, 120))
            doc.saveas(str(dxf_file))

            captured = {}

            def fake_render(d, _msp, out_png, *_a, **_kw):
                if "frame_hatches" not in captured:
                    captured["frame_hatches"] = [
                        e.dxftype() for e in d.blocks.get("CUSTOM_BLK_99") if e.dxftype() == "HATCH"
                    ]
                    captured["part_hatches"] = [
                        e.dxftype() for e in d.blocks.get("PART_SEC_01") if e.dxftype() == "HATCH"
                    ]
                Path(out_png).write_bytes(b"\x89PNG\r\n\x1a\n")

            with patch("bp2sw.cad_ingest._render_dxf_layout_to_png", side_effect=fake_render):
                _parse_and_render_dxf_detailed(str(dxf_file), str(root / "full.png"), str(root / "crop.png"))

            self.assertEqual(captured["frame_hatches"], [])
            self.assertEqual(captured["part_hatches"], ["HATCH"])


class TestAgentsClosedLoopAndMultiImageQA(unittest.TestCase):
    """Agent repair_feedback injection, multi-image QA (3D + 2D + crop), 3D-only QA, and temp cleanup."""

    def test_analyze_repair_feedback_and_multi_image_qa_both_agents(self):
        from PIL import Image, ImageDraw
        from bp2sw.gemini_agent import GeminiBlueprintAgent

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dir_orig = root / "orig_dir"
            dir_crop = root / "crop_dir"
            dir_drw = root / "drw_dir"
            dir_3d = root / "p3d_dir"
            for d in (dir_orig, dir_crop, dir_drw, dir_3d):
                d.mkdir()

            # Draw a simple bordered blueprint so auto-crop also succeeds when part_crop_path=""
            orig_img = dir_orig / "sheet.png"
            im = Image.new("RGB", (800, 1000), (255, 255, 255))
            dr = ImageDraw.Draw(im)
            dr.rectangle([20, 20, 780, 980], outline=(10, 10, 10), width=3)
            for by in (820, 870, 920):
                dr.line([(20, by), (780, by)], fill=(10, 10, 10), width=2)
            dr.rectangle([240, 320, 560, 620], outline=(10, 10, 10), width=4)
            im.save(orig_img)

            crop_img = dir_crop / "part_crop.png"
            drw_img = dir_drw / "gen_drw.png"
            p3d_img = dir_3d / "gen_3d.png"
            for p in (crop_img, drw_img, p3d_img):
                Image.new("RGB", (300, 220), (255, 255, 255)).save(p)

            prev_spec = BlueprintSpec(
                drawing_number="CL-100",
                part_name="定位板",
                material="45",
                category="plate_with_holes",
                plate=PlateSpec(length_mm=100, width_mm=60, thickness_mm=10),
            )
            qa_ok_json = QAReport(passed=True, score=92, summary="OK", issues=[]).model_dump_json()

            # 1) GeminiBlueprintAgent: repair_feedback + 4-image QA + 3D-only QA + duplicate-path dedup
            g_agent = GeminiBlueprintAgent(AppConfig(gemini_api_key="test-key", output_dir=str(root / "g_out")))
            fake_client = MagicMock()
            fake_client.interactions.create.return_value = MagicMock(output_text=prev_spec.model_dump_json())
            with patch.object(g_agent, "_build_client", return_value=fake_client):
                g_agent.analyze_blueprint(
                    str(orig_img),
                    auto_retry_upright=False,
                    repair_feedback="孔数少1个，且右上角缺R5圆角",
                    previous_spec=prev_spec,
                )
            an_text = fake_client.interactions.create.call_args.kwargs["input"][0]["text"]
            self.assertIn("孔数少1个，且右上角缺R5圆角", an_text)
            self.assertIn("CL-100", an_text)
            self.assertIn("custom_script", an_text)

            fake_client.interactions.create.return_value = MagicMock(output_text=qa_ok_json)
            with patch.object(g_agent, "_build_client", return_value=fake_client):
                g_agent.qa_compare_drawing(
                    str(orig_img),
                    0,
                    str(drw_img),
                    spec=prev_spec,
                    generated_3d_png_path=str(p3d_img),
                    part_crop_path=str(crop_img),
                )
            qa_inputs = fake_client.interactions.create.call_args.kwargs["input"]
            self.assertEqual(len([b for b in qa_inputs if b.get("type") == "image"]), 4)

            # 3D-only (empty generated_drw_png_path) must not crash
            with patch.object(g_agent, "_build_client", return_value=fake_client):
                g_agent.qa_compare_drawing(
                    str(orig_img),
                    0,
                    "",
                    spec=prev_spec,
                    generated_3d_png_path=str(p3d_img),
                    part_crop_path=str(crop_img),
                )
            qa_3d_inputs = fake_client.interactions.create.call_args.kwargs["input"]
            self.assertEqual(len([b for b in qa_3d_inputs if b.get("type") == "image"]), 3)
            self.assertIn("3D 实体等轴测预览图", qa_3d_inputs[0]["text"])

            # Distinctness: same path for 3d and drw -> only 3 images (orig + crop + drw)
            with patch.object(g_agent, "_build_client", return_value=fake_client):
                g_agent.qa_compare_drawing(
                    str(orig_img),
                    0,
                    str(drw_img),
                    spec=prev_spec,
                    generated_3d_png_path=str(drw_img),
                    part_crop_path=str(crop_img),
                )
            qa_same_inputs = fake_client.interactions.create.call_args.kwargs["input"]
            self.assertEqual(len([b for b in qa_same_inputs if b.get("type") == "image"]), 3)

            # 2) AntigravityCLIAgent: repair_feedback + single composite sheet QA (4-panel, 3D-only + auto-crop)
            #    + add_dirs=[tmp] + graceful fallback to multi-path + cleanup on success & failure
            agy_out = root / "agy_out"
            agy_agent = AntigravityCLIAgent(AppConfig(output_dir=str(agy_out)))
            tmp_dir = agy_out / "_antigravity_bridge" / "tmp_oriented"
            captured_calls = []

            def fake_run_agy(prompt, schema_path, add_dirs, **_kw):
                live_sheets = []
                if tmp_dir.is_dir():
                    for sp in sorted(tmp_dir.glob("qa_sheet_*.png")):
                        with Image.open(sp) as sim:
                            live_sheets.append((sp.name, sim.size))
                captured_calls.append((prompt, list(add_dirs), live_sheets))
                if "qa_report_schema" in str(schema_path):
                    return {"passed": True, "score": 93, "summary": "ok", "issues": []}
                return prev_spec.model_dump()

            with patch.object(agy_agent, "_run_agy", side_effect=fake_run_agy):
                agy_agent.analyze_blueprint(
                    str(orig_img),
                    auto_retry_upright=False,
                    repair_feedback="理论重量偏差+42%",
                    previous_spec=prev_spec,
                )
                agy_agent.qa_compare_drawing(
                    str(orig_img),
                    0,
                    str(drw_img),
                    spec=prev_spec,
                    generated_3d_png_path=str(p3d_img),
                    part_crop_path=str(crop_img),
                )
                # Auto-crop when part_crop_path="" and 3D-only when drw=""
                agy_agent.qa_compare_drawing(
                    str(orig_img),
                    0,
                    "",
                    spec=prev_spec,
                    generated_3d_png_path=str(p3d_img),
                    part_crop_path="",
                )

            an_prompt = captured_calls[0][0]
            self.assertIn("理论重量偏差+42%", an_prompt)
            self.assertIn("CL-100", an_prompt)
            self.assertIn("custom_script", an_prompt)

            # 4-panel composite sheet: single read_file prompt, 2x2 PNG (2584x1936), add_dirs=[tmp]
            qa4_prompt, qa4_dirs, qa4_sheets = captured_calls[1]
            self.assertEqual(len(qa4_sheets), 1)
            self.assertEqual(qa4_sheets[0][1], (2584, 1936))
            self.assertIn(qa4_sheets[0][0], qa4_prompt)
            self.assertIn("read_file", qa4_prompt)
            self.assertIn("finish", qa4_prompt)
            self.assertIn("1. Original Full Blueprint", qa4_prompt)
            self.assertIn("2. Original Part-Entity Zoom", qa4_prompt)
            self.assertIn("3. SolidWorks Generated GB Drawing", qa4_prompt)
            self.assertIn("4. SolidWorks 3D Model Preview", qa4_prompt)
            self.assertNotIn(str(drw_img), qa4_prompt)
            self.assertNotIn(str(p3d_img), qa4_prompt)
            self.assertEqual(
                [os.path.normcase(os.path.abspath(d)) for d in qa4_dirs],
                [os.path.normcase(os.path.abspath(str(tmp_dir)))],
            )

            # 3D-only + auto-crop: 3 panels (orig + auto-crop + 3D) -> 2x2 PNG (2584x1936), add_dirs=[tmp]
            qa3d_prompt, qa3d_dirs, qa3d_sheets = captured_calls[2]
            self.assertEqual(len(qa3d_sheets), 1)
            self.assertEqual(qa3d_sheets[0][1], (2584, 1936))
            self.assertIn(qa3d_sheets[0][0], qa3d_prompt)
            self.assertIn("4. SolidWorks 3D Model Preview", qa3d_prompt)
            self.assertNotIn("3. SolidWorks Generated GB Drawing", qa3d_prompt)
            self.assertEqual(
                [os.path.normcase(os.path.abspath(d)) for d in qa3d_dirs],
                [os.path.normcase(os.path.abspath(str(tmp_dir)))],
            )

            self.assertEqual(list(tmp_dir.glob("*.png")), [])

            # Cleanup on _run_agy failure after composite sheet creation
            with patch.object(agy_agent, "_run_agy", side_effect=RuntimeError("agy boom")):
                with self.assertRaises(RuntimeError):
                    agy_agent.qa_compare_drawing(
                        str(orig_img),
                        0,
                        str(drw_img),
                        spec=prev_spec,
                        generated_3d_png_path=str(p3d_img),
                        part_crop_path=str(crop_img),
                    )
            self.assertEqual(list(tmp_dir.glob("*.png")), [])

            # Graceful fallback to multi-path prompt when compose_qa_comparison_sheet raises (including partial write)
            fallback_calls = []

            def partial_fail_sheet(**kwargs):
                Path(kwargs["dst_path"]).write_bytes(b"partial-sheet")
                raise RuntimeError("sheet compose boom")

            def fake_run_agy_fallback(prompt, schema_path, add_dirs, **_kw):
                fallback_calls.append((prompt, list(add_dirs)))
                return {"passed": True, "score": 91, "summary": "fallback ok", "issues": []}

            with self.assertLogs("bp2sw.antigravity_agent", level="DEBUG") as fb_log_cm:
                with patch("bp2sw.antigravity_agent.compose_qa_comparison_sheet", side_effect=partial_fail_sheet), \
                     patch.object(agy_agent, "_run_agy", side_effect=fake_run_agy_fallback):
                    fb_rep = agy_agent.qa_compare_drawing(
                        str(orig_img),
                        0,
                        str(drw_img),
                        spec=prev_spec,
                        generated_3d_png_path=str(p3d_img),
                        part_crop_path=str(crop_img),
                    )
            self.assertTrue(fb_rep.passed)
            self.assertIn("sheet compose boom", "\n".join(fb_log_cm.output))
            fb_prompt, fb_dirs = fallback_calls[0]
            self.assertIn(str(crop_img), fb_prompt)
            self.assertIn(str(drw_img), fb_prompt)
            self.assertIn(str(p3d_img), fb_prompt)
            norm_fb_dirs = [os.path.normcase(os.path.abspath(d)) for d in fb_dirs]
            self.assertEqual(len(norm_fb_dirs), len(set(norm_fb_dirs)))
            for expected_d in (dir_crop, dir_drw, dir_3d):
                self.assertIn(os.path.normcase(os.path.abspath(str(expected_d))), norm_fb_dirs)
            self.assertEqual(list(tmp_dir.glob("*.png")), [])

            # Partial temp file cleanup when save_oriented_copy fails mid-write (including fallback path)
            def partial_fail_save(_src, dst, **_kw):
                Path(dst).write_bytes(b"partial")
                raise OSError("disk full")

            with patch("bp2sw.antigravity_agent.save_oriented_copy", side_effect=partial_fail_save):
                with self.assertRaises(OSError):
                    agy_agent.analyze_blueprint(str(orig_img), auto_retry_upright=False)
                with patch(
                    "bp2sw.antigravity_agent.compose_qa_comparison_sheet",
                    side_effect=RuntimeError("force fallback"),
                ):
                    with self.assertRaises(OSError):
                        agy_agent.qa_compare_drawing(str(orig_img), 0, str(drw_img))
                with self.assertRaises(OSError):
                    agy_agent.generate_custom_sw_script(prev_spec, image_path=str(orig_img))
            self.assertEqual(list(tmp_dir.glob("*.png")), [])

            # Crop fallback exceptions emit logger.debug instead of silent swallow
            with self.assertLogs("bp2sw.antigravity_agent", level="DEBUG") as log_cm:
                with patch("bp2sw.antigravity_agent.save_oriented_copy", side_effect=RuntimeError("crop copy boom")), \
                     patch("bp2sw.antigravity_agent.save_part_region_crop", side_effect=RuntimeError("auto crop boom")):
                    res_crop = agy_agent._prepare_tmp_part_crop(
                        str(orig_img),
                        str(tmp_dir / "x.png"),
                        rot=0,
                        precomputed_crop_path=str(crop_img),
                    )
            self.assertIsNone(res_crop)
            joined_debug = "\n".join(log_cm.output)
            self.assertIn("crop copy boom", joined_debug)
            self.assertIn("auto crop boom", joined_debug)


class TestHeadlessClosedLoopPipeline(unittest.TestCase):
    """Stage-1 & Stage-3 autonomous closed-loop tests in HeadlessCADRunner."""

    def test_job_request_overrides_and_stage1_self_check_accept_and_reject(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest
        from bp2sw.sw_engine import BuildOutput

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "bp.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")

            base_cfg = AppConfig(output_dir=str(root / "out"))
            req = HeadlessJobRequest(
                mode="full_pipeline",
                input_files=[str(img)],
                spec_self_check_retries=2,
                qa_repair_rounds=3,
                qa_pass_score_threshold=90,
            )
            runner_cfg = HeadlessCADRunner(base_cfg=base_cfg)._build_job_config(req)
            self.assertEqual(runner_cfg.auto_spec_self_check_retries, 2)
            self.assertEqual(runner_cfg.auto_qa_repair_rounds, 3)
            self.assertEqual(runner_cfg.qa_pass_score_threshold, 90)
            # Base config untouched
            self.assertEqual(base_cfg.auto_spec_self_check_retries, 1)

            bad_plate = BlueprintSpec(
                drawing_number="SC-01",
                part_name="钻孔板",
                material="Q235-A",
                category="plate_with_holes",
                confidence=0.88,
                plate=PlateSpec(
                    length_mm=100,
                    width_mm=80,
                    thickness_mm=10,
                    origin_mode="bottom_left",
                    holes=[HoleSpec(x_mm=98, y_mm=40, diameter_mm=10)],
                ),
            )
            fixed_plate = BlueprintSpec(
                drawing_number="SC-01",
                part_name="钻孔板",
                material="Q235-A",
                category="plate_with_holes",
                confidence=0.92,
                plate=PlateSpec(
                    length_mm=100,
                    width_mm=80,
                    thickness_mm=10,
                    origin_mode="bottom_left",
                    holes=[HoleSpec(x_mm=50, y_mm=40, diameter_mm=10)],
                ),
            )
            missing_sub_plate = BlueprintSpec(
                drawing_number="SC-01",
                part_name="钻孔板",
                material="Q235-A",
                category="plate_with_holes",
                confidence=0.99,
                plate=None,
            )

            class StubEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    self.connected_version = "34.0.0"
                    self.built_specs = []

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, spec, **_kw):
                    self.built_specs.append(spec)
                    return BuildOutput(
                        part_path=str(root / "SC-01.SLDPRT"),
                        drawing_path="",
                        pdf_path="",
                        preview_3d_path="",
                        preview_drw_path="",
                        calculated_mass_kg=0.62,
                        features=["板主体(Extrusion)"],
                        log_lines=[],
                    )

                def shutdown(self):
                    pass

            # 1) Stage-1 accepts improved candidate
            calls_acc = []

            class ImprovingAgent:
                def analyze_blueprint(self, image_path, repair_feedback="", previous_spec=None, **kw):
                    calls_acc.append((repair_feedback, previous_spec, kw.get("auto_retry_upright")))
                    return (fixed_plate, 0) if repair_feedback else (bad_plate, 90)

            eng_holder = []

            def make_eng(c):
                e = StubEngine(c)
                eng_holder.append(e)
                return e

            resp1 = HeadlessCADRunner(
                base_cfg=base_cfg,
                engine_factory=make_eng,
                agent_factory=lambda _c: ImprovingAgent(),
            ).run_job(HeadlessJobRequest(mode="full_pipeline", input_files=[str(img)], spec_self_check_retries=2))
            self.assertEqual(resp1.status, "ok")
            self.assertEqual(len(calls_acc), 2)
            self.assertIn("超出板件外轮廓", calls_acc[1][0])
            self.assertIs(calls_acc[1][1], bad_plate)
            self.assertFalse(calls_acc[1][2])
            self.assertEqual(eng_holder[-1].built_specs[0].plate.holes[0].x_mm, 50)

            # 2) Stage-1 rejects missing-submodel candidate and keeps original populated spec
            class MissingCandidateAgent:
                def analyze_blueprint(self, image_path, repair_feedback="", previous_spec=None, **kw):
                    return (missing_sub_plate, 0) if repair_feedback else (bad_plate, 0)

            resp2 = HeadlessCADRunner(
                base_cfg=base_cfg,
                engine_factory=make_eng,
                agent_factory=lambda _c: MissingCandidateAgent(),
            ).run_job(HeadlessJobRequest(mode="full_pipeline", input_files=[str(img)], spec_self_check_retries=1))
            self.assertEqual(resp2.status, "ok")
            self.assertIsNotNone(eng_holder[-1].built_specs[0].plate)
            self.assertEqual(eng_holder[-1].built_specs[0].plate.holes[0].x_mm, 98)

    def test_stage3_qa_closed_loop_repair_with_stage2_retry_and_defensive_fallback(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest
        from bp2sw.schemas import CustomScriptResponse, QAIssue
        from bp2sw.sw_engine import BuildOutput, CustomScriptExecutionError

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "bp.png"
            drw_png = root / "drw.png"
            p3d_png = root / "p3d.png"
            for f in (img, drw_png, p3d_png):
                f.write_bytes(b"\x89PNG\r\n\x1a\n")

            spec_v1 = BlueprintSpec(
                drawing_number="QA-LOOP-1",
                part_name="支架",
                material="45",
                category="plate_with_holes",
                confidence=0.90,
                plate=PlateSpec(length_mm=100, width_mm=60, thickness_mm=10),
            )
            spec_v2_custom = BlueprintSpec(
                drawing_number="QA-LOOP-1",
                part_name="支架",
                material="45",
                category="custom_script",
                confidence=0.93,
                custom_geometry_summary="带加强筋L型支架",
            )

            trace = []

            class FullLoopAgent:
                def __init__(self):
                    self.qa_calls = 0

                def analyze_blueprint(self, image_path, repair_feedback="", previous_spec=None, **kw):
                    if not repair_feedback:
                        trace.append("analyze_init")
                        return spec_v1, 90
                    trace.append(("analyze_qa_repair", repair_feedback))
                    return spec_v2_custom, 90

                def generate_custom_sw_script(self, spec, previous_error="", previous_code="", **kw):
                    if "sketch broken" in previous_error:
                        trace.append("script_stage2_fix")
                        return CustomScriptResponse(explanation="fixed", python_code="GOOD_CUSTOM_SCRIPT")
                    trace.append(("script_from_qa", previous_error))
                    return CustomScriptResponse(explanation="v1_custom", python_code="BROKEN_CUSTOM_SCRIPT")

                def qa_compare_drawing(
                    self,
                    orig_image_path,
                    orig_rotation_deg,
                    generated_drw_png_path,
                    spec=None,
                    generated_3d_png_path="",
                    part_crop_path="",
                    **kw,
                ):
                    self.qa_calls += 1
                    trace.append(("qa", self.qa_calls, generated_drw_png_path, generated_3d_png_path))
                    if self.qa_calls == 1:
                        return QAReport(
                            passed=False,
                            score=65,
                            summary="缺少L型折弯加强筋",
                            issues=[
                                QAIssue(
                                    severity="critical",
                                    description="主体应为L型支架而非平板",
                                    suggested_fix="切换 custom_script 建L型实体",
                                )
                            ],
                        )
                    return QAReport(passed=True, score=92, summary="几何与标注均准确", issues=[])

            class LoopEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    self.connected_version = "34.0.0"

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, spec, custom_script="", **_kw):
                    if custom_script == "BROKEN_CUSTOM_SCRIPT":
                        raise CustomScriptExecutionError("sketch broken")
                    return BuildOutput(
                        part_path=str(root / "QA-LOOP-1.SLDPRT"),
                        drawing_path=str(root / "QA-LOOP-1.SLDDRW"),
                        pdf_path=str(root / "QA-LOOP-1.pdf"),
                        preview_3d_path=str(p3d_png),
                        preview_drw_path=str(drw_png),
                        calculated_mass_kg=1.85,
                        features=["Boss1"],
                        log_lines=[],
                    )

                def shutdown(self):
                    pass

            runner = HeadlessCADRunner(
                base_cfg=AppConfig(
                    output_dir=str(root / "out"),
                    auto_repair_script_retries=2,
                    auto_qa_repair_rounds=2,
                    qa_pass_score_threshold=85,
                ),
                engine_factory=LoopEngine,
                agent_factory=lambda _c: FullLoopAgent(),
            )
            resp = runner.run_job(HeadlessJobRequest(mode="full_pipeline", input_files=[str(img)], run_qa=True))
            self.assertEqual(resp.status, "ok")
            r0 = resp.results[0]
            self.assertEqual(r0.qa_passed, True)
            self.assertEqual(r0.qa_score, 92)
            self.assertEqual(r0.qa_repair_rounds_used, 1)
            self.assertEqual(r0.qa_summary, "几何与标注均准确")
            self.assertTrue(any("第1轮QA=65分 -> 纠错后第2轮QA=92分" in l for l in r0.logs))
            # Verify spec_json on disk was updated to spec_v2_custom
            persisted = BlueprintSpec.model_validate_json(Path(r0.artifacts.spec_json).read_text(encoding="utf-8"))
            self.assertEqual(persisted.category, "custom_script")
            # Verify 3D preview was passed to QA
            qa_traces = [item for item in trace if isinstance(item, tuple) and item[0] == "qa"]
            self.assertEqual(len(qa_traces), 2)
            self.assertEqual(qa_traces[0][3], str(p3d_png))
            self.assertIn("script_stage2_fix", trace)

            # Defensive fallback: exception during QA repair round preserves last valid artifacts & QA report
            class CrashOnRepairAgent:
                def analyze_blueprint(self, image_path, repair_feedback="", **kw):
                    if repair_feedback:
                        raise RuntimeError("transient LLM failure")
                    return spec_v1, 0

                def qa_compare_drawing(self, orig_image_path, orig_rotation_deg, generated_drw_png_path, spec=None, progress_cb=None):
                    # Legacy signature without **kwargs, generated_3d_png_path, or part_crop_path!
                    return QAReport(passed=False, score=60, summary="有偏差", issues=[])

            class Preview3DOnlyEngine(LoopEngine):
                def build_part_and_drawing(self, spec, custom_script="", **_kw):
                    return BuildOutput(
                        part_path=str(root / "QA-LOOP-1.SLDPRT"),
                        drawing_path="",
                        pdf_path="",
                        preview_3d_path=str(p3d_png),
                        preview_drw_path="",
                        calculated_mass_kg=1.2,
                        features=["Plate"],
                        log_lines=[],
                    )

            resp_fb = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out_fb"), auto_qa_repair_rounds=2),
                engine_factory=Preview3DOnlyEngine,
                agent_factory=lambda _c: CrashOnRepairAgent(),
            ).run_job(HeadlessJobRequest(mode="full_pipeline", input_files=[str(img)], run_qa=True))
            self.assertEqual(resp_fb.status, "ok")
            self.assertEqual(resp_fb.results[0].qa_passed, False)
            self.assertEqual(resp_fb.results[0].qa_score, 60)
            self.assertEqual(resp_fb.results[0].qa_repair_rounds_used, 0)
            self.assertTrue(any("保留上一轮有效构建产物与 QA 报告" in l for l in resp_fb.results[0].logs))


class TestWorkersAndGuiClosedLoop(unittest.TestCase):
    """Workers Stage-1/QA forwarding & MainWindow Stage-3 autonomous QA closed-loop lifecycle."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_analyze_and_qa_runnables_stage1_repair_and_forwarding(self):
        import threading
        from bp2sw.schemas import CustomScriptResponse
        import bp2sw.workers as workers_mod

        bad_spec = BlueprintSpec(
            drawing_number="WK-01",
            part_name="底板",
            material="Q235-A",
            category="plate_with_holes",
            confidence=0.60,
            plate=PlateSpec(length_mm=100, width_mm=80, thickness_mm=10),
        )
        good_spec = bad_spec.model_copy(update={"confidence": 0.91})
        custom_spec = BlueprintSpec(
            drawing_number="WK-01",
            part_name="异形件",
            material="45",
            category="custom_script",
            confidence=0.90,
        )

        # 1) Stage-1 self-check retries on low confidence & adopts better candidate
        an_calls = []

        class Stage1Agent:
            def analyze_blueprint(self, image_path, repair_feedback="", previous_spec=None, **kw):
                an_calls.append((repair_feedback, previous_spec, kw.get("auto_retry_upright")))
                return (good_spec, 0) if repair_feedback else (bad_spec, 90)

        cfg = AppConfig(ai_engine="gemini_api", auto_spec_self_check_retries=2)
        task = TaskRecord(
            task_id="wk1",
            drawing_number="WK-01",
            image_path="bp.png",
            preview_3d_path="p3d.png",
            preview_drw_path="pdrw.png",
            part_crop_path="crop.png",
        )
        finished_out = []
        r1 = workers_mod.GeminiAnalyzeRunnable(cfg, task)
        r1.signals.finished.connect(lambda *a: finished_out.append(a))
        with patch.object(workers_mod, "_make_agent", return_value=Stage1Agent()):
            r1.run()
        self.assertEqual(len(an_calls), 2)
        self.assertIn("0.60", an_calls[1][0])
        self.assertIs(an_calls[1][1], bad_spec)
        self.assertEqual(len(finished_out), 1)
        final_sp = BlueprintSpec.model_validate_json(finished_out[0][1])
        self.assertAlmostEqual(final_sp.confidence, 0.91)

        # 2) QA repair pass skips Stage-1 self-check and forwards previous_error/previous_code to script generator
        qa_calls = []
        scr_calls = []

        class QARepairAgent:
            def analyze_blueprint(self, image_path, repair_feedback="", previous_spec=None, **kw):
                qa_calls.append((repair_feedback, previous_spec, kw.get("auto_retry_upright")))
                return custom_spec.model_copy(update={"confidence": 0.60}), 0

            def generate_custom_sw_script(self, spec, previous_error="", previous_code="", **kw):
                scr_calls.append((previous_error, previous_code))
                return CustomScriptResponse(explanation="ok", python_code="NEW_CODE")

        finished_qa = []
        r2 = workers_mod.GeminiAnalyzeRunnable(
            cfg,
            task,
            repair_feedback="QA反馈：缺少加强筋",
            previous_spec=good_spec,
            previous_script="OLD_CODE",
            force_auto_build=True,
        )
        r2.signals.finished.connect(lambda *a: finished_qa.append(a))
        with patch.object(workers_mod, "_make_agent", return_value=QARepairAgent()):
            r2.run()
        # Only 1 analyze call (no Stage-1 retry loop on QA repair pass!)
        self.assertEqual(len(qa_calls), 1)
        self.assertEqual(qa_calls[0][0], "QA反馈：缺少加强筋")
        self.assertIs(qa_calls[0][1], good_spec)
        self.assertFalse(qa_calls[0][2])
        self.assertEqual(scr_calls, [("QA反馈：缺少加强筋", "OLD_CODE")])
        self.assertEqual(finished_qa[0][4], "NEW_CODE")

        # 3) Cancellation mid-Stage-1 suppresses finished signal
        cancel_ev = threading.Event()

        class CancelStage1Agent:
            def analyze_blueprint(self, image_path, repair_feedback="", **kw):
                if not repair_feedback:
                    cancel_ev.set()
                    return bad_spec, 0
                raise AssertionError("Should not run Stage-1 retry after cancel")

        cancel_out = []
        r_cancel = workers_mod.GeminiAnalyzeRunnable(cfg, task, cancel_event=cancel_ev)
        r_cancel.signals.finished.connect(lambda *a: cancel_out.append(a))
        with patch.object(workers_mod, "_make_agent", return_value=CancelStage1Agent()):
            r_cancel.run()
        self.assertEqual(cancel_out, [])

        # 4) GeminiQARunnable forwards generated_3d_png_path & part_crop_path safely
        qa_recv = []

        class ModernQAAgent:
            def qa_compare_drawing(
                self,
                orig_image_path,
                orig_rotation_deg,
                generated_drw_png_path,
                spec=None,
                progress_cb=None,
                generated_3d_png_path="",
                part_crop_path="",
            ):
                qa_recv.append((generated_drw_png_path, generated_3d_png_path, part_crop_path))
                return QAReport(passed=True, score=91, summary="ok", issues=[])

        class LegacyQAAgent:
            def qa_compare_drawing(
                self,
                orig_image_path,
                orig_rotation_deg,
                generated_drw_png_path,
                spec=None,
                progress_cb=None,
            ):
                qa_recv.append(("legacy", generated_drw_png_path))
                return QAReport(passed=True, score=90, summary="ok", issues=[])

        r_qa1 = workers_mod.GeminiQARunnable(cfg, task)
        with patch.object(workers_mod, "_make_agent", return_value=ModernQAAgent()):
            r_qa1.run()
        r_qa2 = workers_mod.GeminiQARunnable(cfg, task)
        with patch.object(workers_mod, "_make_agent", return_value=LegacyQAAgent()):
            r_qa2.run()
        self.assertEqual(qa_recv[0], ("pdrw.png", "p3d.png", "crop.png"))
        self.assertEqual(qa_recv[1], ("legacy", "pdrw.png"))

    def test_mainwindow_qa_closed_loop_dispatch_rebuild_cap_reset_and_cleanup(self):
        from PySide6.QtCore import QObject, Signal
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.schemas import QAIssue

        class DummySWWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg
                self.build_calls = []

            def start(self):
                pass

            def shutdown(self, timeout_ms=4000):
                return True

            def update_config(self, cfg):
                self.cfg = cfg

            def enqueue_check_connection(self):
                return True

            def enqueue_build(self, task, high_priority=False):
                self.build_calls.append((task.task_id, task.qa_repair_round, task.custom_script, high_priority))
                return True

            def clear_pending_builds(self):
                return 0

            def is_busy_with_builds(self):
                return False

            def active_build_task_id(self):
                return None

            def is_stopping(self):
                return False

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "bp.png"
            drw = root / "drw.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            drw.write_bytes(b"\x89PNG\r\n\x1a\n")

            cfg_path = root / "cfg.json"
            base = AppConfig(
                output_dir=str(root / "out"),
                ai_engine="gemini_api",
                gemini_api_key="test-key",
                auto_build_sw_after_analyze=False,
                auto_qa_after_sw=True,
                auto_qa_repair_rounds=2,
                qa_pass_score_threshold=85,
                auto_check_updates=False,
            )

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", DummySWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                base.save()
                win = mw_mod.MainWindow()
                try:
                    spec_plate = BlueprintSpec(
                        drawing_number="GUI-CL-1",
                        part_name="底板",
                        material="Q235-A",
                        category="plate_with_holes",
                        plate=PlateSpec(length_mm=100, width_mm=60, thickness_mm=10),
                    )
                    t = TaskRecord(
                        task_id="t_cl",
                        drawing_number="GUI-CL-1",
                        part_name="底板",
                        image_path=str(img),
                        preview_drw_path=str(drw),
                        spec_json=spec_plate.model_dump_json(),
                        custom_script="STALE_CUSTOM_SCRIPT",
                        analyze_status="完成",
                        sw_status="完成",
                    )
                    win.tasks = [t]
                    win.task_map = {t.task_id: t}
                    win._rebuild_table()

                    started_runnables = []
                    with patch.object(win.thread_pool, "start", side_effect=lambda r: started_runnables.append(r)):
                        # 1) Failing QA triggers Round 1 repair
                        win._on_qa_finished(
                            "t_cl",
                            QAReport(
                                passed=False,
                                score=68,
                                summary="漏孔",
                                issues=[QAIssue(severity="critical", description="缺少2个Ø8孔", suggested_fix="补齐2孔")],
                            ),
                        )
                        self.assertEqual(t.qa_repair_round, 1)
                        self.assertEqual(t.qa_status, "自愈纠错(1/2)")
                        self.assertEqual(t.analyze_status, "排队中")
                        self.assertIn("t_cl", win._qa_repair_pending_build)
                        self.assertTrue(win.btn_stop.isEnabled())
                        self.assertEqual(len(started_runnables), 1)
                        r_rep = started_runnables[0]
                        self.assertIn("缺少2个Ø8孔", r_rep.repair_feedback)
                        self.assertEqual(r_rep.previous_script, "STALE_CUSTOM_SCRIPT")
                        self.assertTrue(r_rep.force_auto_build)
                        self.assertIn("视觉质检第 1 轮未达标 (68分)", win.log_box.toPlainText())

                        # 2) _on_ai_finished rebuilds automatically even with auto_build_sw_after_analyze=False
                        #    and clears stale custom_script because repaired spec is plate_with_holes
                        val = validate_blueprint_spec(spec_plate)
                        win._on_ai_finished("t_cl", spec_plate.model_dump_json(), 0, val, "")
                        self.assertNotIn("t_cl", win._qa_repair_pending_build)
                        self.assertEqual(t.custom_script, "")
                        self.assertEqual(len(win.sw_worker.build_calls), 1)
                        self.assertEqual(win.sw_worker.build_calls[0][1], 1)  # qa_repair_round preserved!

                        # 3) Round 2 QA fails -> triggers Round 2 (max=2)
                        win._on_qa_finished("t_cl", QAReport(passed=False, score=74, summary="仍差1孔", issues=[]))
                        self.assertEqual(t.qa_repair_round, 2)
                        self.assertEqual(t.qa_status, "自愈纠错(2/2)")
                        self.assertEqual(len(started_runnables), 2)

                        # 4) _on_ai_failed during QA repair clears _qa_repair_pending_build & unsticks qa_status
                        win._on_ai_failed("t_cl", "network error")
                        self.assertNotIn("t_cl", win._qa_repair_pending_build)
                        self.assertNotIn("自愈纠错", t.qa_status)

                        # 5) At round == max (2/2), another failing QA must NOT trigger round 3
                        win._on_qa_finished("t_cl", QAReport(passed=False, score=76, summary="未达标", issues=[]))
                        self.assertEqual(t.qa_repair_round, 2)
                        self.assertEqual(len(started_runnables), 2)

                        # 6) Manual _run_single_sw resets qa_repair_round to 0
                        win.current_task_id = "t_cl"
                        win._run_single_sw()
                        self.assertEqual(t.qa_repair_round, 0)

                        # 7) Stop queues cleans up in-flight QA repair state & resets 自愈纠错 status
                        win._on_qa_finished("t_cl", QAReport(passed=False, score=60, summary="偏小", issues=[]))
                        self.assertEqual(t.qa_repair_round, 1)
                        self.assertIn("t_cl", win._qa_repair_pending_build)
                        win._stop_queues()
                        self.assertEqual(win._qa_repair_pending_build, set())
                        self.assertEqual(t.qa_status, "未质检")

                        # 8) Manual _dispatch_analyze and _run_batch_sw reset qa_repair_round to 0
                        t.qa_repair_round = 2
                        win._dispatch_analyze([t])
                        self.assertEqual(t.qa_repair_round, 0)

                        t.qa_repair_round = 2
                        t.sw_status = "待建模"
                        win._run_batch_sw()
                        self.assertEqual(t.qa_repair_round, 0)

                        # 8b) _on_sw_failed unsticks 自愈纠错 and discards pending build
                        t.qa_status = "自愈纠错(1/2)"
                        t.qa_score = 70
                        win._qa_repair_pending_build.add("t_cl")
                        win._on_sw_failed("t_cl", "sw crash")
                        self.assertNotIn("t_cl", win._qa_repair_pending_build)
                        self.assertNotIn("自愈纠错", t.qa_status)

                        # 8c) _on_qa_failed discards pending build
                        win._qa_repair_pending_build.add("t_cl")
                        win._on_qa_failed("t_cl", "qa crash")
                        self.assertNotIn("t_cl", win._qa_repair_pending_build)

                    # 9) Restart status normalization resets stale 自愈纠错 status
                    t_stale = TaskRecord(task_id="st", drawing_number="ST-1", image_path="", qa_status="自愈纠错(1/2)")
                    self.assertTrue(mw_mod._normalize_loaded_task_statuses(t_stale))
                    self.assertEqual(t_stale.qa_status, "未质检")
                finally:
                    win._active_runnables.clear()
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_gui_qa_closed_loop_cancellation_rollback_and_overlapping_runnable_isolation(self):
        import threading
        from PySide6.QtCore import QObject, Signal
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.schemas import QAIssue
        from bp2sw.workers import GeminiAnalyzeRunnable, GeminiQARunnable

        class DummySWWorker(QObject):
            sw_connection_changed = Signal(bool, str)
            task_started = Signal(str)
            task_log = Signal(str, str)
            task_finished = Signal(str, object, str)
            task_failed = Signal(str, str)

            def __init__(self, cfg):
                super().__init__()
                self.cfg = cfg
                self.build_calls = []

            def start(self):
                pass

            def shutdown(self, timeout_ms=4000):
                return True

            def update_config(self, cfg):
                self.cfg = cfg

            def enqueue_check_connection(self):
                return True

            def enqueue_build(self, task, high_priority=False):
                self.build_calls.append((task.task_id, task.qa_repair_round, task.custom_script, high_priority))
                return True

            def clear_pending_builds(self):
                return 0

            def is_busy_with_builds(self):
                return False

            def active_build_task_id(self):
                return None

            def is_stopping(self):
                return False

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "bp.png"
            drw = root / "drw.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            drw.write_bytes(b"\x89PNG\r\n\x1a\n")

            cfg_path = root / "cfg.json"
            base = AppConfig(
                output_dir=str(root / "out"),
                ai_engine="gemini_api",
                gemini_api_key="test-key",
                auto_build_sw_after_analyze=False,
                auto_qa_after_sw=True,
                auto_qa_repair_rounds=2,
                qa_pass_score_threshold=85,
                auto_check_updates=False,
            )

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", DummySWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                base.save()
                win = mw_mod.MainWindow()
                try:
                    spec_plate = BlueprintSpec(
                        drawing_number="ISO-01",
                        part_name="基准板",
                        material="Q235-A",
                        category="plate_with_holes",
                        plate=PlateSpec(length_mm=100, width_mm=60, thickness_mm=10),
                    )
                    spec_custom = BlueprintSpec(
                        drawing_number="ISO-01",
                        part_name="异形支架",
                        material="45",
                        category="custom_script",
                        custom_geometry_summary="L型支架",
                    )
                    orig_spec_json = spec_plate.model_dump_json(indent=2)
                    t = TaskRecord(
                        task_id="t_iso",
                        drawing_number="ISO-01",
                        part_name="基准板",
                        image_path=str(img),
                        preview_drw_path=str(drw),
                        spec_json=orig_spec_json,
                        custom_script="PRE_REPAIR_SCRIPT",
                        analyze_status="完成",
                        sw_status="完成",
                    )
                    win.tasks = [t]
                    win.task_map = {t.task_id: t}
                    win._rebuild_table()

                    started_runnables = []
                    with patch.object(win.thread_pool, "start", side_effect=lambda r: started_runnables.append(r)):
                        # --- Regression 1: Non-quota QA-repair failure AFTER _on_ai_spec_ready rolls back cleanly ---
                        win._on_qa_finished(
                            "t_iso",
                            QAReport(
                                passed=False,
                                score=64,
                                summary="缺少倒角",
                                issues=[QAIssue(severity="critical", description="缺倒角", suggested_fix="补充")],
                            ),
                        )
                        self.assertEqual(len(started_runnables), 1)
                        r_rep = started_runnables[-1]
                        self.assertTrue(r_rep.force_auto_build)
                        # Simulate Step 1 spec_ready mutating task to custom_script before script step fails
                        win._on_ai_spec_ready(
                            "t_iso",
                            spec_custom.model_dump_json(indent=2),
                            90,
                            validate_blueprint_spec(spec_custom),
                        )
                        self.assertEqual(t.get_spec().category, "custom_script")
                        self.assertEqual(t.analyze_status, "生成脚本中...")

                        # Step 2 fails with a non-quota error -> MUST roll back to original valid plate spec & status!
                        win._handle_ai_failed(r_rep, "t_iso", "HTTP 502 Bad Gateway")
                        self.assertEqual(t.spec_json, orig_spec_json)
                        self.assertEqual(t.custom_script, "PRE_REPAIR_SCRIPT")
                        self.assertEqual(t.analyze_status, "完成")
                        self.assertEqual(t.qa_status, "未通过(64)")
                        self.assertNotIn("t_iso", win._qa_repair_pending_build)
                        self.assertIn("[视觉质检自动纠错失败]", win.log_box.toPlainText())

                        # --- Regression 2: Overlapping manual runnable (force_auto_build=False) vs QA-repair runnable ---
                        t.qa_repair_round = 0
                        win._on_qa_finished("t_iso", QAReport(passed=False, score=66, summary="差孔", issues=[]))
                        self.assertEqual(len(started_runnables), 2)
                        r_qa_rep = started_runnables[-1]
                        self.assertIn("t_iso", win._qa_repair_pending_build)

                        r_manual_ok = GeminiAnalyzeRunnable(win.cfg, t.model_copy(deep=True), force_auto_build=False)
                        win.sw_worker.build_calls.clear()
                        win._handle_ai_finished(
                            r_manual_ok,
                            "t_iso",
                            spec_plate.model_dump_json(indent=2),
                            0,
                            validate_blueprint_spec(spec_plate),
                            "",
                        )
                        # Manual completion must NOT consume _qa_repair_pending_build, clear script, or trigger forced build
                        self.assertIn("t_iso", win._qa_repair_pending_build)
                        self.assertEqual(t.custom_script, "PRE_REPAIR_SCRIPT")
                        self.assertEqual(win.sw_worker.build_calls, [])

                        # Manual failure while QA repair is still pending must NOT clobber QA repair status/set
                        t.qa_status = "自愈纠错(1/2)"
                        r_manual_fail = GeminiAnalyzeRunnable(win.cfg, t.model_copy(deep=True), force_auto_build=False)
                        win._handle_ai_failed(r_manual_fail, "t_iso", "manual transient err")
                        self.assertIn("t_iso", win._qa_repair_pending_build)
                        self.assertEqual(t.qa_status, "自愈纠错(1/2)")

                        # Now the QA-repair runnable (force_auto_build=True) finishes -> consumes set, clears script, builds!
                        win._handle_ai_finished(
                            r_qa_rep,
                            "t_iso",
                            spec_plate.model_dump_json(indent=2),
                            0,
                            validate_blueprint_spec(spec_plate),
                            "",
                        )
                        self.assertNotIn("t_iso", win._qa_repair_pending_build)
                        self.assertEqual(t.custom_script, "")
                        self.assertEqual(len(win.sw_worker.build_calls), 1)

                        # --- Regression 3: Cancellation race after _stop_queues() & AntigravityCLIAgent cancel latch ---
                        cancel_ev = threading.Event()
                        r_qa_queued = GeminiQARunnable(win.cfg, t.model_copy(deep=True), cancel_event=cancel_ev)
                        r_ai_queued = GeminiAnalyzeRunnable(
                            win.cfg,
                            t.model_copy(deep=True),
                            cancel_event=cancel_ev,
                            force_auto_build=True,
                        )
                        win._batch_cancel_events.append(cancel_ev)
                        win._stop_queues()
                        self.assertTrue(win._queues_cancelled)
                        self.assertTrue(AntigravityCLIAgent.is_cancelled())

                        # Queued finished/failed signals delivered AFTER Stop must be ignored completely!
                        count_before = len(started_runnables)
                        builds_before = len(win.sw_worker.build_calls)
                        win.cfg.auto_build_sw_after_analyze = True
                        win._handle_qa_finished(r_qa_queued, "t_iso", QAReport(passed=False, score=50, summary="错", issues=[]))
                        win._handle_qa_failed(r_qa_queued, "t_iso", "late qa err")
                        win._handle_ai_finished(
                            r_ai_queued,
                            "t_iso",
                            spec_custom.model_dump_json(indent=2),
                            0,
                            validate_blueprint_spec(spec_custom),
                            "BAD_LATE_CODE",
                        )
                        win._handle_ai_failed(r_ai_queued, "t_iso", "late ai err")
                        self.assertEqual(len(started_runnables), count_before)
                        self.assertEqual(len(win.sw_worker.build_calls), builds_before)
                        self.assertEqual(t.get_spec().category, "plate_with_holes")
                        self.assertEqual(t.qa_status, "未质检")
                        self.assertTrue(AntigravityCLIAgent.is_cancelled())

                        # Even a direct _on_qa_finished while _queues_cancelled=True must NOT launch repair or reset cancel
                        t.qa_repair_round = 0
                        win._on_qa_finished("t_iso", QAReport(passed=False, score=52, summary="停后回调", issues=[]))
                        self.assertEqual(len(started_runnables), count_before)
                        self.assertEqual(t.qa_repair_round, 0)
                        self.assertTrue(AntigravityCLIAgent.is_cancelled())

                        # With antigravity_cli + global cancel latch set (even if _queues_cancelled=False), no auto-repair
                        win.cfg.ai_engine = "antigravity_cli"
                        win._queues_cancelled = False
                        AntigravityCLIAgent.cancel_all_running()
                        with patch.object(win, "_check_engine_ready", return_value=True):
                            win._on_qa_finished("t_iso", QAReport(passed=False, score=55, summary="cli已取消", issues=[]))
                        self.assertEqual(len(started_runnables), count_before)
                        self.assertTrue(AntigravityCLIAgent.is_cancelled())

                        # Explicit user interactive _dispatch_qa clears _queues_cancelled & resets cancel latch
                        win._queues_cancelled = True
                        with patch.object(win, "_check_engine_ready", return_value=True):
                            win._dispatch_qa([t], interactive=True)
                        self.assertFalse(win._queues_cancelled)
                        self.assertFalse(AntigravityCLIAgent.is_cancelled())
                finally:
                    AntigravityCLIAgent.reset_cancel()
                    win._active_runnables.clear()
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_headless_stage3_post_rebuild_qa_failure_and_missing_preview_clear_stale_grade(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest
        from bp2sw.sw_engine import BuildOutput

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "bp.png"
            drw_png = root / "drw.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            drw_png.write_bytes(b"\x89PNG\r\n\x1a\n")

            spec_v1 = BlueprintSpec(
                drawing_number="PH-1",
                part_name="初版板",
                material="45",
                category="plate_with_holes",
                plate=PlateSpec(length_mm=100, width_mm=60, thickness_mm=10),
            )
            spec_v2 = BlueprintSpec(
                drawing_number="PH-1",
                part_name="修正板",
                material="45",
                category="plate_with_holes",
                plate=PlateSpec(length_mm=120, width_mm=60, thickness_mm=10),
            )

            # Case A: Rebuild succeeds & commits spec_v2, then post-rebuild _run_qa raises
            class ReQACrashAgent:
                def __init__(self):
                    self.qa_n = 0

                def analyze_blueprint(self, image_path, repair_feedback="", **_kw):
                    return (spec_v2, 0) if repair_feedback else (spec_v1, 0)

                def qa_compare_drawing(self, *_a, **_kw):
                    self.qa_n += 1
                    if self.qa_n == 1:
                        return QAReport(passed=False, score=62, summary="长度偏短", issues=[])
                    raise RuntimeError("QA service 503")

            class SimpleEngine:
                def __init__(self, cfg):
                    self.cfg = cfg
                    self.connected_version = "34.0.0"
                    self.builds = 0

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, spec, **_kw):
                    self.builds += 1
                    return BuildOutput(
                        part_path=str(root / "PH-1.SLDPRT"),
                        drawing_path=str(root / "PH-1.SLDDRW"),
                        pdf_path=str(root / "PH-1.pdf"),
                        preview_3d_path="",
                        preview_drw_path=str(drw_png),
                        calculated_mass_kg=1.5 if self.builds > 1 else 1.2,
                        features=["Boss1"],
                        log_lines=[],
                    )

                def shutdown(self):
                    pass

            resp_a = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out_a"), auto_qa_repair_rounds=2),
                engine_factory=SimpleEngine,
                agent_factory=lambda _c: ReQACrashAgent(),
            ).run_job(HeadlessJobRequest(mode="full_pipeline", input_files=[str(img)], run_qa=True))
            self.assertEqual(resp_a.status, "ok")
            ra = resp_a.results[0]
            self.assertEqual(ra.qa_repair_rounds_used, 1)
            self.assertEqual(ra.part_name, "修正板")
            self.assertAlmostEqual(ra.calculated_mass_kg, 1.5)
            # Stale Round-0 QA score (62 / False) MUST NOT be paired with rebuilt artifacts!
            self.assertIsNone(ra.qa_passed)
            self.assertIsNone(ra.qa_score)
            self.assertIn("复核 QA 未完成", ra.qa_summary)
            self.assertIn("QA service 503", ra.qa_summary)
            persisted_a = BlueprintSpec.model_validate_json(Path(ra.artifacts.spec_json).read_text(encoding="utf-8"))
            self.assertEqual(persisted_a.part_name, "修正板")

            # Case B: Rebuild succeeds & commits spec_v2, but rebuilt output lacks previews
            class NoPreviewOnSecondBuildEngine(SimpleEngine):
                def build_part_and_drawing(self, spec, **_kw):
                    self.builds += 1
                    return BuildOutput(
                        part_path=str(root / "PH-1.SLDPRT"),
                        drawing_path="",
                        pdf_path="",
                        preview_3d_path="",
                        preview_drw_path=str(drw_png) if self.builds == 1 else "",
                        calculated_mass_kg=1.6 if self.builds > 1 else 1.2,
                        features=["Boss1"],
                        log_lines=[],
                    )

            resp_b = HeadlessCADRunner(
                base_cfg=AppConfig(output_dir=str(root / "out_b"), auto_qa_repair_rounds=2),
                engine_factory=NoPreviewOnSecondBuildEngine,
                agent_factory=lambda _c: ReQACrashAgent(),
            ).run_job(HeadlessJobRequest(mode="full_pipeline", input_files=[str(img)], run_qa=True))
            self.assertEqual(resp_b.status, "ok")
            rb = resp_b.results[0]
            self.assertEqual(rb.qa_repair_rounds_used, 1)
            self.assertEqual(rb.part_name, "修正板")
            self.assertIsNone(rb.qa_passed)
            self.assertIsNone(rb.qa_score)
            self.assertIn("缺少工程图与 3D 预览图", rb.qa_summary)


class TestFix1DxfDegenerateSanitization(unittest.TestCase):
    """Fix 1: Sanitize degenerate zero-extrusion vectors and zero-scale INSERTs in DXF/DWG."""

    def test_sanitize_zero_extrusion_in_modelspace_and_anonymous_block(self):
        import ezdxf
        from PIL import Image
        from bp2sw.cad_ingest import (
            _parse_and_render_dxf_detailed,
            _sanitize_dxf_degenerate_entities,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dxf_file = root / "zero_ext.dxf"
            out_png = root / "out.png"

            # ezdxf's Python setter coerces (0,0,0) -> (0,0,1), whereas real AutoCAD DXFs can
            # store 210/220/230 = 0.0 and MTEXT text_direction 11/21/31 = 0.0 directly.
            doc = ezdxf.new("R2010")
            blk = doc.blocks.new(name="*S27")
            blk_mt = blk.add_mtext("Ø25.0")
            blk_mt.dxf.insert = (10.0, 10.0, 0.0)
            blk_mt.dxf.extrusion = (0.0, 1.0, 0.0)
            blk_mt.dxf.text_direction = (0.0, 1.0, 0.0)
            blk_ln = blk.add_line((0.0, 0.0), (40.0, 0.0))
            blk_ln.dxf.extrusion = (0.0, 1.0, 0.0)

            msp = doc.modelspace()
            msp_mt = msp.add_mtext("NOTE")
            msp_mt.dxf.insert = (5.0, 5.0, 0.0)
            msp_mt.dxf.extrusion = (0.0, 1.0, 0.0)
            msp_c = msp.add_circle((20.0, 20.0), radius=12.0)
            msp_c.dxf.extrusion = (0.0, 0.0, -1.0)  # valid non-default extrusion must be preserved
            msp.add_blockref("*S27", insert=(0.0, 0.0))
            doc.saveas(str(dxf_file))

            raw_dxf = dxf_file.read_text(encoding="utf-8")
            patched_dxf = raw_dxf.replace(
                "210\n0.0\n220\n1.0\n230\n0.0", "210\n0.0\n220\n0.0\n230\n0.0"
            ).replace(
                " 11\n0.0\n 21\n1.0\n 31\n0.0", " 11\n0.0\n 21\n0.0\n 31\n0.0"
            )
            self.assertNotEqual(raw_dxf, patched_dxf)
            dxf_file.write_text(patched_dxf, encoding="utf-8")

            # Verify loaded DXF genuinely contains (0, 0, 0) extrusion & text_direction before sanitization
            doc_check = ezdxf.readfile(str(dxf_file))
            blk_ents_before = list(doc_check.blocks.get("*S27"))
            self.assertEqual(tuple(blk_ents_before[0].dxf.extrusion), (0.0, 0.0, 0.0))
            self.assertEqual(tuple(blk_ents_before[0].dxf.text_direction), (0.0, 0.0, 0.0))
            nan_mt = doc_check.modelspace().add_mtext("NAN")
            nan_mt.dxf.__dict__["extrusion"] = ezdxf.math.Vec3(float("nan"), 0.0, 0.0)
            collinear_mt = doc_check.modelspace().add_mtext("COL")
            collinear_mt.dxf.extrusion = (0.0, 0.0, 1.0)
            collinear_mt.dxf.text_direction = (0.0, 0.0, 1.0)

            _sanitize_dxf_degenerate_entities(doc_check)
            _sanitize_dxf_degenerate_entities(doc_check)  # idempotent
            for ent in list(doc_check.modelspace()) + list(doc_check.blocks.get("*S27")):
                if ent.dxf.hasattr("extrusion"):
                    ext = ent.dxf.extrusion
                    norm_sq = ext[0] * ext[0] + ext[1] * ext[1] + ext[2] * ext[2]
                    self.assertGreaterEqual(norm_sq, 0.99)
                if ent.dxf.hasattr("text_direction"):
                    td_v = ent.dxf.text_direction
                    ext_v = ent.dxf.get("extrusion", (0.0, 0.0, 1.0))
                    cross_v = ezdxf.math.Vec3(ext_v).cross(ezdxf.math.Vec3(td_v))
                    self.assertGreaterEqual(cross_v.magnitude_square, 0.99)
            circles = [e for e in doc_check.modelspace() if e.dxftype() == "CIRCLE"]
            self.assertEqual(tuple(circles[0].dxf.extrusion), (0.0, 0.0, -1.0))

            # Full real render pipeline must succeed without ZeroDivisionError
            detail = _parse_and_render_dxf_detailed(str(dxf_file), str(out_png), part_crop_png=None)
            self.assertTrue(out_png.is_file())
            self.assertGreater(out_png.stat().st_size, 1000)
            with Image.open(out_png) as rendered:
                self.assertGreater(rendered.width, 100)
                self.assertGreater(rendered.height, 100)
            self.assertIn("外包框=", detail.vector_summary)

    def test_degenerate_zero_scale_inserts_skipped_in_bbox_render_and_nested_blocks(self):
        import ezdxf
        from PIL import Image
        from bp2sw.cad_ingest import (
            _is_degenerate_insert,
            _is_frame_insert,
            _parse_and_render_dxf_detailed,
            _sanitize_dxf_degenerate_entities,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dxf_file = root / "zero_scale.dxf"
            out_png = root / "full.png"
            crop_png = root / "crop.png"

            # Write sentinel scales (7.75 / 8.75 / 9.75) then patch saved DXF group codes 41/42/43 -> 0.0
            # because ezdxf's Python setter coerces 0.0 -> 1.0 whereas ezdxf.readfile loads raw 0.0.
            doc = ezdxf.new("R2010")
            part_blk = doc.blocks.new(name="PART_BLK")
            part_blk.add_lwpolyline([(0, 0), (50, 0), (50, 30), (0, 30), (0, 0)])

            wrap_blk = doc.blocks.new(name="WRAP_BLK")
            wrap_blk.add_line((0, 0), (60, 40))
            wrap_blk.add_blockref("PART_BLK", insert=(0, 0), dxfattribs={"xscale": 7.75, "yscale": 1.0, "zscale": 1.0})
            wrap_blk.add_blockref("PART_BLK", insert=(0, 0), dxfattribs={"xscale": 1.0, "yscale": 6.75, "zscale": 1.0})

            frame_blk = doc.blocks.new(name="A4_TITLE_FRAME")
            frame_blk.add_lwpolyline([(0, 0), (210, 0), (210, 297), (0, 297), (0, 0)])

            msp = doc.modelspace()
            msp.add_blockref("A4_TITLE_FRAME", insert=(0, 0))
            msp.add_blockref("WRAP_BLK", insert=(40, 80))
            msp.add_circle((90, 140), radius=25)
            bad_x_w = msp.add_blockref("PART_BLK", insert=(10, 10), dxfattribs={"xscale": 7.75, "yscale": 1.0, "zscale": 1.0})
            bad_x_w.add_attrib("件号", "ZS-001", insert=(10, 10))
            msp.add_blockref("A4_TITLE_FRAME", insert=(0, 0), dxfattribs={"xscale": 1.0, "yscale": 8.75, "zscale": 1.0})
            msp.add_blockref("PART_BLK", insert=(10, 10), dxfattribs={"xscale": 1.0, "yscale": 1.0, "zscale": 9.75})
            msp.add_blockref("PART_BLK", insert=(70, 120), dxfattribs={"xscale": -1.0, "yscale": 1.0, "zscale": 1.0})
            doc.saveas(str(dxf_file))

            raw_dxf = dxf_file.read_text(encoding="utf-8")
            patched_dxf = (
                raw_dxf.replace("\n 41\n7.75\n", "\n 41\n0.0\n")
                .replace("\n 42\n6.75\n", "\n 42\n1e-12\n")
                .replace("\n 42\n8.75\n", "\n 42\n0.0\n")
                .replace("\n 43\n9.75\n", "\n 43\n0.0\n")
            )
            self.assertNotEqual(raw_dxf, patched_dxf)
            dxf_file.write_text(patched_dxf, encoding="utf-8")

            # Verify loaded DXF has genuine zero-scale INSERTs and _is_degenerate_insert detects all 3 axes
            doc_mem = ezdxf.readfile(str(dxf_file))
            msp_inserts = [e for e in doc_mem.modelspace() if e.dxftype() == "INSERT"]
            self.assertEqual(len(msp_inserts), 6)
            ok_frame, ok_wrap, bad_x, bad_y, bad_z, mirrored = msp_inserts
            self.assertFalse(_is_degenerate_insert(ok_frame))
            self.assertFalse(_is_degenerate_insert(ok_wrap))
            self.assertTrue(_is_degenerate_insert(bad_x))
            self.assertTrue(_is_degenerate_insert(bad_y))
            self.assertTrue(_is_degenerate_insert(bad_z))
            self.assertFalse(_is_degenerate_insert(mirrored))
            self.assertFalse(_is_frame_insert(bad_y))

            # Non-finite scale is also detected
            bad_nan = doc_mem.modelspace().add_blockref("PART_BLK", insert=(0, 0))
            bad_nan.dxf.__dict__["xscale"] = float("nan")
            self.assertTrue(_is_degenerate_insert(bad_nan))

            # Verify nested zero-scale inserts are deleted from non-layout block in memory
            self.assertEqual(len([e for e in doc_mem.blocks.get("WRAP_BLK") if e.dxftype() == "INSERT"]), 2)
            _sanitize_dxf_degenerate_entities(doc_mem)
            nested_inserts = [e for e in doc_mem.blocks.get("WRAP_BLK") if e.dxftype() == "INSERT"]
            self.assertEqual(nested_inserts, [])

            # Full real render (including part crop) succeeds without ZeroDivisionError
            detail = _parse_and_render_dxf_detailed(str(dxf_file), str(out_png), part_crop_png=str(crop_png))
            self.assertTrue(out_png.is_file())
            self.assertGreater(out_png.stat().st_size, 1000)
            with Image.open(out_png) as rendered:
                self.assertGreater(rendered.width, 100)
            self.assertEqual(detail.title_block_attrs.get("件号"), "ZS-001")
            self.assertIn("外包框=", detail.vector_summary)


class TestFix2PdfPreviewRendering(unittest.TestCase):
    """Fix 2: Crisp PyMuPDF PDF-to-PNG drawing preview rendering with fallback and headless compliance."""

    @staticmethod
    def _write_real_vector_pdf(path: Path) -> None:
        import pymupdf

        doc = pymupdf.open()
        try:
            page = doc.new_page(width=842, height=595)  # A3/A4 landscape aspect
            shape = page.new_shape()
            shape.draw_rect(pymupdf.Rect(30, 30, 812, 565))
            shape.draw_circle(pymupdf.Point(320, 280), 90)
            shape.finish(color=(0, 0, 0), width=1.2)
            shape.commit()
            page.insert_text(pymupdf.Point(600, 520), "GB-TEST-01", fontsize=14)
            doc.save(str(path))
        finally:
            doc.close()

    def test_render_pdf_preview_png_crisp_render_and_error_handling(self):
        import builtins
        from PIL import Image
        from bp2sw.sw_engine import _render_pdf_preview_png

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_pdf = root / "drawing.pdf"
            out_png = root / "previews" / "drw.png"
            self._write_real_vector_pdf(real_pdf)

            self.assertTrue(_render_pdf_preview_png(str(real_pdf), str(out_png), max_side=2200))
            self.assertTrue(out_png.is_file())
            self.assertGreater(out_png.stat().st_size, 2000)
            with Image.open(out_png) as im:
                self.assertEqual(im.mode, "RGB")
                self.assertGreaterEqual(max(im.width, im.height), 2000)
                self.assertLessEqual(max(im.width, im.height), 2400)
            self.assertEqual(list(out_png.parent.glob("*.tmp.png")), [])

            # Missing PDF returns False cleanly
            missing_png = root / "missing.png"
            self.assertFalse(_render_pdf_preview_png(str(root / "no_such.pdf"), str(missing_png)))
            self.assertFalse(missing_png.exists())

            # Corrupt/synthetic PDF returns False with debug log and does NOT clobber existing PNG
            bad_pdf = root / "synthetic.pdf"
            bad_pdf.write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
            existing_png = root / "keep_me.png"
            existing_png.write_bytes(b"KEEP_ORIGINAL")
            with self.assertLogs("bp2sw.sw_engine", level="DEBUG") as cm_bad:
                self.assertFalse(_render_pdf_preview_png(str(bad_pdf), str(existing_png)))
            self.assertEqual(existing_png.read_bytes(), b"KEEP_ORIGINAL")
            self.assertTrue(any("PDF" in line or "pymupdf" in line.lower() for line in cm_bad.output))

            # Unavailable pymupdf returns False cleanly with debug log
            orig_import = builtins.__import__

            def fake_import(name, *args, **kwargs):
                if name == "pymupdf":
                    raise ImportError("no pymupdf")
                return orig_import(name, *args, **kwargs)

            no_fitz_png = root / "no_fitz.png"
            with self.assertLogs("bp2sw.sw_engine", level="DEBUG") as cm_imp:
                with patch("builtins.__import__", side_effect=fake_import):
                    self.assertFalse(_render_pdf_preview_png(str(real_pdf), str(no_fitz_png)))
            self.assertFalse(no_fitz_png.exists())
            self.assertIn("no pymupdf", "\n".join(cm_imp.output))

    def test_create_gb_drawing_prefers_pdf_preview_with_fallback_and_headless_respect(self):
        import bp2sw.sw_engine as sw_mod
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            a4_tpl = root / "a4.DRWDOT"
            a4_tpl.write_text("tpl", encoding="utf-8")

            spec = BlueprintSpec(
                drawing_number="PDF-01",
                part_name="端盖",
                material="45",
                category="bushing_or_flange",
                bushing_or_flange=BushingOrFlangeSpec(
                    outer_diameter_mm=80,
                    bore_diameter_mm=30,
                    total_length_mm=20,
                ),
            )
            vn = {"front": "*前视", "left": "*左视", "iso": "*等轴测"}

            def _make_sw_drw(pdf_mode: str):
                saved_paths = []
                drw = MagicMock()
                drw.GetTitle = "Draw1.SLDDRW"
                sheet = MagicMock()
                sheet.GetProperties2 = (0, 0, 1, 1, 0, 0.297, 0.210)
                drw.GetCurrentSheet = sheet
                drw.CreateDrawViewFromModelView3.return_value = None
                drw.Extension.SaveAs3 = None

                def fake_save_as(path):
                    saved_paths.append(path)
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                    if str(path).lower().endswith(".pdf"):
                        if pdf_mode == "real":
                            self._write_real_vector_pdf(Path(path))
                        else:
                            Path(path).write_bytes(b"%PDF-1.4\nFAKE_MINIMAL\n")
                    else:
                        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nFAKE_SW_PNG")
                    return True

                drw.SaveAs.side_effect = fake_save_as
                sw = MagicMock()
                sw.NewDocument.return_value = drw
                return sw, drw, saved_paths

            # Case 1: Interactive + export_pdf=True + real PDF -> renders crisp PDF PNG, does NOT call SaveAs(.png)
            sw1, _d1, paths1 = _make_sw_drw("real")
            cfg1 = AppConfig(
                output_dir=str(root / "c1"),
                drawing_a4_template=str(a4_tpl),
                export_slddrw=False,
                export_pdf=True,
                export_dwg=False,
                sw_headless_mode=False,
            )
            eng1 = sw_mod.SolidWorksEngine(cfg1)
            eng1.sw = sw1
            pdf1 = str(root / "c1" / "out.pdf")
            png1 = str(root / "c1" / "out_drw.png")
            logs1 = []
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
                res1 = eng1._create_gb_drawing("p.SLDPRT", vn, spec, "", pdf1, "", png1, logs1)
            self.assertEqual(res1, png1)
            self.assertTrue(Path(png1).is_file())
            with Image.open(png1) as im1:
                self.assertGreaterEqual(max(im1.width, im1.height), 2000)
            self.assertFalse(any(p.endswith(".png") for p in paths1))

            # Case 2: Interactive + export_pdf=True + synthetic minimal %PDF- -> falls back seamlessly to _export_preview_png
            sw2, _d2, paths2 = _make_sw_drw("synthetic")
            cfg2 = AppConfig(
                output_dir=str(root / "c2"),
                drawing_a4_template=str(a4_tpl),
                export_slddrw=False,
                export_pdf=True,
                export_dwg=False,
                sw_headless_mode=False,
            )
            eng2 = sw_mod.SolidWorksEngine(cfg2)
            eng2.sw = sw2
            pdf2 = str(root / "c2" / "out.pdf")
            png2 = str(root / "c2" / "out_drw.png")
            logs2 = []
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
                res2 = eng2._create_gb_drawing("p.SLDPRT", vn, spec, "", pdf2, "", png2, logs2)
            self.assertEqual(res2, png2)
            self.assertTrue(any(p.endswith(".png") for p in paths2))

            # Case 3: Headless + sw_export_previews_in_headless=False -> MUST skip preview & preserve headless log
            sw3, _d3, paths3 = _make_sw_drw("real")
            cfg3 = AppConfig(
                output_dir=str(root / "c3"),
                drawing_a4_template=str(a4_tpl),
                export_slddrw=False,
                export_pdf=True,
                export_dwg=False,
                sw_headless_mode=True,
                sw_export_previews_in_headless=False,
            )
            eng3 = sw_mod.SolidWorksEngine(cfg3)
            eng3.sw = sw3
            pdf3 = str(root / "c3" / "out.pdf")
            png3 = str(root / "c3" / "out_drw.png")
            logs3 = []
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
                res3 = eng3._create_gb_drawing("p.SLDPRT", vn, spec, "", pdf3, "", png3, logs3)
            self.assertEqual(res3, "")
            self.assertFalse(Path(png3).exists())
            self.assertTrue(any("无头模式已关闭预览导出" in line for line in logs3))
            self.assertFalse(any(p.endswith(".png") for p in paths3))

            # Case 4: Headless + sw_export_previews_in_headless=True + real PDF -> renders crisp PDF preview
            sw4, _d4, paths4 = _make_sw_drw("real")
            cfg4 = AppConfig(
                output_dir=str(root / "c4"),
                drawing_a4_template=str(a4_tpl),
                export_slddrw=False,
                export_pdf=True,
                export_dwg=False,
                sw_headless_mode=True,
                sw_export_previews_in_headless=True,
            )
            eng4 = sw_mod.SolidWorksEngine(cfg4)
            eng4.sw = sw4
            pdf4 = str(root / "c4" / "out.pdf")
            png4 = str(root / "c4" / "out_drw.png")
            logs4 = []
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None):
                res4 = eng4._create_gb_drawing("p.SLDPRT", vn, spec, "", pdf4, "", png4, logs4)
            self.assertEqual(res4, png4)
            self.assertTrue(Path(png4).is_file())
            self.assertFalse(any(p.endswith(".png") for p in paths4))


class TestFix3ThinCropAndCompositeQASheet(unittest.TestCase):
    """Fix 3: Relaxed thin-part crop floor and labeled 2x2 / 1x2 composite QA comparison sheets."""

    def test_detect_part_region_bbox_thin_ring_floor(self):
        from PIL import Image, ImageDraw
        from bp2sw.image_utils import detect_part_region_bbox

        # Landscape 1200x850 sheet with a thin wide ring view (~10% height, ~4.5% area)
        w, h = 1200, 850
        img = Image.new("L", (w, h), 250)
        draw = ImageDraw.Draw(img)
        draw.rectangle([24, 24, w - 24, h - 24], outline=20, width=3)
        for by in (670, 710, 750, 790, 820):
            draw.line([(24, by), (w - 24, by)], fill=20, width=2)
        # Thin ring cross-section (460px wide x 54px tall -> with 7% padding: ~496x80 => w=41%, h=9.4%, area=3.9%)
        draw.rectangle([340, 340, 800, 394], outline=15, width=4)
        draw.line([(460, 340), (460, 394)], fill=15, width=3)
        draw.line([(680, 340), (680, 394)], fill=15, width=3)

        bbox = detect_part_region_bbox(img)
        self.assertIsNotNone(bbox)
        x0, y0, x1, y1 = bbox
        self.assertLessEqual(x0, 340)
        self.assertGreaterEqual(x1, 800)
        self.assertLessEqual(y0, 340)
        self.assertGreaterEqual(y1, 394)
        self.assertLessEqual(y1, 670)

        # Tiny speck (< 3% area, < 8% height) must still fail safe as None
        speck = Image.new("L", (w, h), 250)
        sd = ImageDraw.Draw(speck)
        sd.rectangle([24, 24, w - 24, h - 24], outline=20, width=3)
        sd.rectangle([580, 380, 610, 400], outline=15, width=3)
        self.assertIsNone(detect_part_region_bbox(speck))

    def test_compose_qa_comparison_sheet_layouts_dedup_orientation_and_autocrop(self):
        from PIL import Image, ImageDraw
        from bp2sw.image_utils import compose_qa_comparison_sheet

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Bordered blueprint (triggers auto-crop when part_crop_path="")
            bordered = root / "bordered.png"
            im = Image.new("RGB", (800, 1000), (255, 255, 255))
            dr = ImageDraw.Draw(im)
            dr.rectangle([20, 20, 780, 980], outline=(10, 10, 10), width=3)
            for by in (820, 870, 920):
                dr.line([(20, by), (780, by)], fill=(10, 10, 10), width=2)
            dr.rectangle([240, 320, 560, 620], outline=(10, 10, 10), width=4)
            im.save(bordered)

            # Plain white uncroppable image (detect_part_region_bbox -> None) for 1x2 & dedup checks
            plain_uncrop = root / "plain_uncrop.png"
            Image.new("RGB", (400, 300), (255, 255, 255)).save(plain_uncrop)

            # Distinct red-top / blue-bottom (400x200) image for rotation check
            rot_src = root / "rot_src.png"
            pim = Image.new("RGB", (400, 200), (255, 255, 255))
            pdr = ImageDraw.Draw(pim)
            pdr.rectangle([0, 0, 399, 99], fill=(220, 20, 20))
            pdr.rectangle([0, 100, 399, 199], fill=(20, 20, 220))
            pim.save(rot_src)

            crop = root / "crop.png"
            drw = root / "drw.png"
            p3d = root / "p3d.png"
            Image.new("RGB", (500, 400), (240, 250, 240)).save(crop)
            Image.new("RGB", (900, 650), (245, 245, 255)).save(drw)
            Image.new("RGB", (700, 500), (255, 245, 235)).save(p3d)

            # 1) 4-panel -> 2x2 (2584 x 1936) with dark header bars (35, 45, 60)
            s4 = root / "out" / "sheet4.png"
            ret4 = compose_qa_comparison_sheet(
                str(bordered), 0, str(drw), str(s4), part_crop_path=str(crop), generated_3d_png_path=str(p3d)
            )
            self.assertEqual(ret4, str(s4))
            with Image.open(s4) as im4:
                self.assertEqual(im4.size, (2584, 1936))
                # Verify dark header bar pixel at top-left of all 4 slots
                for sx, sy in ((10, 10), (8 + 1280 + 8 + 2, 10), (10, 8 + 956 + 8 + 2), (8 + 1280 + 8 + 2, 8 + 956 + 8 + 2)):
                    self.assertEqual(im4.getpixel((sx, sy)), (35, 45, 60))

            # 2) Auto-crop + 3D-only (3 panels) -> 2x2 (2584 x 1936)
            s3 = root / "out" / "sheet3.png"
            compose_qa_comparison_sheet(
                str(bordered), 0, "", str(s3), part_crop_path="", generated_3d_png_path=str(p3d)
            )
            with Image.open(s3) as im3:
                self.assertEqual(im3.size, (2584, 1936))

            # 3) 2-panel (plain uncroppable + drw only) -> 1x2 side-by-side (2584 x 972)
            s2 = root / "out" / "sheet2.png"
            compose_qa_comparison_sheet(str(plain_uncrop), 0, str(drw), str(s2))
            with Image.open(s2) as im2:
                self.assertEqual(im2.size, (2584, 972))

            # 4) Dedup: same path for drw and 3d on plain uncroppable image -> still 1x2 (2584 x 972), not 2x2
            s_dedup = root / "out" / "sheet_dedup.png"
            compose_qa_comparison_sheet(str(plain_uncrop), 0, str(drw), str(s_dedup), generated_3d_png_path=str(drw))
            with Image.open(s_dedup) as im_dd:
                self.assertEqual(im_dd.size, (2584, 972))

            # 5) Orientation: 90° CW turns red-top/blue-bottom (400x200) into blue-left/red-right (200x400)
            s_rot = root / "out" / "sheet_rot.png"
            compose_qa_comparison_sheet(str(rot_src), 90, str(drw), str(s_rot), cell_w=400, cell_h=400)
            with Image.open(s_rot) as im_rot:
                # Panel 1 body starts at x=8, y=8+36=44, size 400x400; 200x400 centered at x=108..308
                left_px = im_rot.getpixel((150, 244))
                right_px = im_rot.getpixel((260, 244))
                self.assertGreater(left_px[2], 150)   # blue on left
                self.assertGreater(right_px[0], 150)  # red on right


class TestFix1BogusAngularAndBushingDrawing(unittest.TestCase):
    """Fix 1: Eliminate bogus 135° chamfer angles, expected_mm check, and bushing_or_flange fallbacks."""

    def test_add_dim_model_deletes_plain_bogus_angular_and_validates_expected_mm(self):
        from types import SimpleNamespace
        from bp2sw.sw_engine import SolidWorksEngine

        eng = SolidWorksEngine(AppConfig(), manage_com=False)
        drw = MagicMock()
        drw.Extension.SelectByID2.return_value = True
        view = MagicMock()
        view.Name = "Drawing View1"
        ann_mock = MagicMock()

        def _make_dd(
            *,
            type2=2,
            dim_type=0,
            suffix_txt="",
            sys_val3=(0.0995,),
            sys_val=0.0995,
            raise_sv3=False,
        ):
            def _get_sv3(_cfg_opt, _cfg_names):
                if raise_sv3:
                    raise RuntimeError("GetSystemValue3 unsupported")
                return sys_val3

            dim_obj = SimpleNamespace(
                GetType=lambda: dim_type,
                GetSystemValue3=_get_sv3,
                SystemValue=sys_val,
            )
            return SimpleNamespace(
                Type2=type2,
                GetType=lambda: type2,
                GetDimension2=lambda _i: dim_obj,
                GetText=lambda p: suffix_txt if p == 2 else "",
                GetAnnotation=lambda: ann_mock,
                SetText=MagicMock(),
            )

        with patch.object(eng, "_m2s", return_value=(0.1, 0.1)):
            # 1) Plain linear dim (prefix="", suffix="", override_text=None) that hits chamfer 135° -> DELETED!
            drw.EditDelete.reset_mock()
            drw.AddDimension2.return_value = _make_dd(type2=3, dim_type=1, suffix_txt="°")
            self.assertIsNone(eng._add_dim_model(drw, view, (0, 10, 0), (20, 10, 0), (50, 50)))
            drw.EditDelete.assert_called_once()

            # 2) Explicit allow_angular=True keeps angular dim even when suffix=""
            drw.EditDelete.reset_mock()
            ang_dd = _make_dd(type2=3, dim_type=1, suffix_txt="°")
            drw.AddDimension2.return_value = ang_dd
            self.assertIs(
                eng._add_dim_model(drw, view, (0, 10, 0), (5, 10, 0), (50, 60), suffix="", allow_angular=True),
                ang_dd,
            )
            drw.EditDelete.assert_not_called()

            # 3) expected_mm with 1-tuple (0.0995,) -> kept; mismatched (0.0965,) -> deleted
            drw.EditDelete.reset_mock()
            ok_tuple_dd = _make_dd(sys_val3=(0.0995,))
            drw.AddDimension2.return_value = ok_tuple_dd
            self.assertIs(
                eng._add_dim_model(drw, view, (0, 50, 0), (0, -50, 0), (50, 50), prefix="<MOD-DIAM>", expected_mm=99.5),
                ok_tuple_dd,
            )
            drw.EditDelete.assert_not_called()

            drw.EditDelete.reset_mock()
            bad_tuple_dd = _make_dd(sys_val3=(0.0965,))
            drw.AddDimension2.return_value = bad_tuple_dd
            self.assertIsNone(
                eng._add_dim_model(drw, view, (0, 50, 0), (0, -50, 0), (50, 50), prefix="<MOD-DIAM>", expected_mm=99.5)
            )
            drw.EditDelete.assert_called_once()

            # 4) Scalar float from GetSystemValue3 -> kept
            drw.EditDelete.reset_mock()
            ok_scalar_dd = _make_dd(sys_val3=0.020)
            drw.AddDimension2.return_value = ok_scalar_dd
            self.assertIs(
                eng._add_dim_model(drw, view, (0, 10, 0), (20, 10, 0), (50, 30), expected_mm=20.0),
                ok_scalar_dd,
            )
            drw.EditDelete.assert_not_called()

            # 5) Fallback to SystemValue when GetSystemValue3 raises -> rejects wrong value, accepts right value
            drw.EditDelete.reset_mock()
            fb_bad_dd = _make_dd(raise_sv3=True, sys_val=0.015)
            drw.AddDimension2.return_value = fb_bad_dd
            self.assertIsNone(
                eng._add_dim_model(drw, view, (0, 10, 0), (20, 10, 0), (50, 30), expected_mm=20.0)
            )
            drw.EditDelete.assert_called_once()

            drw.EditDelete.reset_mock()
            fb_ok_dd = _make_dd(raise_sv3=True, sys_val=0.020)
            drw.AddDimension2.return_value = fb_ok_dd
            self.assertIs(
                eng._add_dim_model(drw, view, (0, 10, 0), (20, 10, 0), (50, 30), expected_mm=20.0),
                fb_ok_dd,
            )
            drw.EditDelete.assert_not_called()

            # 6) Mock / non-numeric / bool / NaN / Inf values safely ignored without crashing or deleting
            for weird in (MagicMock(), True, False, float("nan"), float("inf"), "not-a-num", ()):
                drw.EditDelete.reset_mock()
                weird_dd = _make_dd(sys_val3=weird, sys_val=weird)
                drw.AddDimension2.return_value = weird_dd
                res = eng._add_dim_model(drw, view, (0, 10, 0), (20, 10, 0), (50, 30), expected_mm=20.0)
                self.assertIs(res, weird_dd)
                drw.EditDelete.assert_not_called()

    def test_bushing_or_flange_scale_fallbacks_bolt_circle_and_pcd_offset(self):
        from types import SimpleNamespace
        from bp2sw.sw_engine import SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_a4 = root / "a4.drwdot"
            tpl_a4.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                drawing_a4_template=str(tpl_a4),
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
            )
            eng = SolidWorksEngine(cfg, manage_com=False)

            def _make_drw():
                drw = MagicMock()
                drw.GetTitle = lambda: "DrwBF"
                sheet = SimpleNamespace(
                    GetProperties2=lambda: [0, 0, 0, 0, 0, 0.297, 0.210],
                    SetScale=MagicMock(),
                )
                drw.GetCurrentSheet = lambda: sheet
                v_end = MagicMock(Name="V_END")
                v_sec = MagicMock(Name="V_SEC")
                v_iso = MagicMock(Name="V_ISO")
                drw.CreateDrawViewFromModelView3.side_effect = [v_end, v_iso]
                drw.CreateSectionViewAt5.return_value = v_sec
                bolt_seg = MagicMock()
                drw.SketchManager.CreateCircleByRadius.return_value = bolt_seg
                sw = MagicMock()
                sw.NewDocument.return_value = drw
                return sw, drw, sheet, v_end, v_sec, bolt_seg

            sw, drw, sheet, v_end, v_sec, bolt_seg = _make_drw()
            eng.sw = sw
            bf_spec = BlueprintSpec(
                drawing_number="BF-995",
                part_name="法兰套",
                material="45",
                recommended_sheet_size="A4",
                recommended_scale="1:1",
                category="bushing_or_flange",
                bushing_or_flange=BushingOrFlangeSpec(
                    outer_diameter_mm=99.5,
                    bore_diameter_mm=40.0,
                    total_length_mm=30.0,
                    hub_diameter_mm=65.0,
                    hub_length_mm=12.0,
                    bolt_circle_diameter_mm=80.0,
                    bolt_hole_count=3,
                    bolt_hole_diameter_mm=9.0,
                ),
            )
            vn = {"front": "*前视", "left": "*左视", "right": "*右视", "top": "*上视", "iso": "*等轴测"}

            dim_calls = []
            note_calls = []

            def fake_add_dim(_d, view, p1, p2, txt, **kw):
                dim_calls.append((view.Name, p1, p2, txt, kw))
                # Fail all v_sec probes so every fallback (v_sec thickness/flange & v_end OD/bore/hub) runs;
                # on v_end bolt hole, fail 12-o'clock and 3-o'clock so odd-count -z probe succeeds.
                if view.Name == "V_SEC":
                    return None
                if kw.get("expected_mm") == 9.0 and p1[2] >= 0:
                    return None
                return MagicMock()

            with patch.object(eng, "_m2s", return_value=(0.18, 0.13)), \
                 patch.object(eng, "_add_dim_model", side_effect=fake_add_dim), \
                 patch.object(eng, "_add_centermark"), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, x, y, *_a, **_kw: note_calls.append((txt, x, y))):
                eng._create_gb_drawing("p.SLDPRT", vn, bf_spec, "", "", "", "", [])

            # Ø99.5 stays at 1:1 on Landscape A4 (210 * 0.56 = 117.6 >= 99.5)
            sheet.SetScale.assert_called_once_with(1.0, 1.0, False, False)

            # v_sec tried primary, bottom-midpoint, and outer fallback for total length with expected_mm=30.0
            len_probes = [c for c in dim_calls if c[0] == "V_SEC" and c[4].get("expected_mm") == 30.0]
            self.assertGreaterEqual(len(len_probes), 3)
            self.assertLess(len_probes[1][1][1], 0.0)
            self.assertAlmostEqual(len_probes[2][1][0], -0.2)

            # v_sec tried primary & bottom-midpoint fallback for flange thickness (30 - 12 = 18.0)
            fl_probes = [c for c in dim_calls if c[0] == "V_SEC" and c[4].get("expected_mm") == 18.0]
            self.assertEqual(len(fl_probes), 2)

            # v_end received fallback OD (99.5), bore (40.0), and hub (65.0) circular dims
            end_expected = {c[4].get("expected_mm") for c in dim_calls if c[0] == "V_END"}
            self.assertTrue({99.5, 40.0, 65.0, 9.0}.issubset(end_expected))

            # Bolt hole tried 12-o'clock, 3-o'clock, and -z (odd hole count)
            bh_probes = [c for c in dim_calls if c[0] == "V_END" and c[4].get("expected_mm") == 9.0]
            self.assertEqual(len(bh_probes), 3)
            self.assertLess(bh_probes[2][1][2], 0.0)
            self.assertEqual(bh_probes[2][4].get("prefix"), "3×<MOD-DIAM>")

            # Dashed construction bolt circle drawn on v_end
            drw.SketchManager.CreateCircleByRadius.assert_called_once_with(0.0, 0.0, 0.0, 0.04)
            self.assertIs(bolt_seg.ConstructionGeometry, True)

            # PCD note offset cleanly to the right of ecx=180.0 (clear of vertical A section arrow)
            pcd_notes = [n for n in note_calls if "PCD Φ80" in n[0]]
            self.assertEqual(len(pcd_notes), 1)
            self.assertGreater(pcd_notes[0][1], 180.0 + 10.0)


class TestFix2ShaftDrawingPrecision(unittest.TestCase):
    """Fix 2: shaft_or_bolt chamfer-safe diameters, last-step dimensioning, outside-envelope placement, & notes."""

    def test_shaft_chamfer_safe_probes_last_step_envelope_and_feature_notes(self):
        from types import SimpleNamespace
        from bp2sw.schemas import (
            ShaftEndHolePatternSpec,
            ShaftOrBoltSpec,
            ShaftRadialHoleSpec,
            ShaftStepSpec,
            ShaftWrenchFlatSpec,
        )
        from bp2sw.sw_engine import SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_a4 = root / "a4.drwdot"
            tpl_a4.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                drawing_a4_template=str(tpl_a4),
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
            )
            eng = SolidWorksEngine(cfg, manage_com=False)

            drw = MagicMock()
            drw.GetTitle = lambda: "DrwSH"
            sheet = SimpleNamespace(
                GetProperties2=lambda: [0, 0, 0, 0, 0, 0.297, 0.210],
                SetScale=MagicMock(),
            )
            drw.GetCurrentSheet = lambda: sheet
            v_front = MagicMock(Name="V_FRONT")
            v_front.Position = (0.125, 0.155)
            v_right = MagicMock(Name="V_RIGHT")
            v_iso = MagicMock(Name="V_ISO")
            drw.CreateDrawViewFromModelView3.side_effect = [v_front, v_iso]
            drw.CreateUnfoldedViewAt3.return_value = v_right
            sw = MagicMock()
            sw.NewDocument.return_value = drw
            eng.sw = sw

            # 4-step shaft: step 0 (L=25, D=30), step 1 (L=20, D=50), step 2 (L=120, D=60 - widest interior -> skipped),
            # step 3 (L=107, D=40 - LAST step MUST be dimensioned!). Total L = 272 -> scale 1:2 on 297mm A4.
            shaft_spec = BlueprintSpec(
                drawing_number="30038",
                part_name="传动主轴",
                material="40Cr",
                recommended_sheet_size="A4",
                recommended_scale="1:1",
                category="shaft_or_bolt",
                shaft_or_bolt=ShaftOrBoltSpec(
                    total_length_mm=272.0,
                    steps=[
                        ShaftStepSpec(length_mm=25.0, diameter_mm=30.0, left_chamfer_mm=2.0),
                        ShaftStepSpec(length_mm=20.0, diameter_mm=50.0, left_chamfer_mm=1.0, right_chamfer_mm=1.0),
                        ShaftStepSpec(length_mm=120.0, diameter_mm=60.0),
                        ShaftStepSpec(length_mm=107.0, diameter_mm=40.0, right_chamfer_mm=2.0),
                    ],
                    wrench_flats=[ShaftWrenchFlatSpec(x_start_mm=50.0, x_end_mm=90.0, across_flats_mm=50.0)],
                    end_bolt_holes=[
                        ShaftEndHolePatternSpec(
                            end="right", pcd_mm=55.0, count=4, diameter_mm=10.2, depth_mm=35.0, thread_spec="M12×1.75"
                        ),
                        ShaftEndHolePatternSpec(end="left", pcd_mm=0.0, count=1, diameter_mm=8.0, depth_mm=20.0),
                    ],
                    radial_holes=[
                        ShaftRadialHoleSpec(x_mm=100.0, diameter_mm=8.0, through_all=True),
                        ShaftRadialHoleSpec(x_mm=200.0, diameter_mm=6.0, through_all=False, depth_mm=12.0),
                    ],
                ),
            )
            vn = {"front": "*前视", "left": "*左视", "right": "*右视", "top": "*上视", "iso": "*等轴测"}

            # Realistic linear projection: scale 1:2, centered at (125mm, 155mm) on v_front, (252mm, 155mm) on v_right
            def fake_m2s(view, x_mm, y_mm, z_mm):
                if view.Name == "V_FRONT":
                    return ((57.0 + x_mm * 0.5) / 1000.0, (155.0 + y_mm * 0.5) / 1000.0)
                return ((252.0 + z_mm * 0.5) / 1000.0, (155.0 + y_mm * 0.5) / 1000.0)

            dim_calls = []
            note_calls = []

            def fake_add_dim(_d, view, p1, p2, txt, **kw):
                dim_calls.append((view.Name, p1, p2, txt, kw))
                # Fail silhouette probe on step 1 (expected_mm=50.0) to verify shoulder fallback also passes expected_mm
                if kw.get("expected_mm") == 50.0 and p2 is not None:
                    return None
                return MagicMock()

            with patch.object(eng, "_m2s", side_effect=fake_m2s), \
                 patch.object(eng, "_add_dim_model", side_effect=fake_add_dim), \
                 patch.object(eng, "_add_centermark"), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, x, y, *_a, **_kw: note_calls.append((txt, x, y))):
                eng._create_gb_drawing("p.SLDPRT", vn, shaft_spec, "", "", "", "", [])

            # Hidden lines visible enabled on v_front because end_bolt_holes & radial_holes exist
            v_front.SetDisplayMode4.assert_any_call(False, 1, False, True, False)

            # x0=57, x1=193, yc=155, max_r_s = 30 * 0.5 = 15 -> envelope y in [140, 170]
            # 1) Step lengths: 25, 20, and LAST step 107 are dimensioned; widest interior 120 is skipped; total 272 is dimensioned
            len_expected = [c[4].get("expected_mm") for c in dim_calls if c[4].get("prefix", "") == "" and c[4].get("override_text") is None]
            self.assertIn(25.0, len_expected)
            self.assertIn(20.0, len_expected)
            self.assertIn(107.0, len_expected)
            self.assertNotIn(120.0, len_expected)
            self.assertIn(272.0, len_expected)

            # Every length dim strictly BELOW yc - max_r_s = 140, and total length strictly below all step lengths
            step_len_ys = [c[3][1] for c in dim_calls if c[4].get("expected_mm") in (25.0, 20.0, 107.0)]
            total_len_ys = [c[3][1] for c in dim_calls if c[4].get("expected_mm") == 272.0]
            for sy in step_len_ys:
                self.assertLessEqual(sy, 140.0 - 12.0 + 1e-6)
            self.assertGreater(len(set(round(y, 1) for y in step_len_ys)), 1)  # narrow adjacent steps staggered!
            self.assertTrue(all(ty < min(step_len_ys) for ty in total_len_ys))

            # 2) Step diameters: silhouette probe FIRST (p1=(x_mid, +r, 0), p2=(x_mid, -r, 0)), shoulder fallback when None,
            #    and ALL text positions strictly OUTSIDE shaft envelope
            dia_calls = [c for c in dim_calls if c[4].get("prefix") == "<MOD-DIAM>"]
            dia_expected = {c[4].get("expected_mm") for c in dia_calls}
            self.assertEqual(dia_expected, {30.0, 50.0, 60.0, 40.0})
            # Step 0 silhouette uses chamfer-safe midpoint: lc=2, rc=0 -> x_mid = 2 + (25-2)/2 = 13.5
            s0_sil = [c for c in dia_calls if c[4].get("expected_mm") == 30.0 and c[2] is not None]
            self.assertEqual(len(s0_sil), 1)
            self.assertAlmostEqual(s0_sil[0][1][0], 13.5)
            self.assertAlmostEqual(s0_sil[0][1][1], 15.0)
            self.assertAlmostEqual(s0_sil[0][2][1], -15.0)
            # Step 1 silhouette returned None -> shoulder fallback called with expected_mm=50.0
            s1_fb = [c for c in dia_calls if c[4].get("expected_mm") == 50.0 and c[2] is None]
            self.assertEqual(len(s1_fb), 1)

            for _vn, _p1, _p2, (tx, ty), kw in dia_calls:
                exp = kw["expected_mm"]
                if exp == 30.0:
                    self.assertLess(tx, 57.0)  # strictly left of x0
                elif exp == 40.0:
                    self.assertGreater(tx, 193.0)  # strictly right of x1
                else:
                    self.assertGreaterEqual(ty, 170.0 + 12.0 - 1e-6)  # strictly above yc + max_r_s

            # 3) End-hole, wrench-flat, and radial-hole annotation notes present
            all_notes = "\n".join(t for t, _x, _y in note_calls)
            self.assertIn("右端: 4×M12×1.75 深35 (PCD Φ55)", all_notes)
            self.assertIn("左端: 1×Φ8 深20", all_notes)
            self.assertIn("双扁方对边 50", all_notes)
            self.assertIn("径向孔 Φ8 贯穿", all_notes)
            self.assertIn("径向孔 Φ6 深12", all_notes)


class TestFix3CustomScriptDrawingRefPlanesAndNotes(unittest.TestCase):
    """Fix 3: Reference plane hiding, non-revolved/revolved custom_script drawings, trailing zeros, & note condensation."""

    def test_hide_reference_planes_blanks_only_extra_planes_and_runs_before_3d_preview(self):
        import bp2sw.sw_engine as sw_mod

        eng = sw_mod.SolidWorksEngine(AppConfig(), manage_com=False)

        # Build linked list of 5 RefPlanes + 1 Extrusion
        feats = []
        for idx, (name, ftype) in enumerate(
            [
                ("前视基准面", "RefPlane"),
                ("上视基准面", "RefPlane"),
                ("右视基准面", "RefPlane"),
                ("凸台1", "Extrusion"),
                ("基准面1", "RefPlane"),
                ("基准面2", "RefPlane"),
            ]
        ):
            f = MagicMock()
            f.Name = name
            f.GetTypeName2 = lambda ft=ftype: ft
            f.Select2.return_value = True
            feats.append(f)
        for i in range(len(feats)):
            feats[i].GetNextFeature = (lambda nxt=feats[i + 1]: nxt) if i + 1 < len(feats) else (lambda: None)

        doc = MagicMock()
        doc.FirstFeature = lambda: feats[0]
        eng._hide_reference_planes(doc)

        doc.SetUserPreferenceToggle.assert_called_once_with(199, False)
        # First 3 default planes NOT selected; 4th & 5th extra planes selected & blanked
        for f in feats[:4]:
            f.Select2.assert_not_called()
        feats[4].Select2.assert_called_once_with(False, 0)
        feats[5].Select2.assert_called_once_with(False, 0)
        self.assertEqual(doc.BlankRefGeom.call_count, 2)
        doc.ClearSelection2.assert_called_with(True)

        # Verify build_part_and_drawing calls _hide_reference_planes BEFORE _export_preview_png
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_prt = root / "part.prtdot"
            tpl_prt.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                part_template=str(tpl_prt),
                export_sldprt=True,
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
            )
            eng2 = sw_mod.SolidWorksEngine(cfg, manage_com=False)
            p_doc = MagicMock()
            p_doc.GetTitle = lambda: "Part1"
            mp = MagicMock()
            mp.Mass = 1.25
            p_doc.Extension.CreateMassProperty2 = lambda: mp
            p_doc.FirstFeature = lambda: None
            p_doc.GetModelViewNames = lambda: ["*前视", "*左视", "*右视", "*上视", "*等轴测"]
            p_doc.GetPartBox.return_value = (0.0, 0.0, 0.0, 0.1, 0.05, 0.02)
            sw_mock = MagicMock()
            sw_mock.RevisionNumber = "34.0.0"
            sw_mock.NewDocument.return_value = p_doc
            eng2.sw = sw_mock

            order = []
            spec = BlueprintSpec(
                drawing_number="RP-1",
                part_name="板",
                material="45",
                category="plate_with_holes",
                plate=PlateSpec(length_mm=100, width_mm=50, thickness_mm=20),
            )
            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
                 patch.object(eng2, "_build_plate"), \
                 patch.object(eng2, "_save_doc_silent", side_effect=lambda *_a, **_kw: order.append("save") or True), \
                 patch.object(eng2, "_hide_reference_planes", side_effect=lambda _d: order.append("hide")), \
                 patch.object(eng2, "_export_preview_png", side_effect=lambda *_a: order.append("preview_3d") or "p3d.png"):
                eng2.build_part_and_drawing(spec)
            self.assertEqual(order, ["hide", "save", "preview_3d"])

    def test_custom_script_non_revolved_revolved_trailing_zeros_and_corner_note_dedup(self):
        from types import SimpleNamespace
        from bp2sw.sw_engine import SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_a4 = root / "a4.drwdot"
            tpl_a4.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                drawing_a4_template=str(tpl_a4),
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
            )
            eng = SolidWorksEngine(cfg, manage_com=False)

            def _make_drw():
                drw = MagicMock()
                drw.GetTitle = lambda: "DrwCS"
                sheet = SimpleNamespace(
                    GetProperties2=lambda: [0, 0, 0, 0, 0, 0.297, 0.210],
                    SetScale=MagicMock(),
                )
                drw.GetCurrentSheet = lambda: sheet
                views = {}

                def _mk_view(tag):
                    m = MagicMock(Name=tag)
                    views[tag] = m
                    return m

                drw.CreateDrawViewFromModelView3.side_effect = [_mk_view("V_MODEL1"), _mk_view("V_ISO")]
                drw.CreateUnfoldedViewAt3.side_effect = [_mk_view("V_RIGHT"), _mk_view("V_TOP")]
                drw.CreateSectionViewAt5.return_value = _mk_view("V_SEC")
                sw = MagicMock()
                sw.NewDocument.return_value = drw
                return sw, drw, views

            # 1) Non-revolved custom_script WITH bbox_raw: hidden lines on v_right, dx/dy/dz explicit dims,
            #    NO 32768 flag on InsertModelAnnotations3, trailing zeros removed, corner note deduped on C1
            sw1, drw1, views1 = _make_drw()
            eng.sw = sw1
            spec_with_chamfer_note = BlueprintSpec(
                drawing_number="CS-NR1",
                part_name="支架",
                material="45",
                default_roughness="Ra6.3",
                technical_notes=["1. 未注倒角均为 C0.5。", "2. 调质 HRC28-32。"],
                recommended_sheet_size="A4",
                category="custom_script",
            )
            vn_nr = {
                "front": "*前视", "left": "*左视", "right": "*右视", "top": "*上视", "iso": "*等轴测",
                "_has_revolve": False,
                "_bbox_mm": (100.0, 60.0, 20.0),
                "_bbox_raw_mm": (0.0, 0.0, 0.0, 100.0, 60.0, 20.0),
            }
            nr_dims = []
            nr_notes = []
            with patch.object(eng, "_m2s", return_value=(0.1, 0.1)), \
                 patch.object(eng, "_add_dim_model", side_effect=lambda _d, v, p1, p2, txt, **kw: nr_dims.append((v.Name, p1, p2, kw)) or MagicMock()), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, *_a, **_kw: nr_notes.append(txt)):
                eng._create_gb_drawing("p.SLDPRT", vn_nr, spec_with_chamfer_note, "", "", "", "", [])

            # Trailing zeros disabled
            drw1.Extension.SetUserPreferenceInteger.assert_any_call(28, 0, 2)
            # Hidden lines enabled on v_right
            views1["V_RIGHT"].SetDisplayMode4.assert_any_call(False, 1, False, True, False)
            # Explicit dx=100, dy=60 on front and dz=20 on right
            self.assertEqual([c[3].get("expected_mm") for c in nr_dims], [100.0, 60.0, 20.0])
            self.assertEqual([c[0] for c in nr_dims], ["V_MODEL1", "V_MODEL1", "V_RIGHT"])
            # InsertModelAnnotations3 NOT called with 32768
            for call in drw1.InsertModelAnnotations3.call_args_list:
                self.assertEqual(call.args[1] & 32768, 0)
            # Corner note omits 锐边倒钝 because technical_notes already mentions 倒角 / C0.5
            corner_notes = [n for n in nr_notes if n.startswith("其余 ")]
            self.assertEqual(corner_notes, ["其余 Ra6.3"])

            # 2) Corner note keeps 锐边倒钝 when technical_notes only mentions HRC45 (no C-chamfer/倒角/去锐角)
            sw2, drw2, _views2 = _make_drw()
            eng.sw = sw2
            spec_hrc = BlueprintSpec(
                drawing_number="CS-HRC",
                part_name="块",
                material="45",
                default_roughness="Ra6.3",
                technical_notes=["1. 淬火硬度 HRC45-50。"],
                recommended_sheet_size="A4",
                category="custom_script",
            )
            vn_no_bbox = {"front": "*前视", "left": "*左视", "right": "*右视", "top": "*上视", "iso": "*等轴测"}
            notes_hrc = []
            with patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, *_a, **_kw: notes_hrc.append(txt)):
                eng._create_gb_drawing("p.SLDPRT", vn_no_bbox, spec_hrc, "", "", "", "", [])
            self.assertEqual([n for n in notes_hrc if n.startswith("其余 ")], ["其余 Ra6.3\n锐边倒钝"])
            # Fallback InsertModelAnnotations3 with 32768 still runs when bbox_raw unavailable
            self.assertTrue(any((c.args[1] & 32768) != 0 for c in drw2.InsertModelAnnotations3.call_args_list))

            # 3) Revolved shaft & disc probe centerline (xmin_b, 0, 0) FIRST with expected_mm=dx and fall back on OD
            for label, bbox_mm, bbox_raw in (
                ("disc", (30.0, 100.0, 100.0), (0.0, -50.0, -50.0, 30.0, 50.0, 50.0)),
                ("shaft", (120.0, 40.0, 40.0), (0.0, -20.0, -20.0, 120.0, 20.0, 20.0)),
            ):
                sw_r, _drw_r, _vr = _make_drw()
                eng.sw = sw_r
                vn_r = {
                    "front": "*前视", "left": "*左视", "right": "*右视", "top": "*上视", "iso": "*等轴测",
                    "_has_revolve": True,
                    "_bbox_mm": bbox_mm,
                    "_bbox_raw_mm": bbox_raw,
                }
                rev_dims = []
                # Return None so both primary + fallback probes execute and can be verified
                with patch.object(eng, "_m2s", return_value=(0.1, 0.1)), \
                     patch.object(eng, "_add_dim_model", side_effect=lambda _d, v, p1, p2, txt, **kw: rev_dims.append((v.Name, p1, p2, kw)) or None), \
                     patch.object(eng, "_add_centermark"), \
                     patch.object(eng, "_export_preview_png", return_value=""), \
                     patch.object(eng, "_add_note"):
                    eng._create_gb_drawing("p.SLDPRT", vn_r, spec_hrc, "", "", "", "", [])
                dx_probes = [c for c in rev_dims if c[3].get("expected_mm") == bbox_mm[0]]
                self.assertEqual(dx_probes[0][1], (bbox_raw[0], 0, 0), label)
                self.assertEqual(dx_probes[0][2], (bbox_raw[3], 0, 0), label)
                self.assertEqual(dx_probes[1][1], (bbox_raw[0] - 0.5, 0, 0), label)
                od_probes = [c for c in rev_dims if c[3].get("expected_mm") == max(bbox_mm[1], bbox_mm[2])]
                self.assertGreaterEqual(len(od_probes), 2, label)

    def test_non_revolved_custom_script_in_plane_fallback_hits_distinct_2d_points(self):
        from types import SimpleNamespace
        from bp2sw.sw_engine import SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_a4 = root / "a4.drwdot"
            tpl_a4.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                drawing_a4_template=str(tpl_a4),
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
            )
            eng = SolidWorksEngine(cfg, manage_com=False)

            drw = MagicMock()
            drw.GetTitle = lambda: "DrwLBracket"
            sheet = SimpleNamespace(
                GetProperties2=lambda: [0, 0, 0, 0, 0, 0.297, 0.210],
                SetScale=MagicMock(),
            )
            drw.GetCurrentSheet = lambda: sheet
            v_front = MagicMock(Name="V_FRONT")
            v_right = MagicMock(Name="V_RIGHT")
            v_top = MagicMock(Name="V_TOP")
            v_iso = MagicMock(Name="V_ISO")
            drw.CreateDrawViewFromModelView3.side_effect = [v_front, v_iso]
            drw.CreateUnfoldedViewAt3.side_effect = [v_right, v_top]
            sw = MagicMock()
            sw.NewDocument.return_value = drw
            eng.sw = sw

            spec = BlueprintSpec(
                drawing_number="CS-LB",
                part_name="L型支架",
                material="45",
                recommended_sheet_size="A4",
                category="custom_script",
            )
            vn = {
                "front": "*前视", "left": "*左视", "right": "*右视", "top": "*上视", "iso": "*等轴测",
                "_has_revolve": False,
                "_bbox_mm": (100.0, 60.0, 20.0),
                "_bbox_raw_mm": (0.0, 0.0, 0.0, 100.0, 60.0, 20.0),
            }

            # Realistic orthographic projection: v_front projects (x, y) ignoring z; v_right projects (z, y) ignoring x.
            def ortho_m2s(view, x_mm, y_mm, z_mm):
                if view.Name == "V_FRONT":
                    return ((30.0 + x_mm * 0.5) / 1000.0, (110.0 + y_mm * 0.5) / 1000.0)
                return ((160.0 + z_mm * 0.5) / 1000.0, (110.0 + y_mm * 0.5) / 1000.0)

            sheet_picks_by_expected: dict[float, list[tuple[tuple[float, float], tuple[float, float]]]] = {
                100.0: [],
                60.0: [],
                20.0: [],
            }
            succeeded: list[float] = []

            def fake_add_dim(_d, view, p1, p2, _txt, **kw):
                exp = float(kw["expected_mm"])
                s1 = ortho_m2s(view, *p1)
                s2 = ortho_m2s(view, *p2)
                prev_picks = sheet_picks_by_expected[exp]
                prev_picks.append((s1, s2))
                # Simulate notched/L-bracket part where primary midpoint pick misses (None),
                # and only a genuinely distinct 2D sheet coordinate succeeds!
                if len(prev_picks) == 1:
                    return None
                if (s1, s2) == prev_picks[0]:
                    return None
                succeeded.append(exp)
                return MagicMock()

            with patch.object(eng, "_m2s", side_effect=ortho_m2s), \
                 patch.object(eng, "_add_dim_model", side_effect=fake_add_dim), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_add_note"):
                eng._create_gb_drawing("p.SLDPRT", vn, spec, "", "", "", "", [])

            self.assertEqual(succeeded, [100.0, 60.0, 20.0])
            for exp in (100.0, 60.0, 20.0):
                picks = sheet_picks_by_expected[exp]
                self.assertEqual(len(picks), 2, f"Expected primary + distinct in-plane fallback for {exp}")
                self.assertNotEqual(picks[0], picks[1], f"Fallback repeated identical 2D point for {exp}")

    def test_wrap_tech_notes_lines_condenses_verbose_multiband_tolerance_tables(self):
        from bp2sw.sw_engine import wrap_tech_notes_lines

        verbose_with_cd = (
            "3. 一般公差表(未注尺寸公差): 长度/外径 0~6:±0.1, 6~30:±0.2, 30~120:±0.3, 120~400:±0.5; "
            "孔加工 0~6:+0.1/0, 6~30:+0.2/0, 30~120:+0.3/0; 孔中心距±0.25。"
        )
        res1 = wrap_tech_notes_lines(["技术要求：", verbose_with_cd], max_cjk_cols=28, max_total_lines=12)
        joined1 = "".join(line.strip() for line in res1[1:])
        self.assertEqual(joined1, "3. 未注线性/外径/孔加工一般公差按原图公差表(GB/T 1804-m)，孔中心距±0.25")

        verbose_custom_cd = (
            "2. 一般公差: 0-6 ±0.1, 6-30 ±0.2, 30-100 ±0.3, 100-300 ±0.5; "
            "孔加工 0-6:+0.1/0, 6-30:+0.2/0, 30-100:+0.3/0, 未注倒角按图面通用规定执行并且孔中心距±0.15。"
        )
        self.assertGreater(len(verbose_custom_cd), 95)
        res2 = wrap_tech_notes_lines([verbose_custom_cd], max_cjk_cols=40, max_total_lines=12)
        self.assertEqual(res2, ["2. 未注线性/外径/孔加工一般公差按原图公差表(GB/T 1804-m)，孔中心距±0.15"])

        verbose_no_cd = (
            "未注线性与孔加工公差表：长度与外径 0～6为±0.1，6～30为±0.2，30～120为±0.3，120～400为±0.5；"
            "内孔加工 0～6:+0.1/0，6～30:+0.2/0，30～120:+0.3/0，所有未注角度与形位公差参照原图公差表执行。"
        )
        self.assertGreater(len(verbose_no_cd), 95)
        res3 = wrap_tech_notes_lines([verbose_no_cd], max_cjk_cols=40, max_total_lines=12)
        self.assertEqual(res3, ["未注线性/外径/孔加工一般公差按原图公差表(GB/T 1804-m)"])

        # Short (<= 95 chars) tolerance note must NOT be condensed
        short_tol = "2. 一般公差: 0-6 ±0.1, 6-30 ±0.2, 30-120 ±0.3。"
        self.assertLessEqual(len(short_tol), 95)
        res_short = wrap_tech_notes_lines([short_tol], max_cjk_cols=40, max_total_lines=12)
        self.assertEqual(res_short, [short_tol])

        # Normal non-table long line must NOT be condensed
        normal_long = (
            "1. 零件加工完成后需进行磁粉探伤检验，不得存在裂纹、夹渣、气孔等缺陷，表面防锈处理后包装入库存放以备装配使用。"
        )
        res4 = wrap_tech_notes_lines([normal_long], max_cjk_cols=40, max_total_lines=12)
        self.assertIn("磁粉探伤检验", "".join(res4))


class TestFix4ComplexA3SpeedAndTimeout(unittest.TestCase):
    """Fix 4: 240s default timeout, 2400px crop / 1600px full overview, and parallel read_file prompt."""

    def setUp(self):
        self._orig_stagger = AntigravityCLIAgent._spawn_stagger_s
        AntigravityCLIAgent._spawn_stagger_s = 0.0
        AntigravityCLIAgent.reset_cancel()

    def tearDown(self):
        AntigravityCLIAgent._spawn_stagger_s = self._orig_stagger
        AntigravityCLIAgent.reset_cancel()

    def test_timeout_defaults_and_run_agy_minimum_240s(self):
        self.assertEqual(AppConfig().timeout_ms, 240000)

        with tempfile.TemporaryDirectory() as td:
            schema = Path(td) / "s.json"
            schema.write_text("{}", encoding="utf-8")
            agent = AntigravityCLIAgent(AppConfig(output_dir=td, timeout_ms=120000))
            seen_timeouts = []

            def fake_popen(_cmd, **_kw):
                p = MagicMock()
                p.returncode = 0

                def _comm(timeout=None):
                    seen_timeouts.append(timeout)
                    return (json.dumps({"status": "SUCCESS", "response": '{"ok": true}'}), "")

                p.communicate.side_effect = _comm
                return p

            with patch.object(agent, "resolve_cli", return_value=r"C:\fake\agy.exe"), \
                 patch.object(agent, "ensure_server_started"), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=fake_popen):
                agent._run_agy("hi", schema, [td])
            self.assertEqual(seen_timeouts, [240])

    def test_dual_image_resolutions_and_parallel_read_prompt(self):
        from PIL import Image, ImageDraw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bordered = root / "a3_sheet.png"
            im = Image.new("RGB", (800, 1000), (255, 255, 255))
            dr = ImageDraw.Draw(im)
            dr.rectangle([20, 20, 780, 980], outline=(10, 10, 10), width=3)
            for by in (820, 870, 920):
                dr.line([(20, by), (780, by)], fill=(10, 10, 10), width=2)
            dr.rectangle([240, 320, 560, 620], outline=(10, 10, 10), width=4)
            im.save(bordered)

            spec = BlueprintSpec(
                drawing_number="A3-01",
                part_name="箱体",
                material="HT250",
                category="custom_script",
            )
            agent = AntigravityCLIAgent(AppConfig(output_dir=str(root / "out")))
            expected_par = "请在第一轮并行调用 read_file 同时读取上述两张图片，切勿分多轮串行读取，读完后立即调用 finish 提交结果"

            events = []
            prompts = {}

            def fake_crop(img_p, dst_p, rot=0, precomputed_crop_path="", max_side=2800):
                events.append(("crop", max_side))
                Path(dst_p).write_bytes(b"crop")
                return dst_p

            def fake_save_oriented(src, dst, rotation_cw_deg=0, max_side=None):
                events.append(("full", max_side))
                Path(dst).write_bytes(b"full")
                return dst

            def fake_run_agy(prompt, schema_path, _add_dirs, **_kw):
                if "custom_script_schema" in str(schema_path):
                    prompts["script"] = prompt
                    return {"explanation": "ok", "python_code": "pass"}
                prompts["analyze"] = prompt
                return spec.model_dump()

            # When tmp_crop succeeds: crop FIRST at 2400, full overview at 1600, parallel-read instruction in both
            with patch.object(agent, "_prepare_tmp_part_crop", side_effect=fake_crop), \
                 patch("bp2sw.antigravity_agent.save_oriented_copy", side_effect=fake_save_oriented), \
                 patch.object(agent, "_run_agy", side_effect=fake_run_agy):
                agent.analyze_blueprint(str(bordered), auto_retry_upright=False)
                agent.generate_custom_sw_script(spec, image_path=str(bordered))

            self.assertEqual(events, [("crop", 2400), ("full", 1600), ("crop", 2400), ("full", 1600)])
            self.assertIn(expected_par, prompts["analyze"])
            self.assertIn(expected_par, prompts["script"])
            self.assertNotIn("仅可调用 read_file 读取上述 PNG 一次", prompts["script"])


class TestFix5SmartQARepairRoutingAndScriptPromptPolish(unittest.TestCase):
    """Fix 5: Skip pure 2D drawing annotation omissions in Stage-3 QA and polish QA->script prompt labels."""

    def test_needs_qa_repair_skips_pure_2d_omissions_and_triggers_with_3d_directive_on_real_defects(self):
        from bp2sw.physics_validator import needs_qa_repair
        from bp2sw.schemas import QAIssue

        # 1) Pure 2D drawing annotation omissions (even critical / low score) -> skip Stage-3 AI repair!
        rep_2d_only = QAReport(
            passed=False,
            score=72,
            summary="3D实体造型与原图一致，仅2D工程图缺少部分尺寸标注与中心线。",
            issues=[
                QAIssue(
                    severity="critical",
                    description="2D工程图剖视图漏标总厚度20和外径Ø99.5标注",
                    suggested_fix="在2D工程图中补充厚度与外径标注",
                ),
                QAIssue(
                    severity="warning",
                    description="2D工程图端视图缺少分度圆中心线及1×45°倒角标注",
                    suggested_fix="补充中心线和倒角标注",
                ),
            ],
        )
        self.assertEqual(needs_qa_repair(rep_2d_only, pass_threshold=85), (False, ""))

        # 2) Mixed 2D omission + genuine 3D feature defect -> MUST trigger repair with 3D focus directive
        rep_mixed = QAReport(
            passed=False,
            score=68,
            summary="3D模型缺少4个均布孔，且2D工程图漏标外径",
            issues=[
                QAIssue(
                    severity="critical",
                    description="3D模型缺少4个Ø10均布安装孔",
                    suggested_fix="补齐4×Ø10均布孔",
                ),
                QAIssue(
                    severity="warning",
                    description="2D工程图漏标外径Ø99.5",
                    suggested_fix="补充外径标注",
                ),
            ],
        )
        need_m, fb_m = needs_qa_repair(rep_mixed, pass_threshold=85)
        self.assertTrue(need_m)
        self.assertIn("修复重点", fb_m)
        self.assertIn("BlueprintSpec", fb_m)

        # 3) Wrong dimension VALUE on 2D drawing (mismatch with original) -> MUST trigger repair
        rep_val_err = QAReport(
            passed=False,
            score=70,
            summary="2D工程图外径数值与原图不符",
            issues=[
                QAIssue(
                    severity="critical",
                    description="2D工程图外径标注为Ø80，与原图Ø100不符",
                    suggested_fix="将外径修正为100mm",
                ),
            ],
        )
        need_v, fb_v = needs_qa_repair(rep_val_err, pass_threshold=85)
        self.assertTrue(need_v)
        self.assertIn("BlueprintSpec", fb_v)

        # 4) Missing physical feature reported on 2D drawing ("2D工程图缺少4个安装孔") -> MUST trigger repair
        rep_missing_feat = QAReport(
            passed=False,
            score=74,
            summary="2D工程图视图缺少安装孔特征",
            issues=[
                QAIssue(
                    severity="critical",
                    description="2D工程图缺少4个安装孔",
                    suggested_fix="在模型中补齐4个安装孔",
                ),
            ],
        )
        self.assertTrue(needs_qa_repair(rep_missing_feat, pass_threshold=85)[0])

    def test_needs_qa_repair_compound_defects_fail_closed_and_negated_defect_summaries_skip(self):
        from bp2sw.physics_validator import needs_qa_repair
        from bp2sw.schemas import QAIssue

        # (a)-(d) Compound / real 3D or value defects mixed with 2D omission phrasing MUST trigger repair (True)
        compound_cases = [
            (
                "case_a_unmachined_holes",
                "2D工程图未标注4×Ø9孔，模型未打出螺栓孔",
                "在模型上增加4个螺栓孔",
            ),
            (
                "case_b_value_override",
                "2D工程图漏标外径，且总长应为120而非100",
                "将总长改为120",
            ),
            (
                "case_c_compound_missing_holes_and_dim",
                "2D工程图端视图缺少4个安装孔和外径尺寸标注",
                "补充安装孔和外径标注",
            ),
            (
                "case_d_english_compound",
                "2D drawing missing OD dimension and flange has no bolt holes",
                "add bolt holes",
            ),
            (
                "case_unlisted_clause_fail_closed",
                "2D工程图漏标外径，此外凸台偏心严重",
                "",
            ),
        ]
        for label, desc, fix in compound_cases:
            rep = QAReport(
                passed=False,
                score=65,
                summary="复核发现问题",
                issues=[QAIssue(severity="critical", description=desc, suggested_fix=fix)],
            )
            need, fb = needs_qa_repair(rep, pass_threshold=85)
            self.assertTrue(need, f"{label} should trigger Stage-3 repair")
            self.assertIn("BlueprintSpec", fb, label)

        # (e) Positive negated-defect summary + pure-2D annotation omissions MUST skip repair (False)
        rep_negated_summary = QAReport(
            passed=False,
            score=76,
            summary="3D实体无明显偏差、无错误，仅2D工程图缺少部分尺寸标注",
            issues=[
                QAIssue(
                    severity="warning",
                    description="2D工程图主视图漏标总长尺寸",
                    suggested_fix="在2D工程图中补充总长标注",
                ),
                QAIssue(
                    severity="warning",
                    description="2D drawing missing OD dimension and centerline",
                    suggested_fix="add OD dimension and centerline",
                ),
            ],
        )
        self.assertEqual(needs_qa_repair(rep_negated_summary, pass_threshold=85), (False, ""))

    def test_generate_custom_sw_script_qa_switch_prompt_label_both_agents(self):
        from bp2sw.gemini_agent import GeminiBlueprintAgent

        spec = BlueprintSpec(
            drawing_number="QA-SW1",
            part_name="异形座",
            material="45",
            category="custom_script",
        )

        # 1) AntigravityCLIAgent
        with tempfile.TemporaryDirectory() as td:
            agy = AntigravityCLIAgent(AppConfig(output_dir=td))
            agy_prompts = []

            def fake_run_agy(prompt, *_a, **_kw):
                agy_prompts.append(prompt)
                return {"explanation": "ok", "python_code": "pass"}

            with patch.object(agy, "_run_agy", side_effect=fake_run_agy):
                agy.generate_custom_sw_script(spec, previous_error="主体应为L型支架", previous_code="")
                agy.generate_custom_sw_script(spec, previous_error="ZeroMassError", previous_code="x = 1")

            self.assertIn("视觉QA复核修正要求：主体应为L型支架", agy_prompts[0])
            self.assertNotIn("上次报错需修复：", agy_prompts[0])
            self.assertNotIn("上次代码：", agy_prompts[0])

            self.assertIn("上次报错需修复：ZeroMassError", agy_prompts[1])
            self.assertIn("上次代码：\nx = 1", agy_prompts[1])

        # 2) GeminiBlueprintAgent
        gem = GeminiBlueprintAgent(AppConfig(gemini_api_key="k"))
        fake_client = MagicMock()
        fake_client.interactions.create.return_value = MagicMock(
            output_text='{"explanation": "ok", "python_code": "pass"}'
        )
        with patch.object(gem, "_build_client", return_value=fake_client):
            gem.generate_custom_sw_script(spec, previous_error="缺少加强筋", previous_code="   ")
            p_qa = fake_client.interactions.create.call_args.kwargs["input"][0]["text"]
            gem.generate_custom_sw_script(spec, previous_error="SyntaxError", previous_code="bad()")
            p_err = fake_client.interactions.create.call_args.kwargs["input"][0]["text"]

        self.assertIn("视觉QA复核修正要求：", p_qa)
        self.assertIn("缺少加强筋", p_qa)
        self.assertNotIn("上一次脚本执行失败", p_qa)
        self.assertNotIn("上一次代码：", p_qa)

        self.assertIn("上一次脚本执行失败", p_err)
        self.assertIn("上一次代码：\nbad()", p_err)


class TestFix1FontCmapAndTradToSimp(unittest.TestCase):
    """Fix 1: Real HYSWLongFangSong.ttf cmap parser, Trad->Simp map, Ø->Φ, & title-block sanitization."""

    @staticmethod
    def _build_synthetic_ttf_format4() -> bytes:
        import struct

        # Segment 0: 0x0041..0x0043 ('A'..'C') via idRangeOffset=0, idDelta=1-0x41 -> gid 1..3
        # Segment 1: 0x03A6..0x03A6 ('Φ') via idRangeOffset=0, idDelta=10-0x03A6 -> gid 10
        # Segment 2: 0x4E00..0x4E02 ('一','丁','丂') via glyphIdArray [20, 0, 22] (0x4E01 -> gid 0 MUST be excluded!)
        # Segment 3: 0xFFFF..0xFFFF sentinel
        seg_count = 4
        end_codes = [0x0043, 0x03A6, 0x4E02, 0xFFFF]
        start_codes = [0x0041, 0x03A6, 0x4E00, 0xFFFF]
        id_deltas = [1 - 0x0041, 10 - 0x03A6, 0, 1]
        # idRangeOffset for seg 2: byte distance from ro[2] to glyphIdArray[0] = (seg_count - 2) * 2 = 4 bytes
        id_range_offsets = [0, 0, 4, 0]
        glyph_id_array = [20, 0, 22]

        sub_body = (
            struct.pack(f">{seg_count}H", *end_codes)
            + struct.pack(">H", 0)  # reservedPad
            + struct.pack(f">{seg_count}H", *start_codes)
            + struct.pack(f">{seg_count}h", *id_deltas)
            + struct.pack(f">{seg_count}H", *id_range_offsets)
            + struct.pack(f">{len(glyph_id_array)}H", *glyph_id_array)
        )
        sub_len = 14 + len(sub_body)
        sub_hdr = struct.pack(">HHHHHHH", 4, sub_len, 0, seg_count * 2, 8, 2, 0)
        cmap_hdr = struct.pack(">HH", 0, 1) + struct.pack(">HHI", 3, 1, 12)
        cmap_table = cmap_hdr + sub_hdr + sub_body

        # SFNT header (12 bytes) + 1 table directory entry (16 bytes) -> cmap at offset 28
        sfnt_hdr = struct.pack(">IHHHH", 0x00010000, 1, 16, 0, 0)
        table_dir = struct.pack(">4sIII", b"cmap", 0, 28, len(cmap_table))
        return sfnt_hdr + table_dir + cmap_table

    def test_parse_ttf_cmap_synthetic_missing_corrupt_and_real_font(self):
        from bp2sw.sw_engine import (
            _TRAD_TO_SIMP_MAP,
            _load_sw_drawing_font_codepoints,
            _parse_ttf_cmap_codepoints,
        )

        # 1) Synthetic Format 4 TTF (both idRangeOffset==0 and glyphIdArray indirect lookup with gid==0)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            syn = root / "synthetic.ttf"
            syn.write_bytes(self._build_synthetic_ttf_format4())
            cps = _parse_ttf_cmap_codepoints(str(syn))
            self.assertIsNotNone(cps)
            assert cps is not None
            self.assertEqual(cps, frozenset({ord("A"), ord("B"), ord("C"), ord("Φ"), 0x4E00, 0x4E02}))
            self.assertNotIn(0x4E01, cps)  # glyph_id == 0 excluded

            # 2) Missing and corrupt files return None cleanly (never raise)
            self.assertIsNone(_parse_ttf_cmap_codepoints(str(root / "does_not_exist.ttf")))
            corrupt = root / "corrupt.ttf"
            corrupt.write_bytes(b"NOT_A_FONT_HEADER")
            self.assertIsNone(_parse_ttf_cmap_codepoints(str(corrupt)))

        # 3) _TRAD_TO_SIMP_MAP hygiene: all trad != simp and all Simplified targets GB2312-encodable
        self.assertGreaterEqual(len(_TRAD_TO_SIMP_MAP), 500)
        for trad, simp in _TRAD_TO_SIMP_MAP.items():
            self.assertNotEqual(trad, simp)
            self.assertEqual(len(trad), 1)
            self.assertEqual(len(simp), 1)
            simp.encode("gb2312")  # raises UnicodeEncodeError if invalid

        # 4) Real HYSWLongFangSong.ttf verification when installed on Windows
        win_font = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "hyswlongfangsong.ttf")
        if os.path.isfile(win_font):
            _load_sw_drawing_font_codepoints.cache_clear()
            real_cps = _load_sw_drawing_font_codepoints()
            self.assertIsNotNone(real_cps)
            assert real_cps is not None
            for ch in "Φ±×°：，。、（）<MOD-DIAM>侧轴调质渗齿轮铣镗铰":
                self.assertIn(ord(ch), real_cps, f"Expected {ch!r} in HYSWLongFangSong.ttf")
            self.assertNotIn(ord("Ø"), real_cps)
            for ch in "側軸連鉆調質滲強絲標為週線擋襯桿撐壓夾塊頭齒輪盤銷導墊圓徑寬長數圖號備註機構車鐵鋼銅鋁鑄鍛熱處銑鏜鉸衝擊離搖雙單對邊進過與無應須計設審製廠業實體點區組裝運轉動傳開關門蓋條規範驗檢試產":
                self.assertNotIn(ord(ch), real_cps, f"Did not expect missing Trad char {ch!r} in font")
            for simp in _TRAD_TO_SIMP_MAP.values():
                self.assertIn(ord(simp), real_cps, f"Simplified target {simp!r} missing from font")

    def test_sanitize_roughness_and_gb2312_fallback(self):
        import bp2sw.sw_engine as sw_mod
        from bp2sw.sw_engine import normalize_roughness_to_gb, sanitize_sw_note_text

        # Diameter symbols -> Φ, <MOD-DIAM> untouched, Trad -> Simp, unsupported glyphs dropped
        self.assertEqual(sanitize_sw_note_text("<MOD-DIAM>25H7"), "<MOD-DIAM>25H7")
        self.assertEqual(sanitize_sw_note_text("Ø12 ⌀14 ∅16"), "Φ12 Φ14 Φ16")
        self.assertEqual(
            sanitize_sw_note_text("側滑板連接軸 / 調質 / 滲碳後淬火 / 齒輪 / 銑鏜鉸"),
            "侧滑板连接轴 / 调质 / 渗碳后淬火 / 齿轮 / 铣镗铰",
        )
        # Rare / unmapped glyphs dropped cleanly without raising
        self.assertEqual(sanitize_sw_note_text("轴🚀\U00020000ß件"), "轴件")

        # normalize_roughness_to_gb shares Ø->Φ, Trad->Simp, and cmap guard
        self.assertEqual(normalize_roughness_to_gb("▽▽▽（調質 Ø12🚀）"), "Ra1.6（调质 Φ12）")

        # Fullwidth ASCII fallback when font_cps excludes fullwidth but includes ASCII
        tiny_cps = frozenset({ord("A"), ord("1"), ord("Φ")})
        with patch.object(sw_mod, "_load_sw_drawing_font_codepoints", return_value=tiny_cps):
            self.assertEqual(sanitize_sw_note_text("Ａ１Ø🚀"), "A1Φ")

        # GB2312 fallback when font file absent (_load_sw_drawing_font_codepoints -> None)
        with patch.object(sw_mod, "_load_sw_drawing_font_codepoints", return_value=None):
            self.assertEqual(
                sanitize_sw_note_text("側滑板連接軸 <MOD-DIAM> Ø10 🚀\U00020000"),
                "侧滑板连接轴 <MOD-DIAM> Φ10 ",
            )

    def test_add_note_sanitizes_and_build_part_sanitizes_props_and_blank_dno(self):
        import bp2sw.sw_engine as sw_mod

        eng = sw_mod.SolidWorksEngine(AppConfig(), manage_com=False)
        drw = MagicMock()
        eng._add_note(drw, "側滑板連接軸 Ø25", 50.0, 60.0)
        drw.InsertNote.assert_called_once_with("侧滑板连接轴 Φ25")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_prt = root / "part.prtdot"
            tpl_prt.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                part_template=str(tpl_prt),
                export_sldprt=True,
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
            )
            eng2 = sw_mod.SolidWorksEngine(cfg, manage_com=False)

            def _run_build(spec_obj, preview_tag=""):
                p_doc = MagicMock()
                p_doc.GetTitle = lambda: "Part1"
                mp = MagicMock()
                mp.Mass = 1.5
                p_doc.Extension.CreateMassProperty2 = lambda: mp
                cpm = MagicMock()
                p_doc.Extension.CustomPropertyManager.return_value = cpm
                p_doc.FirstFeature = lambda: None
                p_doc.GetModelViewNames = lambda: ["*前视", "*左视", "*右视", "*上视", "*等轴测"]
                p_doc.GetPartBox.return_value = (0.0, 0.0, 0.0, 0.1, 0.05, 0.02)
                sw_mock = MagicMock()
                sw_mock.RevisionNumber = "34.0.0"
                sw_mock.NewDocument.return_value = p_doc
                eng2.sw = sw_mock
                with patch.object(sw_mod.win32com.client, "VARIANT", return_value=None), \
                     patch.object(eng2, "_build_plate"), \
                     patch.object(eng2, "_save_doc_silent", return_value=True), \
                     patch.object(eng2, "_hide_reference_planes"), \
                     patch.object(eng2, "_export_preview_png", return_value=""):
                    out = eng2.build_part_and_drawing(spec_obj, preview_tag=preview_tag)
                props = {c.args[0]: c.args[2] for c in cpm.Add3.call_args_list}
                return out, props

            # 1) Traditional Chinese in part_name / drawing_number / material / machine_model
            trad_spec = BlueprintSpec(
                drawing_number="圖-01",
                part_name="側滑板連接軸",
                material="鑄鐵",
                machine_model="機型A",
                category="plate_with_holes",
                plate=PlateSpec(length_mm=100, width_mm=50, thickness_mm=10),
            )
            out1, props1 = _run_build(trad_spec)
            self.assertEqual(Path(out1.part_path).name, "图-01_侧滑板连接轴.SLDPRT")
            self.assertEqual(props1["代号"], "图-01")
            self.assertEqual(props1["名称"], "侧滑板连接轴")
            self.assertEqual(props1["材料"], "铸铁")
            self.assertEqual(props1["零件号"], "机型A")

            # 2) Blank drawing_number -> no leading underscore in base_name & preview_tag fallback for 代号
            blank_spec = BlueprintSpec(
                drawing_number="",
                part_name="支架",
                material="45",
                category="plate_with_holes",
                plate=PlateSpec(length_mm=100, width_mm=50, thickness_mm=10),
            )
            out2, props2 = _run_build(blank_spec, preview_tag="60012A")
            self.assertEqual(Path(out2.part_path).name, "支架.SLDPRT")
            self.assertFalse(Path(out2.part_path).name.startswith("_"))
            self.assertEqual(props2["代号"], "60012A")

    def test_ai_prompts_instruct_traditional_to_simplified_chinese(self):
        from PIL import Image
        from bp2sw.gemini_agent import BLUEPRINT_SYSTEM_PROMPT

        self.assertIn("繁体中文", BLUEPRINT_SYSTEM_PROMPT)
        self.assertIn("简体中文", BLUEPRINT_SYSTEM_PROMPT)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "bp.png"
            Image.new("RGB", (200, 200), (255, 255, 255)).save(img)
            agy = AntigravityCLIAgent(AppConfig(output_dir=str(root / "out")))
            captured = []
            spec = BlueprintSpec(drawing_number="T1", part_name="轴", material="45", category="custom_script")

            def fake_run(prompt, *_a, **_kw):
                captured.append(prompt)
                return spec.model_dump()

            with patch.object(agy, "_prepare_tmp_part_crop", return_value=None), \
                 patch.object(agy, "_run_agy", side_effect=fake_run):
                agy.analyze_blueprint(str(img), auto_retry_upright=False)

            self.assertEqual(len(captured), 1)
            self.assertIn("繁体中文", captured[0])
            self.assertIn("简体中文", captured[0])


class TestFix2BlankDrawingNumberFallback(unittest.TestCase):
    """Fix 2: Auto-fallback blank drawing_number from filename in workers and headless runner."""

    def test_workers_analyze_runnable_fills_blank_drawing_number_initial_and_self_check(self):
        from bp2sw.workers import GeminiAnalyzeRunnable

        task = TaskRecord(
            task_id="t_dno_1",
            drawing_number="",
            part_name="",
            source_path=r"C:\blueprints\60012A.wmf",
            image_path=r"C:\blueprints\60012A.png",
        )
        cfg = AppConfig(ai_engine="gemini_api", auto_spec_self_check_retries=1)
        runnable = GeminiAnalyzeRunnable(cfg, task, bom_hint={})

        seen_hints = []
        # Initial spec has blank drawing_number & low confidence (triggers Stage-1 self-check);
        # Self-check candidate ALSO returns blank drawing_number with higher confidence!
        spec_initial = BlueprintSpec(
            drawing_number="",
            part_name="支架",
            material="45",
            category="plate_with_holes",
            confidence=0.45,
            plate=PlateSpec(length_mm=100, width_mm=50, thickness_mm=10),
        )
        spec_cand = BlueprintSpec(
            drawing_number="",
            part_name="支架",
            material="45",
            category="plate_with_holes",
            confidence=0.95,
            plate=PlateSpec(length_mm=100, width_mm=50, thickness_mm=10),
        )

        class _FakeAgent:
            def __init__(self):
                self.calls = 0

            def analyze_blueprint(self, _img, **kw):
                self.calls += 1
                seen_hints.append(dict(kw.get("bom_hint") or {}))
                return (spec_initial if self.calls == 1 else spec_cand), 0

        finished_payloads = []
        runnable.signals.finished.connect(lambda *args: finished_payloads.append(args))

        with patch("bp2sw.workers._make_agent", return_value=_FakeAgent()):
            runnable.run()

        self.assertEqual(len(seen_hints), 2)
        self.assertEqual(seen_hints[0].get("drawing_number"), "60012A")
        self.assertEqual(seen_hints[1].get("drawing_number"), "60012A")
        self.assertEqual(len(finished_payloads), 1)
        parsed = BlueprintSpec.model_validate_json(finished_payloads[0][1])
        self.assertEqual(parsed.drawing_number, "60012A")

    def test_headless_runner_fills_blank_drawing_number_across_stages_and_persist_stem(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest, _persist_spec_json
        from bp2sw.schemas import QAIssue
        from bp2sw.sw_engine import BuildOutput

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) _persist_spec_json: no leading underscore when drawing_number blank; fallback to task_id when both blank
            p_no_dno = Path(
                _persist_spec_json(
                    BlueprintSpec(drawing_number="", part_name="支架", material="45", category="custom_script"),
                    str(root / "out_stem"),
                    "task_99",
                )
            )
            self.assertEqual(p_no_dno.name, "支架_spec.json")
            p_both_blank = Path(
                _persist_spec_json(
                    BlueprintSpec(drawing_number="", part_name="", material="45", category="custom_script"),
                    str(root / "out_stem"),
                    "task_99",
                )
            )
            self.assertEqual(p_both_blank.name, "task_99_spec.json")

            # 2) Full pipeline: blank drawing_number filled from filename (30031.png) across initial, Stage-1, Stage-3 QA
            src_img = root / "30031.png"
            src_img.write_bytes(b"\x89PNG\r\n\x1a\n")
            prev_drw = root / "prev_drw.png"
            prev_drw.write_bytes(b"\x89PNG\r\n\x1a\n")

            seen_hints = []
            built_dnos = []

            class _FakeAgent:
                def __init__(self):
                    self.an_calls = 0
                    self.qa_calls = 0

                def analyze_blueprint(self, _img, **kw):
                    self.an_calls += 1
                    seen_hints.append(dict(kw.get("bom_hint") or {}))
                    conf = 0.45 if self.an_calls == 1 else 0.95
                    return (
                        BlueprintSpec(
                            drawing_number="",
                            part_name="挡块",
                            material="45",
                            category="plate_with_holes",
                            confidence=conf,
                            plate=PlateSpec(length_mm=80, width_mm=40, thickness_mm=10),
                        ),
                        0,
                    )

                def qa_compare_drawing(self, **_kw):
                    self.qa_calls += 1
                    if self.qa_calls == 1:
                        return QAReport(
                            passed=False,
                            score=65,
                            summary="3D模型缺少通孔",
                            issues=[QAIssue(severity="critical", description="3D模型缺少通孔", suggested_fix="补孔")],
                        )
                    return QAReport(passed=True, score=94, summary="一致", issues=[])

            class _FakeEngine:
                connected_version = "34.0.0"

                def connect(self):
                    return True, "ok"

                def build_part_and_drawing(self, spec_obj, **_kw):
                    built_dnos.append(spec_obj.drawing_number)
                    return BuildOutput(
                        part_path=str(root / "p.SLDPRT"),
                        drawing_path=str(root / "p.SLDDRW"),
                        pdf_path=str(root / "p.pdf"),
                        preview_3d_path="",
                        preview_drw_path=str(prev_drw),
                        calculated_mass_kg=0.25,
                        features=[],
                        log_lines=[],
                    )

                def shutdown(self):
                    pass

            cfg = AppConfig(
                output_dir=str(root / "out_pipe"),
                auto_spec_self_check_retries=1,
                auto_qa_repair_rounds=1,
            )
            runner = HeadlessCADRunner(
                base_cfg=cfg,
                engine_factory=lambda _c: _FakeEngine(),
                agent_factory=lambda _c: _FakeAgent(),
            )
            req = HeadlessJobRequest(
                mode="full_pipeline",
                input_files=[str(src_img)],
                run_qa=True,
                spec_self_check_retries=1,
                qa_repair_rounds=1,
            )
            resp = runner.run_job(req)
            self.assertEqual(resp.status, "ok")
            self.assertEqual(len(seen_hints), 3)  # initial + Stage-1 self-check + Stage-3 QA repair
            self.assertTrue(all(h.get("drawing_number") == "30031" for h in seen_hints))
            self.assertEqual(built_dnos, ["30031", "30031"])
            self.assertEqual(resp.results[0].drawing_number, "30031")
            persisted = BlueprintSpec.model_validate_json(
                Path(resp.results[0].artifacts.spec_json).read_text(encoding="utf-8")
            )
            self.assertEqual(persisted.drawing_number, "30031")


class TestFix3DynamicTechNotesAndMinorCleanups(unittest.TestCase):
    """Fix 3: Dynamic zero-overlap 技术要求 placement on Landscape A4 + end_bolt_holes zero-depth guard."""

    def test_get_view_outline_mm_safety(self):
        from bp2sw.sw_engine import SolidWorksEngine

        self.assertIsNone(SolidWorksEngine._get_view_outline_mm(None))
        self.assertIsNone(SolidWorksEngine._get_view_outline_mm(MagicMock()))

        bad_cases = [
            (0.1, 0.2),
            (True, False, 0.2, 0.3),
            (float("nan"), 0.1, 0.2, 0.3),
            (0.1, 0.1, 0.1, 0.2),  # zero width
            (0.2, 0.2, 0.1, 0.3),  # inverted
            "not-a-seq",
        ]
        for bad in bad_cases:
            v = MagicMock()
            v.GetOutline = lambda val=bad: val
            self.assertIsNone(SolidWorksEngine._get_view_outline_mm(v), f"Expected None for {bad!r}")

        v_err = MagicMock()
        v_err.GetOutline.side_effect = RuntimeError("COM err")
        self.assertIsNone(SolidWorksEngine._get_view_outline_mm(v_err))

        v_ok = MagicMock()
        v_ok.GetOutline = lambda: (0.04, 0.08, 0.11, 0.16)
        self.assertEqual(SolidWorksEngine._get_view_outline_mm(v_ok), (40.0, 80.0, 110.0, 160.0))

    def test_non_revolved_custom_script_dynamic_tech_notes_zero_overlap(self):
        from types import SimpleNamespace
        from bp2sw.sw_engine import SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_a4 = root / "a4.drwdot"
            tpl_a4.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                drawing_a4_template=str(tpl_a4),
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
            )
            eng = SolidWorksEngine(cfg, manage_com=False)

            def _run_case(v_right_outline, v_top_outline, tech_notes):
                drw = MagicMock()
                drw.GetTitle = lambda: "DrwDyn"
                sheet = SimpleNamespace(
                    GetProperties2=lambda: [0, 0, 0, 0, 0, 0.297, 0.210],
                    SetScale=MagicMock(),
                )
                drw.GetCurrentSheet = lambda: sheet
                v_front = MagicMock(Name="V_FRONT")
                v_front.GetOutline = lambda: (0.040, 0.130, 0.115, 0.185)
                v_right = MagicMock(Name="V_RIGHT")
                v_right.GetOutline = lambda: v_right_outline
                v_top = MagicMock(Name="V_TOP")
                v_top.GetOutline = lambda: v_top_outline
                v_iso = MagicMock(Name="V_ISO")
                drw.CreateDrawViewFromModelView3.side_effect = [v_front, v_iso]
                drw.CreateUnfoldedViewAt3.side_effect = [v_right, v_top]
                sw = MagicMock()
                sw.NewDocument.return_value = drw
                eng.sw = sw

                spec = BlueprintSpec(
                    drawing_number="CS-DYN",
                    part_name="异形座",
                    material="45",
                    technical_notes=tech_notes,
                    recommended_sheet_size="A4",
                    category="custom_script",
                )
                vn = {
                    "front": "*前视", "left": "*左视", "right": "*右视", "top": "*上视", "iso": "*等轴测",
                    "_has_revolve": False,
                    "_bbox_mm": (100.0, 60.0, 30.0),
                    "_bbox_raw_mm": (0.0, 0.0, 0.0, 100.0, 60.0, 30.0),
                }
                notes = []
                with patch.object(eng, "_m2s", return_value=(0.1, 0.1)), \
                     patch.object(eng, "_add_dim_model", return_value=MagicMock()), \
                     patch.object(eng, "_export_preview_png", return_value=""), \
                     patch.object(eng, "_add_note", side_effect=lambda _d, txt, x, y, *_a, **_kw: notes.append((txt, x, y))):
                    eng._create_gb_drawing("p.SLDPRT", vn, spec, "", "", "", "", [])
                tech = [n for n in notes if n[0].startswith("技术要求")][0]
                return drw, tech

            notes_4 = [
                "1. 调质处理 HRC28-32。",
                "2. 未注倒角 C1，锐边倒钝。",
                "3. 未注公差按 GB/T 1804-m。",
            ]

            # Case 1: v_right leaves ample clearance above title block (ymin=122mm -> 122-16=106 >= 66+block_h)
            drw1, (txt1, x1, y1) = _run_case((0.150, 0.122, 0.210, 0.185), (0.045, 0.072, 0.105, 0.115), notes_4)
            # Landscape A4 lifted view positions verified: v_front (0.26, 0.75), v_right (0.60, 0.75), v_top (0.26, 0.44)
            vf_args = drw1.CreateDrawViewFromModelView3.call_args_list[0].args
            self.assertAlmostEqual(vf_args[2] * 1000.0, 297.0 * 0.26, places=2)
            self.assertAlmostEqual(vf_args[3] * 1000.0, 210.0 * 0.75, places=2)
            vt_args = drw1.CreateUnfoldedViewAt3.call_args_list[1].args
            self.assertAlmostEqual(vt_args[0] * 1000.0, 297.0 * 0.26, places=2)
            self.assertAlmostEqual(vt_args[1] * 1000.0, 210.0 * 0.44, places=2)

            block_h1 = len(txt1.splitlines()) * (3.1 * 1.55) + 4.0
            self.assertAlmostEqual(x1, 126.0)
            self.assertLessEqual(y1, 122.0 - 16.0 + 1e-6)
            self.assertLessEqual(y1, 108.0 + 1e-6)
            self.assertGreaterEqual(y1 - block_h1, 66.0 - 1e-6)

            # Case 2: v_right extends low (ymin=88mm -> 88-16=72 < 66+block_h) -> moves to bottom-left (x=30, max_cols=22)
            _drw2, (txt2, x2, y2) = _run_case((0.150, 0.088, 0.210, 0.185), (0.045, 0.072, 0.105, 0.115), notes_4)
            block_h2 = len(txt2.splitlines()) * (3.1 * 1.55) + 4.0
            self.assertAlmostEqual(x2, 30.0)
            self.assertLessEqual(y2, 72.0 - 10.0 + 1e-6)
            self.assertGreaterEqual(y2 - block_h2, 12.0 - 1e-6)

            # Case 3: Both v_right and v_top extend low with long 10-line notes -> caps lines cleanly without overlap
            long_notes = [f"{i}. 第{i}条较长机械加工工艺与检验技术要求说明内容。" for i in range(1, 10)]
            _drw3, (txt3, x3, y3) = _run_case((0.150, 0.088, 0.210, 0.185), (0.045, 0.048, 0.105, 0.115), long_notes)
            # above_tb_avail = (88-16)-66 = 6mm vs bot_left_avail = (48-10)-12 = 26mm -> bottom-left chosen & capped!
            block_h3 = len(txt3.splitlines()) * (3.1 * 1.55) + 4.0
            self.assertAlmostEqual(x3, 30.0)
            self.assertLessEqual(y3, 48.0 - 10.0 + 1e-6)
            self.assertGreaterEqual(y3 - block_h3, 12.0 - 1e-6)

    def test_end_bolt_holes_non_positive_depth_skipped_in_drawing_note(self):
        from types import SimpleNamespace
        from bp2sw.schemas import ShaftEndHolePatternSpec, ShaftOrBoltSpec, ShaftStepSpec
        from bp2sw.sw_engine import SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_a4 = root / "a4.drwdot"
            tpl_a4.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(root / "out"),
                drawing_a4_template=str(tpl_a4),
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
            )
            eng = SolidWorksEngine(cfg, manage_com=False)
            drw = MagicMock()
            drw.GetTitle = lambda: "DrwEH"
            sheet = SimpleNamespace(
                GetProperties2=lambda: [0, 0, 0, 0, 0, 0.297, 0.210],
                SetScale=MagicMock(),
            )
            drw.GetCurrentSheet = lambda: sheet
            v_front = MagicMock(Name="V_FRONT")
            v_front.Position = (0.125, 0.155)
            v_right = MagicMock(Name="V_RIGHT")
            v_iso = MagicMock(Name="V_ISO")
            drw.CreateDrawViewFromModelView3.side_effect = [v_front, v_iso]
            drw.CreateUnfoldedViewAt3.return_value = v_right
            sw = MagicMock()
            sw.NewDocument.return_value = drw
            eng.sw = sw

            shaft_spec = BlueprintSpec(
                drawing_number="EH-01",
                part_name="端孔轴",
                material="45",
                recommended_sheet_size="A4",
                category="shaft_or_bolt",
                shaft_or_bolt=ShaftOrBoltSpec(
                    total_length_mm=100.0,
                    steps=[ShaftStepSpec(length_mm=100.0, diameter_mm=40.0)],
                    end_bolt_holes=[
                        ShaftEndHolePatternSpec(end="right", pcd_mm=24.0, count=4, diameter_mm=6.0, depth_mm=0.0),
                        ShaftEndHolePatternSpec(end="left", pcd_mm=0.0, count=1, diameter_mm=8.0, depth_mm=18.0),
                    ],
                ),
            )
            vn = {"front": "*前视", "left": "*左视", "right": "*右视", "top": "*上视", "iso": "*等轴测"}
            notes = []
            with patch.object(eng, "_m2s", return_value=(0.15, 0.15)), \
                 patch.object(eng, "_add_dim_model", return_value=MagicMock()), \
                 patch.object(eng, "_add_centermark"), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, *_a, **_kw: notes.append(txt)):
                eng._create_gb_drawing("p.SLDPRT", vn, shaft_spec, "", "", "", "", [])
            all_notes = "\n".join(notes)
            self.assertNotIn("右端:", all_notes)
            self.assertIn("左端: 1×Φ8 深18", all_notes)


class TestWorkspaceUxUpgrade(unittest.TestCase):
    """Comprehensive tests for Workspace Wizard, Project Explorer Panel, Banner, and Storage UX."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _make_fake_sw_cls(self):
        from PySide6.QtCore import QObject, Signal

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

            def enqueue_check_connection(self):
                return True

            def clear_pending_builds(self):
                return 0

            def is_busy_with_builds(self):
                return False

            def active_build_task_id(self):
                return None

        return _FakeSW

    def _sample_spec(self, dno: str = "UX-01", part_name: str = "端盖") -> BlueprintSpec:
        return BlueprintSpec(
            drawing_number=dno,
            part_name=part_name,
            material="Q235-A",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=100.0, width_mm=60.0, thickness_mm=8.0),
        )

    def _write_png(self, path: Path, color: tuple = (220, 220, 220)) -> Path:
        from PIL import Image

        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (48, 32), color).save(str(path), format="PNG")
        return path

    def test_config_workspace_fields_normalization_and_record_recent_package(self):
        import ast
        import bp2sw.config as cfg_mod

        # Headless invariant: zero PySide6/shiboken6 imports in bp2sw/config.py
        cfg_src = (PROJECT_ROOT / "bp2sw" / "config.py").read_text(encoding="utf-8")
        tree = ast.parse(cfg_src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith(("PySide6", "shiboken6")))
            elif isinstance(node, ast.ImportFrom):
                self.assertFalse((node.module or "").startswith(("PySide6", "shiboken6")))

        # Defaults & invalid field normalization
        default_cfg = AppConfig()
        self.assertTrue(default_cfg.show_startup_wizard)
        self.assertTrue(default_cfg.show_project_panel)
        self.assertEqual(default_cfg.recent_packages, [])

        bad_cfg = AppConfig(
            show_startup_wizard=0,  # type: ignore[arg-type]
            show_project_panel="",  # type: ignore[arg-type]
            recent_packages="not-a-list",  # type: ignore[arg-type]
        )
        self.assertIs(bad_cfg.show_startup_wizard, False)
        self.assertIs(bad_cfg.show_project_panel, False)
        self.assertEqual(bad_cfg.recent_packages, [])

        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "Alpha.bp2sw"
            p_more = [Path(td) / f"Pkg_{i}.bp2sw" for i in range(10)]
            mixed = [
                None,
                123,
                "   ",
                f"  {p1}  ",
                str(p1).upper(),  # Windows case-insensitive duplicate
                Path(p_more[0]),
                *[str(p) for p in p_more[1:]],
            ]
            norm_cfg = AppConfig(recent_packages=mixed)  # type: ignore[arg-type]
            self.assertEqual(len(norm_cfg.recent_packages), 8)
            self.assertEqual(norm_cfg.recent_packages[0], str(p1.resolve()))
            self.assertEqual(norm_cfg.recent_packages[1], str(p_more[0].resolve()))

            # record_recent_package ignores blank strings
            before = list(norm_cfg.recent_packages)
            norm_cfg.record_recent_package("   ")
            self.assertEqual(norm_cfg.recent_packages, before)

            # Moving an existing item (case-variant) to the top deduplicates and caps
            norm_cfg.record_recent_package(str(p_more[2]).lower(), max_items=4)
            self.assertEqual(len(norm_cfg.recent_packages), 4)
            self.assertEqual(
                os.path.normcase(norm_cfg.recent_packages[0]),
                os.path.normcase(str(p_more[2].resolve())),
            )
            norm_keys = [os.path.normcase(cfg_mod.canonicalize_path(x)) for x in norm_cfg.recent_packages]
            self.assertEqual(len(norm_keys), len(set(norm_keys)))

            # max_items <= 0 clamps to 1
            norm_cfg.record_recent_package(p_more[9], max_items=0)
            self.assertEqual(len(norm_cfg.recent_packages), 1)
            self.assertEqual(norm_cfg.recent_packages[0], str(p_more[9].resolve()))

            # Persistence & backward-compatible load
            cfg_file = Path(td) / "ux_cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_file):
                norm_cfg.show_startup_wizard = False
                norm_cfg.show_project_panel = False
                norm_cfg.save()
                reloaded = AppConfig.load()
                self.assertFalse(reloaded.show_startup_wizard)
                self.assertFalse(reloaded.show_project_panel)
                self.assertEqual(reloaded.recent_packages, norm_cfg.recent_packages)

                cfg_file.write_text(json.dumps({"ai_engine": "antigravity_cli"}), encoding="utf-8")
                legacy = AppConfig.load()
                self.assertTrue(legacy.show_startup_wizard)
                self.assertTrue(legacy.show_project_panel)
                self.assertEqual(legacy.recent_packages, [])

    def test_new_icons_styles_and_wcag_aa_contrast(self):
        from bp2sw.gui.icons import ICONS, make_icon
        from bp2sw.gui.styles import THEME_ORDER, THEMES, get_theme_qss

        for icon_name in ("sidebar", "compass", "package", "clock", "folder-open"):
            self.assertIn(icon_name, ICONS)
            ico = make_icon(icon_name, "#cbd5e1", disabled_color="#64748b", size=16)
            self.assertFalse(ico.isNull(), f"Icon {icon_name!r} failed to render")

        def _linear(ch: int) -> float:
            s = ch / 255.0
            return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

        def _lum(hx: str) -> float:
            c = hx.lstrip("#")
            return 0.2126 * _linear(int(c[0:2], 16)) + 0.7152 * _linear(int(c[2:4], 16)) + 0.0722 * _linear(int(c[4:6], 16))

        def _contrast(fg: str, bg: str) -> float:
            hi, lo = sorted((_lum(fg), _lum(bg)), reverse=True)
            return (hi + 0.05) / (lo + 0.05)

        required_selectors = (
            'QFrame#workspaceBanner[mode="package"]',
            'QFrame#workspaceBanner[mode="folder"]',
            'QLabel#modePill[mode="package"]',
            'QLabel#modePill[mode="folder"]',
            "QFrame#projectCard",
            "QTreeWidget#projectTree",
            "QFrame#wizardCard",
            "QFrame#wizardCardPrimary",
            "QLabel#storageHintLabel",
        )
        for tid in THEME_ORDER:
            qss = get_theme_qss(tid)
            for sel in required_selectors:
                self.assertIn(sel, qss, f"Missing selector {sel!r} in theme {tid}")
            p = THEMES[tid]
            for label, fg, bg in (
                ("banner_pkg", p.badge_ok_fg, p.badge_ok_bg),
                ("banner_folder_title", p.text, p.surface_alt_bg),
                ("banner_folder_desc", p.text_secondary, p.surface_alt_bg),
                ("pill_pkg", "#ffffff", p.success),
                ("pill_folder", p.badge_warn_fg, p.badge_warn_bg),
                ("card_title", p.text, p.surface_bg),
                ("card_hint", p.text_muted, p.surface_bg),
                ("wizard_strip", p.banner_fg, p.banner_bg),
            ):
                self.assertGreaterEqual(_contrast(fg, bg), 4.5, f"{tid} {label} failed WCAG AA")

    def test_workspace_wizard_dialog_actions_recent_filtering_and_themes(self):
        from PySide6.QtCore import Qt
        from bp2sw.gui.styles import THEME_ORDER, get_theme_palette
        from bp2sw.gui.workspace_wizard import WorkspaceWizardDialog
        from bp2sw.project_store import EquipmentProjectPackage

        with tempfile.TemporaryDirectory() as td:
            pkg1_root = Path(td) / "EquipOne.bp2sw"
            pkg2_root = Path(td) / "EquipTwo.bp2sw"
            missing_pkg = Path(td) / "Deleted.bp2sw"
            not_a_pkg = Path(td) / "PlainDir"
            not_a_pkg.mkdir()
            with EquipmentProjectPackage(pkg1_root, create_if_missing=True, decorate=False):
                pass
            with EquipmentProjectPackage(pkg2_root, create_if_missing=True, decorate=False):
                pass

            # Empty session + empty recent packages
            dlg_empty = WorkspaceWizardDialog(
                active_package_path="",
                active_task_count=0,
                recent_packages=[str(missing_pkg), str(not_a_pkg)],
                show_on_startup=False,
                standalone_output_dir=str(Path(td) / "standalone"),
            )
            try:
                self.assertTrue(dlg_empty.session_strip.isHidden())
                self.assertFalse(dlg_empty.show_on_startup())
                self.assertEqual(dlg_empty.list_recent.count(), 1)
                self.assertEqual(dlg_empty.list_recent.item(0).text(), "暂无最近打开的项目包")
                self.assertEqual(dlg_empty.list_recent.item(0).flags(), Qt.ItemFlag.NoItemFlags)
                self.assertFalse(dlg_empty.btn_open_recent.isEnabled())
                self.assertFalse(dlg_empty.lbl_standalone_output.isHidden())
                dlg_empty.chk_show_startup.setChecked(True)
                self.assertTrue(dlg_empty.show_on_startup())
                dlg_empty.btn_close.click()
                self.assertEqual(dlg_empty.selected_action, "")
            finally:
                dlg_empty.close()
                dlg_empty.deleteLater()

            # Button action dispatch checks
            action_buttons = (
                ("btn_continue", "continue"),
                ("btn_new_pkg_import", "new_package_import"),
                ("btn_new_pkg_empty", "new_package_empty"),
                ("btn_open_pkg", "open_package"),
                ("btn_temp_folder", "temp_import_folder"),
                ("btn_temp_files", "temp_import_files"),
                ("btn_temp_enter", "temp_enter"),
            )
            for idx, (btn_attr, expected_action) in enumerate(action_buttons):
                tid = THEME_ORDER[idx % len(THEME_ORDER)]
                dlg = WorkspaceWizardDialog(
                    active_package_path=str(pkg1_root),
                    active_task_count=3,
                    recent_packages=[str(pkg1_root), str(pkg2_root), str(pkg1_root).upper(), str(missing_pkg)],
                    show_on_startup=True,
                    palette=get_theme_palette(tid),
                )
                try:
                    self.assertFalse(dlg.session_strip.isHidden())
                    self.assertEqual(dlg.list_recent.count(), 2)
                    getattr(dlg, btn_attr).click()
                    self.assertEqual(dlg.selected_action, expected_action)
                finally:
                    dlg.close()
                    dlg.deleteLater()

            # Recent single-click + button click & double-click
            dlg_recent = WorkspaceWizardDialog(recent_packages=[str(pkg1_root), str(pkg2_root)])
            try:
                self.assertFalse(dlg_recent.btn_open_recent.isEnabled())
                dlg_recent.list_recent.setCurrentRow(1)
                self.app.processEvents()
                self.assertTrue(dlg_recent.btn_open_recent.isEnabled())
                dlg_recent.btn_open_recent.click()
                self.assertEqual(dlg_recent.selected_action, "open_recent")
                self.assertEqual(
                    os.path.normcase(dlg_recent.selected_recent_path),
                    os.path.normcase(str(pkg2_root.resolve())),
                )
            finally:
                dlg_recent.close()
                dlg_recent.deleteLater()

            dlg_dbl = WorkspaceWizardDialog(recent_packages=[str(pkg1_root), str(pkg2_root)])
            try:
                dlg_dbl.list_recent.itemDoubleClicked.emit(dlg_dbl.list_recent.item(0))
                self.assertEqual(dlg_dbl.selected_action, "open_recent")
                self.assertEqual(
                    os.path.normcase(dlg_dbl.selected_recent_path),
                    os.path.normcase(str(pkg1_root.resolve())),
                )
            finally:
                dlg_dbl.close()
                dlg_dbl.deleteLater()

    def test_project_explorer_panel_sections_signals_fallback_and_themes(self):
        from PySide6.QtCore import Qt
        from bp2sw.gui.project_panel import ProjectExplorerPanel
        from bp2sw.gui.styles import THEME_ORDER, get_theme_palette
        from bp2sw.project_store import EquipmentProjectPackage

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dir_a = root / "FolderA"
            dir_b = root / "FolderB"
            img_a = self._write_png(dir_a / "A-01.png")
            img_b = self._write_png(dir_b / "B-01.png")
            part_done = root / "B-01.SLDPRT"
            part_done.write_bytes(b"sw")

            t_todo_ai = TaskRecord(
                task_id="t1",
                drawing_number="A-01",
                image_path=str(img_a),
                source_path=str(img_a),
                analyze_status="待识图",
                sw_status="待建模",
            )
            t_done_sw = TaskRecord(
                task_id="t2",
                drawing_number="B-01",
                image_path=str(img_b),
                source_path=str(img_b),
                spec_json=self._sample_spec("B-01").model_dump_json(),
                analyze_status="完成",
                sw_status="完成",
                part_path=str(part_done),
            )
            t_md5_mod = TaskRecord(
                task_id="t3",
                drawing_number="C-01",
                image_path=str(img_a),
                source_path=str(img_a),
                spec_json=self._sample_spec("C-01").model_dump_json(),
                md5_state="modified",
                analyze_status="待复核(MD5变化)",
                sw_status="待建模",
            )

            panel = ProjectExplorerPanel()
            try:
                filters_emitted = []
                paths_opened = []
                recents_opened = []
                wizard_clicks = []
                pack_clicks = []
                backup_clicks = []
                panel.filter_changed.connect(lambda k, v: filters_emitted.append((k, v)))
                panel.open_path_requested.connect(lambda p, lbl: paths_opened.append((p, lbl)))
                panel.open_recent_package_requested.connect(lambda p: recents_opened.append(p))
                panel.wizard_requested.connect(lambda: wizard_clicks.append(True))
                panel.pack_to_package_requested.connect(lambda: pack_clicks.append(True))
                panel.backup_now_requested.connect(lambda: backup_clicks.append(True))

                # 1) Temp folder mode (no source_group -> grouped by parent folder)
                eff = panel.refresh_state(
                    active_package=None,
                    tasks=[t_todo_ai, t_done_sw, t_md5_mod],
                    recent_packages=[],
                    output_dir=str(root / "out"),
                    active_filter=("all", ""),
                )
                self.assertEqual(eff, ("all", ""))
                self.assertEqual(panel.lbl_mode_pill.text(), "临时/目录模式")
                self.assertEqual(panel.lbl_project_name.text(), "临时工作区")
                self.assertEqual(panel.btn_panel_import.text(), "临时导入")
                self.assertTrue(panel.pkg_footer.isHidden())
                self.assertFalse(panel.temp_footer.isHidden())

                sec_smart = panel.tree.topLevelItem(0)
                smart_texts = [sec_smart.child(i).text(0) for i in range(sec_smart.childCount())]
                self.assertEqual(
                    smart_texts,
                    [
                        "全部图纸 (3)",
                        "待识图 (2)",
                        "待建模 (1)",
                        "已完工 (1)",
                        "MD5 有变动 (1)",
                        "待复核 / 异常 (1)",
                    ],
                )
                sec_groups = panel.tree.topLevelItem(1)
                grp_texts = [sec_groups.child(i).text(0) for i in range(sec_groups.childCount())]
                self.assertEqual(grp_texts, ["FolderA (2)", "FolderB (1)"])
                self.assertEqual(panel.tree.topLevelItemCount(), 2)

                # Selecting a filter emits filter_changed
                panel.tree.setCurrentItem(sec_smart.child(4))
                self.app.processEvents()
                self.assertEqual(filters_emitted[-1], ("status", "md5_modified"))

                # Fallback when filtered folder disappears
                eff_fb = panel.refresh_state(
                    active_package=None,
                    tasks=[t_todo_ai],
                    recent_packages=[],
                    output_dir=str(root / "out"),
                    active_filter=("folder", os.path.normcase(str(dir_b.resolve()))),
                )
                self.assertEqual(eff_fb, ("all", ""))

                # 2) Package mode with source groups, live subdir file counts & recent package
                pkg_active_root = root / "ActiveEq.bp2sw"
                pkg_other_root = root / "OtherEq.bp2sw"
                with EquipmentProjectPackage(pkg_other_root, create_if_missing=True, decorate=False):
                    pass
                with EquipmentProjectPackage(pkg_active_root, create_if_missing=True, decorate=False) as pkg:
                    self._write_png(pkg.sources_dir / "S-01.png")
                    self._write_png(pkg.sources_dir / "sub" / "S-02.png")
                    (pkg.sources_dir / ".hidden_meta").write_text("ignore", encoding="utf-8")
                    (pkg.parts_dir / "P-01.SLDPRT").write_bytes(b"p1")
                    pkg.create_backup(max_backups=5)

                    t_g1 = TaskRecord(task_id="g1", drawing_number="S-01", image_path=str(img_a), source_group="机架")
                    t_g2 = TaskRecord(task_id="g2", drawing_number="S-02", image_path=str(img_b), source_group="")

                    eff_pkg = panel.refresh_state(
                        active_package=pkg,
                        tasks=[t_g1, t_g2],
                        recent_packages=[str(pkg_active_root), str(pkg_other_root)],
                        output_dir=str(pkg.root),
                        active_filter=("group", "机架"),
                    )
                    self.assertEqual(eff_pkg, ("group", "机架"))
                    self.assertEqual(panel.lbl_mode_pill.text(), "项目包模式")
                    self.assertEqual(panel.lbl_project_name.text(), "ActiveEq.bp2sw")
                    self.assertEqual(panel.btn_panel_import.text(), "归档导入")
                    self.assertFalse(panel.pkg_footer.isHidden())
                    self.assertTrue(panel.temp_footer.isHidden())

                    # 4 top sections: smart, groups, pkg_dirs, recent
                    self.assertEqual(panel.tree.topLevelItemCount(), 4)
                    sec_g = panel.tree.topLevelItem(1)
                    self.assertEqual(
                        [sec_g.child(i).text(0) for i in range(sec_g.childCount())],
                        ["机架 (1)", "未分组原图 (1)"],
                    )
                    sec_dirs = panel.tree.topLevelItem(2)
                    dir_texts = [sec_dirs.child(i).text(0) for i in range(sec_dirs.childCount())]
                    self.assertIn("00_原始图纸_Sources (2)", dir_texts)
                    self.assertIn("01_零件_Parts (1)", dir_texts)
                    self.assertTrue(any("数据库备份 (.bp2sw_backups · 1)" == x for x in dir_texts))

                    sec_rec = panel.tree.topLevelItem(3)
                    self.assertEqual(sec_rec.childCount(), 1)
                    self.assertEqual(sec_rec.child(0).text(0), "OtherEq.bp2sw")

                    # Double-click dir & recent items
                    panel.tree.itemDoubleClicked.emit(sec_dirs.child(0), 0)
                    self.assertEqual(paths_opened[-1][1], "00_原始图纸_Sources")
                    panel.tree.itemDoubleClicked.emit(sec_rec.child(0), 0)
                    self.assertEqual(
                        os.path.normcase(recents_opened[-1]),
                        os.path.normcase(str(pkg_other_root.resolve())),
                    )

                    # Footer & card buttons
                    panel.btn_panel_wizard.click()
                    panel.btn_backup_now.click()
                    panel.btn_open_pkg_dir.click()
                    panel.btn_pack_to_pkg.click()
                    self.assertEqual(len(wizard_clicks), 1)
                    self.assertEqual(len(backup_clicks), 1)
                    self.assertEqual(len(pack_clicks), 1)
                    self.assertEqual(paths_opened[-1][1], "ActiveEq.bp2sw")

                    # Apply all 4 themes cleanly
                    for tid in THEME_ORDER:
                        panel.apply_theme(get_theme_palette(tid))
            finally:
                panel.close()
                panel.deleteLater()

    def test_multi_folder_import_dialog_destination_hint(self):
        from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog

        dlg_no_hint = MultiFolderImportDialog()
        try:
            self.assertTrue(dlg_no_hint.lbl_dest_hint.isHidden())
        finally:
            dlg_no_hint.close()
            dlg_no_hint.deleteLater()

        hint_text = "当前处于【项目包模式：Demo.bp2sw】— 所选图纸将自动复制归档至包内 00_原始图纸_Sources\\。"
        dlg_with_hint = MultiFolderImportDialog(import_destination_hint=hint_text)
        try:
            self.assertFalse(dlg_with_hint.lbl_dest_hint.isHidden())
            self.assertEqual(dlg_with_hint.lbl_dest_hint.text(), hint_text)
            self.assertEqual(dlg_with_hint.lbl_dest_hint.objectName(), "infoBanner")
        finally:
            dlg_with_hint.close()
            dlg_with_hint.deleteLater()

    def test_main_window_ux_banner_panel_filter_storage_and_logs(self):
        from PySide6.QtWidgets import QToolButton
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.gui.styles import THEME_ORDER

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "cfg.json"
            out_dir = root / "standalone_out"
            out_dir.mkdir()
            src_a = self._write_png(root / "raw_a" / "PA-01.png", (200, 100, 100))
            src_b = self._write_png(root / "raw_b" / "PB-02.png", (100, 200, 100))

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(out_dir), auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    win.resize(1280, 760)
                    win.show()
                    self.app.processEvents()

                    # 4-pane horizontal splitter & toolbar fits 1280px across all 4 themes
                    self.assertEqual(win.h_split.count(), 4)
                    self.assertIs(win.h_split.widget(0), win.project_panel)
                    for tid in THEME_ORDER:
                        win._apply_theme(tid, save=False)
                        self.app.processEvents()
                        self.assertLessEqual(win.main_toolbar.sizeHint().width(), 1280)
                        ext_btn = win.main_toolbar.findChild(QToolButton, "qt_toolbar_ext_button")
                        if ext_btn is not None:
                            self.assertFalse(ext_btn.isVisible())

                    # Initial temp/folder mode checks
                    self.assertIn("[临时/目录模式]", win.windowTitle())
                    self.assertEqual(win.btn_import_menu.text(), "临时导入")
                    self.assertIn("文件夹模式", win.btn_project_mode.text())
                    self.assertEqual(win.workspace_banner.property("mode"), "folder")
                    self.assertEqual(win.lbl_banner_pill.text(), "临时/目录模式")

                    # Toggle project panel persistence via toolbar & menu sync
                    win.btn_toggle_project_panel.click()
                    self.app.processEvents()
                    self.assertTrue(win.project_panel.isHidden())
                    self.assertFalse(win.act_toggle_project_panel.isChecked())
                    self.assertFalse(AppConfig.load().show_project_panel)

                    win.act_toggle_project_panel.trigger()
                    self.app.processEvents()
                    self.assertFalse(win.project_panel.isHidden())
                    self.assertTrue(win.btn_toggle_project_panel.isChecked())
                    self.assertTrue(AppConfig.load().show_project_panel)

                    # Temp import log & external storage display + tooltip
                    win._add_image_paths([str(src_a), str(src_b)], source_groups={str(src_a): "机架", str(src_b): "传动"})
                    self.app.processEvents()
                    self.assertIn("[临时导入]", win.log_box.toPlainText())
                    win.tbl.selectRow(0)
                    self.app.processEvents()
                    self.assertIn("外部原目录引用", win.lbl_summary.text())
                    self.assertIn("存储: 外部原目录（临时模式）", win.tbl.item(0, 1).toolTip())

                    # Panel filter composition with search box
                    win.tasks[1].spec_json = self._sample_spec("PB-02", "传动轮").model_dump_json()
                    win.tasks[1].analyze_status = "完成"
                    win._rebuild_table()
                    self.app.processEvents()

                    win._on_project_panel_filter_changed("status", "todo_ai")
                    self.assertFalse(win.tbl.isRowHidden(0))
                    self.assertTrue(win.tbl.isRowHidden(1))

                    win._on_project_panel_filter_changed("group", "传动")
                    self.assertTrue(win.tbl.isRowHidden(0))
                    self.assertFalse(win.tbl.isRowHidden(1))

                    win.ed_search.setText("NO_SUCH_DRAWING")
                    self.assertTrue(win.tbl.isRowHidden(1))
                    win.ed_search.clear()
                    self.assertFalse(win.tbl.isRowHidden(1))

                    # Verify MultiFolderImportDialog receives mode-specific destination hint
                    captured_hints = []

                    class _CapturingMultiDlg:
                        def __init__(self, *args, **kwargs):
                            captured_hints.append(kwargs.get("import_destination_hint", ""))

                        def exec(self):
                            return 0

                        def deleteLater(self):
                            pass

                    with patch.object(mw_mod, "MultiFolderImportDialog", _CapturingMultiDlg):
                        win._open_multi_folder_import()
                    self.assertIn("临时/目录模式", captured_hints[-1])

                    # Switch to Package Mode (non-interactive programmatic API)
                    pkg_root = root / "LineAlpha.bp2sw"
                    win.create_project_package(pkg_root)
                    self.app.processEvents()
                    self.assertIn("[项目包] LineAlpha.bp2sw", win.windowTitle())
                    self.assertEqual(win.btn_import_menu.text(), "归档导入")
                    self.assertEqual(win.btn_project_mode.text(), "项目包模式: LineAlpha.bp2sw")
                    self.assertEqual(win.workspace_banner.property("mode"), "package")
                    self.assertEqual(win.lbl_banner_pill.text(), "项目包模式")
                    self.assertEqual(win._panel_filter_kind, "all")
                    self.assertEqual(
                        os.path.normcase(win.cfg.recent_packages[0]),
                        os.path.normcase(str(pkg_root.resolve())),
                    )

                    with patch.object(mw_mod, "MultiFolderImportDialog", _CapturingMultiDlg):
                        win._open_multi_folder_import()
                    self.assertIn("项目包模式：LineAlpha.bp2sw", captured_hints[-1])

                    # Import in package mode logs archive copy and displays archived storage info
                    win._add_image_paths([str(src_a)])
                    self.app.processEvents()
                    self.assertIn("[项目包归档]", win.log_box.toPlainText())
                    self.assertIn("已将 1 份原图复制归档至 LineAlpha.bp2sw\\00_原始图纸_Sources\\", win.log_box.toPlainText())
                    win.tbl.selectRow(0)
                    self.app.processEvents()
                    self.assertIn("项目包内已归档", win.lbl_summary.text())
                    self.assertIn("00_原始图纸_Sources/", win.lbl_summary.text())
                    self.assertIn("存储: 项目包内已归档", win.tbl.item(0, 1).toolTip())
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_main_window_drop_bp2sw_wizard_dispatch_prompt_and_offscreen_guard(self):
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDropEvent
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.project_store import EquipmentProjectPackage

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "cfg.json"
            out_dir = root / "out"
            out_dir.mkdir()
            pkg1_root = root / "DropPkg.bp2sw"
            pkg2_root = root / "RecentPkg.bp2sw"
            with EquipmentProjectPackage(pkg1_root, create_if_missing=True, decorate=False):
                pass
            with EquipmentProjectPackage(pkg2_root, create_if_missing=True, decorate=False):
                pass

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(
                    output_dir=str(out_dir),
                    auto_check_updates=False,
                    show_startup_wizard=True,
                    recent_packages=[str(pkg2_root)],
                ).save()
                win = mw_mod.MainWindow()
                try:
                    # 1) Startup offscreen guard
                    self.assertFalse(win._should_auto_show_startup_wizard())
                    with patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}):
                        self.assertTrue(win._should_auto_show_startup_wizard())
                        win.cfg.show_startup_wizard = False
                        self.assertFalse(win._should_auto_show_startup_wizard())
                        win.cfg.show_startup_wizard = True
                        win._closing = True
                        self.assertFalse(win._should_auto_show_startup_wizard())
                        win._closing = False

                    # 2) Drag-and-drop single .bp2sw opens package directly
                    mime = QMimeData()
                    mime.setUrls([QUrl.fromLocalFile(str(pkg1_root))])
                    drop_ev = QDropEvent(
                        QPointF(10.0, 10.0),
                        Qt.DropAction.CopyAction,
                        mime,
                        Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier,
                    )
                    win.dropEvent(drop_ev)
                    self.assertTrue(drop_ev.isAccepted())
                    self.assertIsNotNone(win._active_package)
                    self.assertEqual(win._active_package.root.resolve(), pkg1_root.resolve())

                    # Busy guard blocks .bp2sw drop switch
                    with patch.object(win, "_has_active_or_queued_jobs", return_value=True), \
                         patch.object(mw_mod.QMessageBox, "warning") as mock_warn:
                        mime2 = QMimeData()
                        mime2.setUrls([QUrl.fromLocalFile(str(pkg2_root))])
                        ev2 = QDropEvent(
                            QPointF(10.0, 10.0),
                            Qt.DropAction.CopyAction,
                            mime2,
                            Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier,
                        )
                        win.dropEvent(ev2)
                        mock_warn.assert_called_once()
                    self.assertEqual(win._active_package.root.resolve(), pkg1_root.resolve())

                    # 3) open_workspace_wizard persists show_on_startup even on dismiss and dispatches actions
                    def _run_fake_wizard(action: str, *, recent_path: str = "", show_startup: bool = True):
                        class _FakeWizard:
                            def __init__(self, *args, **kwargs):
                                self.selected_action = action
                                self.selected_recent_path = recent_path
                                self._show = show_startup

                            def exec(self):
                                return 1 if action else 0

                            def show_on_startup(self):
                                return self._show

                            def deleteLater(self):
                                pass

                        with patch.object(mw_mod, "WorkspaceWizardDialog", _FakeWizard):
                            return win.open_workspace_wizard()

                    res_dismiss = _run_fake_wizard("", show_startup=False)
                    self.assertIsNone(res_dismiss)
                    self.assertFalse(win.cfg.show_startup_wizard)
                    self.assertFalse(AppConfig.load().show_startup_wizard)

                    res_recent = _run_fake_wizard("open_recent", recent_path=str(pkg2_root), show_startup=True)
                    self.assertEqual(res_recent, "open_recent")
                    self.assertTrue(win.cfg.show_startup_wizard)
                    self.assertEqual(win._active_package.root.resolve(), pkg2_root.resolve())

                    with patch.object(win, "_import_folder") as mock_imp_folder:
                        res_tmp_folder = _run_fake_wizard("temp_import_folder")
                        self.assertEqual(res_tmp_folder, "temp_import_folder")
                        self.assertIsNone(win._active_package)
                        mock_imp_folder.assert_called_once()

                    with patch.object(win, "_ui_create_project_package", return_value=True) as mock_create, \
                         patch.object(win, "_import_folder") as mock_imp_folder:
                        res_new_imp = _run_fake_wizard("new_package_import")
                        self.assertEqual(res_new_imp, "new_package_import")
                        mock_create.assert_called_once_with(offer_import_prompt=False)
                        mock_imp_folder.assert_called_once()

                    # 4) _ui_create_project_package offers 3-button import prompt when offer_import_prompt=True
                    created_pkg_root = root / "PromptPkg.bp2sw"
                    with patch.object(win, "_prompt_new_package_location", return_value=(created_pkg_root, "PromptPkg")), \
                         patch.object(win, "_import_folder") as mock_imp_folder, \
                         patch.object(mw_mod, "QMessageBox") as mock_mb_cls:
                        fake_box = MagicMock()
                        btn_f = object()
                        btn_s = object()
                        btn_l = object()
                        fake_box.addButton.side_effect = [btn_f, btn_s, btn_l]
                        fake_box.clickedButton.return_value = btn_f
                        mock_mb_cls.return_value = fake_box
                        mock_mb_cls.Icon.Question = mw_mod.QMessageBox.Icon.Question
                        mock_mb_cls.ButtonRole = mw_mod.QMessageBox.ButtonRole
                        ok = win._ui_create_project_package(offer_import_prompt=True)
                        self.assertTrue(ok)
                        self.assertEqual(win._active_package.root.resolve(), created_pkg_root.resolve())
                        mock_imp_folder.assert_called_once()
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_rework_r1_smart_view_row_visibility_syncs_on_refresh_task_row(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "cfg.json"
            out_dir = root / "out"
            out_dir.mkdir()
            img1 = self._write_png(root / "S-01.png")
            img2 = self._write_png(root / "S-02.png")
            part1 = root / "S-01.SLDPRT"
            part1.write_bytes(b"sw-part")

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(out_dir), auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    t1 = TaskRecord(
                        task_id="t1",
                        drawing_number="S-01",
                        image_path=str(img1),
                        source_path=str(img1),
                        analyze_status="待识图",
                        sw_status="待建模",
                    )
                    t2 = TaskRecord(
                        task_id="t2",
                        drawing_number="S-02",
                        image_path=str(img2),
                        source_path=str(img2),
                        spec_json=self._sample_spec("S-02").model_dump_json(),
                        previous_spec_json=self._sample_spec("S-02").model_dump_json(),
                        file_md5="b" * 32,
                        previous_md5="a" * 32,
                        md5_state="modified",
                        analyze_status="待复核(MD5变化)",
                        sw_status="待建模",
                    )
                    win.tasks = [t1, t2]
                    win.task_map = {t.task_id: t for t in win.tasks}
                    win._rebuild_table()

                    # 1) Smart View `todo_sw`: t1 starts hidden; completing AI reveals t1 and increments SW count
                    win._on_project_panel_filter_changed("status", "todo_sw")
                    self.assertTrue(win.tbl.isRowHidden(0))
                    self.assertFalse(win.tbl.isRowHidden(1))
                    self.assertEqual(win.btn_sw_batch.text(), "2. SW建模出图 (1)")

                    t1.spec_json = self._sample_spec("S-01").model_dump_json()
                    t1.analyze_status = "完成"
                    win._refresh_task_row("t1")
                    self.assertFalse(win.tbl.isRowHidden(0))
                    self.assertEqual(win.btn_sw_batch.text(), "2. SW建模出图 (2)")

                    # 2) Smart View `todo_ai`: t1 hidden (complete), t2 visible (modified); accepting t2 hides t2
                    win._on_project_panel_filter_changed("status", "todo_ai")
                    self.assertTrue(win.tbl.isRowHidden(0))
                    self.assertFalse(win.tbl.isRowHidden(1))

                    # Transition t1 back to incomplete -> refresh reveals it immediately
                    t1.analyze_status = "待识图"
                    win._refresh_task_row("t1")
                    self.assertFalse(win.tbl.isRowHidden(0))
                    t1.analyze_status = "完成"
                    win._refresh_task_row("t1")
                    self.assertTrue(win.tbl.isRowHidden(0))

                    # 3) Smart View `done_sw`: t1 hidden until SW finishes with artifact
                    win._on_project_panel_filter_changed("status", "done_sw")
                    self.assertTrue(win.tbl.isRowHidden(0))
                    t1.sw_status = "完成"
                    t1.part_path = str(part1)
                    win._refresh_task_row("t1", refresh_fs=True)
                    self.assertFalse(win.tbl.isRowHidden(0))
                    self.assertEqual(win.btn_sw_batch.text(), "2. SW建模出图 (1)")

                    # 4) Smart View `md5_modified`: t2 visible until accept_modified_task hides it
                    win._on_project_panel_filter_changed("status", "md5_modified")
                    self.assertTrue(win.tbl.isRowHidden(0))
                    self.assertFalse(win.tbl.isRowHidden(1))
                    self.assertTrue(win.accept_modified_task("t2"))
                    self.assertTrue(win.tbl.isRowHidden(1))
                    self.assertEqual(win.btn_sw_batch.text(), "2. SW建模出图 (0)")
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_rework_r1_wizard_standalone_output_dir_mode_aware(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "cfg.json"
            old_out = root / "old_standalone"
            new_out = root / "new_standalone"
            old_out.mkdir()
            new_out.mkdir()
            pkg_root = root / "ModeAware.bp2sw"

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(old_out), auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    captured_dirs = []

                    class _CapturingWizard:
                        def __init__(self, *args, **kwargs):
                            captured_dirs.append(kwargs.get("standalone_output_dir", ""))
                            self.selected_action = ""
                            self.selected_recent_path = ""

                        def exec(self):
                            return 0

                        def show_on_startup(self):
                            return True

                        def deleteLater(self):
                            pass

                    # 1) Package Mode -> back to Folder Mode -> update cfg.output_dir -> wizard gets new_out (not stale old_out)
                    win.create_project_package(pkg_root)
                    win.switch_to_folder_mode()
                    self.assertEqual(Path(win.cfg.standalone_output_dir).resolve(), old_out.resolve())
                    win.cfg.output_dir = str(new_out)

                    with patch.object(mw_mod, "WorkspaceWizardDialog", _CapturingWizard):
                        win.open_workspace_wizard()
                    self.assertEqual(Path(captured_dirs[-1]).resolve(), new_out.resolve())

                    # 2) Package Mode with empty standalone_output_dir MUST NOT leak .bp2sw root path
                    win.open_project_package(pkg_root)
                    win.cfg.standalone_output_dir = ""
                    with patch.object(mw_mod, "WorkspaceWizardDialog", _CapturingWizard):
                        win.open_workspace_wizard()
                    self.assertEqual(captured_dirs[-1], "")
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_rework_r1_panel_fs_cache_and_single_refresh_on_lifecycle(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        import bp2sw.gui.project_panel as pp_mod
        from bp2sw.project_store import EquipmentProjectPackage

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "cfg.json"
            out_dir = root / "out"
            out_dir.mkdir()
            pkg_active = root / "CacheActive.bp2sw"
            pkg_other = root / "CacheOther.bp2sw"
            with EquipmentProjectPackage(pkg_other, create_if_missing=True, decorate=False):
                pass

            # 1) Direct ProjectExplorerPanel refresh_fs=False cache hit vs refresh_fs=True live rescan
            panel = pp_mod.ProjectExplorerPanel()
            try:
                with EquipmentProjectPackage(pkg_active, create_if_missing=True, decorate=False) as pkg:
                    self._write_png(pkg.sources_dir / "P1.png")
                    panel.refresh_state(
                        active_package=pkg,
                        tasks=[],
                        recent_packages=[str(pkg_active), str(pkg_other)],
                        output_dir=str(pkg.root),
                        refresh_fs=True,
                    )
                    sec_dirs = panel.tree.topLevelItem(2)
                    self.assertEqual(sec_dirs.child(0).text(0), "00_原始图纸_Sources (1)")

                    # Add new file on disk; refresh_fs=False must NOT invoke disk probes and keeps cached count
                    self._write_png(pkg.sources_dir / "P2.png")
                    with patch.object(pp_mod, "_count_non_hidden_files", wraps=pp_mod._count_non_hidden_files) as spy_cnt, \
                         patch.object(pp_mod, "is_project_package_dir", wraps=pp_mod.is_project_package_dir) as spy_pkg, \
                         patch.object(pkg, "list_backups", wraps=pkg.list_backups) as spy_bk:
                        panel.refresh_state(
                            active_package=pkg,
                            tasks=[],
                            recent_packages=[str(pkg_active), str(pkg_other)],
                            output_dir=str(pkg.root),
                            refresh_fs=False,
                        )
                        spy_cnt.assert_not_called()
                        spy_pkg.assert_not_called()
                        spy_bk.assert_not_called()
                        self.assertEqual(panel.tree.topLevelItem(2).child(0).text(0), "00_原始图纸_Sources (1)")

                    # refresh_fs=True rescans and updates live count to 2
                    panel.refresh_state(
                        active_package=pkg,
                        tasks=[],
                        recent_packages=[str(pkg_active), str(pkg_other)],
                        output_dir=str(pkg.root),
                        refresh_fs=True,
                    )
                    self.assertEqual(panel.tree.topLevelItem(2).child(0).text(0), "00_原始图纸_Sources (2)")
            finally:
                panel.close()
                panel.deleteLater()

            # 2) MainWindow lifecycle transitions refresh panel once (no double rebuild) & row update skips FS probes
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                AppConfig(output_dir=str(out_dir), auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    with patch.object(win.project_panel, "refresh_state", wraps=win.project_panel.refresh_state) as spy_ref:
                        win.open_project_package(pkg_active, auto_backup=False)
                        self.assertEqual(spy_ref.call_count, 1)

                        spy_ref.reset_mock()
                        win._apply_theme("solidworks_light", save=False)
                        self.assertEqual(spy_ref.call_count, 1)
                        self.assertIs(spy_ref.call_args.kwargs.get("refresh_fs"), False)

                        spy_ref.reset_mock()
                        win.switch_to_folder_mode()
                        self.assertEqual(spy_ref.call_count, 1)

                        spy_ref.reset_mock()
                        win.create_project_package(root / "FreshOnce.bp2sw")
                        self.assertEqual(spy_ref.call_count, 1)

                    # Hot row update does not invoke filesystem or recent-package disk probes
                    src_p = self._write_png(root / "hot.png")
                    win._add_image_paths([str(src_p)])
                    tid = win.tasks[0].task_id
                    with patch.object(pp_mod, "_count_non_hidden_files") as spy_cnt, \
                         patch.object(pp_mod, "is_project_package_dir") as spy_pkg:
                        win.tasks[0].analyze_status = "识图中..."
                        win._refresh_task_row(tid)
                        spy_cnt.assert_not_called()
                        spy_pkg.assert_not_called()
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(self.app)

    def test_short_path_8dot3_canonicalization_dedup_and_filtering(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        import bp2sw.gui.project_panel as pp_mod
        from bp2sw.gui.workspace_wizard import WorkspaceWizardDialog
        from bp2sw.project_store import EquipmentProjectPackage

        # 1) canonicalize_path edge cases & OSError fallback
        class _BytesPathLike:
            def __fspath__(self):
                return b"C:\\bytes_path"

        self.assertEqual(cfg_mod.canonicalize_path(""), "")
        self.assertEqual(cfg_mod.canonicalize_path("   "), "")
        self.assertEqual(cfg_mod.canonicalize_path("bad\x00path"), "")
        self.assertEqual(cfg_mod.canonicalize_path(None), "")  # type: ignore[arg-type]
        self.assertEqual(cfg_mod.canonicalize_path(123), "")  # type: ignore[arg-type]
        self.assertEqual(cfg_mod.canonicalize_path(_BytesPathLike()), "")  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as td:
            real_root = Path(td).resolve()
            pkg_active_long = real_root / "ActiveShort.bp2sw"
            pkg_other_long = real_root / "OtherShort.bp2sw"
            pkg_stale_long = real_root / "MissingStale.bp2sw"
            draw_dir_long = real_root / "ShopDrawings"
            img_real = self._write_png(draw_dir_long / "SP-01.png")
            with EquipmentProjectPackage(pkg_active_long, create_if_missing=True, decorate=False) as active_pkg, \
                 EquipmentProjectPackage(pkg_other_long, create_if_missing=True, decorate=False):
                # Fallback when Path.resolve raises OSError
                with patch.object(Path, "resolve", side_effect=OSError("unavailable share")):
                    fb = cfg_mod.canonicalize_path(str(pkg_other_long))
                    self.assertEqual(os.path.normcase(fb), os.path.normcase(os.path.abspath(str(pkg_other_long))))

                # Simulate Windows 8.3 short-path alias prefix (like C:\Users\RUNNER~1\... -> real_root)
                short_prefix = str(real_root.parent / "RUNNER~1")
                short_prefix_norm = os.path.normcase(short_prefix)
                orig_resolve = Path.resolve

                def _fake_resolve(self_path: Path, strict: bool = False) -> Path:
                    raw_s = str(self_path)
                    norm_s = os.path.normcase(os.path.normpath(raw_s))
                    if norm_s == short_prefix_norm:
                        return real_root
                    if norm_s.startswith(short_prefix_norm + os.sep):
                        suffix = os.path.normpath(raw_s)[len(short_prefix) + 1 :]
                        return orig_resolve(real_root / suffix, strict=strict)
                    return orig_resolve(self_path, strict=strict)

                short_active = f"{short_prefix}\\ActiveShort.bp2sw"
                short_active_rel = f"{short_prefix}\\sub\\..\\ACTIVESHORT.BP2SW"
                short_other = f"{short_prefix}\\OtherShort.bp2sw"
                short_stale = f"{short_prefix}\\MissingStale.bp2sw"
                short_draw_dir = f"{short_prefix}\\ShopDrawings"
                short_img = f"{short_draw_dir}\\SP-02.png"

                with patch.object(Path, "resolve", _fake_resolve):
                    # 2) AppConfig normalization & record_recent_package deduplicate short/long/relative variants
                    cfg = AppConfig(recent_packages=[short_active, str(pkg_active_long), short_active_rel, short_other])
                    self.assertEqual(len(cfg.recent_packages), 2)
                    self.assertEqual(
                        os.path.normcase(cfg.recent_packages[0]),
                        os.path.normcase(str(pkg_active_long)),
                    )
                    self.assertEqual(
                        os.path.normcase(cfg.recent_packages[1]),
                        os.path.normcase(str(pkg_other_long)),
                    )
                    cfg.record_recent_package(short_other.upper())
                    self.assertEqual(len(cfg.recent_packages), 2)
                    self.assertEqual(
                        os.path.normcase(cfg.recent_packages[0]),
                        os.path.normcase(str(pkg_other_long)),
                    )

                    # 3) WorkspaceWizardDialog deduplicates short & long variants and exposes canonical path
                    dlg = WorkspaceWizardDialog(
                        recent_packages=[short_active, str(pkg_active_long), short_other, str(pkg_other_long).upper()]
                    )
                    try:
                        self.assertEqual(dlg.list_recent.count(), 2)
                        dlg.list_recent.setCurrentRow(1)
                        self.app.processEvents()
                        dlg.btn_open_recent.click()
                        self.assertEqual(dlg.selected_action, "open_recent")
                        self.assertEqual(
                            os.path.normcase(dlg.selected_recent_path),
                            os.path.normcase(str(pkg_other_long)),
                        )
                    finally:
                        dlg.close()
                        dlg.deleteLater()

                    # 4) ProjectExplorerPanel excludes active package (short alias) & merges short/long folder tasks
                    panel = pp_mod.ProjectExplorerPanel()
                    try:
                        t_long = TaskRecord(task_id="tl", drawing_number="SP-01", image_path=str(img_real), source_path=str(img_real))
                        t_short = TaskRecord(task_id="ts", drawing_number="SP-02", image_path=short_img, source_path=short_img)

                        eff = panel.refresh_state(
                            active_package=active_pkg,
                            tasks=[t_long, t_short],
                            recent_packages=[short_active, short_active_rel, short_other],
                            output_dir=str(active_pkg.root),
                            active_filter=("folder", short_draw_dir),
                            refresh_fs=True,
                        )
                        expected_norm_dir = os.path.normcase(str(draw_dir_long))
                        self.assertEqual(eff, ("folder", expected_norm_dir))

                        # Folder grouping merges both tasks into 1 canonical folder node
                        sec_groups = panel.tree.topLevelItem(1)
                        self.assertEqual(sec_groups.childCount(), 1)
                        self.assertEqual(sec_groups.child(0).text(0), "ShopDrawings (2)")

                        # Recent packages excludes active_pkg despite short-path alias
                        sec_recent = panel.tree.topLevelItem(3)
                        self.assertEqual(sec_recent.childCount(), 1)
                        self.assertEqual(sec_recent.child(0).text(0), "OtherShort.bp2sw")

                        # task_matches_panel_filter matches short task <-> long filter and long task <-> short filter
                        self.assertTrue(pp_mod.task_matches_panel_filter(t_short, "folder", expected_norm_dir))
                        self.assertTrue(pp_mod.task_matches_panel_filter(t_long, "folder", short_draw_dir))
                        self.assertTrue(pp_mod.task_matches_panel_filter(t_short, "folder", short_draw_dir))
                    finally:
                        panel.close()
                        panel.deleteLater()

                    # 5) MainWindow._ui_open_recent_package prunes stale long-path entry when triggered with short alias
                    cfg_path = real_root / "prune_cfg.json"
                    out_dir = real_root / "out"
                    out_dir.mkdir()
                    with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                         patch.object(mw_mod, "SolidWorksQueueWorker", self._make_fake_sw_cls()), \
                         patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None):
                        AppConfig(
                            output_dir=str(out_dir),
                            auto_check_updates=False,
                            recent_packages=[str(pkg_stale_long), str(pkg_other_long)],
                        ).save()
                        win = mw_mod.MainWindow()
                        try:
                            with patch.object(mw_mod.QMessageBox, "warning") as mock_warn:
                                win._ui_open_recent_package(short_stale)
                                mock_warn.assert_called_once()
                            self.assertEqual(len(win.cfg.recent_packages), 1)
                            self.assertEqual(
                                os.path.normcase(win.cfg.recent_packages[0]),
                                os.path.normcase(str(pkg_other_long)),
                            )
                        finally:
                            win.bridge_timer.stop()
                            win.activity_timer.stop()
                            win.close()
                            win.deleteLater()
                            _drain_qt_deletes(self.app)


# ==============================================================================
# Merged v1.2.0 + feat/parallel-sw-modeling Regression Test Suites
# ==============================================================================


class TestTokenUsageTracking(unittest.TestCase):
    """Token usage stats, coercion, post-response preservation, effort/model routing, compact schema."""

    def test_token_usage_stats_format_and_coercion(self):
        from bp2sw.schemas import (
            TokenUsageStats,
            coerce_non_neg_float,
            coerce_non_neg_int,
            format_token_count,
        )

        for bad in (True, False, None, -5, float("nan"), float("inf"), float("-inf"), "abc", ""):
            self.assertEqual(coerce_non_neg_int(bad), 0)
            self.assertEqual(coerce_non_neg_float(bad), 0.0)
        self.assertEqual(coerce_non_neg_int("42"), 42)
        self.assertAlmostEqual(coerce_non_neg_float("3.14159"), 3.14159)
        self.assertEqual(format_token_count(950), "950")
        self.assertEqual(format_token_count(12400), "12.4k")
        self.assertEqual(format_token_count(1250000), "1.25M")

        u = TokenUsageStats(input_tokens=100, output_tokens=50, thinking_tokens=20, call_count=1, duration_sec=1.5, model_used="m1")
        self.assertEqual(u.resolved_total(), 170)
        tr = TaskRecord(
            task_id="tok1",
            image_path="a.png",
            ai_input_tokens=True,  # type: ignore[arg-type]
            ai_elapsed_sec="nan",  # type: ignore[arg-type]
        )
        self.assertEqual(tr.ai_input_tokens, 0)
        self.assertEqual(tr.ai_elapsed_sec, 0.0)
        tr.record_usage(u)
        tr.record_usage(TokenUsageStats(input_tokens=10, output_tokens=5, call_count=1, duration_sec=0.5, model_used="m2"))
        self.assertEqual(tr.ai_total_tokens, 185)
        self.assertEqual(tr.ai_call_count, 2)
        self.assertEqual(tr.ai_model_used, "m2")

    def test_agy_cli_usage_extraction_and_error_preservation(self):
        from bp2sw.antigravity_agent import AntigravityCLIAgent

        agent = AntigravityCLIAgent(AppConfig(agy_model="gemini-4-neon-medium"))
        env_ok = json.dumps(
            {
                "status": "SUCCESS",
                "duration_seconds": 4.2,
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 250,
                    "thinking_tokens": 50,
                    "cache_read_tokens": 300,
                    "total_tokens": 1300,
                },
                "response": '{"drawing_number":"D-1"}',
            }
        )
        payload, u = agent._extract_json_and_usage_from_cli_stdout(env_ok, model_name="gemini-4-neon-medium")
        self.assertEqual(payload["drawing_number"], "D-1")
        self.assertEqual(u.resolved_total(), 1300)
        self.assertEqual(u.cache_read_tokens, 300)
        self.assertAlmostEqual(u.duration_sec, 4.2)

        env_empty = json.dumps(
            {
                "conversation_id": "c1",
                "status": "SUCCESS",
                "response": "",
                "usage": {"input_tokens": 400, "output_tokens": 20, "total_tokens": 420},
            }
        )
        with self.assertRaises(RuntimeError):
            agent._extract_json_and_usage_from_cli_stdout(env_empty, record_on_error=True)
        self.assertEqual(agent.consume_usage().resolved_total(), 420)
        self.assertEqual(agent.last_usage.resolved_total(), 0)

    def test_gemini_agent_records_usage_before_validation(self):
        from bp2sw.gemini_agent import _extract_usage_from_interaction

        class _FakeUsage:
            total_input_tokens = 200
            total_output_tokens = 80
            total_thought_tokens = 30
            total_cached_tokens = 40
            total_tokens = 310

        class _FakeInter:
            usage = _FakeUsage()

        u = _extract_usage_from_interaction(_FakeInter(), elapsed_sec=1.23, model_name="gemini-4-neon")
        self.assertEqual(u.input_tokens, 200)
        self.assertEqual(u.output_tokens, 80)
        self.assertEqual(u.thinking_tokens, 30)
        self.assertEqual(u.cache_read_tokens, 40)
        self.assertEqual(u.total_tokens, 310)
        self.assertAlmostEqual(u.duration_sec, 1.23)

    def test_smart_effort_and_compact_schema_and_settings_persist(self):
        from PySide6.QtWidgets import QApplication
        from bp2sw import config as cfg_mod
        from bp2sw.antigravity_agent import _model_has_effort_suffix, inline_json_schema
        from bp2sw.gui.settings_dialog import SettingsDialog

        self.assertTrue(_model_has_effort_suffix("gemini-4-neon-medium"))
        self.assertTrue(_model_has_effort_suffix("gemini-4-carbon (high)"))
        self.assertFalse(_model_has_effort_suffix("gemini-4-neon"))
        self.assertFalse(_model_has_effort_suffix(""))

        inlined = inline_json_schema(
            {
                "type": "object",
                "title": "Root",
                "additionalProperties": False,
                "properties": {"title": {"type": "string", "title": "FieldTitle"}},
            }
        )
        self.assertNotIn("title", inlined)
        self.assertNotIn("additionalProperties", inlined)
        self.assertIn("title", inlined["properties"])
        self.assertNotIn("title", inlined["properties"]["title"])

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path):
                cfg = AppConfig(output_dir=td)
                dlg = SettingsDialog(cfg)
                try:
                    self.assertFalse(dlg.chk_pregen_script.isChecked())
                    dlg.chk_pregen_script.setChecked(True)
                    dlg.cb_agy_script_model.setCurrentText("gemini-4-carbon-high")
                    dlg.sp_sw_parallel_workers.setValue(3)
                    dlg.chk_sw_prefetch.setChecked(False)
                    dlg._on_accept()
                    reloaded = AppConfig.load()
                    self.assertTrue(reloaded.pregenerate_custom_script_on_analyze)
                    self.assertEqual(reloaded.agy_script_model, "gemini-4-carbon-high")
                    self.assertEqual(reloaded.sw_parallel_workers, 3)
                    self.assertFalse(reloaded.sw_prefetch_custom_scripts)
                finally:
                    dlg.deleteLater()
                    _drain_qt_deletes(app)

    def test_deferred_custom_script_on_analyze_and_excel_token_columns(self):
        import openpyxl
        from bp2sw.antigravity_agent import AntigravityCLIAgent
        from bp2sw.schemas import CustomScriptResponse, TokenUsageStats
        from bp2sw.workers import GeminiAnalyzeRunnable

        AntigravityCLIAgent.reset_cancel()
        calls: List[str] = []

        class _FakeAgent:
            def __init__(self, *_a, **_kw):
                self._u = TokenUsageStats()

            def analyze_blueprint(self, *_a, **_kw):
                calls.append("analyze")
                self._u = self._u.merged(TokenUsageStats(input_tokens=50, output_tokens=20, call_count=1, duration_sec=0.4, model_used="m-ana"))
                return BlueprintSpec(drawing_number="CS-1", part_name="异形件", category="custom_script", confidence=0.9), 0

            def generate_custom_sw_script(self, *_a, **_kw):
                calls.append("script")
                return CustomScriptResponse(explanation="ok", python_code="x=1")

            def consume_usage(self):
                s = self._u
                self._u = TokenUsageStats()
                return s

        with tempfile.TemporaryDirectory() as td:
            t = TaskRecord(task_id="def1", image_path=str(Path(td) / "CS-1.png"))
            out_events: List[tuple] = []
            err_events: List[tuple] = []
            with patch("bp2sw.workers._make_agent", _FakeAgent):
                r = GeminiAnalyzeRunnable(AppConfig(output_dir=td, pregenerate_custom_script_on_analyze=False, auto_spec_self_check_retries=0), t)
                r.signals.finished.connect(lambda *args: out_events.append(args))
                r.signals.failed.connect(lambda *args: err_events.append(args))
                r.run()
            self.assertEqual(err_events, [])
            self.assertEqual(calls, ["analyze"])
            self.assertEqual(out_events[0][4], "")
            self.assertEqual(r.last_usage.resolved_total(), 70)

            t.record_usage(r.last_usage)
            xlsx = Path(td) / "prog.xlsx"
            export_progress_excel([t], str(xlsx))
            wb = openpyxl.load_workbook(xlsx)
            try:
                ws = wb["建模与出图进度表"]
                ws2 = wb["统计汇总"]
                self.assertEqual(ws.cell(1, 8).value, "视觉质检状态")
                self.assertEqual(ws.cell(1, 18).value, "总Token")
                self.assertEqual(ws.cell(2, 18).value, 70)
                summary = {ws2.cell(r_i, 1).value: ws2.cell(r_i, 2).value for r_i in range(1, ws2.max_row + 1)}
                self.assertEqual(summary["累计总 Token"], 70)
            finally:
                wb.close()

    def test_headless_runner_tracks_token_usage(self):
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest
        from bp2sw.schemas import TokenUsageStats

        class _FakeAgent:
            def __init__(self, *_a, **_kw):
                self._u = TokenUsageStats()

            def analyze_blueprint(self, *_a, **_kw):
                self._u = TokenUsageStats(input_tokens=120, output_tokens=30, call_count=1, duration_sec=0.5, model_used="hd-m")
                return BlueprintSpec(drawing_number="HD-1", part_name="板", category="plate_with_holes", plate=PlateSpec(length_mm=50, width_mm=50, thickness_mm=5)), 0

            def consume_usage(self):
                s = self._u
                self._u = TokenUsageStats()
                return s

        class _FakeEng:
            def __init__(self, _cfg):
                self.connected_version = "34.0"

            def connect(self):
                return True, "ok"

            def build_part_and_drawing(self, _spec, **_kw):
                from bp2sw.sw_engine import BuildOutput
                return BuildOutput(part_path="", drawing_path="", pdf_path="", preview_3d_path="", preview_drw_path="", calculated_mass_kg=0.1, features=[], log_lines=[])

            def shutdown(self):
                pass

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "HD-1.png"
            img.write_bytes(b"png")
            runner = HeadlessCADRunner(base_cfg=AppConfig(output_dir=td), engine_factory=_FakeEng, agent_factory=lambda c: _FakeAgent())
            resp = runner.run_job(HeadlessJobRequest(mode="full_pipeline", input_files=[str(img)]))
            self.assertEqual(resp.status, "ok")
            self.assertEqual(resp.total_tokens, 150)
            self.assertEqual(resp.results[0].token_usage.resolved_total(), 150)


class TestDrawingNoAndAgentsLock(unittest.TestCase):
    """Placeholder drawing number healing and thread-safe agent discovery."""

    def test_placeholder_drawing_no_and_resolve_best(self):
        from bp2sw.excel_tracker import is_placeholder_drawing_no, resolve_best_drawing_no

        for ph in ("", "   ", "空白", "未标注", "未知", "cli_deadbeef.png", "render_0123abcd", "N/A", "-"):
            self.assertTrue(is_placeholder_drawing_no(ph), ph)
        self.assertFalse(is_placeholder_drawing_no("AB-102"))
        self.assertEqual(resolve_best_drawing_no("cli_deadbeef.png", "OLD-01", "C:/x/NEW-02.dwg"), "OLD-01")
        self.assertEqual(resolve_best_drawing_no("未标注", "", "C:/x/NEW-02.dwg"), "NEW-02")
        self.assertEqual(resolve_best_drawing_no("PART-99", "OLD-01", "C:/x/NEW-02.dwg"), "PART-99")

    def test_list_available_agents_serializes_concurrent_calls(self):
        import concurrent.futures
        import threading
        from bp2sw.antigravity_agent import AntigravityCLIAgent

        calls = 0
        lock = threading.Lock()

        def _fake_run(*_a, **_kw):
            nonlocal calls
            with lock:
                calls += 1
            time.sleep(0.05)

            class _Res:
                returncode = 0
                stdout = "blueprint-reader\ndrawing-qa-critic\n"

            return _Res()

        with tempfile.TemporaryDirectory() as td:
            fake_exe = Path(td) / "agy.exe"
            fake_exe.write_bytes(b"exe")
            AntigravityCLIAgent._agents_cache.clear()
            ag = AntigravityCLIAgent(AppConfig(agy_cli_path=str(fake_exe)))
            with patch("bp2sw.antigravity_agent.subprocess.run", side_effect=_fake_run):
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                    results = list(ex.map(lambda _: ag.list_available_agents(), range(4)))
            self.assertEqual(calls, 1)
            for res in results:
                self.assertEqual(res, ["blueprint-reader", "drawing-qa-critic"])


class TestParallelSolidWorksPool(unittest.TestCase):
    """Multi-instance SolidWorks pool, single-instance lock, safe close/save diagnostics, clamping."""

    def test_config_clamping_and_single_instance_lock(self):
        from main import acquire_single_instance_lock

        c1 = AppConfig(sw_parallel_workers=99, sw_aux_recycle_every=True)  # type: ignore[arg-type]
        self.assertEqual(c1.sw_parallel_workers, 4)
        self.assertEqual(c1.sw_aux_recycle_every, 40)
        c2 = AppConfig(sw_parallel_workers=1.7, sw_aux_recycle_every=-5)  # type: ignore[arg-type]
        self.assertEqual(c2.sw_parallel_workers, 1)
        self.assertEqual(c2.sw_aux_recycle_every, 0)

        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "app.lock"
            lk1, pid1 = acquire_single_instance_lock(lp)
            self.assertIsNotNone(lk1)
            self.assertIsNone(pid1)
            lk2, pid2 = acquire_single_instance_lock(lp)
            self.assertIsNone(lk2)
            self.assertTrue(pid2 is None or pid2 > 0)
            lk1.unlock()

    def test_safe_close_doc_and_save_lock_hint_and_isolated_guard(self):
        from bp2sw.sw_engine import SolidWorksEngine

        with tempfile.TemporaryDirectory() as td:
            eng = SolidWorksEngine(AppConfig(output_dir=td, sw_headless_mode=True, sw_suppress_dialogs=True))
            closed: List[str] = []

            class _FakeSW:
                def CloseDoc(self, title):
                    closed.append(title)

            class _BrokenDoc:
                def GetTitle(self):
                    raise RuntimeError("COM dead")

            eng.sw = _FakeSW()
            eng._safe_close_doc(_BrokenDoc(), cached_title="Part1.SLDPRT")
            self.assertEqual(closed, ["Part1.SLDPRT"])

            target = Path(td) / "locked.pdf"
            (Path(td) / "~$locked.pdf").write_bytes(b"lock")

            class _LockDoc:
                class Extension:
                    @staticmethod
                    def SaveAs3(_p, _v, _o, _e1, _e2, errs, _warns):
                        errs.value = 16
                        return False

                @staticmethod
                def SaveAs(_p):
                    return 512

            with self.assertRaises(RuntimeError) as ctx:
                eng._save_doc_silent(_LockDoc(), str(target), label="PDF")
            err_s = str(ctx.exception)
            self.assertIn("(code=512)", err_s)
            self.assertIn("SaveAs3 err=16", err_s)
            self.assertIn("~$", err_s)

            eng._isolated_spawn = True
            eng.sw = None
            with self.assertRaises(RuntimeError) as ctx_iso:
                eng.ensure_connected()
            self.assertIn("独立并发 SolidWorks 实例已断开", str(ctx_iso.exception))

    def test_worker_pool_helpers_and_pid_guard_and_prefetch_skip(self):
        from bp2sw.workers import SolidWorksQueueWorker

        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(output_dir=td, sw_parallel_workers=2, sw_prefetch_custom_scripts=True)
            w = SolidWorksQueueWorker(cfg)
            self.assertEqual(w.active_build_task_ids(), set())
            self.assertIsNone(w.active_build_task_id())
            self.assertEqual(w.ready_worker_count(), 0)
            self.assertFalse(w.is_busy_with_builds())
            self.assertFalse(w.is_stopping())

            # Pool status sequence ignores out-of-order updates
            emitted: List[tuple] = []
            w.sw_pool_status_changed.connect(lambda r, t, fb: emitted.append((r, t, fb)))
            w._emit_pool_status((2, (2, 2, False)))
            w._emit_pool_status((1, (1, 2, True)))
            self.assertEqual(emitted, [(2, 2, False)])

            # Prefetch skips rework_pending and non_part_drawing tasks
            cs_json = BlueprintSpec(drawing_number="CS-1", part_name="异形", category="custom_script").model_dump_json()
            np_json = BlueprintSpec(drawing_number="NP-1", part_name="装配", category="non_part_drawing").model_dump_json()
            w.enqueue_build(TaskRecord(task_id="rw1", image_path="a.png", spec_json=cs_json, rework_pending=True))
            w.enqueue_build(TaskRecord(task_id="np1", image_path="b.png", spec_json=np_json))
            self.assertEqual(len(w._prefetch_inflight), 0)
            w.clear_pending_builds()


class TestOvernightStabilityAndRecovery(unittest.TestCase):
    """Log cap, debounced save, async Excel export, and disk output reconciliation."""

    def test_reconcile_tasks_with_disk_outputs_and_guards(self):
        from bp2sw.excel_tracker import reconcile_tasks_with_disk_outputs
        from bp2sw.schemas import SW_STATUS_SKIPPED

        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                output_dir=td,
                export_sldprt=True,
                export_step=False,
                export_slddrw=True,
                export_pdf=True,
                export_dwg=False,
            )
            parts = cfg.resolve_parts_dir()
            drws = cfg.resolve_drawings_dir()
            parts.mkdir(parents=True, exist_ok=True)
            drws.mkdir(parents=True, exist_ok=True)
            (parts / "D-1_板.SLDPRT").write_bytes(b"prt")
            (drws / "D-1_板.SLDDRW").write_bytes(b"drw")
            (drws / "D-1_板.pdf").write_bytes(b"pdf")
            # Incomplete (missing pdf)
            (parts / "D-2_轴.SLDPRT").write_bytes(b"prt")
            (drws / "D-2_轴.SLDDRW").write_bytes(b"drw")
            # Locked
            (parts / "D-3_套.SLDPRT").write_bytes(b"prt")
            (drws / "D-3_套.SLDDRW").write_bytes(b"drw")
            (drws / "D-3_套.pdf").write_bytes(b"pdf")
            (drws / "~$D-3_套.pdf").write_bytes(b"lock")

            t1 = TaskRecord(task_id="t1", drawing_number="D-1", part_name="板", image_path="a.png", sw_status="失败", notes="超时")
            t2 = TaskRecord(task_id="t2", drawing_number="D-2", part_name="轴", image_path="b.png", sw_status="待建模")
            t3 = TaskRecord(task_id="t3", drawing_number="D-3", part_name="套", image_path="c.png", sw_status="待建模")
            t4 = TaskRecord(task_id="t4", drawing_number="D-1", part_name="板", image_path="d.png", sw_status=SW_STATUS_SKIPPED)
            t5 = TaskRecord(task_id="t5", drawing_number="D-1", part_name="板", image_path="e.png", sw_status="待建模")
            rec = reconcile_tasks_with_disk_outputs([t1, t2, t3, t4, t5], cfg, exclude_task_ids={"t5"})
            self.assertEqual(rec, 1)
            self.assertEqual(t1.sw_status, "完成")
            self.assertIn("自动恢复", t1.notes)
            self.assertEqual(t2.sw_status, "待建模")
            self.assertEqual(t3.sw_status, "待建模")
            self.assertEqual(t4.sw_status, SW_STATUS_SKIPPED)
            self.assertEqual(t5.sw_status, "待建模")

    def test_log_box_max_blocks_and_debounced_save(self):
        from PySide6.QtWidgets import QApplication
        from bp2sw import config as cfg_mod
        from bp2sw.gui import main_window as mw_mod

        class _FakeSW:
            def __init__(self, _cfg):
                from PySide6.QtCore import Signal, QObject
                self.sw_connection_changed = type("_S", (), {"connect": lambda *_a: None})()
                self.task_started = type("_S", (), {"connect": lambda *_a: None})()
                self.task_log = type("_S", (), {"connect": lambda *_a: None})()
                self.task_finished = type("_S", (), {"connect": lambda *_a: None})()
                self.task_failed = type("_S", (), {"connect": lambda *_a: None})()
            def start(self): pass
            def shutdown(self, *_a): return True
            def update_config(self, *_a): pass
            def enqueue_check_connection(self): return True
            def clear_pending_builds(self): return 0
            def is_building(self): return False
            def is_busy_with_builds(self): return False
            def active_build_task_id(self): return None
            def pending_build_count(self): return 0
            def is_stopping(self): return False

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", _FakeSW), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda *_a, **_kw: None):
                AppConfig(output_dir=td, auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    self.assertEqual(win.log_box.maximumBlockCount(), 3000)
                    win._schedule_save_state()
                    win._schedule_save_state()
                    self.assertTrue(win._save_state_timer.isActive())
                    self.assertTrue(win._state_dirty)
                    win._save_state()
                    self.assertFalse(win._state_dirty)
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(app)


class TestNonPartDrawingWorkflow(unittest.TestCase):
    """Non-part drawing classification, skipping across physics/SW/worker/headless/excel/UI."""

    def test_schema_physics_sw_worker_headless_and_themes(self):
        import threading
        from bp2sw.gui.styles import THEMES
        from bp2sw.headless_runner import HeadlessCADRunner, HeadlessJobRequest, _aggregate_status, HeadlessTaskResult
        from bp2sw.physics_validator import validate_blueprint_spec
        from bp2sw.schemas import (
            SW_STATUS_SKIPPED,
            format_non_part_skip_reason,
            is_non_part_spec,
        )
        from bp2sw.sw_engine import NonPartDrawingError, SolidWorksEngine
        from bp2sw.workers import SolidWorksQueueWorker

        np_spec = BlueprintSpec(drawing_number="ASM-01", part_name="总装图", category="non_part_drawing", non_part_reason="多零件装配图")
        self.assertTrue(is_non_part_spec(np_spec))
        self.assertEqual(format_non_part_skip_reason(np_spec), "多零件装配图")
        vr = validate_blueprint_spec(np_spec)
        self.assertTrue(vr.ok)
        self.assertIsNone(vr.estimated_mass_kg)
        self.assertEqual(vr.warnings, [])

        for tid, pal in THEMES.items():
            self.assertTrue(bool(pal.badge_skip_bg) and bool(pal.badge_skip_fg), tid)

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "no_create"
            eng = SolidWorksEngine(AppConfig(output_dir=str(out_dir)))
            with self.assertRaises(NonPartDrawingError):
                eng.build_part_and_drawing(np_spec)
            self.assertFalse(out_dir.exists())

            # Headless skips SW construction when all specs are non-part
            class _NoSW:
                def __init__(self, _c):
                    raise AssertionError("SW must not connect for all-non-part batch")

            runner = HeadlessCADRunner(base_cfg=AppConfig(output_dir=td), engine_factory=_NoSW)
            resp = runner.run_job(HeadlessJobRequest(mode="build_from_spec", spec_inline=np_spec))
            self.assertEqual(resp.status, "ok")
            self.assertEqual(resp.skipped, 1)
            self.assertFalse(resp.sw_connected)

            # Mixed status aggregation
            self.assertEqual(
                _aggregate_status([HeadlessTaskResult(task_id="a", status="skipped"), HeadlessTaskResult(task_id="b", status="failed")])[4],
                "partial",
            )

            # Worker emits task_skipped without calling SW
            w = SolidWorksQueueWorker(AppConfig(output_dir=td))
            skipped_ev: List[tuple] = []
            w.task_skipped.connect(lambda tid, r: skipped_ev.append((tid, r)))
            t_np = TaskRecord(task_id="tnp", image_path="x.png", spec_json=np_spec.model_dump_json())
            res = w._execute_build_task(object(), t_np, AppConfig(output_dir=td), 0, threading.Event(), worker_idx=0)
            self.assertIsNone(res)
            self.assertEqual(skipped_ev, [("tnp", "多零件装配图")])

            # Excel skips reconcile & counts skipped in summary
            t_np.sw_status = SW_STATUS_SKIPPED
            t_np.qa_status = SW_STATUS_SKIPPED
            xlsx = Path(td) / "np.xlsx"
            export_progress_excel([t_np], str(xlsx))
            import openpyxl
            wb = openpyxl.load_workbook(xlsx)
            try:
                ws2 = wb["统计汇总"]
                summary = {ws2.cell(r_i, 1).value: ws2.cell(r_i, 2).value for r_i in range(1, ws2.max_row + 1)}
                self.assertEqual(summary["已跳过非零件图"], 1)
            finally:
                wb.close()


class TestQARenameAndReworkWorkflow(unittest.TestCase):
    """'通过' in '未通过' fix, 质检 labels, promote_spec_for_rework, manual pass/rework."""

    def test_qa_helpers_and_excel_counts(self):
        import openpyxl
        from bp2sw.schemas import (
            QAIssue,
            QAReport,
            format_qa_rework_feedback,
            is_qa_failed,
            is_qa_passed,
            promote_spec_for_rework,
        )

        self.assertTrue(is_qa_passed("通过(92)"))
        self.assertTrue(is_qa_passed("通过(人工)"))
        self.assertFalse(is_qa_passed("未通过(52)"))
        self.assertFalse(is_qa_passed("质检失败"))
        self.assertTrue(is_qa_failed("未通过(52)"))
        self.assertTrue(is_qa_failed("待返工"))
        self.assertTrue(is_qa_failed("质检失败"))
        self.assertFalse(is_qa_failed("通过(92)"))

        pl = BlueprintSpec(drawing_number="P-1", part_name="板", category="plate_with_holes", plate=PlateSpec(length_mm=80, width_mm=40, thickness_mm=8))
        rep = QAReport(passed=False, score=58, summary="漏孔", issues=[QAIssue(severity="critical", description="缺Ø6孔", suggested_fix="补孔")])
        fb = format_qa_rework_feedback(rep)
        self.assertIn("漏孔", fb)
        self.assertIn("缺Ø6孔", fb)
        prom = promote_spec_for_rework(pl, fb)
        self.assertEqual(prom.category, "custom_script")
        self.assertIn("plate", prom.custom_geometry_summary or "")

        t_ok = TaskRecord(task_id="a", drawing_number="A", image_path="a.png", qa_status="通过(90)")
        t_ng = TaskRecord(task_id="b", drawing_number="B", image_path="b.png", qa_status="未通过(52)")
        with tempfile.TemporaryDirectory() as td:
            xlsx = Path(td) / "qa.xlsx"
            export_progress_excel([t_ok, t_ng], str(xlsx))
            wb = openpyxl.load_workbook(xlsx)
            try:
                ws2 = wb["统计汇总"]
                summary = {ws2.cell(r_i, 1).value: ws2.cell(r_i, 2).value for r_i in range(1, ws2.max_row + 1)}
                self.assertEqual(summary["视觉质检通过"], 1)
                self.assertEqual(summary["视觉质检未通过"], 1)
            finally:
                wb.close()

    def test_sw_worker_rework_regenerates_script_with_feedback(self):
        import threading
        from bp2sw.schemas import CustomScriptResponse
        from bp2sw.sw_engine import BuildOutput
        from bp2sw.workers import SolidWorksQueueWorker

        captured_err: List[str] = []

        class _FakeAgent:
            def __init__(self, *_a, **_kw):
                pass

            def generate_custom_sw_script(self, _spec, **kw):
                captured_err.append(kw.get("previous_error", ""))
                return CustomScriptResponse(explanation="fix", python_code="fixed=1")

            def consume_usage(self):
                return None

        class _FakeEngine:
            def build_part_and_drawing(self, _spec, custom_script="", **_kw):
                assert custom_script == "fixed=1"
                return BuildOutput(part_path="", drawing_path="", pdf_path="", preview_3d_path="", preview_drw_path="", calculated_mass_kg=0.5, features=[], log_lines=[])

        with tempfile.TemporaryDirectory() as td:
            cs_json = BlueprintSpec(drawing_number="RW-1", part_name="异形", category="custom_script").model_dump_json()
            t = TaskRecord(
                task_id="rw1",
                image_path="a.png",
                spec_json=cs_json,
                custom_script="old=0",
                rework_pending=True,
                qa_last_issues="缺侧孔Ø8",
            )
            w = SolidWorksQueueWorker(AppConfig(output_dir=td, ai_engine="gemini_api", gemini_api_key="test-key"))
            with patch("bp2sw.workers._make_agent", _FakeAgent):
                err = w._execute_build_task(_FakeEngine(), t, w.cfg, 0, threading.Event(), worker_idx=0)
            self.assertIsNone(err)
            self.assertEqual(len(captured_err), 1)
            self.assertIn("缺侧孔Ø8", captured_err[0])

    def test_main_window_colors_stats_batch_check_and_manual_pass(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
        from bp2sw import config as cfg_mod
        from bp2sw.gui import main_window as mw_mod

        class _FakeSW:
            def __init__(self, _cfg):
                self.sw_connection_changed = type("_S", (), {"connect": lambda *_a: None})()
                self.task_started = type("_S", (), {"connect": lambda *_a: None})()
                self.task_log = type("_S", (), {"connect": lambda *_a: None})()
                self.task_finished = type("_S", (), {"connect": lambda *_a: None})()
                self.task_failed = type("_S", (), {"connect": lambda *_a: None})()
            def start(self): pass
            def shutdown(self, *_a): return True
            def update_config(self, *_a): pass
            def enqueue_check_connection(self): return True
            def clear_pending_builds(self): return 0
            def is_building(self): return False
            def is_busy_with_builds(self): return False
            def active_build_task_id(self): return None
            def pending_build_count(self): return 0
            def is_stopping(self): return False

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", _FakeSW), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda *_a, **_kw: None):
                AppConfig(output_dir=td, auto_check_updates=False).save()
                win = mw_mod.MainWindow()
                try:
                    p = win._theme_palette
                    self.assertEqual(win._style_for_status("未通过(52)")[0].name(), p.badge_err_bg.lower())
                    self.assertEqual(win._style_for_status("通过(88)")[0].name(), p.badge_ok_bg.lower())
                    self.assertEqual(win._style_for_status("待返工")[0].name(), p.badge_warn_bg.lower())
                    self.assertEqual(win._style_for_status("已跳过")[0].name(), p.badge_skip_bg.lower())
                    self.assertEqual(win._style_for_status("完成(非零件图)")[0].name(), p.badge_ok_bg.lower())

                    t1 = TaskRecord(task_id="q1", drawing_number="Q-1", image_path="a.png", qa_status="未通过(50)", qa_last_issues="漏孔")
                    t2 = TaskRecord(task_id="q2", drawing_number="Q-2", image_path="b.png", qa_status="通过(92)")
                    win.tasks = [t1, t2]
                    win.task_map = {"q1": t1, "q2": t2}
                    win._rebuild_table()
                    self.assertIn("1 通过 / 1 未过", win.lbl_stats.text())

                    win._batch_check("qa_failed")
                    self.assertEqual(win.tbl.item(0, 0).checkState(), Qt.CheckState.Checked)
                    self.assertEqual(win.tbl.item(1, 0).checkState(), Qt.CheckState.Unchecked)

                    win.current_task_id = "q1"
                    win._mark_qa_passed_manually()
                    self.assertEqual(t1.qa_status, "通过(人工)")
                    self.assertEqual(t1.qa_last_issues, "")
                    self.assertFalse(t1.rework_pending)
                    self.assertIn("[人工复核] 已手动标记通过。", t1.qa_summary)
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(app)

    def test_manual_rework_generates_custom_script_once_and_clears_on_quota_fail(self):
        import threading
        from PySide6.QtWidgets import QApplication
        from bp2sw import config as cfg_mod
        from bp2sw.antigravity_agent import AntigravityCLIAgent
        from bp2sw.gui import main_window as mw_mod
        from bp2sw.schemas import CustomScriptResponse
        from bp2sw.sw_engine import BuildOutput
        from bp2sw.workers import SolidWorksQueueWorker

        AntigravityCLIAgent.reset_cancel()
        gen_calls: List[str] = []

        class _FakeAgent:
            def __init__(self, *_a, **_kw):
                pass

            def analyze_blueprint(self, *_a, **_kw):
                return BlueprintSpec(drawing_number="RW-ONCE", part_name="异形", category="custom_script", confidence=0.95), 0

            def generate_custom_sw_script(self, _spec, **kw):
                gen_calls.append(kw.get("previous_error", ""))
                return CustomScriptResponse(explanation="ok", python_code="repaired=1")

            def consume_usage(self):
                return None

        class _FakeEngine:
            def build_part_and_drawing(self, _spec, custom_script="", **_kw):
                assert custom_script == "repaired=1"
                return BuildOutput(part_path="", drawing_path="", pdf_path="", preview_3d_path="", preview_drw_path="", calculated_mass_kg=0.5, features=[], log_lines=[])

        class _CaptureSW:
            def __init__(self, _cfg):
                self.sw_connection_changed = type("_S", (), {"connect": lambda *_a: None})()
                self.task_started = type("_S", (), {"connect": lambda *_a: None})()
                self.task_log = type("_S", (), {"connect": lambda *_a: None})()
                self.task_finished = type("_S", (), {"connect": lambda *_a: None})()
                self.task_failed = type("_S", (), {"connect": lambda *_a: None})()
                self.queued: List[TaskRecord] = []

            def start(self): pass
            def shutdown(self, *_a): return True
            def update_config(self, *_a): pass
            def enqueue_check_connection(self): return True
            def clear_pending_builds(self): return 0
            def is_building(self): return False
            def is_busy_with_builds(self): return False
            def active_build_task_id(self): return None
            def pending_build_count(self): return 0
            def is_stopping(self): return False
            def enqueue_build(self, task, **_kw):
                self.queued.append(task.model_copy(deep=True))
                return True

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            img = Path(td) / "RW-ONCE.png"
            img.write_bytes(b"png")
            cs_spec = BlueprintSpec(drawing_number="RW-ONCE", part_name="异形", category="custom_script", confidence=0.95)
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", _CaptureSW), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda *_a, **_kw: None), \
                 patch("bp2sw.workers._make_agent", _FakeAgent):
                AppConfig(output_dir=td, auto_check_updates=False, ai_engine="gemini_api", gemini_api_key="test-key", auto_spec_self_check_retries=0).save()
                win = mw_mod.MainWindow()
                try:
                    t = TaskRecord(
                        task_id="rw_once",
                        drawing_number="RW-ONCE",
                        image_path=str(img),
                        spec_json=cs_spec.model_dump_json(),
                        custom_script="old=0",
                        qa_status="未通过(55)",
                        qa_last_issues="缺沉孔",
                    )
                    win.tasks = [t]
                    win.task_map = {t.task_id: t}
                    started_runs: List[object] = []
                    with patch.object(win.thread_pool, "start", side_effect=lambda r: started_runs.append(r)):
                        win._rework_tasks([t])
                    self.assertTrue(t.rework_pending)
                    self.assertEqual(len(started_runs), 1)
                    # Run analyze runnable synchronously (its finished signal is already wired to win._handle_ai_finished)
                    started_runs[0].run()
                    self.assertEqual(len(gen_calls), 1)
                    self.assertFalse(t.rework_pending)
                    self.assertEqual(len(win.sw_worker.queued), 1)
                    self.assertFalse(win.sw_worker.queued[0].rework_pending)
                    # Execute queued build in SolidWorksQueueWorker -> must NOT call generate_custom_sw_script again!
                    real_w = SolidWorksQueueWorker(win.cfg)
                    err = real_w._execute_build_task(_FakeEngine(), win.sw_worker.queued[0], win.cfg, 0, threading.Event(), worker_idx=0)
                    self.assertIsNone(err)
                    self.assertEqual(len(gen_calls), 1)

                    # Quota failure during rework pass must clear rework_pending immediately
                    t.rework_pending = True
                    t.qa_status = "自愈纠错(2)"
                    win._qa_repair_pending_build.add(t.task_id)
                    with patch.object(win, "_stop_queues", lambda **_kw: None):
                        win._on_ai_failed(t.task_id, "Individual quota reached", is_qa_repair=True)
                    self.assertFalse(t.rework_pending)
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(app)

    def test_restore_prior_complete_status_require_custom_script_modes(self):
        from bp2sw.gui.main_window import _normalize_loaded_task_statuses, _restore_prior_complete_status_if_valid
        from bp2sw.gui.project_panel import task_has_recoverable_completed_spec

        cs_json = BlueprintSpec(drawing_number="DF-1", part_name="异形", category="custom_script").model_dump_json()
        t_deferred = TaskRecord(task_id="d1", image_path="a.png", spec_json=cs_json, custom_script="", analyze_status="识图中...")
        self.assertTrue(task_has_recoverable_completed_spec(t_deferred, require_custom_script=False))
        self.assertFalse(task_has_recoverable_completed_spec(t_deferred, require_custom_script=True))
        _normalize_loaded_task_statuses(t_deferred)
        self.assertEqual(t_deferred.analyze_status, "完成")

        t_quota = TaskRecord(
            task_id="q1",
            image_path="a.png",
            spec_json=cs_json,
            custom_script="",
            analyze_status="失败",
            notes="Individual quota reached",
        )
        self.assertFalse(_restore_prior_complete_status_if_valid(t_quota, require_custom_script=True))
        _normalize_loaded_task_statuses(t_quota)
        self.assertEqual(t_quota.analyze_status, "失败")

    def test_persistence_flushed_and_isolated_across_package_switches_and_restore(self):
        from PySide6.QtWidgets import QApplication
        from bp2sw import config as cfg_mod
        from bp2sw.gui import main_window as mw_mod

        class _FakeSW:
            def __init__(self, _cfg):
                self.sw_connection_changed = type("_S", (), {"connect": lambda *_a: None})()
                self.task_started = type("_S", (), {"connect": lambda *_a: None})()
                self.task_log = type("_S", (), {"connect": lambda *_a: None})()
                self.task_finished = type("_S", (), {"connect": lambda *_a: None})()
                self.task_failed = type("_S", (), {"connect": lambda *_a: None})()

            def start(self): pass
            def shutdown(self, *_a): return True
            def update_config(self, *_a): pass
            def enqueue_check_connection(self): return True
            def clear_pending_builds(self): return 0
            def is_building(self): return False
            def is_busy_with_builds(self): return False
            def active_build_task_id(self): return None
            def pending_build_count(self): return 0
            def is_stopping(self): return False

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            standalone_dir = root / "standalone"
            standalone_dir.mkdir()
            pkg_a_dir = root / "PkgA.bp2sw"
            pkg_b_dir = root / "PkgB.bp2sw"
            cfg_path = root / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", _FakeSW), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda *_a, **_kw: None):
                AppConfig(output_dir=str(standalone_dir), auto_check_updates=False, export_progress_xlsx=True).save()
                win = mw_mod.MainWindow()
                try:
                    # 1) Folder mode pending debounced save flushes before switching to PkgA
                    t_f = TaskRecord(task_id="tf1", drawing_number="F-01", image_path="f.png")
                    win.tasks = [t_f]
                    win.task_map = {t_f.task_id: t_f}
                    win._schedule_save_state()
                    self.assertTrue(win._save_state_timer.isActive())
                    win.create_project_package(pkg_a_dir, project_name="PkgA")
                    saved_standalone = json.loads((standalone_dir / "bp2sw_project_state.json").read_text(encoding="utf-8"))
                    self.assertEqual([x["drawing_number"] for x in saved_standalone], ["F-01"])

                    # 2) PkgA pending async Excel export flushes to PkgA's xlsx when switching to PkgB
                    t_a = TaskRecord(task_id="ta1", drawing_number="A-01", part_name="件A", image_path="a.png", sw_status="完成")
                    win.tasks = [t_a]
                    win.task_map = {t_a.task_id: t_a}
                    win._schedule_excel_export()
                    self.assertTrue(win._excel_export_timer.isActive())
                    win.create_project_package(pkg_b_dir, project_name="PkgB")
                    self.assertTrue((pkg_a_dir / "建模与出图进度表.xlsx").is_file())
                    self.assertFalse((pkg_b_dir / "建模与出图进度表.xlsx").exists())

                    # 3) Restore backup discards stale pending save/Excel instead of overwriting restored data
                    t_old = TaskRecord(task_id="tb1", drawing_number="B-01", image_path="b.png")
                    win.tasks = [t_old]
                    win.task_map = {t_old.task_id: t_old}
                    win._save_state()
                    bk = win._active_package.create_backup(max_backups=5)
                    t_stale = TaskRecord(task_id="tb2", drawing_number="B-STALE", image_path="s.png")
                    win.tasks.append(t_stale)
                    win.task_map[t_stale.task_id] = t_stale
                    win._schedule_save_state()
                    win._schedule_excel_export()
                    win._flush_pending_persistence_before_switch(save_state=False, flush_excel=False)
                    self.assertFalse(win._state_dirty)
                    self.assertFalse(win._excel_dirty)
                    self.assertIsNone(win._excel_pending_snapshot)
                    self.assertTrue(bk.is_file())
                    self.assertFalse((pkg_b_dir / "建模与出图进度表.xlsx").exists())
                finally:
                    win.bridge_timer.stop()
                    win.activity_timer.stop()
                    win.close()
                    win.deleteLater()
                    _drain_qt_deletes(app)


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
