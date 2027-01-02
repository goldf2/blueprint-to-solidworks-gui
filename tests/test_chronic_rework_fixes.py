"""Unit tests for weight-prioritized systemic fixes for chronic rework failures."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from bp2sw.antigravity_agent import AntigravityCLIAgent
from bp2sw.config import AppConfig
from bp2sw.defect_patch import (
    REWORK_LESSONS_HEADER,
    filter_issues_for_rework,
    format_recent_rework_lessons,
    should_prefer_full_rework_over_patch,
)
from bp2sw.gemini_agent import QA_SYSTEM_PROMPT, GeminiBlueprintAgent
from bp2sw.gui.main_window import MainWindow
from bp2sw.openai_agent import CodexCLIAgent, OpenAICompatibleAgent
from bp2sw.physics_validator import QA_CAD_SIMPLIFICATION_RULE
from bp2sw.schemas import (
    BlueprintSpec,
    QAIssue,
    QAReport,
    ScriptPatchResponse,
    TaskRecord,
)
from bp2sw.sw_engine import BuildOutput
from bp2sw.workers import SolidWorksQueueWorker, _build_key

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_spec(dno: str = "DEMO-01") -> BlueprintSpec:
    return BlueprintSpec(drawing_number=dno, part_name="测试齿轮", category="custom_script")


def _make_task(
    tid: str,
    img_path: str,
    part_path: str,
    *,
    qa_status: str = "未通过(60)",
    qa_score: int | None = 60,
    qa_3d_score: int | None = 60,
    qa_2d_score: int | None = 60,
    custom_script: str = "x = 1",
    issues: list[QAIssue] | None = None,
    qa_last_issues: str = "",
    rework_fail_history: list[dict[str, object]] | None = None,
) -> TaskRecord:
    spec = _make_spec(tid.upper())
    return TaskRecord(
        task_id=tid,
        drawing_number=tid.upper(),
        part_name="测试齿轮",
        source_path=img_path,
        image_path=img_path,
        part_path=part_path,
        preview_drw_path=img_path,
        spec_json=spec.model_dump_json(),
        custom_script=custom_script,
        analyze_status="完成",
        sw_status="完成",
        qa_status=qa_status,
        qa_score=qa_score,
        qa_3d_score=qa_3d_score,
        qa_2d_score=qa_2d_score,
        qa_issues_json=json.dumps([i.model_dump() for i in (issues or [])], ensure_ascii=False),
        qa_last_issues=qa_last_issues,
        rework_fail_history=rework_fail_history or [],
    )


class TestChronicReworkFixes(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_qapp()
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_test_chronic_"))
        self.img_path = self.tmp_dir / "src" / "DEMO-01.png"
        self.img_path.parent.mkdir(parents=True, exist_ok=True)
        self.img_path.write_bytes(_TINY_PNG)
        self.part_path = self.tmp_dir / "out" / "DEMO-01.SLDPRT"
        self.part_path.parent.mkdir(parents=True, exist_ok=True)
        self.part_path.write_bytes(b"SOLID")
        self.cfg = AppConfig(
            ai_engine="openai_api",
            openai_api_key="test-key",
            output_dir=str(self.tmp_dir / "out"),
            auto_qa_after_sw=False,
            auto_qa_repair_rounds=0,
            auto_repair_script_retries=1,
            qa_pass_score_threshold=80,
            qa_acceptance_mode="3d_only",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_window(self) -> MainWindow:
        with (
            patch("bp2sw.gui.main_window.AppConfig.load", return_value=self.cfg),
            patch("bp2sw.gui.main_window.AppConfig.save"),
            patch("bp2sw.gui.main_window.AppConfig.save_preserving_shell_session"),
            patch("bp2sw.gui.main_window.SolidWorksQueueWorker.start", lambda _self: None),
        ):
            win = MainWindow(skip_startup_restore=True, skip_auto_update_check=True)
        win.cfg = self.cfg
        win.sw_worker = MagicMock()
        win.sw_worker.active_build_task_ids.return_value = set()
        win.sw_worker.active_build_task_id.return_value = None
        win.sw_worker.list_queue_snapshot.return_value = []
        win.sw_worker.is_builds_paused.return_value = False
        win.sw_worker.enqueue_build.return_value = True
        win._drain_run_queue = MagicMock()
        return win

    def _close_window(self, win: MainWindow) -> None:
        with (
            patch("bp2sw.gui.main_window.AppConfig.save"),
            patch("bp2sw.gui.main_window.AppConfig.save_preserving_shell_session"),
        ):
            win.save_and_prepare_close()
        win.deleteLater()

    def test_filter_issues_for_rework_3d_only_strips_2d_noise_and_keeps_manual(self) -> None:
        iss_3d = QAIssue(
            severity="warning",
            category="geometry_3d",
            defect_type="wrong_dimension",
            description="外径少 2mm",
        )
        iss_2d = QAIssue(
            severity="warning",
            category="drawing_2d",
            defect_type="missing_annotation",
            description="漏标倒角 C1",
        )
        iss_tb = QAIssue(
            severity="warning",
            category="title_block",
            defect_type="missing_annotation",
            description="标题栏缺重量",
        )
        iss_miss = QAIssue(
            severity="warning",
            category="drawing_2d",
            defect_type="missing_feature",
            description="缺少键槽特征",
        )
        iss_manual = QAIssue(
            severity="warning",
            category="drawing_2d",
            defect_type="layout_overlap",
            source="manual",
            description="人工框选修正",
        )

        all_issues = [iss_3d, iss_2d, iss_tb, iss_miss, iss_manual]
        filtered = filter_issues_for_rework(all_issues, acceptance_mode="3d_only")
        self.assertEqual(filtered, [iss_3d, iss_miss, iss_manual])

        # In 3d_and_2d mode all issues are preserved
        self.assertEqual(
            filter_issues_for_rework(all_issues, acceptance_mode="3d_and_2d"),
            all_issues,
        )

        # If all issues are 2D/title_block, never return an empty list
        only_2d = [iss_2d, iss_tb]
        self.assertEqual(filter_issues_for_rework(only_2d, acceptance_mode="3d_only"), only_2d)

        # Empty input stays empty
        self.assertEqual(filter_issues_for_rework([], acceptance_mode="3d_only"), [])

    def test_should_prefer_full_rework_over_patch_thresholds(self) -> None:
        t_low_3d = _make_task("t1", str(self.img_path), str(self.part_path), qa_3d_score=28)
        prefer, reason = should_prefer_full_rework_over_patch(t_low_3d)
        self.assertTrue(prefer)
        self.assertIn("28", reason)
        self.assertIn("55", reason)

        t_two_rollbacks = _make_task(
            "t2",
            str(self.img_path),
            str(self.part_path),
            qa_3d_score=70,
            rework_fail_history=[
                {"kind": "patch_rollback", "summary": "r1"},
                {"kind": "patch_rollback", "summary": "r2"},
            ],
        )
        prefer, reason = should_prefer_full_rework_over_patch(t_two_rollbacks)
        self.assertTrue(prefer)
        self.assertIn("2", reason)

        t_one_patch = _make_task(
            "t3",
            str(self.img_path),
            str(self.part_path),
            qa_3d_score=70,
            rework_fail_history=[{"kind": "patch_3d", "summary": "r1"}],
        )
        prefer, reason = should_prefer_full_rework_over_patch(t_one_patch)
        self.assertFalse(prefer)
        self.assertEqual(reason, "")

        t_two_full = _make_task(
            "t4",
            str(self.img_path),
            str(self.part_path),
            qa_3d_score=70,
            rework_fail_history=[
                {"kind": "full_rework", "summary": "f1"},
                {"kind": "full_rework", "summary": "f2"},
            ],
        )
        prefer, reason = should_prefer_full_rework_over_patch(t_two_full)
        self.assertFalse(prefer)
        self.assertEqual(reason, "")

        t_none = _make_task("t5", str(self.img_path), str(self.part_path), qa_3d_score=None)
        prefer, reason = should_prefer_full_rework_over_patch(t_none)
        self.assertFalse(prefer)
        self.assertEqual(reason, "")

        # Bool value must not trigger int(False) == 0 threshold
        t_bool = _make_task("t6", str(self.img_path), str(self.part_path), qa_3d_score=70)
        t_bool.qa_3d_score = False  # type: ignore[assignment]
        prefer, _ = should_prefer_full_rework_over_patch(t_bool)
        self.assertFalse(prefer)

    def test_format_recent_rework_lessons_scrubs_paths_and_caps_items(self) -> None:
        long_note = "A" * 200
        t = _make_task(
            "t_lessons",
            str(self.img_path),
            str(self.part_path),
            rework_fail_history=[
                {"kind": "full_rework", "summary": "oldest failure"},
                {"kind": "patch_3d", "summary": "   "},
                {
                    "kind": "patch_rollback",
                    "summary": r"脚本读取 C:\Users\alice\work\demo_part.SLDPRT 失败" + "\n第二行原因",
                },
                {"kind": "full_rework", "summary": f"/home/bob/data/part.png {long_note}"},
            ],
        )
        block = format_recent_rework_lessons(t, max_items=2)
        self.assertTrue(block.startswith(REWORK_LESSONS_HEADER))
        self.assertNotIn("oldest failure", block)
        self.assertNotIn("C:\\Users\\alice", block)
        self.assertNotIn("/home/bob", block)
        self.assertIn("<path>/demo_part.SLDPRT", block)
        self.assertIn("<path>/part.png", block)
        self.assertIn("- 第3次 (patch_rollback):", block)
        self.assertIn("- 第4次 (full_rework):", block)
        # Compact single-line per bullet and capped at 160 chars after prefix
        bullet_lines = [ln for ln in block.splitlines() if ln.startswith("- ")]
        self.assertEqual(len(bullet_lines), 2)
        for ln in bullet_lines:
            payload = ln.split("): ", 1)[1]
            self.assertLessEqual(len(payload), 160)

        # Edge cases: empty history or non-positive max_items
        t_empty = _make_task("t_empty", str(self.img_path), str(self.part_path))
        self.assertEqual(format_recent_rework_lessons(t_empty, max_items=2), "")
        self.assertEqual(format_recent_rework_lessons(t, max_items=0), "")

    def test_patch_3d_worker_retries_on_silent_cut_or_boss_failure(self) -> None:
        iss_3d = QAIssue(
            severity="critical",
            category="geometry_3d",
            defect_type="missing_feature",
            description="缺少侧面油孔",
        )
        iss_2d = QAIssue(
            severity="warning",
            category="drawing_2d",
            defect_type="missing_annotation",
            description="2D漏标倒角",
        )
        task = _make_task(
            "patch_task_1",
            str(self.img_path),
            str(self.part_path),
            issues=[iss_3d, iss_2d],
            rework_fail_history=[
                {"kind": "patch_rollback", "summary": r"上次在 C:\work\a.SLDPRT 方向反了"}
            ],
        )

        # Run 1: automatic filtering (explicit_selection=False) + silent failure retry
        captured_calls: list[dict[str, object]] = []

        class _FakeAgent:
            def patch_custom_sw_script(
                self,
                spec,
                base_script,
                defect_instructions,
                *,
                previous_patch_error="",
                **_kwargs,
            ):
                captured_calls.append(
                    {
                        "defect_instructions": defect_instructions,
                        "previous_patch_error": previous_patch_error,
                    }
                )
                return ScriptPatchResponse(
                    mode="append",
                    append_code="x_patch = 2\nunwrap(doc.EditRebuild3)",
                    explanation="补切油孔",
                )

            def consume_usage(self):
                return None

        build_results = [
            BuildOutput(
                part_path=str(self.part_path),
                drawing_path="",
                pdf_path="",
                dwg_path="",
                step_path="",
                preview_3d_path="",
                preview_drw_path="",
                calculated_mass_kg=1.0,
                features=[],
                log_lines=[],
                failed_cut_count=2,
                failed_feature_details=["FeatureCut3 孔切除返回 None"],
            ),
            BuildOutput(
                part_path=str(self.part_path),
                drawing_path="",
                pdf_path="",
                dwg_path="",
                step_path="",
                preview_3d_path="",
                preview_drw_path="",
                calculated_mass_kg=1.0,
                features=[],
                log_lines=[],
                failed_cut_count=0,
                failed_boss_count=0,
            ),
        ]
        call_idx = {"i": 0}

        def _fake_build(_engine, _spec, **_kw):
            out = build_results[call_idx["i"]]
            call_idx["i"] += 1
            return out

        worker = SolidWorksQueueWorker(self.cfg)
        finished_outs: list[BuildOutput] = []
        logs: list[str] = []
        worker.task_finished.connect(lambda _tid, out, _script: finished_outs.append(out))
        worker.task_log.connect(lambda _tid, msg: logs.append(msg))
        bkey = _build_key("", task.task_id)
        worker._task_repair_modes[bkey] = "patch_3d"
        worker._task_patch_payloads[bkey] = {
            "target_issues": [iss_3d.model_dump(), iss_2d.model_dump()],
            "force_incremental": True,
            "explicit_selection": False,
        }

        with (
            patch("bp2sw.workers._make_agent", return_value=_FakeAgent()),
            patch("bp2sw.workers._call_build_part_and_drawing", side_effect=_fake_build),
        ):
            worker._execute_build_task(
                MagicMock(),
                task,
                self.cfg,
                worker._build_generation,
                threading.Event(),
                worker_idx=1,
            )

        self.assertEqual(len(captured_calls), 2)
        first_inst = str(captured_calls[0]["defect_instructions"])
        self.assertIn("缺少侧面油孔", first_inst)
        self.assertNotIn("2D漏标倒角", first_inst)
        self.assertIn(REWORK_LESSONS_HEADER, first_inst)
        self.assertIn("<path>/a.SLDPRT", first_inst)
        self.assertNotIn("C:\\work\\a.SLDPRT", first_inst)

        second_err = str(captured_calls[1]["previous_patch_error"])
        self.assertIn("FeatureCut3 孔切除返回 None", second_err)
        self.assertIn("前视(XY)", second_err)
        self.assertIn("0.1~0.5mm", second_err)
        self.assertTrue(any("局部补修·自动修复" in m for m in logs))
        self.assertEqual(len(finished_outs), 1)
        self.assertEqual(finished_outs[0].failed_cut_count, 0)

        # Run 2: explicit_selection=True keeps user-checked 2D issues
        explicit_calls: list[str] = []

        class _FakeAgentExplicit:
            def patch_custom_sw_script(self, spec, base_script, defect_instructions, **_kw):
                explicit_calls.append(defect_instructions)
                return ScriptPatchResponse(
                    mode="append",
                    append_code="x_patch = 3\nunwrap(doc.EditRebuild3)",
                    explanation="按手选修补",
                )

            def consume_usage(self):
                return None

        worker._task_repair_modes[bkey] = "patch_3d"
        worker._task_patch_payloads[bkey] = {
            "target_issues": [iss_3d.model_dump(), iss_2d.model_dump()],
            "force_incremental": True,
            "explicit_selection": True,
        }
        call_idx["i"] = 1
        with (
            patch("bp2sw.workers._make_agent", return_value=_FakeAgentExplicit()),
            patch("bp2sw.workers._call_build_part_and_drawing", side_effect=_fake_build),
        ):
            worker._execute_build_task(
                MagicMock(),
                task,
                self.cfg,
                worker._build_generation,
                threading.Event(),
                worker_idx=1,
            )
        self.assertEqual(len(explicit_calls), 1)
        self.assertIn("2D漏标倒角", explicit_calls[0])

    def test_mainwindow_3d_only_issue_checkboxes_batch_patch_thrashing_guard_and_full_rework_feedback(
        self,
    ) -> None:
        win = self._make_window()
        try:
            iss_3d = QAIssue(
                severity="critical",
                category="geometry_3d",
                defect_type="wrong_dimension",
                description="台阶外径偏大",
            )
            iss_2d = QAIssue(
                severity="warning",
                category="drawing_2d",
                defect_type="missing_annotation",
                description="2D漏标粗糙度",
            )
            iss_manual = QAIssue(
                severity="warning",
                category="title_block",
                defect_type="missing_annotation",
                source="manual",
                description="人工备注",
            )
            t_good_patch = _make_task(
                "t_patch_ok",
                str(self.img_path),
                str(self.part_path),
                qa_status="未通过(3D:70)",
                qa_3d_score=70,
                issues=[iss_3d, iss_2d, iss_manual],
                qa_last_issues="包含旧 2D 噪音描述",
                rework_fail_history=[
                    {"kind": "patch_3d", "summary": r"C:\tmp\old.SLDPRT 切除偏心"}
                ],
            )
            t_low_3d = _make_task(
                "t_low_3d",
                str(self.img_path),
                str(self.part_path),
                qa_status="未通过(3D:30)",
                qa_3d_score=30,
                issues=[iss_3d],
            )
            t_thrash = _make_task(
                "t_thrash",
                str(self.img_path),
                str(self.part_path),
                qa_status="未通过(3D:65)",
                qa_3d_score=65,
                issues=[iss_3d],
                rework_fail_history=[
                    {"kind": "patch_3d", "summary": "fail 1"},
                    {"kind": "patch_rollback", "summary": "fail 2"},
                ],
            )
            win.tasks = [t_good_patch, t_low_3d, t_thrash]
            win.task_map = {t.task_id: t for t in win.tasks}

            # 1) Default checkboxes in 3d_only mode
            win._refresh_qa_issues_ui(t_good_patch)
            self.assertEqual(win.list_qa_issues.count(), 3)
            self.assertEqual(win.list_qa_issues.item(0).checkState(), Qt.CheckState.Checked)
            self.assertEqual(win.list_qa_issues.item(1).checkState(), Qt.CheckState.Unchecked)
            self.assertEqual(win.list_qa_issues.item(2).checkState(), Qt.CheckState.Checked)

            # 2) Batch thrashing guard puts low-3D and 2x-patch-failed into fallback_only
            patch_ready, fallback_only, busy = win._collect_patch_rework_buckets("qa_failed")
            self.assertEqual([t.task_id for t in patch_ready], ["t_patch_ok"])
            self.assertEqual([t.task_id for t in fallback_only], ["t_low_3d", "t_thrash"])
            self.assertEqual(busy, [])

            # 3) _patch_rework_tasks filters 2D noise and sets explicit_selection=False by default
            win._ensure_sw_mode_ready_for_build = MagicMock(return_value=True)
            win._check_engine_ready = MagicMock(return_value=True)
            win._patch_rework_tasks([t_good_patch])
            self.assertEqual(win.sw_worker.enqueue_build.call_count, 1)
            payload = win.sw_worker.enqueue_build.call_args.kwargs["patch_payload"]
            self.assertFalse(payload["explicit_selection"])
            self.assertEqual(len(payload["target_issues"]), 2)

            # 4) _rework_tasks in 3d_only mode strips 2D noise and appends lessons without polluting qa_last_issues
            dispatched: list[tuple[str, str]] = []
            win._dispatch_qa_repair_analyze = lambda t, fb: dispatched.append((t.task_id, fb))
            win._is_task_busy_for_rework = MagicMock(return_value=False)
            win._rework_tasks([t_good_patch])
            self.assertEqual(len(dispatched), 1)
            repair_fb = dispatched[0][1]
            self.assertIn("台阶外径偏大", repair_fb)
            self.assertIn("人工备注", repair_fb)
            self.assertNotIn("2D漏标粗糙度", repair_fb)
            self.assertNotIn("包含旧 2D 噪音描述", repair_fb)
            self.assertIn(REWORK_LESSONS_HEADER, repair_fb)
            self.assertIn("<path>/old.SLDPRT", repair_fb)
            self.assertNotIn(REWORK_LESSONS_HEADER, t_good_patch.qa_last_issues)
        finally:
            self._close_window(win)

    def test_batch_patch_btn_all_respects_thrashing_guard_and_fallback_dialog_copy(self) -> None:
        win = self._make_window()
        try:
            iss_3d = QAIssue(
                severity="critical",
                category="geometry_3d",
                defect_type="missing_feature",
                description="缺少通孔",
            )
            t_patch_ok = _make_task(
                "t_patch_ok",
                str(self.img_path),
                str(self.part_path),
                qa_status="未通过(3D:72)",
                qa_3d_score=72,
                issues=[iss_3d],
            )
            t_low_3d = _make_task(
                "t_low_3d",
                str(self.img_path),
                str(self.part_path),
                qa_status="未通过(3D:30)",
                qa_3d_score=30,
                issues=[iss_3d],
            )
            t_thrash = _make_task(
                "t_thrash",
                str(self.img_path),
                str(self.part_path),
                qa_status="未通过(3D:66)",
                qa_3d_score=66,
                issues=[iss_3d],
                rework_fail_history=[
                    {"kind": "patch_3d", "summary": "p1"},
                    {"kind": "patch_rollback", "summary": "p2"},
                ],
            )
            # 1) Mixed buckets -> clicking btn_all dispatches ONLY t_patch_ok to _patch_rework_tasks
            #    and routes t_low_3d & t_thrash straight to _rework_tasks
            win.tasks = [t_patch_ok, t_low_3d, t_thrash]
            win.task_map = {t.task_id: t for t in win.tasks}
            win._check_engine_ready = MagicMock(return_value=True)
            win._ensure_sw_mode_ready_for_build = MagicMock(return_value=True)
            win._patch_rework_tasks = MagicMock()
            win._rework_tasks = MagicMock()

            def _exec_click_btn_all(box_self: object) -> int:
                for b in box_self.buttons():
                    if "全部返工" in b.text():
                        box_self._fake_clicked = b
                        break
                return 0

            with (
                patch("bp2sw.gui.main_window.QMessageBox.exec", _exec_click_btn_all),
                patch(
                    "bp2sw.gui.main_window.QMessageBox.clickedButton",
                    lambda box_self: getattr(box_self, "_fake_clicked", None),
                ),
            ):
                win._run_batch_patch_rework(mode="qa_failed")

            win._check_engine_ready.assert_called_once_with(interactive=True)
            win._ensure_sw_mode_ready_for_build.assert_called_once_with()
            win._patch_rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._patch_rework_tasks.call_args.args[0]],
                ["t_patch_ok"],
            )
            win._rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._rework_tasks.call_args.args[0]],
                ["t_low_3d", "t_thrash"],
            )

            # 2) btn_all stops early if engine/SW readiness guard returns False (no double-dialog)
            win._check_engine_ready.reset_mock()
            win._check_engine_ready.return_value = False
            win._ensure_sw_mode_ready_for_build.reset_mock()
            win._patch_rework_tasks.reset_mock()
            win._rework_tasks.reset_mock()
            with (
                patch("bp2sw.gui.main_window.QMessageBox.exec", _exec_click_btn_all),
                patch(
                    "bp2sw.gui.main_window.QMessageBox.clickedButton",
                    lambda box_self: getattr(box_self, "_fake_clicked", None),
                ),
            ):
                win._run_batch_patch_rework(mode="qa_failed")
            win._ensure_sw_mode_ready_for_build.assert_not_called()
            win._patch_rework_tasks.assert_not_called()
            win._rework_tasks.assert_not_called()

            # 3) Fallback-only dialog accurately explains thrashing/low-3D reasons
            t_no_script = _make_task(
                "t_no_script",
                str(self.img_path),
                "",
                qa_status="未通过(3D:70)",
                qa_3d_score=70,
                custom_script="",
                issues=[iss_3d],
            )
            win.tasks = [t_low_3d, t_thrash, t_no_script]
            win.task_map = {t.task_id: t for t in win.tasks}
            with patch(
                "bp2sw.gui.main_window.QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ) as mock_q:
                win._run_batch_patch_rework(mode="qa_failed")
            msg_text = str(mock_q.call_args.args[2])
            self.assertIn("2 项因 3D 评分过低或局部补修累计失败过多", msg_text)
            self.assertIn("1 项缺少现有 SolidWorks 脚本", msg_text)
        finally:
            self._close_window(win)

    def test_qa_cad_simplification_rule_present_in_all_agent_prompts(self) -> None:
        self.assertIn(QA_CAD_SIMPLIFICATION_RULE, QA_SYSTEM_PROMPT)

        sample_qa = QAReport(passed=True, score=90, geometry_3d_score=90, drawing_2d_score=90, summary="ok")

        # 1) GeminiBlueprintAgent
        gem_prompts: list[str] = []
        fake_client = MagicMock()

        def _fake_create(**kw):
            gem_prompts.append(str(kw.get("system_instruction", "")))
            resp = MagicMock()
            resp.output_text = sample_qa.model_dump_json()
            resp.usage = None
            return resp

        fake_client.interactions.create.side_effect = _fake_create
        gem_agent = GeminiBlueprintAgent(AppConfig(ai_engine="gemini_api", gemini_api_key="k"))
        with patch.object(gem_agent, "_build_client", return_value=fake_client):
            gem_agent.qa_compare_drawing(
                str(self.img_path),
                0,
                "",
                generated_3d_png_path=str(self.img_path),
                spec=_make_spec(),
            )
        self.assertTrue(gem_prompts and QA_CAD_SIMPLIFICATION_RULE in gem_prompts[0])

        # 2) AntigravityCLIAgent
        agy_prompts: list[str] = []
        agy_agent = AntigravityCLIAgent(
            AppConfig(ai_engine="antigravity_cli"),
            ignore_global_cancel=True,
        )
        with patch.object(
            agy_agent,
            "_run_agy",
            side_effect=lambda prompt, *_a, **_kw: (agy_prompts.append(prompt), sample_qa.model_dump())[1],
        ):
            agy_agent.qa_compare_drawing(
                str(self.img_path),
                0,
                "",
                generated_3d_png_path=str(self.img_path),
                spec=_make_spec(),
            )
        self.assertTrue(agy_prompts and QA_CAD_SIMPLIFICATION_RULE in agy_prompts[0])

        # 3) OpenAICompatibleAgent
        oai_sys_prompts: list[str] = []
        oai_user_prompts: list[str] = []
        oai_agent = OpenAICompatibleAgent(
            AppConfig(ai_engine="openai_api", openai_api_key="k"),
            ignore_global_cancel=True,
        )
        with patch.object(
            oai_agent,
            "_post_chat_json",
            side_effect=lambda **kw: (
                oai_sys_prompts.append(str(kw.get("system_prompt", ""))),
                oai_user_prompts.append(str(kw.get("user_prompt", ""))),
                sample_qa.model_dump(),
            )[2],
        ):
            oai_agent.qa_compare_drawing(
                str(self.img_path),
                0,
                "",
                generated_3d_png_path=str(self.img_path),
                spec=_make_spec(),
            )
        self.assertTrue(oai_sys_prompts and QA_CAD_SIMPLIFICATION_RULE in oai_sys_prompts[0])
        self.assertTrue(oai_user_prompts and QA_CAD_SIMPLIFICATION_RULE in oai_user_prompts[0])

        # 4) CodexCLIAgent
        codex_prompts: list[str] = []
        codex_agent = CodexCLIAgent(
            AppConfig(ai_engine="codex_cli"),
            ignore_global_cancel=True,
        )
        with patch.object(
            codex_agent,
            "_run_codex",
            side_effect=lambda **kw: (
                codex_prompts.append(str(kw.get("prompt", ""))),
                sample_qa.model_dump(),
            )[1],
        ):
            codex_agent.qa_compare_drawing(
                str(self.img_path),
                0,
                "",
                generated_3d_png_path=str(self.img_path),
                spec=_make_spec(),
            )
        self.assertTrue(codex_prompts and QA_CAD_SIMPLIFICATION_RULE in codex_prompts[0])


if __name__ == "__main__":
    unittest.main()
