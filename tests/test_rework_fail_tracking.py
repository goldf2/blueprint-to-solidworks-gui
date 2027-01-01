"""Tests for persistent post-rework failure accumulation and lesson extraction."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import openpyxl
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from bp2sw.config import AppConfig
from bp2sw.defect_patch import (
    build_rework_lessons_summary,
    create_task_patch_backup,
    export_rework_lessons_report,
    restore_task_patch_backup,
)
from bp2sw.excel_tracker import export_progress_excel
from bp2sw.gui.main_window import MainWindow, _normalize_loaded_task_statuses
from bp2sw.gui.qa_detail_dialog import QADetailDialog
from bp2sw.physics_validator import validate_blueprint_spec
from bp2sw.project_store import (
    load_folder_manifest,
    reconcile_imported_tasks,
    save_folder_manifest,
)
from bp2sw.schemas import (
    BlueprintSpec,
    PlateSpec,
    QAIssue,
    QAReport,
    REWORK_FAIL_HISTORY_MAX,
    TaskRecord,
    record_task_rework_failure,
)
from bp2sw.sidecar_store import hydrate_task_from_sidecar, save_sidecar_json
from bp2sw.sw_engine import BuildOutput


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_sample_spec(dno: str = "DEMO-001", category: str = "custom_script") -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number=dno,
        part_name="示例支架",
        material="Q235-A",
        category=category,
        plate=(
            PlateSpec(length_mm=100.0, width_mm=60.0, thickness_mm=10.0)
            if category == "plate_with_holes"
            else None
        ),
        custom_geometry_summary="基础矩形支架，含安装孔" if category == "custom_script" else None,
    )


def _make_dummy_png(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 240), (240, 240, 240))
    img.save(path, format="PNG")
    img.close()
    return str(path)


def _make_qa_report(
    passed: bool,
    score: int,
    *,
    score_3d: int | None = None,
    score_2d: int | None = None,
    summary: str = "质检摘要",
    issues: list[QAIssue] | None = None,
) -> QAReport:
    return QAReport(
        passed=passed,
        score=score,
        geometry_3d_score=score if score_3d is None else score_3d,
        drawing_2d_score=score if score_2d is None else score_2d,
        summary=summary,
        issues=issues or [],
    )


class TestReworkFailTrackingCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_test_rwfail_"))
        self.img_path = _make_dummy_png(self.tmp_dir / "DEMO-001.png")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_task_record_backward_compat_and_validation(self) -> None:
        legacy = TaskRecord.model_validate(
            {
                "task_id": "legacy-1",
                "image_path": self.img_path,
            }
        )
        self.assertEqual(legacy.rework_fail_count, 0)
        self.assertEqual(legacy.rework_fail_history, [])
        self.assertFalse(legacy.rework_awaiting_qa)
        self.assertEqual(legacy.rework_last_kind, "")

        raw_hist = ["bad", 123, None] + [{"idx": i, "kind": "full_rework"} for i in range(25)]
        dirty = TaskRecord.model_validate(
            {
                "task_id": "dirty-1",
                "image_path": self.img_path,
                "rework_fail_count": -7,
                "rework_fail_history": raw_hist,
                "rework_awaiting_qa": "false",
                "rework_last_kind": "bogus_kind",
            }
        )
        self.assertEqual(dirty.rework_fail_count, 0)
        self.assertEqual(len(dirty.rework_fail_history), REWORK_FAIL_HISTORY_MAX)
        self.assertEqual(dirty.rework_fail_history[0]["idx"], 5)
        self.assertEqual(dirty.rework_fail_history[-1]["idx"], 24)
        self.assertFalse(dirty.rework_awaiting_qa)
        self.assertEqual(dirty.rework_last_kind, "")

        for bad_count in (True, "abc", float("nan"), None):
            t = TaskRecord.model_validate(
                {
                    "task_id": "bad-c",
                    "image_path": self.img_path,
                    "rework_fail_count": bad_count,
                    "rework_fail_history": "not-a-list",
                    "rework_last_kind": "patch_3d",
                    "rework_awaiting_qa": "true",
                }
            )
            self.assertEqual(t.rework_fail_count, 0)
            self.assertEqual(t.rework_fail_history, [])
            self.assertEqual(t.rework_last_kind, "patch_3d")
            self.assertTrue(t.rework_awaiting_qa)

    def test_02_record_helper_accumulation_dedup_and_cap(self) -> None:
        task = TaskRecord(
            task_id="acc-1",
            image_path=self.img_path,
            rework_awaiting_qa=True,
            rework_last_kind="patch_3d",
        )
        issues = [
            QAIssue(severity="critical", description="漏孔", defect_type="missing_feature"),
            QAIssue(severity="warning", description="漏孔2", defect_type="missing_feature"),
            QAIssue(severity="warning", description="尺寸偏差", defect_type="wrong_dimension"),
            QAIssue(severity="info", description="说明", defect_type=""),
        ]
        long_summary = "A" * 400
        cnt = record_task_rework_failure(
            task,
            kind="patch_3d",
            qa_score=55,
            qa_3d_score=50,
            qa_2d_score=65,
            model="model-alpha",
            issues=issues,
            summary=long_summary,
        )
        self.assertEqual(cnt, 1)
        self.assertEqual(task.rework_fail_count, 1)
        self.assertFalse(task.rework_awaiting_qa)
        self.assertEqual(task.rework_last_kind, "")
        rec = task.rework_fail_history[0]
        self.assertEqual(rec["kind"], "patch_3d")
        self.assertEqual(rec["defect_types"], ["missing_feature", "wrong_dimension"])
        self.assertEqual(rec["model"], "model-alpha")
        self.assertEqual(len(rec["summary"]), 240)
        self.assertTrue(rec["at"])

        for i in range(2, 26):
            cnt = record_task_rework_failure(task, kind="full_rework", qa_score=40 + i, summary=f"fail-{i}")
        self.assertEqual(cnt, 25)
        self.assertEqual(task.rework_fail_count, 25)
        self.assertEqual(len(task.rework_fail_history), REWORK_FAIL_HISTORY_MAX)
        self.assertEqual(task.rework_fail_history[0]["summary"], "fail-6")
        self.assertEqual(task.rework_fail_history[-1]["summary"], "fail-25")

    def test_04_persistence_survives_state_manifest_and_sidecar(self) -> None:
        src_dir = self.tmp_dir / "drawings"
        src_file = src_dir / "P-100.png"
        src_str = _make_dummy_png(src_file)
        spec = _make_sample_spec("P-100", "plate_with_holes")
        task = TaskRecord(
            task_id="pers-1",
            drawing_number="P-100",
            part_name="底板",
            source_path=src_str,
            image_path=src_str,
            spec_json=spec.model_dump_json(),
            analyze_status="完成",
            sw_status="完成",
            qa_status="待复检",
            rework_awaiting_qa=True,
            rework_last_kind="reannotate_2d",
        )
        record_task_rework_failure(
            task,
            kind="full_rework",
            qa_score=60,
            qa_3d_score=58,
            qa_2d_score=62,
            model="model-x",
            issues=[QAIssue(severity="critical", description="漏孔", defect_type="missing_feature")],
            summary="首轮返工未过",
        )
        task.rework_awaiting_qa = True
        task.rework_last_kind = "reannotate_2d"

        # 1. bp2sw_project_state.json roundtrip
        state_json = json.loads(json.dumps([task.model_dump()], ensure_ascii=False))
        reloaded_state = TaskRecord.model_validate(state_json[0])
        _normalize_loaded_task_statuses(reloaded_state)
        self.assertEqual(reloaded_state.rework_fail_count, 1)
        self.assertEqual(len(reloaded_state.rework_fail_history), 1)
        self.assertTrue(reloaded_state.rework_awaiting_qa)
        self.assertEqual(reloaded_state.rework_last_kind, "reannotate_2d")

        # 2. .bp2sw_folder.json roundtrip
        ok, err = save_folder_manifest(src_dir, [task], merge_existing=False)
        self.assertTrue(ok, err)
        manifest = load_folder_manifest(src_dir)
        self.assertIsNotNone(manifest)
        entry = manifest["files"]["P-100.png"]
        self.assertEqual(entry["rework_fail_count"], 1)
        self.assertTrue(entry["rework_awaiting_qa"])
        self.assertEqual(entry["rework_last_kind"], "reannotate_2d")

        fresh_manifest_task = TaskRecord(
            task_id="pers-m",
            source_path=src_str,
            image_path=src_str,
        )
        reconcile_imported_tasks([fresh_manifest_task], folder_manifests_by_dir={str(src_dir): manifest})
        self.assertEqual(fresh_manifest_task.rework_fail_count, 1)
        self.assertEqual(len(fresh_manifest_task.rework_fail_history), 1)
        self.assertTrue(fresh_manifest_task.rework_awaiting_qa)
        self.assertEqual(fresh_manifest_task.rework_last_kind, "reannotate_2d")

        # 3. .bp2sw.json sidecar roundtrip
        ok_sc, err_sc = save_sidecar_json(task)
        self.assertTrue(ok_sc, err_sc)
        fresh_sc_task = TaskRecord(
            task_id="pers-s",
            source_path=src_str,
            image_path=src_str,
        )
        self.assertTrue(hydrate_task_from_sidecar(fresh_sc_task))
        self.assertEqual(fresh_sc_task.rework_fail_count, 1)
        self.assertEqual(len(fresh_sc_task.rework_fail_history), 1)
        self.assertTrue(fresh_sc_task.rework_awaiting_qa)
        self.assertEqual(fresh_sc_task.rework_last_kind, "reannotate_2d")


class TestReworkFailTrackingMainWindow(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_qapp()
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_test_rwmw_"))
        self.img_path = _make_dummy_png(self.tmp_dir / "src" / "DEMO-10.png")
        self.part_file = self.tmp_dir / "out" / "DEMO-10.SLDPRT"
        self.part_file.parent.mkdir(parents=True, exist_ok=True)
        self.part_file.write_bytes(b"ORIGINAL_SOLID")
        self.spec = _make_sample_spec("DEMO-10", "custom_script")
        self.cfg = AppConfig(
            ai_engine="openai_api",
            openai_api_key="test-key",
            output_dir=str(self.tmp_dir / "out"),
            auto_qa_after_sw=False,
            auto_qa_repair_rounds=0,
            qa_pass_score_threshold=80,
            qa_acceptance_mode="3d_and_2d",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_window(self) -> MainWindow:
        with patch("bp2sw.gui.main_window.AppConfig.load", return_value=self.cfg), patch(
            "bp2sw.gui.main_window.SolidWorksQueueWorker.start", lambda self: None
        ):
            win = MainWindow(skip_startup_restore=True, skip_auto_update_check=True)
        win.cfg = self.cfg
        win.sw_worker = MagicMock()
        win.sw_worker.active_build_task_ids.return_value = set()
        win.sw_worker.active_build_task_id.return_value = None
        win.sw_worker.is_builds_paused.return_value = False
        win.sw_worker.enqueue_build.return_value = True
        win._drain_run_queue = MagicMock()
        return win

    def _make_task(self, tid: str = "t1", dno: str = "DEMO-10") -> TaskRecord:
        return TaskRecord(
            task_id=tid,
            drawing_number=dno,
            part_name="支架",
            source_path=self.img_path,
            image_path=self.img_path,
            preview_drw_path=self.img_path,
            part_path=str(self.part_file),
            spec_json=self.spec.model_dump_json(),
            custom_script="val = 1",
            analyze_status="完成",
            sw_status="完成",
            qa_status="未通过(65)",
            qa_score=65,
            qa_3d_score=65,
            qa_2d_score=65,
            ai_model_used="test-model",
        )

    def test_03_full_rework_cycle_accumulates_and_never_resets_on_pass(self) -> None:
        win = self._make_window()
        try:
            t = self._make_task()
            win.tasks = [t]
            win.task_map = {t.task_id: t}
            win._rebuild_table()
            win.current_task_id = t.task_id

            val = validate_blueprint_spec(self.spec)
            out = BuildOutput(
                part_path=str(self.part_file),
                drawing_path="",
                pdf_path="",
                dwg_path="",
                step_path="",
                preview_3d_path="",
                preview_drw_path=self.img_path,
                calculated_mass_kg=1.0,
                features=["Extrude1"],
                log_lines=[],
            )

            # Round 1: full rework -> AI done -> SW done -> QA fails => count 1
            win._rework_tasks([t])
            self.assertEqual(win._active_rework_kinds.get(t.task_id), "full_rework")
            win._on_ai_finished(
                t.task_id, self.spec.model_dump_json(), 0, val, "val = 2", force_auto_build=True
            )
            self.assertEqual(win._active_rework_kinds.get(t.task_id), "full_rework")
            win._on_sw_finished(t.task_id, out, "val = 2")
            self.assertTrue(t.rework_awaiting_qa)
            self.assertEqual(t.rework_last_kind, "full_rework")
            win._on_qa_finished(
                t.task_id,
                _make_qa_report(False, 62, issues=[QAIssue(severity="critical", description="漏孔", defect_type="missing_feature")]),
            )
            self.assertEqual(t.rework_fail_count, 1)
            self.assertFalse(t.rework_awaiting_qa)

            # Round 2: full rework -> QA fails => count 2
            win._rework_tasks([t])
            win._on_ai_finished(
                t.task_id, self.spec.model_dump_json(), 0, val, "val = 3", force_auto_build=True
            )
            win._on_sw_finished(t.task_id, out, "val = 3")
            win._on_qa_finished(t.task_id, _make_qa_report(False, 58, summary="仍少倒角"))
            self.assertEqual(t.rework_fail_count, 2)
            self.assertIn("×2", win.tbl.item(0, 5).text())
            self.assertIn("累计返工未过 2 次", win.lbl_rework_info.text())

            # Round 3: full rework -> QA passes => count MUST remain 2
            win._rework_tasks([t])
            win._on_ai_finished(
                t.task_id, self.spec.model_dump_json(), 0, val, "val = 4", force_auto_build=True
            )
            win._on_sw_finished(t.task_id, out, "val = 4")
            win._on_qa_finished(t.task_id, _make_qa_report(True, 92, summary="通过"))
            self.assertEqual(t.rework_fail_count, 2)
            self.assertEqual(len(t.rework_fail_history), 2)
            self.assertNotIn("×2", win.tbl.item(0, 5).text())
        finally:
            win.save_and_prepare_close()
            win.deleteLater()

    def test_04b_reloaded_awaiting_qa_increments_on_qa_fail(self) -> None:
        win = self._make_window()
        try:
            t = self._make_task("reload-1")
            t.rework_awaiting_qa = True
            t.rework_last_kind = "patch_3d"
            win.tasks = [t]
            win.task_map = {t.task_id: t}
            win._rebuild_table()

            win._on_qa_finished(t.task_id, _make_qa_report(False, 50, summary="重启后复检仍未通过"))
            self.assertEqual(t.rework_fail_count, 1)
            self.assertEqual(t.rework_fail_history[0]["kind"], "patch_3d")
            self.assertFalse(t.rework_awaiting_qa)
        finally:
            win.save_and_prepare_close()
            win.deleteLater()

    def test_05_patch_sw_crash_and_regression_rollback_increment_once(self) -> None:
        win = self._make_window()
        try:
            t = self._make_task("patch-1")
            t.qa_score = 82
            t.qa_3d_score = 82
            t.qa_2d_score = 80
            win.tasks = [t]
            win.task_map = {t.task_id: t}
            win._rebuild_table()

            # A. Patch SW crash rollback increments ONCE and is not wiped by restore_task_patch_backup
            win._patch_rework_tasks([t], force_incremental=True)
            self.assertEqual(win._active_rework_kinds.get(t.task_id), "patch_3d")
            self.part_file.write_bytes(b"CORRUPT_SOLID")
            win._on_sw_failed(t.task_id, "COM rebuild failed")
            self.assertEqual(t.rework_fail_count, 1)
            self.assertEqual(t.rework_fail_history[-1]["kind"], "patch_rollback")
            self.assertEqual(self.part_file.read_bytes(), b"ORIGINAL_SOLID")

            # B. Patch QA 3D regression rollback increments ONCE (count 1 -> 2)
            win._patch_rework_tasks([t], force_incremental=True)
            out = BuildOutput(
                part_path=str(self.part_file),
                drawing_path="",
                pdf_path="",
                dwg_path="",
                step_path="",
                preview_3d_path="",
                preview_drw_path=self.img_path,
                calculated_mass_kg=1.0,
                features=["Patch"],
                log_lines=[],
                patched_incremental=True,
            )
            self.part_file.write_bytes(b"REGRESSED_SOLID")
            win._on_sw_finished(t.task_id, out, "val = 99")
            self.assertTrue(t.rework_awaiting_qa)
            win._on_qa_finished(
                t.task_id,
                _make_qa_report(False, 60, score_3d=70, score_2d=60, summary="补修后退化"),
            )
            self.assertEqual(t.rework_fail_count, 2)
            self.assertEqual(t.rework_fail_history[-1]["kind"], "patch_rollback")
            self.assertEqual(self.part_file.read_bytes(), b"ORIGINAL_SOLID")

            # C. Direct unit check: restore_task_patch_backup clears awaiting flags, keeps count/history
            bk = create_task_patch_backup(t, str(self.tmp_dir / "bk"))
            t.rework_awaiting_qa = True
            t.rework_last_kind = "patch_3d"
            ok, errs = restore_task_patch_backup(t, bk)
            self.assertTrue(ok, errs)
            self.assertEqual(t.rework_fail_count, 2)
            self.assertEqual(len(t.rework_fail_history), 2)
            self.assertFalse(t.rework_awaiting_qa)
            self.assertEqual(t.rework_last_kind, "")
        finally:
            win.save_and_prepare_close()
            win.deleteLater()

    def test_06_quota_exhaustion_never_increments_and_qa_preserves_awaiting(self) -> None:
        win = self._make_window()
        win._handle_quota_exhausted = MagicMock()
        try:
            t = self._make_task("quota-1")
            win.tasks = [t]
            win.task_map = {t.task_id: t}
            win._rebuild_table()

            # AI quota error
            win._rework_tasks([t])
            win._on_ai_failed(t.task_id, "429 RESOURCE_EXHAUSTED quota exceeded", is_qa_repair=True)
            self.assertEqual(t.rework_fail_count, 0)
            self.assertNotIn(t.task_id, win._active_rework_kinds)

            # SW quota error
            win._patch_rework_tasks([t], force_incremental=True)
            win._on_sw_failed(t.task_id, "429 quota exceeded")
            self.assertEqual(t.rework_fail_count, 0)
            self.assertNotIn(t.task_id, win._active_rework_kinds)

            # QA quota error preserves rework_awaiting_qa and rework_last_kind
            t.rework_awaiting_qa = True
            t.rework_last_kind = "reannotate_2d"
            win._on_qa_failed(t.task_id, "429 RESOURCE_EXHAUSTED")
            self.assertEqual(t.rework_fail_count, 0)
            self.assertTrue(t.rework_awaiting_qa)
            self.assertEqual(t.rework_last_kind, "reannotate_2d")
        finally:
            win.save_and_prepare_close()
            win.deleteLater()

    def test_07_normal_runs_do_not_reset_count_or_mark_awaiting(self) -> None:
        win = self._make_window()
        try:
            t = self._make_task("norm-1")
            record_task_rework_failure(t, kind="full_rework", qa_score=55, summary="prior fail")
            win.tasks = [t]
            win.task_map = {t.task_id: t}
            win._rebuild_table()

            # Normal AI dispatch clears stale rework_awaiting_qa without resetting count
            t.rework_awaiting_qa = True
            t.rework_last_kind = "full_rework"
            win._active_rework_kinds[t.task_id] = "full_rework"
            win._dispatch_analyze([t])
            self.assertEqual(t.rework_fail_count, 1)
            self.assertFalse(t.rework_awaiting_qa)
            self.assertEqual(t.rework_last_kind, "")
            self.assertNotIn(t.task_id, win._active_rework_kinds)

            # Normal SW dispatch + finish does NOT mark awaiting QA and keeps count
            win._dispatch_sw([t])
            out = BuildOutput(
                part_path=str(self.part_file),
                drawing_path="",
                pdf_path="",
                dwg_path="",
                step_path="",
                preview_3d_path="",
                preview_drw_path=self.img_path,
                calculated_mass_kg=1.0,
                features=["Extrude1"],
                log_lines=[],
            )
            win._on_sw_finished(t.task_id, out, "val = 1")
            self.assertEqual(t.rework_fail_count, 1)
            self.assertFalse(t.rework_awaiting_qa)
            self.assertEqual(t.rework_last_kind, "")
        finally:
            win.save_and_prepare_close()
            win.deleteLater()

    def test_07b_ai_failed_rework_and_reannotate_2d_rework_accumulate(self) -> None:
        win = self._make_window()
        try:
            t = self._make_task("rw-extra-1")
            win.tasks = [t]
            win.task_map = {t.task_id: t}
            win._rebuild_table()

            # Non-quota AI failure during rework increments count AFTER rollback
            win._rework_tasks([t])
            win._on_ai_failed(t.task_id, "schema decode error", is_qa_repair=True)
            self.assertEqual(t.rework_fail_count, 1)
            self.assertEqual(t.rework_fail_history[-1]["kind"], "full_rework")
            self.assertNotIn(t.task_id, win._active_rework_kinds)

            # 2D reannotate rework via _on_qa_finished auto-reannotate path
            t.qa_repair_round = 0
            t.qa_reannotate_round = 0
            t.mass_diff_pct = 0.5
            win.cfg.auto_qa_repair_rounds = 1
            win.cfg.auto_qa_after_sw = True
            win._check_engine_ready = MagicMock(return_value=True)
            win._on_qa_finished(
                t.task_id,
                _make_qa_report(
                    False,
                    70,
                    score_3d=93,
                    score_2d=50,
                    summary="2D漏标",
                    issues=[QAIssue(severity="warning", description="漏标", category="drawing_2d")],
                ),
            )
            self.assertEqual(win._active_rework_kinds.get(t.task_id), "reannotate_2d")
            out_2d = BuildOutput(
                part_path=str(self.part_file),
                drawing_path="",
                pdf_path="",
                dwg_path="",
                step_path="",
                preview_3d_path="",
                preview_drw_path=self.img_path,
                calculated_mass_kg=1.0,
                features=["Redraw2D"],
                log_lines=[],
                drawing_only=True,
            )
            win._on_sw_finished(t.task_id, out_2d, "")
            self.assertTrue(t.rework_awaiting_qa)
            self.assertEqual(t.rework_last_kind, "reannotate_2d")
            win._on_qa_finished(t.task_id, _make_qa_report(False, 64, summary="2D仍漏标"))
            self.assertEqual(t.rework_fail_count, 2)
            self.assertEqual(t.rework_fail_history[-1]["kind"], "reannotate_2d")
        finally:
            win.save_and_prepare_close()
            win.deleteLater()

    def test_08_filters_table_dialog_excel_and_lessons_export(self) -> None:
        win = self._make_window()
        try:
            t0 = self._make_task("f0", "D-0")
            t0.qa_status = "未通过(70)"
            t0.qa_score = 70
            t0.qa_3d_score = 70

            t1 = self._make_task("f1", "D-1")
            t1.qa_status = "未通过(60)"
            t1.qa_score = 60
            t1.qa_3d_score = 60
            record_task_rework_failure(
                t1,
                kind="patch_3d",
                qa_score=60,
                qa_3d_score=60,
                model="model-a",
                issues=[QAIssue(severity="critical", description="漏孔", defect_type="missing_feature")],
                summary="一次返工失败",
            )

            t2 = self._make_task("f2", "D-2")
            t2.qa_status = "未通过(45)"
            t2.qa_score = 45
            t2.qa_3d_score = 45
            record_task_rework_failure(
                t2,
                kind="full_rework",
                qa_score=50,
                qa_3d_score=50,
                model="model-b",
                issues=[QAIssue(severity="critical", description="错位", defect_type="wrong_dimension")],
                summary="第一轮仍失败",
            )
            record_task_rework_failure(
                t2,
                kind="patch_rollback",
                qa_score=45,
                qa_3d_score=45,
                model="model-b",
                issues=[QAIssue(severity="critical", description="漏孔", defect_type="missing_feature")],
                summary="第二轮退化回滚",
            )

            win.tasks = [t0, t1, t2]
            win.task_map = {t.task_id: t for t in win.tasks}
            win._rebuild_table()

            # Table display: 0 keeps exact text, >0 gets suffix
            self.assertEqual(win.tbl.item(0, 5).text(), "未通过(70)")
            self.assertEqual(win.tbl.item(1, 5).text(), "未通过(60) ×1")
            self.assertEqual(win.tbl.item(2, 5).text(), "未通过(45) ×2")

            # Quick filters
            win._batch_check("qa_rework_failed")
            checked = [win.tasks[r].task_id for r in range(3) if win.tbl.item(r, 0).checkState() == Qt.CheckState.Checked]
            self.assertEqual(checked, ["f1", "f2"])

            win._batch_check("qa_rework_stubborn")
            checked2 = [win.tasks[r].task_id for r in range(3) if win.tbl.item(r, 0).checkState() == Qt.CheckState.Checked]
            self.assertEqual(checked2, ["f2"])

            # QADetailDialog displays count and history
            dlg = QADetailDialog(t2, parent=win)
            try:
                self.assertIn("累计返工未过：</b>2 次", dlg.lbl_identity.text())
                raw_txt = dlg.txt_raw_report.toPlainText()
                self.assertIn("[历次返工未通过记录 (共 2 次)]", raw_txt)
                self.assertIn("第一轮仍失败", raw_txt)
                self.assertIn("第二轮退化回滚", raw_txt)
            finally:
                dlg.deleteLater()

            # Excel column 22 + summary row
            xlsx_path = str(self.tmp_dir / "out" / "progress.xlsx")
            export_progress_excel(win.tasks, xlsx_path)
            wb = openpyxl.load_workbook(xlsx_path)
            ws = wb["建模与出图进度表"]
            self.assertEqual(ws.cell(1, 21).value, "AI模型")
            self.assertEqual(ws.cell(1, 22).value, "返工仍未通过次数")
            self.assertIsNone(ws.cell(2, 22).value)
            self.assertEqual(ws.cell(3, 22).value, 1)
            self.assertEqual(ws.cell(4, 22).value, 2)
            ws2 = wb["统计汇总"]
            summary_kv = {ws2.cell(r, 1).value: ws2.cell(r, 2).value for r in range(1, ws2.max_row + 1)}
            self.assertEqual(summary_kv.get("累计返工仍未通过"), "2 张 / 累计 3 次")
            wb.close()

            # Export lessons report: desc sort + basename-only anonymization
            json_path = str(self.tmp_dir / "out" / "rework_lessons_report.json")
            md_path = str(self.tmp_dir / "out" / "rework_lessons_report.md")
            rep = export_rework_lessons_report(win.tasks, json_path, md_path)
            self.assertEqual(rep["stubborn_task_count"], 2)
            self.assertEqual(rep["high_freq_task_count"], 1)
            self.assertEqual(rep["total_rework_failures"], 3)
            self.assertEqual([x["drawing_number"] for x in rep["tasks"]], ["D-2", "D-1"])
            self.assertEqual(rep["tasks"][0]["source_file"], "DEMO-10.png")
            self.assertNotIn(str(self.tmp_dir), Path(json_path).read_text(encoding="utf-8"))
            self.assertNotIn(str(self.tmp_dir), Path(md_path).read_text(encoding="utf-8"))
            self.assertEqual(build_rework_lessons_summary([])["stubborn_task_count"], 0)
        finally:
            win.save_and_prepare_close()
            win.deleteLater()

    def test_09_rework_round1_regressions(self) -> None:
        # 1. Stale sidecar does NOT downgrade monotonic count, history, or awaiting flags
        src_str = _make_dummy_png(self.tmp_dir / "sc_dir" / "STALE-1.png")
        stale_task = TaskRecord(
            task_id="stale-src",
            source_path=src_str,
            image_path=src_str,
            rework_fail_count=0,
            rework_fail_history=[],
            rework_awaiting_qa=False,
            rework_last_kind="",
        )
        ok_sc, err_sc = save_sidecar_json(stale_task)
        self.assertTrue(ok_sc, err_sc)

        newer_task = TaskRecord(
            task_id="stale-dst",
            source_path=src_str,
            image_path=src_str,
            rework_awaiting_qa=True,
            rework_last_kind="full_rework",
        )
        record_task_rework_failure(newer_task, kind="full_rework", qa_score=50, summary="first")
        record_task_rework_failure(newer_task, kind="patch_3d", qa_score=48, summary="second")
        newer_task.rework_awaiting_qa = True
        newer_task.rework_last_kind = "full_rework"
        self.assertTrue(hydrate_task_from_sidecar(newer_task))
        self.assertEqual(newer_task.rework_fail_count, 2)
        self.assertEqual(len(newer_task.rework_fail_history), 2)
        self.assertTrue(newer_task.rework_awaiting_qa)
        self.assertEqual(newer_task.rework_last_kind, "full_rework")

        win = self._make_window()
        try:
            # 2. _stop_queues() prunes cancelled tasks while keeping active_sw_tid
            win._active_rework_kinds = {"t_active": "patch_3d", "t_cancelled": "full_rework"}
            win.sw_worker.active_build_task_id.return_value = "t_active"
            win._stop_queues()
            self.assertEqual(win._active_rework_kinds, {"t_active": "patch_3d"})

            win.sw_worker.active_build_task_id.return_value = None
            win._stop_queues()
            self.assertEqual(win._active_rework_kinds, {})

            # 3. _on_ai_finished(is_qa_repair=True) skipped due to _queues_cancelled clears _active_rework_kinds
            t = self._make_task("skip-1")
            win.tasks = [t]
            win.task_map = {t.task_id: t}
            win._rebuild_table()
            val = validate_blueprint_spec(self.spec)

            win._active_rework_kinds[t.task_id] = "full_rework"
            win._queues_cancelled = True
            win._on_ai_finished(
                t.task_id, self.spec.model_dump_json(), 0, val, "val = 2", force_auto_build=True
            )
            self.assertNotIn(t.task_id, win._active_rework_kinds)

            # _on_ai_finished(is_qa_repair=True) skipped due to non_part clears _active_rework_kinds
            win._queues_cancelled = False
            np_spec = BlueprintSpec(
                drawing_number="NP-1",
                part_name="总装图",
                material="",
                category="non_part_drawing",
                non_part_reason="总装配图",
            )
            t_np = self._make_task("np-1")
            win.tasks.append(t_np)
            win.task_map[t_np.task_id] = t_np
            win._active_rework_kinds[t_np.task_id] = "full_rework"
            win._on_ai_finished(
                t_np.task_id,
                np_spec.model_dump_json(),
                0,
                validate_blueprint_spec(np_spec),
                "",
                force_auto_build=True,
            )
            self.assertNotIn(t_np.task_id, win._active_rework_kinds)

            # _dispatch_sw early return (not ready: missing spec) clears _active_rework_kinds
            t_nospec = TaskRecord(task_id="nospec-1", drawing_number="NS-1", image_path=self.img_path)
            win._active_rework_kinds[t_nospec.task_id] = "reannotate_2d"
            with patch("bp2sw.gui.main_window.QMessageBox.information"):
                win._dispatch_sw([t_nospec], high_priority=True, repair_mode="reannotate_2d")
            self.assertNotIn(t_nospec.task_id, win._active_rework_kinds)

            # 4. export_rework_lessons_report redacts Windows and POSIX absolute paths in history[].summary
            t_leak = self._make_task("leak-1", "D-LEAK")
            win_path = r"C:\Users\alice\drawings\secret_part.SLDPRT"
            posix_path = "/Users/alice/projects/secret_drawing.pdf"
            record_task_rework_failure(
                t_leak,
                kind="sw_fail",
                qa_score=40,
                summary=f"打开失败 {win_path} 以及 {posix_path}",
            )
            orig_mem_summary = t_leak.rework_fail_history[0]["summary"]
            jpath = str(self.tmp_dir / "out" / "redacted_lessons.json")
            rep = export_rework_lessons_report([t_leak], jpath)
            exported_sum = rep["tasks"][0]["history"][0]["summary"]
            self.assertNotIn(r"C:\Users\alice", exported_sum)
            self.assertNotIn("/Users/alice", exported_sum)
            self.assertIn("<path>/secret_part.SLDPRT", exported_sum)
            self.assertIn("<path>/secret_drawing.pdf", exported_sum)
            # In-memory history remains untouched
            self.assertEqual(t_leak.rework_fail_history[0]["summary"], orig_mem_summary)
        finally:
            win.save_and_prepare_close()
            win.deleteLater()


if __name__ == "__main__":
    unittest.main()
