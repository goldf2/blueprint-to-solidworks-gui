"""Unit tests for Phase 2 Unified Task Queue Manager."""

from __future__ import annotations

import dataclasses
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from bp2sw.config import AppConfig
from bp2sw.gui.styles import get_theme_palette
from bp2sw.schemas import BlueprintSpec, TaskRecord


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication([])
    return app


def _make_spec(part_name: str = "垫片", category: str = "custom_script", summary: str = "") -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number="D-001",
        part_name=part_name,
        category=category,
        custom_geometry_summary=summary or part_name,
    )


def _make_task(
    tid: str,
    dno: str,
    part_name: str = "垫片",
    image_path: str = "",
    preview_drw_path: str = "",
    spec: BlueprintSpec | None = None,
) -> TaskRecord:
    t = TaskRecord(
        task_id=tid,
        drawing_number=dno,
        part_name=part_name,
        image_path=image_path,
        preview_drw_path=preview_drw_path,
    )
    if spec is not None:
        t.spec_json = spec.model_dump_json()
    return t


class TestManagedRunQueue(unittest.TestCase):
    def test_enqueue_dedup_front_promote_and_concurrency(self):
        from bp2sw.task_queue import ManagedRunQueue

        q = ManagedRunQueue()
        self.assertTrue(q.enqueue("ai", "t1", {"n": 1}, drawing_number="D1", part_name="P1", complexity_score=80))
        self.assertTrue(q.enqueue("ai", "t2", {"n": 2}, drawing_number="D2", part_name="P2", complexity_score=15))
        self.assertTrue(q.enqueue("qa", "t1", {"n": 3}, drawing_number="D1", part_name="P1"))

        # Duplicate pending updates payload and returns False
        self.assertFalse(q.enqueue("ai", "t2", {"n": 22}, front=True, drawing_number="D2", part_name="P2-upd"))
        snap = q.snapshot()
        self.assertEqual([(e.kind, e.task_id) for e in snap], [("ai", "t2"), ("ai", "t1"), ("qa", "t1")])
        self.assertEqual(snap[0].part_name, "P2-upd")

        # pop_ready obeys max_concurrency
        popped = q.pop_ready(2)
        self.assertEqual([(k, tid, p["n"]) for k, tid, p in popped], [("ai", "t2", 22), ("ai", "t1", 1)])
        self.assertEqual(q.counts(), (2, 1))

        # Already-active dedup returns False and leaves active untouched
        self.assertFalse(q.enqueue("ai", "t2", {"n": 999}))
        self.assertTrue(q.is_active("ai", "t2"))
        self.assertFalse(q.is_pending("ai", "t2"))

        # Pop blocked while at capacity
        self.assertEqual(q.pop_ready(2), [])

        # Snapshot lists running before queued
        snap2 = q.snapshot()
        self.assertEqual([e.state for e in snap2], ["running", "running", "queued"])

        # Finishing one frees one slot
        self.assertTrue(q.mark_finished("ai", "t2"))
        self.assertFalse(q.mark_finished("ai", "t2"))
        popped2 = q.pop_ready(2)
        self.assertEqual([(k, tid) for k, tid, _p in popped2], [("qa", "t1")])

    def test_pause_resume_promote_move_remove_sort_clear(self):
        from bp2sw.task_queue import ManagedRunQueue

        q = ManagedRunQueue()
        q.enqueue("ai", "a", "pa", complexity_score=70)
        q.enqueue("ai", "b", "pb", complexity_score=10)
        q.enqueue("ai", "c", "pc", complexity_score=40)

        q.pause()
        self.assertTrue(q.is_paused())
        self.assertEqual(q.pop_ready(4), [])

        # Move / promote / sort
        self.assertTrue(q.move("ai", "c", -1))
        self.assertEqual([e.task_id for e in q.snapshot()], ["a", "c", "b"])
        self.assertFalse(q.move("ai", "a", -1))
        self.assertTrue(q.promote("ai", "b"))
        self.assertEqual([e.task_id for e in q.snapshot()], ["b", "a", "c"])
        self.assertEqual(q.sort_pending(lambda s: s.complexity_score or 50), 3)
        self.assertEqual([e.task_id for e in q.snapshot()], ["b", "c", "a"])

        # Remove single pending
        self.assertEqual(q.remove_pending("ai", "c"), "pc")
        self.assertIsNone(q.remove_pending("ai", "missing"))

        # Resume, start one, then clear_pending leaves active untouched
        q.resume()
        self.assertFalse(q.is_paused())
        started = q.pop_ready(1)
        self.assertEqual([tid for _k, tid, _p in started], ["b"])
        self.assertIsNone(q.remove_pending("ai", "b"))
        cleared = q.clear_pending()
        self.assertEqual([(k, tid) for k, tid, _p in cleared], [("ai", "a")])
        self.assertEqual(q.counts(), (1, 0))
        self.assertTrue(q.is_active("ai", "b"))

        # clear_all resets pause and empties active + pending (preserving payloads for both)
        q.enqueue("qa", "x", "px")
        q.pause()
        removed_all = q.clear_all()
        self.assertEqual(len(removed_all), 2)
        self.assertEqual({tid: payload for _k, tid, payload in removed_all}, {"b": "pb", "x": "px"})
        self.assertFalse(q.is_paused())
        self.assertEqual(q.counts(), (0, 0))


