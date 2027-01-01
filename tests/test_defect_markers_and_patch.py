"""Unit and headless GUI tests for defect pinpointing, manual red-box marking, and incremental patching."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from bp2sw.antigravity_agent import inline_json_schema
from bp2sw.config import AppConfig
from bp2sw.defect_patch import (
    ScriptPatchApplyError,
    apply_script_patch,
    can_use_incremental_patch,
    cleanup_task_patch_backup,
    create_task_patch_backup,
    crop_defect_regions,
    is_2d_annotation_only_issues,
    merge_incremental_drawing_annotations,
    restore_task_patch_backup,
)
from bp2sw.gui.image_viewer import DefectMarker, ImageViewerWidget
from bp2sw.gui.main_window import MainWindow
from bp2sw.gui.qa_detail_dialog import ManualDefectDialog, QADetailDialog
from bp2sw.schemas import (
    BlueprintSpec,
    DrawingDimensionItem,
    PlateSpec,
    QAIssue,
    QAReport,
    ScriptEditOp,
    ScriptPatchResponse,
    TaskRecord,
    format_qa_issues_for_patch,
)
from bp2sw.sw_engine import BuildOutput
from bp2sw.workers import SolidWorksQueueWorker


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_sample_spec(category: str = "custom_script") -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number="TEST-001",
        part_name="测试支架",
        material="Q235-A",
        category=category,
        plate=PlateSpec(length_mm=100.0, width_mm=60.0, thickness_mm=10.0) if category == "plate_with_holes" else None,
        custom_geometry_summary="基础矩形支架，带安装孔" if category == "custom_script" else None,
    )


def _make_dummy_png(path: Path, size: tuple[int, int] = (800, 600), color: tuple[int, int, int] = (245, 245, 245)) -> str:
    img = Image.new("RGB", size, color)
    img.save(path, format="PNG")
    img.close()
    return str(path)


def _contains_key_recursive(obj: object, target_key: str) -> bool:
    if isinstance(obj, dict):
        if target_key in obj:
            return True
        return any(_contains_key_recursive(v, target_key) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_key_recursive(item, target_key) for item in obj)
    return False


class TestDefectSchemasAndPatchCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_test_patch_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_qa_issue_validation_and_legacy_compat(self) -> None:
        # Legacy JSON without new fields
        legacy = QAIssue.model_validate({"severity": "warning", "description": "孔位偏差"})
        self.assertIsNone(legacy.bbox_orig)
        self.assertIsNone(legacy.bbox_gen)
        self.assertEqual(legacy.defect_type, "")
        self.assertEqual(legacy.source, "ai")

        # Clamping & coordinate swap
        iss = QAIssue.model_validate(
            {
                "severity": "critical",
                "description": "漏画倒角",
                "category": "3D几何",
                "bbox_orig": [500, 1200, -10, 100],
                "bbox_gen": [200.4, 300.6, 150.2, 100.1],
                "defect_type": "少孔漏槽",
                "source": "人工标记",
            }
        )
        self.assertEqual(iss.category, "geometry_3d")
        self.assertEqual(iss.bbox_orig, [0, 100, 500, 1000])
        self.assertEqual(iss.bbox_gen, [150, 100, 200, 301])
        self.assertEqual(iss.defect_type, "missing_feature")
        self.assertEqual(iss.source, "manual")

        # Degenerate, bool, non-finite, malformed bboxes -> None
        for bad in (None, "", [], [10, 20, 12, 50], [10, 20, 100, 22], [True, 0, 100, 100], [0, float("nan"), 100, 100], [1, 2, 3]):
            x = QAIssue.model_validate({"severity": "info", "description": "x", "bbox_orig": bad})
            self.assertIsNone(x.bbox_orig, msg=f"expected None for {bad!r}")

        formatted = format_qa_issues_for_patch([iss])
        self.assertIn("#1", formatted)
        self.assertIn("严重", formatted)
        self.assertIn("3D几何", formatted)
        self.assertIn("漏特征", formatted)
        self.assertIn("人工", formatted)
        self.assertIn("[0,100,500,1000]", formatted)

    def test_inlined_schemas_are_ref_free(self) -> None:
        qa_schema = inline_json_schema(QAReport.model_json_schema())
        patch_schema = inline_json_schema(ScriptPatchResponse.model_json_schema())
        self.assertFalse(_contains_key_recursive(qa_schema, "$ref"))
        self.assertFalse(_contains_key_recursive(qa_schema, "$defs"))
        self.assertFalse(_contains_key_recursive(patch_schema, "$ref"))
        self.assertFalse(_contains_key_recursive(patch_schema, "$defs"))
        self.assertIn("properties", qa_schema)
        self.assertIn("properties", patch_schema)
        self.assertIn("mode", patch_schema["properties"])

    def test_crop_defect_regions_padded_upscaled_and_non_mutating(self) -> None:
        src = Path(_make_dummy_png(self.tmp_dir / "orig.png", size=(1000, 800)))
        before_bytes = src.read_bytes()
        issues = [
            QAIssue(
                severity="critical",
                description="右下角漏了 M6 螺纹孔",
                category="geometry_3d",
                defect_type="missing_feature",
                bbox_orig=[700, 750, 780, 830],
            ),
            QAIssue(
                severity="warning",
                description="无框问题",
                category="drawing_2d",
            ),
        ]
        ov_path, crops = crop_defect_regions(str(src), 0, issues, str(self.tmp_dir / "crops"))
        self.assertTrue(os.path.isfile(ov_path))
        self.assertEqual(len(crops), 1)
        self.assertTrue(os.path.isfile(crops[0].crop_path))
        self.assertEqual(crops[0].index, 1)
        # Small box (~80x64 px + pad) gets upscaled 2x via LANCZOS
        self.assertGreaterEqual(max(crops[0].width, crops[0].height), 250)
        # Source file is never mutated
        self.assertEqual(src.read_bytes(), before_bytes)

        # No bbox_orig still creates clean overview and returns empty crop list
        ov2, crops2 = crop_defect_regions(str(src), 0, [issues[1]], str(self.tmp_dir / "crops_empty"))
        self.assertTrue(os.path.isfile(ov2))
        self.assertEqual(crops2, [])

    def test_apply_script_patch_modes_and_security(self) -> None:
        base = "d = 0.020\nselect_plane(doc, ['前视基准面'])\n# main body\n"

        # Append mode (with markdown fence stripping + auto EditRebuild3)
        merged_a, tag_a = apply_script_patch(
            base,
            ScriptPatchResponse(
                explanation="补切通孔",
                mode="append",
                append_code="```python\nx = d / 2.0\n```",
            ),
        )
        self.assertEqual(tag_a, "append")
        self.assertIn("# === 局部增量补丁 ===", merged_a)
        self.assertIn("x = d / 2.0", merged_a)
        self.assertIn("unwrap(doc.EditRebuild3)", merged_a)

        # Edit mode (unique replace + append)
        merged_e, tag_e = apply_script_patch(
            base,
            ScriptPatchResponse(
                explanation="修改孔径并追加倒角",
                mode="edit",
                edits=[ScriptEditOp(search="d = 0.020", replace="d = 0.024")],
                append_code="y = d + 0.002",
            ),
        )
        self.assertEqual(tag_e, "edit(1)+append")
        self.assertIn("d = 0.024", merged_e)
        self.assertIn("y = d + 0.002", merged_e)

        # Ambiguity rejection (count > 1)
        with self.assertRaises(ScriptPatchApplyError):
            apply_script_patch(
                "a = 1\na = 1\n",
                ScriptPatchResponse(
                    explanation="歧义替换",
                    mode="edit",
                    edits=[ScriptEditOp(search="a = 1", replace="a = 2")],
                ),
            )

        # Missing search rejection
        with self.assertRaises(ScriptPatchApplyError):
            apply_script_patch(
                base,
                ScriptPatchResponse(
                    explanation="无匹配",
                    mode="edit",
                    edits=[ScriptEditOp(search="not_present_xyz", replace="x = 1")],
                ),
            )

        # AST sandbox rejections
        for bad_code in ("import os\nx = 1", "z = ().__class__"):
            with self.assertRaises(ScriptPatchApplyError):
                apply_script_patch(
                    base,
                    ScriptPatchResponse(explanation="unsafe", mode="append", append_code=bad_code),
                )

        # Full mode
        merged_f, tag_f = apply_script_patch(
            base,
            ScriptPatchResponse(
                explanation="全量重排",
                mode="full",
                full_python_code="val = 0.05\nunwrap(doc.EditRebuild3)",
            ),
        )
        self.assertEqual(tag_f, "full")
        self.assertIn("val = 0.05", merged_f)

        # No-op rejection when no annotations
        with self.assertRaises(ScriptPatchApplyError):
            apply_script_patch(base, ScriptPatchResponse(explanation="empty", mode="append", append_code=""))

        # Deduplication helper
        a1 = DrawingDimensionItem(label="Φ20", value_mm=20.0, notes="主孔")
        a2 = DrawingDimensionItem(label="Φ20", value_mm=20.0, notes="主孔")
        a3 = DrawingDimensionItem(label="C2", value_mm=2.0, notes="倒角")
        merged_anns = merge_incremental_drawing_annotations([a1], [a2, a3])
        self.assertEqual(len(merged_anns), 2)

    def test_eligibility_and_2d_only_helpers(self) -> None:
        spec_c = _make_sample_spec("custom_script")
        part_file = self.tmp_dir / "p.SLDPRT"
        part_file.write_bytes(b"solid")

        iss_2d = QAIssue(severity="warning", description="漏标长度", category="drawing_2d", defect_type="missing_annotation")
        iss_3d = QAIssue(severity="critical", description="漏画孔", category="geometry_3d", defect_type="missing_feature")
        self.assertTrue(is_2d_annotation_only_issues([iss_2d]))
        self.assertFalse(is_2d_annotation_only_issues([iss_2d, iss_3d]))
        self.assertFalse(is_2d_annotation_only_issues([]))

        t = TaskRecord(
            task_id="t1",
            image_path="x.png",
            spec_json=spec_c.model_dump_json(),
            custom_script="x = 1",
            qa_3d_score=45,
        )
        ok_low, reason_low = can_use_incremental_patch(t, [iss_3d], force_incremental=False)
        self.assertFalse(ok_low)
        self.assertIn("55", reason_low)
        ok_forced, _ = can_use_incremental_patch(t, [iss_3d], force_incremental=True)
        self.assertTrue(ok_forced)

        t_2d = TaskRecord(
            task_id="t2",
            image_path="x.png",
            spec_json=spec_c.model_dump_json(),
            custom_script="",
            part_path=str(part_file),
            qa_3d_score=90,
        )
        ok_2d, _ = can_use_incremental_patch(t_2d, [iss_2d], force_incremental=False)
        self.assertTrue(ok_2d)

    def test_task_patch_backup_and_restore_roundtrip(self) -> None:
        part_file = self.tmp_dir / "part.SLDPRT"
        drw_file = self.tmp_dir / "part.SLDDRW"
        part_file.write_bytes(b"ORIGINAL_PART")
        drw_file.write_bytes(b"ORIGINAL_DRW")
        task = TaskRecord(
            task_id="t-bk-1",
            image_path="orig.png",
            spec_json='{"a":1}',
            custom_script="orig_script = 1",
            qa_score=82,
            qa_3d_score=82,
            qa_2d_score=75,
            qa_status="未通过(82)",
            qa_summary="old sum",
            sw_status="完成",
            part_path=str(part_file),
            drawing_path=str(drw_file),
        )
        backup = create_task_patch_backup(task, str(self.tmp_dir / "out"))

        # Mutate both files and task fields
        part_file.write_bytes(b"BROKEN_PART")
        drw_file.write_bytes(b"BROKEN_DRW")
        task.custom_script = "broken_script = 2"
        task.qa_3d_score = 60
        task.sw_status = "失败"

        ok, failed = restore_task_patch_backup(task, backup)
        self.assertTrue(ok)
        self.assertEqual(failed, [])
        self.assertEqual(part_file.read_bytes(), b"ORIGINAL_PART")
        self.assertEqual(drw_file.read_bytes(), b"ORIGINAL_DRW")
        self.assertEqual(task.custom_script, "orig_script = 1")
        self.assertEqual(task.qa_3d_score, 82)
        self.assertEqual(task.sw_status, "完成")

        # (c) Simulated os.replace failure returns (False, [...]) and leaves metadata/backup intact
        part_file.write_bytes(b"LOCKED_PART")
        task.custom_script = "patched_script = 3"
        task.qa_3d_score = 70
        with patch("bp2sw.defect_patch.os.replace", side_effect=OSError("file locked")):
            ok_fail, failed_list = restore_task_patch_backup(task, backup)
        self.assertFalse(ok_fail)
        self.assertGreaterEqual(len(failed_list), 1)
        self.assertEqual(task.custom_script, "patched_script = 3")
        self.assertEqual(task.qa_3d_score, 70)
        self.assertTrue(os.path.isdir(backup.backup_dir))

        cleanup_task_patch_backup(backup)
        self.assertFalse(os.path.exists(backup.backup_dir))

    def test_apply_script_patch_noop_edit_and_comment_editrebuild3(self) -> None:
        base = "d = 0.020\n# EditRebuild3 is mentioned only in a comment\n"
        # (d) No-op mode="edit" (search == replace) must be rejected when no annotations
        with self.assertRaises(ScriptPatchApplyError):
            apply_script_patch(
                base,
                ScriptPatchResponse(
                    explanation="无实质改动",
                    mode="edit",
                    edits=[ScriptEditOp(search="d = 0.020", replace="d = 0.020")],
                ),
            )
        # Comment mentioning EditRebuild3 must NOT suppress automatic unwrap(doc.EditRebuild3)
        merged, tag = apply_script_patch(
            base,
            ScriptPatchResponse(
                explanation="改直径",
                mode="edit",
                edits=[ScriptEditOp(search="d = 0.020", replace="d = 0.025")],
            ),
        )
        self.assertEqual(tag, "edit(1)")
        self.assertIn("unwrap(doc.EditRebuild3)", merged)

    def test_composite_sheet_qa_prompt_omits_bboxes(self) -> None:
        from bp2sw.openai_agent import _build_qa_composite_prompt
        spec = _make_sample_spec("custom_script")
        prompt = _build_qa_composite_prompt(has_drw=True, has_3d=True, spec=spec, has_dual_3d=True)
        self.assertIn("null", prompt)
        self.assertIn("多宫格拼接图回退模式", prompt)
        self.assertNotIn("严格基于【原图1：扶正后完整原始蓝图】", prompt)

        # Also check AntigravityCLIAgent composite fallback prompt mentions null bboxes
        src_agy = Path("bp2sw/antigravity_agent.py").read_text(encoding="utf-8")
        self.assertIn("由于当前为多宫格拼接图回退模式", src_agy)


class TestWorkerPatchDispatch(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_qapp()
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_test_wk_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_patch_3d_bypasses_analyze_crops_merges_and_updates_spec(self) -> None:
        img_path = _make_dummy_png(self.tmp_dir / "bp.png", size=(600, 400))
        spec = _make_sample_spec("custom_script")
        task = TaskRecord(
            task_id="wk-1",
            drawing_number="TEST-001",
            part_name="测试支架",
            image_path=img_path,
            spec_json=spec.model_dump_json(),
            custom_script="d = 0.010\n",
            qa_3d_score=80,
            sw_status="完成",
        )
        cfg = AppConfig(
            ai_engine="openai_api",
            openai_api_key="test-key",
            output_dir=str(self.tmp_dir / "out"),
            auto_repair_script_retries=0,
        )
        worker = SolidWorksQueueWorker(cfg)
        issue = QAIssue(
            severity="critical",
            description="左侧漏了 Ø8 通孔",
            category="geometry_3d",
            defect_type="missing_feature",
            bbox_orig=[200, 100, 400, 300],
            source="manual",
        )
        worker.enqueue_build(
            task,
            high_priority=True,
            repair_mode="patch_3d",
            patch_payload={"target_issues": [issue.model_dump()], "force_incremental": True},
        )
        worker._task_repair_modes["wk-1"] = "patch_3d"
        worker._task_patch_payloads["wk-1"] = {"target_issues": [issue.model_dump()]}

        captured: dict = {}

        class _FakeAgent:
            def patch_custom_sw_script(self, s, base_script, defect_instructions, **kwargs):
                captured["base_script"] = base_script
                captured["defect_instructions"] = defect_instructions
                captured["overview_exists"] = os.path.isfile(kwargs.get("overview_image_path", ""))
                captured["crop_count"] = len(kwargs.get("crop_image_paths", ()))
                return ScriptPatchResponse(
                    explanation="追加 Ø8 通孔",
                    mode="append",
                    append_code="r = 0.004",
                    add_drawing_annotations=[DrawingDimensionItem(label="Φ8", value_mm=8.0, notes="通孔")],
                )

            def drain_usage_stats(self):
                return None

        finished_events: list = []
        worker.task_finished.connect(lambda tid, out, scr: finished_events.append((tid, out, scr)))

        def _fake_build(engine, sp, **kwargs):
            captured["built_script"] = kwargs.get("custom_script", "")
            captured["built_spec"] = sp
            return BuildOutput(
                part_path=str(self.tmp_dir / "p.SLDPRT"),
                drawing_path=str(self.tmp_dir / "p.SLDDRW"),
                pdf_path=str(self.tmp_dir / "p.pdf"),
                preview_3d_path="",
                preview_drw_path="",
                calculated_mass_kg=1.25,
                features=["Boss"],
                log_lines=[],
            )

        with patch("bp2sw.workers._make_agent", return_value=_FakeAgent()), patch(
            "bp2sw.workers._call_build_part_and_drawing", side_effect=_fake_build
        ):
            worker._execute_build_task(
                engine=MagicMock(),
                task=task,
                cmd_cfg=cfg,
                cmd_gen=worker._build_generation,
                cmd_cancel=threading.Event(),
                worker_idx=0,
                ensure_connected_cb=lambda: (True, "ok"),
            )

        self.assertTrue(captured["overview_exists"])
        self.assertEqual(captured["crop_count"], 1)
        self.assertIn("r = 0.004", captured["built_script"])
        self.assertIn("unwrap(doc.EditRebuild3)", captured["built_script"])
        self.assertEqual(len(finished_events), 1)
        _tid, out, final_script = finished_events[0]
        self.assertTrue(out.patched_incremental)
        self.assertTrue(bool(out.updated_spec_json))
        upd_spec = BlueprintSpec.model_validate_json(out.updated_spec_json)
        self.assertTrue(any(a.label == "Φ8" for a in upd_spec.drawing_annotations))
        self.assertIn("r = 0.004", final_script)

    def test_patch_3d_annotation_only_tag_routes_to_rebuild_drawing_only(self) -> None:
        # (e) patch_tag == "annotation_only" routes to rebuild_drawing_only even when issue category == ""
        img_path = _make_dummy_png(self.tmp_dir / "bp2.png", size=(600, 400))
        part_file = self.tmp_dir / "existing.SLDPRT"
        part_file.write_bytes(b"SOLID")
        spec = _make_sample_spec("custom_script")
        task = TaskRecord(
            task_id="wk-ann",
            drawing_number="TEST-ANN",
            part_name="测试支架",
            image_path=img_path,
            part_path=str(part_file),
            spec_json=spec.model_dump_json(),
            custom_script="d = 0.010\n",
            qa_3d_score=85,
            sw_status="完成",
        )
        cfg = AppConfig(
            ai_engine="openai_api",
            openai_api_key="test-key",
            output_dir=str(self.tmp_dir / "out"),
            auto_repair_script_retries=0,
        )
        worker = SolidWorksQueueWorker(cfg)
        issue_uncategorized = QAIssue(severity="warning", description="补充标注", category="")
        worker.enqueue_build(
            task,
            high_priority=True,
            repair_mode="patch_3d",
            patch_payload={"target_issues": [issue_uncategorized.model_dump()], "force_incremental": True},
        )
        worker._task_repair_modes["wk-ann"] = "patch_3d"
        worker._task_patch_payloads["wk-ann"] = {"target_issues": [issue_uncategorized.model_dump()]}

        class _FakeAnnAgent:
            def patch_custom_sw_script(self, s, base_script, defect_instructions, **kwargs):
                return ScriptPatchResponse(
                    explanation="仅补充 2D 标注",
                    mode="append",
                    append_code="",
                    add_drawing_annotations=[DrawingDimensionItem(label="R3", value_mm=3.0, notes="圆角")],
                )

            def drain_usage_stats(self):
                return None

        mock_engine = MagicMock()
        mock_engine.rebuild_drawing_only.return_value = BuildOutput(
            part_path=str(part_file),
            drawing_path=str(self.tmp_dir / "p.SLDDRW"),
            pdf_path=str(self.tmp_dir / "p.pdf"),
            preview_3d_path="",
            preview_drw_path="",
            calculated_mass_kg=1.0,
            features=["Boss"],
            log_lines=[],
            drawing_only=True,
        )
        finished_events: list = []
        worker.task_finished.connect(lambda tid, out, scr: finished_events.append((tid, out, scr)))

        with patch("bp2sw.workers._make_agent", return_value=_FakeAnnAgent()), patch(
            "bp2sw.workers._call_build_part_and_drawing"
        ) as mock_full_build:
            worker._execute_build_task(
                engine=mock_engine,
                task=task,
                cmd_cfg=cfg,
                cmd_gen=worker._build_generation,
                cmd_cancel=threading.Event(),
                worker_idx=0,
                ensure_connected_cb=lambda: (True, "ok"),
            )

        mock_full_build.assert_not_called()
        mock_engine.rebuild_drawing_only.assert_called_once()
        self.assertEqual(len(finished_events), 1)
        _tid, out, _scr = finished_events[0]
        self.assertTrue(out.patched_incremental)
        self.assertIn("R3", out.updated_spec_json)


class TestImageViewerAndDialogs(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_qapp()
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_test_gui_"))
        self.img_path = _make_dummy_png(self.tmp_dir / "bp.png", size=(500, 400))

    def tearDown(self) -> None:
        ImageViewerWidget.shutdown_preview_pool(timeout_ms=1000)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_image_viewer_markers_async_race_drag_and_clear(self) -> None:
        viewer = ImageViewerWidget(allow_draw_box=True)
        viewer.resize(520, 420)
        viewer.show()
        QApplication.processEvents()

        # Call set_markers BEFORE async image finishes applying -> must render inside _apply_qimage
        mk = DefectMarker(index=1, bbox=(100, 200, 400, 600), label="#1 漏孔", severity="critical", source="ai")
        viewer.set_markers([mk])
        self.assertEqual(len(viewer._marker_items), 0)

        qimg = QImage(500, 400, QImage.Format.Format_RGB888)
        qimg.fill(Qt.GlobalColor.white)
        viewer._apply_qimage(self.img_path, 0, qimg)
        self.assertGreaterEqual(len(viewer._marker_items), 3)

        # Highlight & zoom
        viewer.highlight_marker(1, zoom_to=True)
        self.assertEqual(viewer._highlighted_marker_idx, 1)

        # Clicking an existing marker emits marker_clicked
        clicked_ids: list[int] = []
        viewer.marker_clicked.connect(clicked_ids.append)
        rect_item = viewer._marker_rect_by_idx[1]
        center_vp = viewer.view.mapFromScene(rect_item.rect().center())
        QTest.mouseClick(viewer.view.viewport(), Qt.MouseButton.LeftButton, pos=center_vp)
        self.assertEqual(clicked_ids, [1])

        # Draw-box mode drag emits normalized [y1, x1, y2, x2]
        drawn: list[tuple[int, int, int, int]] = []
        viewer.box_drawn.connect(lambda y1, x1, y2, x2: drawn.append((y1, x1, y2, x2)))
        viewer.set_draw_box_mode(True)
        p1 = viewer.view.mapFromScene(50, 40)
        p2 = viewer.view.mapFromScene(250, 240)
        QTest.mousePress(viewer.view.viewport(), Qt.MouseButton.LeftButton, pos=p1)
        QTest.mouseMove(viewer.view.viewport(), pos=p2)
        QTest.mouseRelease(viewer.view.viewport(), Qt.MouseButton.LeftButton, pos=p2)
        self.assertEqual(len(drawn), 1)
        y1, x1, y2, x2 = drawn[0]
        self.assertTrue(0 <= y1 < y2 <= 1000)
        self.assertTrue(0 <= x1 < x2 <= 1000)

        # Escape exits draw mode
        QTest.keyClick(viewer.view, Qt.Key.Key_Escape)
        self.assertFalse(viewer._btn_draw_box.isChecked())

        # Clear safely removes marker items
        viewer.clear()
        self.assertEqual(len(viewer._marker_items), 0)
        self.assertEqual(len(viewer._markers), 0)
        viewer.close()

    def test_qa_detail_dialog_markers_sync_and_patch_action(self) -> None:
        spec = _make_sample_spec("custom_script")
        issues = [
            QAIssue(
                severity="critical",
                description="缺少定位孔",
                category="geometry_3d",
                defect_type="missing_feature",
                bbox_orig=[100, 100, 300, 300],
                bbox_gen=[120, 120, 320, 320],
            )
        ]
        task = TaskRecord(
            task_id="dlg-1",
            drawing_number="TEST-002",
            image_path=self.img_path,
            preview_drw_path=self.img_path,
            spec_json=spec.model_dump_json(),
            custom_script="a = 1",
            qa_issues_json=json.dumps([i.model_dump() for i in issues], ensure_ascii=False),
        )
        dlg = QADetailDialog(task)
        try:
            self.assertEqual(len(dlg.viewer_orig._markers), 1)
            self.assertEqual(len(dlg.viewer_drw._markers), 1)
            dlg._on_issue_row_clicked(0, 0)
            self.assertEqual(dlg.viewer_orig._highlighted_marker_idx, 1)
            self.assertEqual(dlg.viewer_drw._highlighted_marker_idx, 1)

            dlg.btn_rework_3d.click()
            self.assertEqual(dlg.selected_action, "rework_3d")

            dlg.btn_patch_3d.click()
            self.assertEqual(dlg.selected_action, "patch_3d")
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_main_window_manual_box_patch_rollback_and_regression(self) -> None:
        part_file = self.tmp_dir / "part.SLDPRT"
        part_file.write_bytes(b"PRE_PATCH_SOLID")
        spec = _make_sample_spec("custom_script")
        task = TaskRecord(
            task_id="mw-1",
            drawing_number="TEST-MW-1",
            part_name="支架",
            image_path=self.img_path,
            preview_drw_path=self.img_path,
            part_path=str(part_file),
            spec_json=spec.model_dump_json(),
            custom_script="base_val = 1",
            qa_score=82,
            qa_3d_score=82,
            qa_2d_score=80,
            qa_status="未通过(82)",
            sw_status="完成",
        )

        # Use isolated temp config so real ~/.bp2sw_gui_config.json is never touched
        fake_cfg = AppConfig(
            ai_engine="openai_api",
            openai_api_key="test-key",
            output_dir=str(self.tmp_dir / "out"),
            auto_qa_after_sw=False,
        )
        with patch("bp2sw.gui.main_window.AppConfig.load", return_value=fake_cfg), patch.object(
            MainWindow, "_start_sw_worker", lambda self: None
        ) if hasattr(MainWindow, "_start_sw_worker") else patch(
            "bp2sw.gui.main_window.SolidWorksQueueWorker.start", lambda self: None
        ):
            win = MainWindow(skip_startup_restore=True, skip_auto_update_check=True)
            try:
                win.cfg = fake_cfg
                win.sw_worker = MagicMock()
                win.sw_worker.active_build_task_ids.return_value = set()
                win.sw_worker.active_build_task_id.return_value = None
                win.sw_worker.is_builds_paused.return_value = False
                win.sw_worker.enqueue_build.return_value = True

                win.tasks = [task]
                win.task_map = {task.task_id: task}
                win._populate_table() if hasattr(win, "_populate_table") else None
                win.current_task_id = task.task_id
                win._show_task_details(task)

                # Verify locked attribute names still exist
                for attr in ("viewer_cmp_left", "viewer_cmp_right", "txt_qa_report", "btn_rework_one"):
                    self.assertTrue(hasattr(win, attr))

                # 1. Manual box draw persists manual QAIssue and populates list_qa_issues
                manual_issue = QAIssue(
                    severity="critical",
                    description="漏画 Ø10 安装孔",
                    category="geometry_3d",
                    bbox_orig=[150, 200, 350, 400],
                    defect_type="missing_feature",
                    source="manual",
                )
                with patch("bp2sw.gui.main_window.ManualDefectDialog") as mock_dlg_cls:
                    inst = mock_dlg_cls.return_value
                    inst.exec.return_value = QDialog.DialogCode.Accepted
                    inst.created_issue = manual_issue
                    inst.action = "save"
                    win._on_manual_defect_box_drawn(150, 200, 350, 400)

                self.assertEqual(win.list_qa_issues.count(), 1)
                self.assertIn("[手]", win.list_qa_issues.item(0).text())
                self.assertEqual(len(win.viewer_cmp_left._markers), 1)

                # 2. Dispatch patch_3d & verify backup created and SW failure auto-rolls back
                win._run_single_patch_rework()
                win.sw_worker.enqueue_build.assert_called_once()
                enq_kwargs = win.sw_worker.enqueue_build.call_args.kwargs
                self.assertEqual(enq_kwargs.get("repair_mode"), "patch_3d")
                self.assertIn(task.task_id, win._patch_backups)

                # Simulate broken file & SW failure -> auto rollback
                part_file.write_bytes(b"FAILED_PART")
                task.custom_script = "broken_code = 99"
                win._on_sw_failed(task.task_id, "SW crash during patch")
                self.assertEqual(part_file.read_bytes(), b"PRE_PATCH_SOLID")
                self.assertEqual(task.custom_script, "base_val = 1")
                self.assertEqual(task.sw_status, "完成")
                self.assertNotIn(task.task_id, win._patch_backups)

                # 3. Dispatch patch again -> SW succeeds -> QA 3D score regresses 82 -> 68 -> auto rollback
                win.sw_worker.enqueue_build.reset_mock()
                win._run_single_patch_rework()
                self.assertIn(task.task_id, win._patch_backups)
                part_file.write_bytes(b"REGRESSED_PART")
                upd_spec = spec.model_copy(
                    update={"drawing_annotations": [DrawingDimensionItem(label="Φ10", value_mm=10.0)]}
                )
                out = BuildOutput(
                    part_path=str(part_file),
                    drawing_path="",
                    pdf_path="",
                    preview_3d_path="",
                    preview_drw_path="",
                    calculated_mass_kg=1.0,
                    features=[],
                    log_lines=[],
                    updated_spec_json=upd_spec.model_dump_json(),
                    patched_incremental=True,
                )
                win._on_sw_finished(task.task_id, out, "patched_code = 2")
                self.assertIn(task.task_id, win._awaiting_patch_qa)
                self.assertIn("Φ10", task.spec_json)

                regressed_report = QAReport(
                    passed=False,
                    score=68,
                    geometry_3d_score=68,
                    drawing_2d_score=75,
                    summary="补丁导致主体破损",
                    issues=[],
                )
                win._on_qa_finished(task.task_id, regressed_report)
                self.assertEqual(part_file.read_bytes(), b"PRE_PATCH_SOLID")
                self.assertEqual(task.custom_script, "base_val = 1")
                self.assertEqual(task.qa_3d_score, 82)
                self.assertNotIn(task.task_id, win._patch_backups)
                self.assertNotIn(task.task_id, win._awaiting_patch_qa)

                # (a) Non-patch build failure with stale _patch_backups must NOT auto-rollback
                win._patch_backups[task.task_id] = create_task_patch_backup(task, str(self.tmp_dir / "out"))
                task.sw_status = "建模中..."
                part_file.write_bytes(b"NON_PATCH_PART")
                win._on_sw_failed(task.task_id, "regular build failed")
                self.assertEqual(task.sw_status, "失败")
                self.assertEqual(part_file.read_bytes(), b"NON_PATCH_PART")
                self.assertIn(task.task_id, win._patch_backups)
                win._clear_patch_backup(task.task_id)

                # (b) enqueue_build() returning False rolls back fields and cleans up backup
                task.sw_status = "完成"
                task.qa_status = "未通过(82)"
                task.qa_repair_round = 1
                win.sw_worker.enqueue_build.reset_mock()
                win.sw_worker.enqueue_build.return_value = False
                win._run_single_patch_rework()
                self.assertEqual(task.qa_repair_round, 1)
                self.assertEqual(task.qa_status, "未通过(82)")
                self.assertEqual(task.sw_status, "完成")
                self.assertNotIn(task.task_id, win._patch_backups)
                self.assertNotIn(task.task_id, win._active_patch_builds)

                # Coalesced non-patch override (was_pending=True, enqueue_build -> False) clears stale patch state
                win._patch_backups[task.task_id] = create_task_patch_backup(task, str(self.tmp_dir / "out"))
                win._active_patch_builds.add(task.task_id)
                task.sw_status = "排队中"
                win.sw_worker.enqueue_build.reset_mock()
                win.sw_worker.enqueue_build.return_value = False
                win._dispatch_sw([task], high_priority=True, repair_mode="rebuild_3d")
                self.assertNotIn(task.task_id, win._active_patch_builds)
                self.assertNotIn(task.task_id, win._patch_backups)
            finally:
                win.close()
                win.deleteLater()


if __name__ == "__main__":
    unittest.main()
