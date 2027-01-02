"""Unit tests for the redraw/rework split dropdown menu on btn_redrw_batch."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox, QToolButton

from bp2sw.config import AppConfig
from bp2sw.gui.main_window import MainWindow
from bp2sw.gui.styles import THEME_ORDER
from bp2sw.schemas import BlueprintSpec, TaskRecord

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


def _make_sample_spec(dno: str) -> BlueprintSpec:
    return BlueprintSpec(drawing_number=dno, part_name="支架", category="custom_script")


class TestRedrawReworkMenu(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_qapp()
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_test_redrw_menu_"))
        self.img_path = self.tmp_dir / "src" / "DEMO-01.png"
        self.img_path.parent.mkdir(parents=True, exist_ok=True)
        self.img_path.write_bytes(_TINY_PNG)
        self.part_file = self.tmp_dir / "out" / "DEMO-01.SLDPRT"
        self.part_file.parent.mkdir(parents=True, exist_ok=True)
        self.part_file.write_bytes(b"SOLID")
        self.cfg = AppConfig(
            ai_engine="openai_api",
            openai_api_key="test-key",
            output_dir=str(self.tmp_dir / "out"),
            auto_qa_after_sw=False,
            auto_qa_repair_rounds=0,
            qa_pass_score_threshold=80,
            qa_acceptance_mode="3d_and_2d",
            auto_escalate_stubborn_rework=True,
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

    def _make_task(
        self,
        tid: str,
        dno: str,
        *,
        qa_status: str = "未通过(60)",
        custom_script: str = "val = 1",
        part_path: str | None = None,
        manual_non_part: bool = False,
        qa_repair_round: int = 0,
        rework_fail_count: int = 0,
        qa_last_issues: str = "",
    ) -> TaskRecord:
        spec = _make_sample_spec(dno)
        return TaskRecord(
            task_id=tid,
            drawing_number=dno,
            part_name="支架",
            source_path=str(self.img_path),
            image_path=str(self.img_path),
            preview_drw_path=str(self.img_path),
            part_path=str(self.part_file) if part_path is None else part_path,
            spec_json=spec.model_dump_json(),
            custom_script=custom_script,
            manual_non_part=manual_non_part,
            analyze_status="完成",
            sw_status="完成",
            qa_status=qa_status,
            qa_score=60 if "未通过" in qa_status else (92 if "通过" in qa_status else None),
            qa_3d_score=60 if "未通过" in qa_status else (92 if "通过" in qa_status else None),
            qa_2d_score=60 if "未通过" in qa_status else (92 if "通过" in qa_status else None),
            qa_repair_round=qa_repair_round,
            rework_fail_count=rework_fail_count,
            qa_last_issues=qa_last_issues,
        )

    def _load_tasks(self, win: MainWindow, tasks: list[TaskRecord]) -> None:
        win.tasks = list(tasks)
        win.task_map = {t.task_id: t for t in win.tasks}
        win._rebuild_table()

    def test_redrw_button_is_split_toolbutton_menu_wiring_and_toolbar_fits_1280(self) -> None:
        app = _ensure_qapp()
        with (
            patch.object(AppConfig, "save") as mock_save,
            patch.object(AppConfig, "save_preserving_shell_session") as mock_save_shell,
        ):
            win = self._make_window()
            try:
                self.assertIsInstance(win.btn_redrw_batch, QToolButton)
                self.assertEqual(
                    win.btn_redrw_batch.popupMode(),
                    QToolButton.ToolButtonPopupMode.MenuButtonPopup,
                )
                self.assertIs(win.btn_redrw_batch.menu(), win.redrw_batch_menu)
                self.assertEqual(win.btn_redrw_batch.text(), "重出图 (0)")

                tb_widgets = [win.main_toolbar.widgetForAction(a) for a in win.main_toolbar.actions()]
                idx_sw = tb_widgets.index(win.btn_sw_batch)
                idx_rd = tb_widgets.index(win.btn_redrw_batch)
                self.assertEqual(idx_rd, idx_sw + 1)

                task_menu = next(
                    a.menu() for a in win.menuBar().actions() if a.text() == "任务(&T)"
                )
                task_labels = [a.text() for a in task_menu.actions()]
                self.assertIn("仅重出工程图（复用3D·0 Token）", task_labels)
                self.assertIn("局部返工：质检未通过零件", task_labels)
                self.assertIn("全局返工：质检未通过零件", task_labels)

                # Main click still invokes _run_batch_redraw_only
                with patch.object(win, "_run_batch_redraw_only") as mock_redraw:
                    win.btn_redrw_batch.click()
                    mock_redraw.assert_called_once()

                win.resize(1280, 720)
                win.show()
                app.processEvents()
                ext_btn = win.main_toolbar.findChild(QToolButton, "qt_toolbar_ext_button")
                for tid in THEME_ORDER:
                    win._apply_theme(tid, save=False, emit_signal=False)
                    for n in (0, 99, 999):
                        win.btn_analyze_batch.setText(f"1. 识图 ({n})")
                        win.btn_sw_batch.setText(f"2. SW建模出图 ({n})")
                        win.btn_redrw_batch.setText(f"重出图 ({n})")
                        win.btn_qa_batch.setText(f"3. 视觉质检 ({n})")
                        win._refresh_toolbar_stage_indicators(
                            {"ai": False, "sw": False, "redrw": False, "qa": False}
                        )
                        win.main_toolbar.layout().invalidate()
                        app.processEvents()
                        idle_w = win.main_toolbar.layout().sizeHint().width()
                        self.assertLessEqual(
                            idle_w,
                            1280,
                            f"Toolbar layout exceeds 1280px in theme {tid} (idle, n={n}): {idle_w}px",
                        )
                        if ext_btn is not None:
                            self.assertFalse(
                                ext_btn.isVisible(),
                                f"Toolbar extension button visible in theme {tid} (idle, n={n})",
                            )
                        self.assertIn("局部返工", win.btn_redrw_batch.toolTip())
                        self.assertIn("全局返工", win.btn_redrw_batch.toolTip())
                        win._refresh_toolbar_stage_indicators(
                            {"ai": True, "sw": True, "redrw": True, "qa": True}
                        )
                        win.main_toolbar.layout().invalidate()
                        app.processEvents()
                        act_w = win.main_toolbar.layout().sizeHint().width()
                        self.assertLessEqual(
                            act_w,
                            1280,
                            f"Toolbar layout exceeds 1280px in theme {tid} (all stageActive, n={n}): {act_w}px",
                        )
                        if ext_btn is not None:
                            self.assertFalse(
                                ext_btn.isVisible(),
                                f"Toolbar extension button visible in theme {tid} (all stageActive, n={n})",
                            )
                        self.assertIn("局部返工", win.btn_redrw_batch.toolTip())
                        self.assertIn("全局返工", win.btn_redrw_batch.toolTip())
                win.btn_analyze_batch.setText("1. 识图 (0)")
                win.btn_sw_batch.setText("2. SW建模出图 (0)")
                win.btn_redrw_batch.setText("重出图 (0)")
                win.btn_qa_batch.setText("3. 视觉质检 (0)")
                win._refresh_toolbar_stage_indicators(
                    {"ai": False, "sw": False, "redrw": False, "qa": False}
                )
                mock_save.assert_not_called()
                mock_save_shell.assert_not_called()
            finally:
                self._close_window(win)

    def test_redrw_menu_counts_and_busy_exclusion(self) -> None:
        win = self._make_window()
        try:
            t_patch = self._make_task("p-ok", "D-01", qa_status="未通过(62)", custom_script="a = 1")
            t_fb = self._make_task("p-fb", "D-02", qa_status="未通过(58)", custom_script="", part_path="")
            t_pass = self._make_task("pass", "D-03", qa_status="通过(92)", custom_script="a = 1")
            t_unrun = self._make_task("unrun", "D-04", qa_status="未质检", custom_script="a = 1")
            t_np = self._make_task("np", "D-05", qa_status="未通过(50)", manual_non_part=True)
            t_busy_sw = self._make_task("busy-sw", "D-06", qa_status="未通过(55)", custom_script="a = 1")
            t_busy_ai = self._make_task("busy-ai", "D-07", qa_status="未通过(52)", custom_script="a = 1")
            t_busy_pend = self._make_task("busy-pend", "D-08", qa_status="未通过(49)", custom_script="a = 1")

            win.sw_worker.list_queue_snapshot.return_value = [
                {"task_id": "busy-sw", "state": "queued", "repair_mode": "normal"}
            ]
            orig_is_pending = win._run_queue.is_pending
            win._run_queue.is_pending = (
                lambda kind, tid: (kind == "ai" and tid == "busy-ai") or orig_is_pending(kind, tid)
            )
            win._qa_repair_pending_build.add("busy-pend")

            self._load_tasks(win, [t_patch, t_fb, t_pass, t_unrun, t_np, t_busy_sw, t_busy_ai, t_busy_pend])
            win._batch_check("all")

            win._refresh_redrw_batch_menu_counts()
            self.assertEqual(win.act_redrw_patch_qa_failed.text(), "局部返工：质检未通过零件 (1)")
            self.assertEqual(win.act_redrw_patch_checked.text(), "局部返工：已勾选可补修零件 (3)")
            self.assertEqual(win.act_redrw_full_qa_failed.text(), "全局返工：质检未通过零件 (2)")
            self.assertEqual(win.act_redrw_full_checked.text(), "全局返工：已勾选任务 (4)")

            # Direct _patch_rework_tasks / _rework_tasks also refuse queued SW build,
            # _run_queue busy tasks, and _qa_repair_pending_build tasks
            win._dispatch_qa_repair_analyze = MagicMock()
            win.sw_worker.enqueue_build.reset_mock()
            win._patch_rework_tasks([t_busy_sw, t_busy_ai, t_busy_pend], force_incremental=True)
            win.sw_worker.enqueue_build.assert_not_called()
            win._rework_tasks([t_busy_sw, t_busy_ai, t_busy_pend])
            win._dispatch_qa_repair_analyze.assert_not_called()

            # Also verify _run_queue qa active/pending blocks direct dispatchers
            t_busy_qa = self._make_task("busy-qa", "D-09", qa_status="未通过(48)", custom_script="a = 1")
            orig_is_active = win._run_queue.is_active
            win._run_queue.is_active = (
                lambda kind, tid: (kind == "qa" and tid == "busy-qa") or orig_is_active(kind, tid)
            )
            self._load_tasks(win, [t_busy_qa])
            win._patch_rework_tasks([t_busy_qa], force_incremental=True)
            win.sw_worker.enqueue_build.assert_not_called()
            win._rework_tasks([t_busy_qa])
            win._dispatch_qa_repair_analyze.assert_not_called()
        finally:
            self._close_window(win)

    def test_batch_patch_rework_qa_failed_and_smart_split_and_fallback_prompt(self) -> None:
        win = self._make_window()
        try:
            t_patch = self._make_task(
                "p-1", "D-P1", qa_status="未通过(64)", custom_script="a = 1", rework_fail_count=1
            )
            t_fb = self._make_task(
                "fb-1", "D-F1", qa_status="未通过(52)", custom_script="", part_path=""
            )
            self._load_tasks(win, [t_patch, t_fb])
            win._patch_rework_tasks = MagicMock()
            win._rework_tasks = MagicMock()

            def _exec_click_label(label: str):
                def _fake_exec(box_self: object) -> int:
                    for b in box_self.buttons():
                        if b.text() == label:
                            box_self._fake_clicked = b
                            break
                    return 0

                return _fake_exec

            # 1. Mixed smart split -> click patch-only
            with (
                patch("bp2sw.gui.main_window.QMessageBox.exec", _exec_click_label("仅局部返工可补修项 (1)")),
                patch(
                    "bp2sw.gui.main_window.QMessageBox.clickedButton",
                    lambda self: getattr(self, "_fake_clicked", None),
                ),
            ):
                win._run_batch_patch_rework(mode="qa_failed")
            win._patch_rework_tasks.assert_called_once()
            self.assertEqual([t.task_id for t in win._patch_rework_tasks.call_args.args[0]], ["p-1"])
            self.assertTrue(win._patch_rework_tasks.call_args.kwargs.get("force_incremental"))

            # 2. Mixed smart split -> click all (includes fallback item)
            win._patch_rework_tasks.reset_mock()
            with (
                patch(
                    "bp2sw.gui.main_window.QMessageBox.exec",
                    _exec_click_label("全部返工（含 1 项回退全量）"),
                ),
                patch(
                    "bp2sw.gui.main_window.QMessageBox.clickedButton",
                    lambda self: getattr(self, "_fake_clicked", None),
                ),
            ):
                win._run_batch_patch_rework(mode="qa_failed")
            win._patch_rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._patch_rework_tasks.call_args.args[0]],
                ["p-1"],
            )
            win._rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._rework_tasks.call_args.args[0]],
                ["fb-1"],
            )

            # 3. Mixed smart split -> close/X (clickedButton returns None) fails closed
            win._patch_rework_tasks.reset_mock()
            win._rework_tasks.reset_mock()
            with (
                patch("bp2sw.gui.main_window.QMessageBox.exec", lambda _self: 0),
                patch("bp2sw.gui.main_window.QMessageBox.clickedButton", lambda _self: None),
            ):
                win._run_batch_patch_rework(mode="qa_failed")
            win._patch_rework_tasks.assert_not_called()
            win._rework_tasks.assert_not_called()

            # 4. Fallback-only -> defaults to No; No does nothing, Yes calls _rework_tasks
            self._load_tasks(win, [t_fb])
            with patch(
                "bp2sw.gui.main_window.QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ) as mock_q:
                win._run_batch_patch_rework(mode="qa_failed")
                self.assertEqual(mock_q.call_args.args[4], QMessageBox.StandardButton.No)
            win._rework_tasks.assert_not_called()

            with patch(
                "bp2sw.gui.main_window.QMessageBox.question",
                return_value=QMessageBox.StandardButton.Yes,
            ):
                win._run_batch_patch_rework(mode="qa_failed")
            win._rework_tasks.assert_called_once()
            self.assertEqual([t.task_id for t in win._rework_tasks.call_args.args[0]], ["fb-1"])

            # 5. Antigravity bridge mode guards upfront before showing confirmation
            win.cfg.ai_engine = "antigravity_bridge"
            win._patch_rework_tasks.reset_mock()
            win._rework_tasks.reset_mock()
            with (
                patch("bp2sw.gui.main_window.QMessageBox.information") as mock_info,
                patch("bp2sw.gui.main_window.QMessageBox.question") as mock_q,
            ):
                win._run_batch_patch_rework(mode="qa_failed")
                mock_info.assert_called_once()
                mock_q.assert_not_called()
            win._rework_tasks.assert_not_called()
        finally:
            self._close_window(win)

    def test_batch_patch_rework_checked_handles_fallback_only_and_smart_split(self) -> None:
        win = self._make_window()
        try:
            t_patch = self._make_task(
                "cp-1", "D-CP1", qa_status="未通过(64)", custom_script="a = 1"
            )
            t_fb = self._make_task(
                "cfb-1", "D-CFB1", qa_status="未通过(52)", custom_script="", part_path=""
            )
            t_pass = self._make_task(
                "cpass-1", "D-CPS1", qa_status="通过(92)", custom_script="a = 1"
            )
            self._load_tasks(win, [t_patch, t_fb, t_pass])
            win._batch_check("all")
            win._patch_rework_tasks = MagicMock()
            win._rework_tasks = MagicMock()

            def _exec_click_label(label: str):
                def _fake_exec(box_self: object) -> int:
                    for b in box_self.buttons():
                        if b.text() == label:
                            box_self._fake_clicked = b
                            break
                    return 0

                return _fake_exec

            # 1. Mixed checked -> patch-only
            with (
                patch(
                    "bp2sw.gui.main_window.QMessageBox.exec",
                    _exec_click_label("仅局部返工可补修项 (2)"),
                ),
                patch(
                    "bp2sw.gui.main_window.QMessageBox.clickedButton",
                    lambda self: getattr(self, "_fake_clicked", None),
                ),
            ):
                win._run_batch_patch_rework(mode="checked")
            win._patch_rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._patch_rework_tasks.call_args.args[0]],
                ["cp-1", "cpass-1"],
            )

            # 2. Mixed checked -> all (includes fallback item)
            win._patch_rework_tasks.reset_mock()
            with (
                patch(
                    "bp2sw.gui.main_window.QMessageBox.exec",
                    _exec_click_label("全部返工（含 1 项回退全量）"),
                ),
                patch(
                    "bp2sw.gui.main_window.QMessageBox.clickedButton",
                    lambda self: getattr(self, "_fake_clicked", None),
                ),
            ):
                win._run_batch_patch_rework(mode="checked")
            win._patch_rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._patch_rework_tasks.call_args.args[0]],
                ["cp-1", "cpass-1"],
            )
            win._rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._rework_tasks.call_args.args[0]],
                ["cfb-1"],
            )

            # 3. Mixed checked -> close/X fails closed
            win._patch_rework_tasks.reset_mock()
            win._rework_tasks.reset_mock()
            with (
                patch("bp2sw.gui.main_window.QMessageBox.exec", lambda _self: 0),
                patch("bp2sw.gui.main_window.QMessageBox.clickedButton", lambda _self: None),
            ):
                win._run_batch_patch_rework(mode="checked")
            win._patch_rework_tasks.assert_not_called()
            win._rework_tasks.assert_not_called()

            # 4. Fallback-only checked -> defaults to No; No does nothing, Yes calls _rework_tasks
            self._load_tasks(win, [t_fb])
            win._batch_check("all")
            with patch(
                "bp2sw.gui.main_window.QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ) as mock_q:
                win._run_batch_patch_rework(mode="checked")
                self.assertEqual(mock_q.call_args.args[4], QMessageBox.StandardButton.No)
                self.assertIn("已勾选的 1 项质检未通过零件", mock_q.call_args.args[2])
            win._rework_tasks.assert_not_called()

            with patch(
                "bp2sw.gui.main_window.QMessageBox.question",
                return_value=QMessageBox.StandardButton.Yes,
            ):
                win._run_batch_patch_rework(mode="checked")
            win._rework_tasks.assert_called_once()
            self.assertEqual([t.task_id for t in win._rework_tasks.call_args.args[0]], ["cfb-1"])
        finally:
            self._close_window(win)

    def test_batch_full_rework_qa_failed_dispatches_only_failed_idle_tasks(self) -> None:
        win = self._make_window()
        try:
            t_fail_1 = self._make_task("f1", "D-01", qa_status="未通过(61)", rework_fail_count=1)
            t_fail_2 = self._make_task("f2", "D-02", qa_status="未通过(55)", qa_repair_round=2)
            t_busy = self._make_task("f-busy", "D-03", qa_status="未通过(50)")
            t_pass = self._make_task("pass", "D-04", qa_status="通过(95)")
            t_unrun = self._make_task("unrun", "D-05", qa_status="未质检")
            t_np = self._make_task("np", "D-06", qa_status="未通过(40)", manual_non_part=True)

            win.sw_worker.list_queue_snapshot.return_value = [
                {"task_id": "f-busy", "state": "queued", "repair_mode": "normal"}
            ]
            self._load_tasks(win, [t_fail_1, t_fail_2, t_busy, t_pass, t_unrun, t_np])
            win._batch_check("all")
            win._rework_tasks = MagicMock()

            with patch(
                "bp2sw.gui.main_window.QMessageBox.question",
                return_value=QMessageBox.StandardButton.Yes,
            ) as mock_q:
                win._run_batch_full_rework(mode="qa_failed")
                mock_q.assert_called_once()
                msg = mock_q.call_args.args[2]
                self.assertIn("2 项顽固件将自动单件升档至高配模型", msg)
                self.assertIn("另有 1 项正在执行或排队中", msg)
            win._rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._rework_tasks.call_args.args[0]],
                ["f1", "f2"],
            )
        finally:
            self._close_window(win)

    def test_batch_full_rework_checked_smart_split_prioritizes_qa_failed_and_fails_closed(self) -> None:
        win = self._make_window()
        try:
            t_fail = self._make_task("f1", "D-01", qa_status="未通过(61)")
            t_pass = self._make_task("p1", "D-02", qa_status="通过(93)")
            t_unrun = self._make_task("u1", "D-03", qa_status="未质检")
            self._load_tasks(win, [t_fail, t_pass, t_unrun])
            win._batch_check("all")
            win._rework_tasks = MagicMock()

            def _exec_click_label(label: str):
                def _fake_exec(box_self: object) -> int:
                    for b in box_self.buttons():
                        if b.text() == label:
                            box_self._fake_clicked = b
                            break
                    return 0

                return _fake_exec

            # 1. Mixed checked -> click QA-failed only
            with (
                patch(
                    "bp2sw.gui.main_window.QMessageBox.exec",
                    _exec_click_label("仅全局返工质检未通过项 (1)"),
                ),
                patch(
                    "bp2sw.gui.main_window.QMessageBox.clickedButton",
                    lambda self: getattr(self, "_fake_clicked", None),
                ),
            ):
                win._run_batch_full_rework(mode="checked")
            win._rework_tasks.assert_called_once()
            self.assertEqual([t.task_id for t in win._rework_tasks.call_args.args[0]], ["f1"])

            # 2. Mixed checked -> click all
            win._rework_tasks.reset_mock()
            with (
                patch(
                    "bp2sw.gui.main_window.QMessageBox.exec",
                    _exec_click_label("全部全局返工 (3)"),
                ),
                patch(
                    "bp2sw.gui.main_window.QMessageBox.clickedButton",
                    lambda self: getattr(self, "_fake_clicked", None),
                ),
            ):
                win._run_batch_full_rework(mode="checked")
            win._rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._rework_tasks.call_args.args[0]],
                ["f1", "p1", "u1"],
            )

            # 3. Mixed checked -> close/X fails closed
            win._rework_tasks.reset_mock()
            with (
                patch("bp2sw.gui.main_window.QMessageBox.exec", lambda _self: 0),
                patch("bp2sw.gui.main_window.QMessageBox.clickedButton", lambda _self: None),
            ):
                win._run_batch_full_rework(mode="checked")
            win._rework_tasks.assert_not_called()

            # 4. Only passed/unrun checked -> defaults to No, fails closed
            self._load_tasks(win, [t_pass, t_unrun])
            win._batch_check("all")
            with patch(
                "bp2sw.gui.main_window.QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ) as mock_q:
                win._run_batch_full_rework(mode="checked")
                self.assertEqual(mock_q.call_args.args[4], QMessageBox.StandardButton.No)
            win._rework_tasks.assert_not_called()

            with patch(
                "bp2sw.gui.main_window.QMessageBox.question",
                return_value=QMessageBox.StandardButton.Yes,
            ):
                win._run_batch_full_rework(mode="checked")
            win._rework_tasks.assert_called_once()
            self.assertEqual(
                [t.task_id for t in win._rework_tasks.call_args.args[0]],
                ["p1", "u1"],
            )
        finally:
            self._close_window(win)


if __name__ == "__main__":
    unittest.main()