class TestSolidWorksQueueWorkerQueueOps(unittest.TestCase):
    def _make_worker(self) -> "SolidWorksQueueWorker":
        from bp2sw.workers import SolidWorksQueueWorker

        cfg = AppConfig(sw_execution_mode="local", sw_prefetch_custom_scripts=False, sw_parallel_workers=1)
        return SolidWorksQueueWorker(cfg)

    def test_pause_resume_multi_project_isolation_and_no_busy_wait(self):
        from bp2sw.workers import ProjectSWProxy

        w = self._make_worker()
        proxy_a = ProjectSWProxy(w, project_id="projA")
        proxy_b = ProjectSWProxy(w, project_id="projB")
        try:
            t_a1 = _make_task("a1", "A-01", "底座")
            t_b1 = _make_task("b1", "B-01", "压板")
            proxy_a.enqueue_build(t_a1)
            proxy_b.enqueue_build(t_b1)

            proxy_a.pause_builds()
            self.assertTrue(proxy_a.is_builds_paused())
            self.assertFalse(proxy_b.is_builds_paused())

            # Project B build pops normally even though Project A is paused
            cmd = w._pop_next_command(timeout=0.05)
            self.assertIsNotNone(cmd)
            assert cmd is not None
            self.assertEqual(cmd[0], "build")
            self.assertEqual(cmd[1][0].task_id, "b1")
            self.assertEqual(cmd[1][1], "projB")

            # Only paused build remains -> _pop_next_command waits instead of spinning immediately
            t0 = time.monotonic()
            none_cmd = w._pop_next_command(timeout=0.08)
            elapsed = time.monotonic() - t0
            self.assertIsNone(none_cmd)
            self.assertGreaterEqual(elapsed, 0.05)

            # Interactive check still bypasses paused builds immediately
            proxy_a.enqueue_check_connection()
            chk_cmd = w._pop_next_command(timeout=0.05)
            self.assertIsNotNone(chk_cmd)
            assert chk_cmd is not None
            self.assertEqual(chk_cmd[0], "check")

            # Aux pop also respects pause and waits
            t1 = time.monotonic()
            w.cfg.sw_parallel_workers = 2
            aux_none = w._pop_next_build_only(1, timeout=0.08)
            elapsed_aux = time.monotonic() - t1
            self.assertIsNone(aux_none)
            self.assertGreaterEqual(elapsed_aux, 0.05)

            # cancel_project resets pause flag for projA
            removed = proxy_a.cancel_project()
            self.assertEqual(removed, 1)
            self.assertFalse(proxy_a.is_builds_paused())

            # Re-enqueue after resume pops cleanly
            proxy_a.enqueue_build(t_a1)
            proxy_a.pause_builds()
            proxy_a.resume_builds()
            self.assertFalse(proxy_a.is_builds_paused())
            cmd_a = w._pop_next_command(timeout=0.05)
            self.assertIsNotNone(cmd_a)
            assert cmd_a is not None
            self.assertEqual(cmd_a[1][0].task_id, "a1")
        finally:
            proxy_a.detach()
            proxy_b.detach()

    def test_snapshot_promote_move_remove_reorder_and_clear_pending_only(self):
        from bp2sw.workers import ProjectSWProxy

        w = self._make_worker()
        proxy = ProjectSWProxy(w, project_id="p1")
        try:
            t1 = _make_task("t1", "D-01", "一")
            t2 = _make_task("t2", "D-02", "二")
            t3 = _make_task("t3", "D-03", "三")
            t4 = _make_task("t4", "D-04", "四")
            for t in (t1, t2, t3, t4):
                proxy.enqueue_build(t)

            # Simulate t1 actively running
            popped = w._pop_next_command(timeout=0.05)
            self.assertIsNotNone(popped)
            assert popped is not None
            self.assertEqual(popped[1][0].task_id, "t1")

            snap = proxy.list_queue_snapshot()
            self.assertEqual([(d["task_id"], d["state"]) for d in snap], [
                ("t1", "running"),
                ("t2", "queued"),
                ("t3", "queued"),
                ("t4", "queued"),
            ])

            # Promote t4
            self.assertTrue(proxy.promote_pending_build("t4"))
            self.assertFalse(proxy.promote_pending_build("t1"))  # active cannot be promoted
            self.assertEqual([d["task_id"] for d in proxy.list_queue_snapshot() if d["state"] == "queued"], ["t4", "t2", "t3"])

            # Move t3 up
            self.assertTrue(proxy.move_pending_build("t3", -1))
            self.assertEqual([d["task_id"] for d in proxy.list_queue_snapshot() if d["state"] == "queued"], ["t4", "t3", "t2"])

            # Reorder
            cnt = proxy.reorder_pending_builds(["t2", "t4"])
            self.assertEqual(cnt, 3)
            self.assertEqual([d["task_id"] for d in proxy.list_queue_snapshot() if d["state"] == "queued"], ["t2", "t4", "t3"])

            # Remove single pending
            self.assertTrue(proxy.remove_pending_build("t4"))
            self.assertFalse(proxy.remove_pending_build("t1"))  # active not removed
            self.assertEqual([d["task_id"] for d in proxy.list_queue_snapshot() if d["state"] == "queued"], ["t2", "t3"])

            # clear_pending_builds_only leaves active t1 intact
            removed_ids = proxy.clear_pending_builds_only()
            self.assertEqual(removed_ids, ["t2", "t3"])
            self.assertEqual(proxy.active_build_task_ids(), {"t1"})
            self.assertEqual(proxy.pending_build_count(), 0)
        finally:
            proxy.detach()

    def test_move_and_reorder_preserve_priority_bands_across_projects(self):
        from bp2sw.workers import ProjectSWProxy

        w = self._make_worker()
        proxy_a = ProjectSWProxy(w, project_id="projA")
        proxy_b = ProjectSWProxy(w, project_id="projB")
        try:
            # Enqueue distinct priority bands (15, 20, 30) in projA and a band-20 item in projB
            a1 = _make_task("a1", "A-1", "一")
            a2 = _make_task("a2", "A-2", "二")
            a3 = _make_task("a3", "A-3", "三")
            b1 = _make_task("b1", "B-1", "乙")
            proxy_a.enqueue_build(a1)
            proxy_a.promote_pending_build("a1")  # prio 15
            proxy_a.enqueue_build(a2, high_priority=True)  # prio 20
            proxy_a.enqueue_build(a3, high_priority=False)  # prio 30
            proxy_b.enqueue_build(b1, high_priority=True)  # prio 20

            # Capture exact projA priority slots before move/reorder
            orig_slots = [d["priority"] for d in proxy_a.list_queue_snapshot()]
            self.assertEqual(orig_slots, [15, 20, 30])

            self.assertTrue(proxy_a.move_pending_build("a3", -1))
            moved_snap = proxy_a.list_queue_snapshot()
            self.assertEqual([d["task_id"] for d in moved_snap], ["a1", "a3", "a2"])
            self.assertEqual([d["priority"] for d in moved_snap], [15, 20, 30])
            self.assertEqual([d["priority"] for d in proxy_b.list_queue_snapshot()], [20])

            self.assertEqual(proxy_a.reorder_pending_builds(["a2", "a1", "a3"]), 3)
            reord_snap = proxy_a.list_queue_snapshot()
            self.assertEqual([d["task_id"] for d in reord_snap], ["a2", "a1", "a3"])
            self.assertEqual([d["priority"] for d in reord_snap], [15, 20, 30])
            self.assertEqual([d["priority"] for d in proxy_b.list_queue_snapshot()], [20])
        finally:
            proxy_a.detach()
            proxy_b.detach()


class TestTaskQueueDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _get_qapp()

    def test_dialog_renders_filters_disables_running_and_emits_signals(self):
        from bp2sw.gui.task_queue_dialog import TaskQueueDialog
        from bp2sw.task_queue import QueueEntryView

        entries = [
            QueueEntryView(kind="ai", task_id="t1", drawing_number="D-01", part_name="底板", source_group="G1", state="running", priority=10, tier_label="快速(helium)"),
            QueueEntryView(kind="ai", task_id="t2", drawing_number="D-02", part_name="支架", source_group="G1", state="queued", priority=10, complexity_score=45, tier_label="均衡(neon-med)"),
            QueueEntryView(kind="sw", task_id="t3", drawing_number="D-03", part_name="轴套", source_group="G2", state="queued", priority=30, complexity_score=12, detail="常规"),
        ]
        paused_state = [False]
        dlg = TaskQueueDialog(lambda: (entries, paused_state[0]), palette=get_theme_palette("dark_cad"))
        try:
            dlg.refresh_queue()
            self.assertEqual(dlg.tbl.rowCount(), 3)
            self.assertIn("运行中: 1", dlg.lbl_summary.text())
            self.assertIn("等待排队: 2", dlg.lbl_summary.text())
            self.assertEqual(dlg.btn_pause_resume.text(), "暂停队列")

            # Selecting running row disables reorder/remove
            dlg.tbl.selectRow(0)
            self.assertFalse(dlg.btn_promote.isEnabled())
            self.assertFalse(dlg.btn_move_up.isEnabled())
            self.assertFalse(dlg.btn_move_down.isEnabled())
            self.assertFalse(dlg.btn_remove.isEnabled())

            # Selecting queued row enables reorder/remove and emits expected signals
            promoted = []
            moved = []
            removed = []
            located = []
            dlg.promote_requested.connect(promoted.append)
            dlg.move_requested.connect(lambda k, tid, d: moved.append((k, tid, d)))
            dlg.remove_requested.connect(removed.append)
            dlg.locate_task_requested.connect(located.append)

            dlg.tbl.selectRow(1)
            self.assertTrue(dlg.btn_promote.isEnabled())
            self.assertTrue(dlg.btn_remove.isEnabled())
            dlg.btn_promote.click()
            dlg.btn_move_down.click()
            dlg.btn_remove.click()
            self.assertEqual(promoted, [[("ai", "t2")]])
            self.assertEqual(moved, [("ai", "t2", 1)])
            self.assertEqual(removed, [[("ai", "t2")]])

            # Stage filter
            dlg.cmb_stage.setCurrentText("SW建模")
            self.assertEqual(dlg.tbl.rowCount(), 1)
            self.assertEqual(dlg.tbl.item(0, 3).text(), "D-03")

            # Paused label + theme switching
            paused_state[0] = True
            dlg.refresh_queue()
            self.assertEqual(dlg.btn_pause_resume.text(), "继续队列")
            self.assertIn("已暂停", dlg.lbl_summary.text())
            dlg.apply_theme(get_theme_palette("solidworks_light"))

            # Multi-row selection survives refresh_queue()
            dlg.cmb_stage.setCurrentText("全部")
            dlg.refresh_queue()
            sel_model = dlg.tbl.selectionModel()
            model = dlg.tbl.model()
            from PySide6.QtCore import QItemSelectionModel
            sel_model.clearSelection()
            flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
            for r in (0, 1, 2):
                sel_model.select(model.index(r, 0), flags)
            dlg.refresh_queue()
            kept_rows = sorted({idx.row() for idx in sel_model.selectedRows()})
            self.assertEqual(kept_rows, [0, 1, 2])
        finally:
            dlg.close()
            dlg.deleteLater()


class TestMainWindowQueueWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _get_qapp()

    def test_mainwindow_queue_concurrency_pause_remove_sort_and_clear_waiting(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.antigravity_agent import AntigravityCLIAgent
        from bp2sw.workers import SolidWorksQueueWorker

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "bp.png"
            img.write_bytes(b"png")
            cfg_path = Path(td) / "cfg.json"
            cfg = AppConfig(
                output_dir=str(Path(td) / "out"),
                auto_check_updates=False,
                ai_engine="antigravity_cli",
                max_gemini_workers=2,
                sw_prefetch_custom_scripts=False,
            )

            class DummySWWorker(SolidWorksQueueWorker):
                def start(self, *_a, **_kw):
                    return None

                def shutdown(self, timeout_ms: int = 4000) -> bool:
                    return True

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", DummySWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None), \
                 patch.object(AntigravityCLIAgent, "is_available", return_value=(True, r"C:\fake\agy.exe")):
                cfg.save()
                win = mw_mod.MainWindow()
                try:
                    t_heavy = _make_task("t_heavy", "A0-本台床身木模-01", "本台床身木模", image_path=str(img))
                    t_med = _make_task("t_med", "M-支架-02", "支架", image_path=str(img))
                    t_simple = _make_task("t_simple", "S-垫片-03", "垫片", image_path=str(img))
                    t_sw_active = _make_task("t_sw_act", "SW-00", "衬套", spec=_make_spec("衬套"))
                    t_sw_wait = _make_task("t_sw_wait", "SW-01", "床身铸件", spec=_make_spec("床身铸件"))
                    win.tasks = [t_heavy, t_med, t_simple, t_sw_active, t_sw_wait]
                    win.task_map = {t.task_id: t for t in win.tasks}
                    win._rebuild_table()

                    # Verify quick queue buttons live in log_header (not main_toolbar)
                    self.assertIs(win.btn_queue_mgr.parent(), win.log_header)
                    self.assertIs(win.btn_pause_queue.parent(), win.log_header)

                    # Queue 3 AI jobs with max_gemini_workers=2 -> 2 started, 1 waiting
                    started = []
                    with patch.object(win.thread_pool, "start", side_effect=started.append):
                        win._dispatch_analyze([t_heavy, t_med, t_simple])
                    self.assertEqual(len(started), 2)
                    self.assertEqual(win._run_queue.counts(), (2, 1))
                    self.assertIn("运行", win.btn_queue_mgr.text())
                    self.assertTrue(win.btn_pause_queue.isEnabled())

                    # Pause halts draining when a slot frees
                    win._toggle_queue_pause()
                    self.assertTrue(win._run_queue.is_paused())
                    self.assertTrue(win.sw_worker.is_builds_paused())
                    self.assertEqual(win.btn_pause_queue.text(), "继续队列")
                    with patch.object(win.thread_pool, "start", side_effect=started.append):
                        win._release_runnable(started[0])
                    self.assertEqual(len(started), 2)  # still paused, t_simple not drained
                    self.assertEqual(win._run_queue.counts(), (1, 1))

                    # Remove pending AI item restores "待识图"
                    win._remove_queue_items([("ai", "t_simple")])
                    self.assertEqual(t_simple.analyze_status, "待识图")
                    self.assertEqual(win._run_queue.counts(), (1, 0))

                    # Re-enqueue two waiting items, sort simple-first, then resume
                    with patch.object(win.thread_pool, "start", side_effect=started.append):
                        win._dispatch_analyze([t_heavy, t_simple])
                    win._sort_queue_by_complexity(ascending=True)
                    pending_ai = [e.task_id for e in win._run_queue.snapshot() if e.state == "queued" and e.kind == "ai"]
                    self.assertEqual(pending_ai[0], "t_simple")

                    # Clear waiting leaves active SW build and active AI runnable intact
                    win.sw_worker.enqueue_build(t_sw_active)
                    win.sw_worker.enqueue_build(t_sw_wait)
                    popped = win.sw_worker._pop_next_command(timeout=0.05)  # paused -> None
                    self.assertIsNone(popped)
                    win.sw_worker.resume_builds()
                    popped = win.sw_worker._pop_next_command(timeout=0.05)
                    self.assertIsNotNone(popped)
                    win.sw_worker.pause_builds()

                    win._clear_waiting_queues()
                    self.assertEqual(win._run_queue.counts(), (1, 0))
                    self.assertEqual(win.sw_worker.active_build_task_ids(), {"t_sw_act"})
                    self.assertEqual(win.sw_worker.pending_build_count(), 0)
                    self.assertEqual(t_sw_wait.sw_status, "待建模")
                finally:
                    win.save_and_prepare_close()
                    win.deleteLater()

    def test_rework_r1_stop_qa_active_guard_restore_tier_and_mixed_priority(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.antigravity_agent import AntigravityCLIAgent
        from bp2sw.workers import SolidWorksQueueWorker

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "bp.png"
            drw = Path(td) / "drw.png"
            img.write_bytes(b"png")
            drw.write_bytes(b"png")
            cfg_path = Path(td) / "cfg.json"
            cfg = AppConfig(
                output_dir=str(Path(td) / "out"),
                auto_check_updates=False,
                ai_engine="antigravity_cli",
                agy_model="gemini-helium-medium",
                agy_script_model="gemini-helium-medium",
                openai_model="auto",
                openai_script_model="auto",
                gemini_model="auto",
                max_gemini_workers=2,
                sw_prefetch_custom_scripts=False,
                qa_pass_score_threshold=85,
            )

            class DummySWWorker(SolidWorksQueueWorker):
                def start(self, *_a, **_kw):
                    return None

                def shutdown(self, timeout_ms: int = 4000) -> bool:
                    return True

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", DummySWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None), \
                 patch.object(AntigravityCLIAgent, "is_available", return_value=(True, r"C:\fake\agy.exe")):
                cfg.save()
                win = mw_mod.MainWindow()
                try:
                    t_ai = _make_task("t_ai", "AI-01", "支架", image_path=str(img))
                    t_ai.qa_repair_round = 2
                    t_qa_pass = _make_task("t_qp", "QA-01", "垫片", image_path=str(img), preview_drw_path=str(drw), spec=_make_spec("垫片"))
                    t_qa_pass.qa_score = 92
                    t_qa_pass.qa_status = "通过(人工)"
                    t_qa_fail = _make_task("t_qf", "QA-02", "底座", image_path=str(img), preview_drw_path=str(drw), spec=_make_spec("底座"))
                    t_qa_fail.qa_score = 68
                    t_qa_fail.qa_status = "未通过(68)"
                    t_sw_only = _make_task("t_sw", "SW-01", "轴套", spec=_make_spec("轴套"))
                    win.tasks = [t_ai, t_qa_pass, t_qa_fail, t_sw_only]
                    win.task_map = {t.task_id: t for t in win.tasks}
                    win._rebuild_table()

                    # 1) Active engine check in _estimate_task_complexity_and_tier(..., "script")
                    _sc, lbl_agy = win._estimate_task_complexity_and_tier(t_sw_only, "script")
                    self.assertEqual(lbl_agy, "")  # inactive openai/gemini auto must NOT leak
                    win.cfg.ai_engine = "gemini_api"
                    _sc2, lbl_gem = win._estimate_task_complexity_and_tier(t_sw_only, "script")
                    self.assertTrue(lbl_gem)  # active gemini_api=auto produces tier label
                    win.cfg.ai_engine = "antigravity_cli"

                    # 2) Re-enqueueing already-active AI task leaves status and qa_repair_round untouched
                    started = []
                    with patch.object(win.thread_pool, "start", side_effect=started.append):
                        win._dispatch_analyze([t_ai])
                    self.assertTrue(win._run_queue.is_active("ai", "t_ai"))
                    t_ai.analyze_status = "识图中..."
                    t_ai.qa_repair_round = 3
                    with patch.object(win.thread_pool, "start", side_effect=started.append):
                        win._dispatch_analyze([t_ai])
                    self.assertEqual(t_ai.analyze_status, "识图中...")
                    self.assertEqual(t_ai.qa_repair_round, 3)

                    # 3) Pause -> enqueue re-QA tasks -> remove restores exact prior QA status / score
                    win._run_queue.pause()
                    win._dispatch_qa([t_qa_pass, t_qa_fail])
                    self.assertEqual(t_qa_pass.qa_status, "排队中")
                    self.assertEqual(t_qa_fail.qa_status, "排队中")
                    win._remove_queue_items([("qa", "t_qp"), ("qa", "t_qf")])
                    self.assertEqual(t_qa_pass.qa_status, "通过(人工)")
                    self.assertEqual(t_qa_fail.qa_status, "未通过(68)")

                    # 4) Active QA re-enqueue guard leaves status untouched
                    win._run_queue.resume()
                    with patch.object(win.thread_pool, "start", side_effect=started.append):
                        win._dispatch_qa([t_qa_pass])
                    self.assertTrue(win._run_queue.is_active("qa", "t_qp"))
                    t_qa_pass.qa_status = "AI视觉对比质检中..."
                    with patch.object(win.thread_pool, "start", side_effect=started.append):
                        win._dispatch_qa([t_qa_pass])
                    self.assertEqual(t_qa_pass.qa_status, "AI视觉对比质检中...")

                    # 5) _stop_queues clears QA "排队中" (preserving prior score) and disables btn_stop
                    win._stop_queues()
                    t_qa_fail.qa_status = "排队中"
                    t_qa_fail.qa_score = 70
                    t_qa_none = _make_task("t_qn", "QA-03", "销", preview_drw_path=str(drw))
                    t_qa_none.qa_status = "排队中"
                    win.tasks.append(t_qa_none)
                    win.task_map[t_qa_none.task_id] = t_qa_none
                    win._stop_queues()
                    self.assertEqual(t_qa_fail.qa_status, "未通过(70)")
                    self.assertEqual(t_qa_none.qa_status, "未质检")
                    self.assertFalse(win.btn_stop.isEnabled())

                    # 6) _enqueue_selected_priority still dispatches to_sw when to_ai fails _check_engine_ready
                    t_un_ai = _make_task("t_un", "U-01", "压板", image_path=str(img))
                    win.tasks.append(t_un_ai)
                    win.task_map[t_un_ai.task_id] = t_un_ai
                    with patch.object(win, "_check_engine_ready", return_value=False), \
                         patch.object(win, "_dispatch_sw") as mock_sw:
                        win._enqueue_selected_priority([t_un_ai, t_sw_only])
                        mock_sw.assert_called_once()
                        self.assertEqual([x.task_id for x in mock_sw.call_args.args[0]], ["t_sw"])
                finally:
                    win.save_and_prepare_close()
                    win.deleteLater()

    def test_stop_queues_preserves_manual_pass_prev_qa_status_queued_and_running(self):
        import bp2sw.config as cfg_mod
        import bp2sw.gui.main_window as mw_mod
        from bp2sw.antigravity_agent import AntigravityCLIAgent
        from bp2sw.workers import SolidWorksQueueWorker

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "bp.png"
            drw = Path(td) / "drw.png"
            img.write_bytes(b"png")
            drw.write_bytes(b"png")
            cfg_path = Path(td) / "cfg.json"
            cfg = AppConfig(
                output_dir=str(Path(td) / "out"),
                auto_check_updates=False,
                ai_engine="antigravity_cli",
                max_gemini_workers=2,
                sw_prefetch_custom_scripts=False,
                qa_pass_score_threshold=85,
            )

            class DummySWWorker(SolidWorksQueueWorker):
                def start(self, *_a, **_kw):
                    return None

                def shutdown(self, timeout_ms: int = 4000) -> bool:
                    return True

            with patch.object(cfg_mod, "CONFIG_PATH", cfg_path), \
                 patch.object(mw_mod, "SolidWorksQueueWorker", DummySWWorker), \
                 patch.object(mw_mod.MainWindow, "_check_for_updates", lambda self, silent=False: None), \
                 patch.object(AntigravityCLIAgent, "is_available", return_value=(True, r"C:\fake\agy.exe")):
                cfg.save()
                win = mw_mod.MainWindow()
                try:
                    t_q = _make_task("t_mq", "MQ-01", "垫片", image_path=str(img), preview_drw_path=str(drw), spec=_make_spec("垫片"))
                    t_q.qa_score = 58
                    t_q.qa_status = "通过(人工)"

                    t_r1 = _make_task("t_mr1", "MR-01", "压板", image_path=str(img), preview_drw_path=str(drw), spec=_make_spec("压板"))
                    t_r1.qa_score = None
                    t_r1.qa_status = "通过(人工)"

                    t_r2 = _make_task("t_mr2", "MR-02", "底座", image_path=str(img), preview_drw_path=str(drw), spec=_make_spec("底座"))
                    t_r2.qa_score = 62
                    t_r2.qa_status = "通过(人工)"

                    win.tasks = [t_q, t_r1, t_r2]
                    win.task_map = {t.task_id: t for t in win.tasks}
                    win._rebuild_table()

                    # Case 1: Queued QA stopped via _stop_queues restores "通过(人工)" instead of "未通过(58)"
                    win._run_queue.pause()
                    win._dispatch_qa([t_q])
                    self.assertEqual(t_q.qa_status, "排队中")
                    win._stop_queues()
                    self.assertEqual(t_q.qa_status, "通过(人工)")

                    # Case 2: Running (in-flight) QA stopped via _stop_queues restores "通过(人工)" (both None & low score)
                    started = []
                    with patch.object(win.thread_pool, "start", side_effect=started.append):
                        win._dispatch_qa([t_r1, t_r2])
                    self.assertTrue(win._run_queue.is_active("qa", "t_mr1"))
                    self.assertTrue(win._run_queue.is_active("qa", "t_mr2"))
                    self.assertEqual(t_r1.qa_status, "质检中...")
                    self.assertEqual(t_r2.qa_status, "质检中...")
                    win._stop_queues()
                    self.assertEqual(t_r1.qa_status, "通过(人工)")
                    self.assertEqual(t_r2.qa_status, "通过(人工)")

                    # Case 3: Repeated antigravity_bridge QA dispatch must NOT overwrite saved "通过(人工)" with transient status
                    t_br = _make_task("t_mbr", "MBR-01", "压块", image_path=str(img), preview_drw_path=str(drw), spec=_make_spec("压块"))
                    t_br.qa_score = 58
                    t_br.qa_status = "通过(人工)"
                    win.tasks.append(t_br)
                    win.task_map[t_br.task_id] = t_br
                    win.cfg.ai_engine = "antigravity_bridge"
                    with patch.object(
                        mw_mod.AntigravityBridgeManager,
                        "export_pending_qa_batch",
                        return_value=(str(Path(td) / "qa_batch.json"), "prompt"),
                    ), patch.object(mw_mod, "AntigravityBridgeDialog"):
                        win._dispatch_qa([t_br], interactive=True)
                        self.assertEqual(t_br.qa_status, "等待AGY质检...")
                        # Second dispatch while already waiting for AGY bridge
                        win._dispatch_qa([t_br], interactive=True)
                        self.assertEqual(t_br.qa_status, "等待AGY质检...")
                    win._stop_queues()
                    self.assertEqual(t_br.qa_status, "通过(人工)")
                finally:
                    win.save_and_prepare_close()
                    win.deleteLater()


if __name__ == "__main__":
    unittest.main()
