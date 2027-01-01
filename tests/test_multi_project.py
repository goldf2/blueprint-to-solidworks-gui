"""Unit and offscreen GUI tests for Phase B multi-project shell, isolation, File menu, and decoupling."""

from __future__ import annotations

import gc
import json
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMenu, QTabBar, QToolButton

import bp2sw.antigravity_agent as agy_mod
import bp2sw.config as cfg_mod
import bp2sw.openai_agent as oai_mod
from bp2sw.antigravity_agent import AntigravityCLIAgent
from bp2sw.config import AppConfig
from bp2sw.gui.main_window import MainWindow
from bp2sw.gui.multi_project_window import MultiProjectShellWindow, _build_shell_tab_qss
from bp2sw.gui.styles import THEME_ORDER, get_theme_palette, get_theme_qss
from bp2sw.openai_agent import CodexCLIAgent
from bp2sw.project_store import EquipmentProjectPackage
from bp2sw.schemas import BlueprintSpec, PlateSpec, TaskRecord
from bp2sw.sw_engine import BuildOutput
from bp2sw.version import APP_VERSION
from bp2sw.workers import (
    GeminiAnalyzeRunnable,
    GeminiQARunnable,
    ProjectSWProxy,
    SolidWorksQueueWorker,
)

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002700-\U000027BF"
    "\U00002600-\U000026FF"
    "]+",
    flags=re.UNICODE,
)


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _iter_actions_with_menu(menu: QMenu):
    for act in menu.actions():
        sub = act.menu()
        if sub is not None:
            yield act, sub
            yield from _iter_actions_with_menu(sub)
        elif not act.isSeparator():
            yield act, None


def _make_package(root: Path, project_name: str, tasks: list[TaskRecord]) -> Path:
    pkg = EquipmentProjectPackage(
        root,
        create_if_missing=True,
        auto_backup_on_open=False,
        project_name=project_name,
        decorate=False,
    )
    try:
        pkg.save_tasks(tasks)
    finally:
        pkg.close()
    return root


class TestMultiProjectAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        _get_app()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._cfg_path = self.root / "config.json"
        self._orig_cfg_path = cfg_mod.CONFIG_PATH
        cfg_mod.CONFIG_PATH = self._cfg_path
        AntigravityCLIAgent.reset_cancel()
        CodexCLIAgent.reset_cancel()

    def tearDown(self) -> None:
        AntigravityCLIAgent.reset_cancel()
        CodexCLIAgent.reset_cancel()
        cfg_mod.CONFIG_PATH = self._orig_cfg_path
        gc.collect()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self._tmp.cleanup()

    def test_version_bumped_to_rc7(self) -> None:
        self.assertEqual(APP_VERSION, "1.3.3-rc.4")

    def test_cancel_for_event_isolation_agy_and_codex(self) -> None:
        for cls, kill_patch_target in (
            (AntigravityCLIAgent, "bp2sw.antigravity_agent._kill_process_tree"),
            (CodexCLIAgent, "bp2sw.openai_agent._kill_process_tree"),
        ):
            ev_a = threading.Event()
            ev_b = threading.Event()
            proc_a = MagicMock(name="proc_a")
            proc_b = MagicMock(name="proc_b")

            with cls._proc_lock:
                cls._active_procs.clear()
                cls._procs_by_cancel_id.clear()
                cls._register_proc_locked(proc_a, ev_a)
                cls._register_proc_locked(proc_b, ev_b)

            killed: list[object] = []
            with patch(kill_patch_target, side_effect=lambda p: killed.append(p)):
                cls.cancel_for_event(None, blocking=True)
                self.assertEqual(killed, [])
                self.assertFalse(ev_a.is_set())
                self.assertFalse(ev_b.is_set())

                cls.cancel_for_event(ev_a, blocking=True)
                self.assertTrue(ev_a.is_set())
                self.assertFalse(ev_b.is_set())
                self.assertEqual(killed, [proc_a])
                self.assertNotIn(proc_a, cls._active_procs)
                self.assertIn(proc_b, cls._active_procs)
                self.assertFalse(cls.is_cancelled())

            with cls._proc_lock:
                cls._unregister_proc_locked(proc_b, ev_b)
                self.assertEqual(len(cls._active_procs), 0)
                self.assertEqual(len(cls._procs_by_cancel_id), 0)

    def test_runnable_ignore_global_cancel_flag(self) -> None:
        cfg = AppConfig(ai_engine="antigravity_cli", output_dir=str(self.root / "out"))
        task = TaskRecord(task_id="t1", drawing_number="D-1", image_path="")
        ev = threading.Event()

        r_iso = GeminiAnalyzeRunnable(cfg, task, cancel_event=ev, ignore_global_cancel=True)
        r_leg = GeminiAnalyzeRunnable(cfg, task, cancel_event=ev, ignore_global_cancel=False)
        q_iso = GeminiQARunnable(cfg, task, cancel_event=ev, ignore_global_cancel=True)
        q_leg = GeminiQARunnable(cfg, task, cancel_event=ev, ignore_global_cancel=False)

        AntigravityCLIAgent._cancel_event.set()
        try:
            self.assertFalse(r_iso._is_cancelled())
            self.assertFalse(q_iso._is_cancelled())
            self.assertTrue(r_leg._is_cancelled())
            self.assertTrue(q_leg._is_cancelled())

            ev.set()
            self.assertTrue(r_iso._is_cancelled())
            self.assertTrue(q_iso._is_cancelled())
        finally:
            AntigravityCLIAgent.reset_cancel()

    def test_qa_runnable_forwards_3d_back_path(self) -> None:
        cfg = AppConfig(ai_engine="antigravity_cli", output_dir=str(self.root / "out"))
        task = TaskRecord(
            task_id="t_qa",
            drawing_number="QA-1",
            image_path="orig.png",
            preview_drw_path="drw.png",
            preview_3d_path="front.png",
            preview_3d_back_path="back.png",
        )
        runnable = GeminiQARunnable(cfg, task, cancel_event=threading.Event(), ignore_global_cancel=True)
        fake_agent = MagicMock()
        captured: dict[str, object] = {}

        def _fake_qa(**kwargs):
            captured.update(kwargs)
            return MagicMock()

        fake_agent.qa_compare_drawing = _fake_qa
        with patch("bp2sw.workers._make_agent", return_value=fake_agent):
            runnable.run()
        self.assertEqual(captured.get("generated_3d_back_png_path"), "back.png")

    def test_shared_worker_project_id_routing_cancel_and_proxy(self) -> None:
        cfg = AppConfig(output_dir=str(self.root / "out"))
        worker = SolidWorksQueueWorker(cfg)
        proxy_a = ProjectSWProxy(worker, project_id="proj_a")
        proxy_b = ProjectSWProxy(worker, project_id="proj_b")

        got_a: list[tuple[str, str]] = []
        got_b: list[tuple[str, str]] = []
        proxy_a.task_started.connect(lambda tid: got_a.append(("start", tid)))
        proxy_a.task_log.connect(lambda tid, msg: got_a.append(("log", f"{tid}:{msg}")))
        proxy_b.task_started.connect(lambda tid: got_b.append(("start", tid)))
        proxy_b.task_log.connect(lambda tid, msg: got_b.append(("log", f"{tid}:{msg}")))

        worker._emit_task_started("same_id", project_id="proj_a")
        worker._emit_task_log("same_id", "hello_a", project_id="proj_a")
        worker._emit_task_started("same_id", project_id="proj_b")
        worker._emit_task_log("same_id", "hello_b", project_id="proj_b")

        self.assertEqual(got_a, [("start", "same_id"), ("log", "same_id:hello_a")])
        self.assertEqual(got_b, [("start", "same_id"), ("log", "same_id:hello_b")])

        t_a = TaskRecord(task_id="same_id", drawing_number="A-1", image_path="")
        t_b = TaskRecord(task_id="same_id", drawing_number="B-1", image_path="")
        self.assertTrue(proxy_a.enqueue_build(t_a))
        self.assertTrue(proxy_b.enqueue_build(t_b))
        self.assertEqual(worker.pending_build_count(), 2)
        self.assertEqual(proxy_a.pending_build_count(), 1)
        self.assertEqual(proxy_b.pending_build_count(), 1)

        # Simulate active build on both projects sharing same task_id
        ev_act_a = threading.Event()
        ev_act_b = threading.Event()
        with worker._cond:
            worker._active_builds["proj_a::act1"] = (worker._build_generation, ev_act_a)
            worker._build_projects["proj_a::act1"] = "proj_a"
            worker._active_builds["proj_b::act1"] = (worker._build_generation, ev_act_b)
            worker._build_projects["proj_b::act1"] = "proj_b"
            worker._prefetch_ready["proj_a::same_id"] = (worker._build_generation, "code_a")
            worker._prefetch_ready["proj_b::same_id"] = (worker._build_generation, "code_b")

        gen_before = worker._build_generation
        removed = proxy_a.cancel_all_builds()
        self.assertEqual(removed, 1)
        self.assertEqual(worker._build_generation, gen_before)
        self.assertTrue(ev_act_a.is_set())
        self.assertFalse(ev_act_b.is_set())
        self.assertNotIn("proj_a::same_id", worker._prefetch_ready)
        self.assertIn("proj_b::same_id", worker._prefetch_ready)
        self.assertEqual(proxy_a.pending_build_count(), 0)
        self.assertEqual(proxy_b.pending_build_count(), 1)

        # Proxy quit/wait are safe no-ops and detach cleanly
        self.assertIsNone(proxy_a.quit())
        self.assertTrue(proxy_a.wait(100))
        proxy_a.detach()
        worker._emit_task_started("after_detach", project_id="proj_a")
        self.assertEqual(len(got_a), 2)
        proxy_b.detach()

    def test_shell_two_concurrent_tabs_dedup_menu_decoupling_and_session_restore(self) -> None:
        pkg_a = _make_package(
            self.root / "10B4s.bp2sw",
            "10B4s",
            [TaskRecord(task_id="a1", drawing_number="10B4-01", part_name="底座", image_path="")],
        )
        pkg_b = _make_package(
            self.root / "13b4s.bp2sw",
            "13b4s",
            [TaskRecord(task_id="b1", drawing_number="13B4-01", part_name="侧板", image_path="")],
        )

        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(
                skip_startup_restore=True,
                skip_auto_update_check=True,
            )
            try:
                win_a = shell.open_project_tab(str(pkg_a))
                # Close initial blank tab so we have exactly 10B4s + 13b4s
                shell.close_project_tab(0, confirm=False)
                win_b = shell.open_project_tab(str(pkg_b))

                self.assertEqual(shell.tab_count(), 2)
                self.assertIn("10B4s.bp2sw", shell.project_tab_bar.tabText(0))
                self.assertIn("13b4s.bp2sw", shell.project_tab_bar.tabText(1))
                self.assertIs(shell.active_window(), win_b)

                # Duplicate open (even uppercase path on Windows) switches instead of opening 3rd tab
                reused = shell.open_project_tab(str(pkg_a).upper())
                self.assertIs(reused, win_a)
                self.assertEqual(shell.tab_count(), 2)
                self.assertIs(shell.active_window(), win_a)

                # Embedded menu bar hidden (no double menu bar); shell menu bar mirrors active tab
                self.assertTrue(win_a.menuBar().isHidden())
                top_titles = [a.text() for a in shell.menuBar().actions()]
                self.assertIn("文件(&F)", top_titles)

                # Complete File menu actions, zero emojis, zero duplicate shortcuts
                seen_shortcuts: dict[str, str] = {}
                all_labels: list[str] = []
                file_labels: list[str] = []
                for top_act in shell.menuBar().actions():
                    sub = top_act.menu()
                    if sub is None:
                        continue
                    is_file = top_act.text() == "文件(&F)"
                    for act, _sub in _iter_actions_with_menu(sub):
                        lbl = act.text()
                        all_labels.append(lbl)
                        if is_file:
                            file_labels.append(lbl)
                        self.assertIsNone(_EMOJI_RE.search(lbl), f"Unexpected emoji in menu: {lbl!r}")
                        sc = act.shortcut().toString().strip()
                        if sc and act.shortcutContext() != 0:  # ignore WidgetShortcut-only menu Delete
                            self.assertNotIn(sc, seen_shortcuts, f"Duplicate shortcut {sc} on {lbl} & {seen_shortcuts.get(sc)}")
                            seen_shortcuts[sc] = lbl

                for expected_substr in (
                    "新建设备项目包",
                    "打开已有项目包",
                    "在新标签页打开项目包",
                    "新建临时文件夹工作区标签页",
                    "最近打开的项目",
                    "工作区与导入向导",
                    "关闭当前项目标签页",
                    "导入图纸/CAD文件",
                    "导入文件夹",
                    "多文件夹扫描导入",
                    "导入 BOM 清单",
                    "加载示例样板",
                    "立即保存当前项目",
                    "打包/另存为设备项目包",
                    "项目包导入 / 导出 / 合并",
                    "导出完整项目包",
                    "从 ZIP 导入项目包",
                    "合并其他项目包",
                    "数据库备份与还原",
                    "立即创建数据库备份",
                    "从历史备份还原",
                    "打开备份文件夹",
                    "导出进度表",
                    "打开当前项目 / 输出文件夹",
                    "退出程序",
                ):
                    self.assertTrue(
                        any(expected_substr in lbl for lbl in file_labels),
                        f"Missing File menu item containing {expected_substr!r} in {file_labels}",
                    )

                # Tab 2 Process-Only default + auto-sync OFF + zero fake rows on unanalyzed tasks
                self.assertFalse(win_a.chk_auto_sync_quote.isChecked())
                win_a.workspace_tabs.setCurrentIndex(1)
                wb = win_a.quote_workbench
                self.assertIsNotNone(wb)
                assert wb is not None
                self.assertTrue(wb._process_only_mode)
                assert wb.result is not None
                self.assertEqual(wb.result.parts, [])
                self.assertFalse(wb.empty_parts_banner.isHidden())
                self.assertIn("已自动跳过 1 项未识图", wb.empty_parts_banner.text())

                # Track A2 wiring: _on_sw_finished stores back preview & cut/sketch counts; drawing_only preserves them
                front_png = self.root / "front.png"
                back_png = self.root / "back.png"
                front_png.write_bytes(b"png")
                back_png.write_bytes(b"png")
                out_full = BuildOutput(
                    part_path="p.SLDPRT",
                    step_path="",
                    drawing_path="p.SLDDRW",
                    pdf_path="",
                    dwg_path="",
                    preview_3d_path=str(front_png),
                    preview_3d_back_path=str(back_png),
                    preview_drw_path="",
                    calculated_mass_kg=1.2,
                    features=["Boss"],
                    log_lines=[],
                    failed_cut_count=2,
                    unconsumed_sketch_count=1,
                )
                win_a._on_sw_finished("a1", out_full, "script_v1")
                t_a1 = win_a.task_map["a1"]
                self.assertEqual(t_a1.preview_3d_back_path, str(back_png))
                self.assertEqual(t_a1.failed_cut_count, 2)
                self.assertEqual(t_a1.unconsumed_sketch_count, 1)

                out_drw_only = BuildOutput(
                    part_path="p.SLDPRT",
                    step_path="",
                    drawing_path="p2.SLDDRW",
                    pdf_path="",
                    dwg_path="",
                    preview_3d_path="",
                    preview_3d_back_path="",
                    preview_drw_path="drw2.png",
                    calculated_mass_kg=1.2,
                    features=["View"],
                    log_lines=[],
                    drawing_only=True,
                )
                win_a._on_sw_finished("a1", out_drw_only, "")
                self.assertEqual(t_a1.preview_3d_back_path, str(back_png))
                self.assertEqual(t_a1.failed_cut_count, 2)
                self.assertEqual(t_a1.unconsumed_sketch_count, 1)

                win_a._show_task_details(t_a1)
                self.assertTrue(win_a.btn_3d_back.isEnabled())

                # Persist session state & restore in a fresh shell
                shell.project_tab_bar.setCurrentIndex(1)
                shell._persist_session_state()
            finally:
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

            reloaded_cfg = AppConfig.load()
            self.assertEqual(len(reloaded_cfg.open_project_tabs), 2)
            self.assertEqual(reloaded_cfg.active_project_tab_index, 1)

            shell2 = MultiProjectShellWindow(
                skip_startup_restore=False,
                skip_auto_update_check=True,
            )
            try:
                self.assertEqual(shell2.tab_count(), 2)
                self.assertEqual(shell2.project_tab_bar.currentIndex(), 1)
                self.assertIn("13b4s.bp2sw", shell2.project_tab_bar.tabText(1))
            finally:
                shell2.close()
                shell2.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_critical_1_per_build_cfg_snapshot_prevents_output_dir_leak(self) -> None:
        out_a = str(self.root / "pkg_a_out")
        out_b = str(self.root / "pkg_b_out")
        cfg_a = AppConfig(output_dir=out_a, ai_engine="gemini_api", sw_parallel_workers=1)
        cfg_b = AppConfig(output_dir=out_b, ai_engine="openai_api", sw_parallel_workers=3)

        worker = SolidWorksQueueWorker(cfg_a)
        proxy_a = ProjectSWProxy(worker, project_id="proj_a")
        proxy_b = ProjectSWProxy(worker, project_id="proj_b")

        proxy_a.update_config(cfg_a)
        proxy_a.enqueue_build(TaskRecord(task_id="ta", drawing_number="A-1", image_path=""))

        # Tab B updates config & enqueues AFTER Tab A queued its build
        proxy_b.update_config(cfg_b)
        proxy_b.enqueue_build(TaskRecord(task_id="tb", drawing_number="B-1", image_path=""))

        popped_1 = worker._pop_next_command(timeout=0.05)
        popped_2 = worker._pop_next_command(timeout=0.05)
        self.assertIsNotNone(popped_1)
        self.assertIsNotNone(popped_2)
        assert popped_1 is not None and popped_2 is not None

        _cmd1, payload1, eff_cfg1, _g1, _ev1 = popped_1
        _cmd2, payload2, eff_cfg2, _g2, _ev2 = popped_2
        by_proj = {payload1[1]: eff_cfg1, payload2[1]: eff_cfg2}

        self.assertEqual(by_proj["proj_a"].output_dir, out_a)
        self.assertEqual(by_proj["proj_a"].ai_engine, "gemini_api")
        self.assertEqual(by_proj["proj_a"].sw_parallel_workers, 3)  # shared pool setting merged
        self.assertEqual(by_proj["proj_b"].output_dir, out_b)
        self.assertEqual(by_proj["proj_b"].ai_engine, "openai_api")
        self.assertEqual(by_proj["proj_b"].sw_parallel_workers, 3)
        proxy_a.detach()
        proxy_b.detach()

    def test_critical_2_in_tab_open_routes_through_shell_dedup(self) -> None:
        pkg_a = _make_package(
            self.root / "PkgA.bp2sw",
            "PkgA",
            [TaskRecord(task_id="a1", drawing_number="A-01", image_path="")],
        )
        pkg_b = _make_package(
            self.root / "PkgB.bp2sw",
            "PkgB",
            [TaskRecord(task_id="b1", drawing_number="B-01", image_path="")],
        )
        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(skip_startup_restore=True, skip_auto_update_check=True)
            try:
                win_a = shell.open_project_tab(str(pkg_a))
                shell.close_project_tab(0, confirm=False)
                win_b = shell.open_project_tab(str(pkg_b))
                orig_pkg_b = win_b._active_package

                with patch("bp2sw.gui.main_window.QFileDialog.getExistingDirectory", return_value=str(pkg_a).upper()):
                    win_b._ui_open_project_package()

                self.assertEqual(shell.tab_count(), 2)
                self.assertIs(shell.active_window(), win_a)
                self.assertIs(win_b._active_package, orig_pkg_b)
            finally:
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_critical_3_embedded_cfg_save_preserves_shell_session(self) -> None:
        pkg_a = _make_package(
            self.root / "SessA.bp2sw",
            "SessA",
            [TaskRecord(task_id="sa1", drawing_number="SA-01", image_path="")],
        )
        pkg_b = _make_package(
            self.root / "SessB.bp2sw",
            "SessB",
            [TaskRecord(task_id="sb1", drawing_number="SB-01", image_path="")],
        )
        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(skip_startup_restore=True, skip_auto_update_check=True)
            try:
                win_a = shell.open_project_tab(str(pkg_a))
                shell.close_project_tab(0, confirm=False)
                shell.open_project_tab(str(pkg_b))
                self.assertEqual(shell.project_tab_bar.currentIndex(), 1)

                # Tab A saves its stale AppConfig instance (panel toggle + auto-chain toggle)
                win_a._set_project_panel_visible(False, save=True)
                win_a._on_auto_chain_toggled(True)

                reloaded = AppConfig.load()
                self.assertEqual(len(reloaded.open_project_tabs), 2)
                self.assertEqual(reloaded.active_project_tab_index, 1)
                self.assertFalse(reloaded.show_project_panel)
                self.assertTrue(reloaded.auto_build_sw_after_analyze)
            finally:
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_important_1_cancel_project_calls_cancel_for_event_on_worker_procs(self) -> None:
        cfg = AppConfig(output_dir=str(self.root / "out"))
        worker = SolidWorksQueueWorker(cfg)
        ev_a = threading.Event()
        ev_b = threading.Event()
        ev_pref_a = threading.Event()
        with worker._cond:
            worker._active_builds["proj_a::t1"] = (worker._build_generation, ev_a)
            worker._build_projects["proj_a::t1"] = "proj_a"
            worker._active_builds["proj_b::t1"] = (worker._build_generation, ev_b)
            worker._build_projects["proj_b::t1"] = "proj_b"
            worker._prefetch_inflight["proj_a::p1"] = (worker._build_generation, ev_pref_a, MagicMock())

        agy_calls: list[threading.Event] = []
        codex_calls: list[threading.Event] = []
        with patch.object(AntigravityCLIAgent, "cancel_for_event", side_effect=lambda ev, blocking=False: agy_calls.append(ev)), \
             patch.object(CodexCLIAgent, "cancel_for_event", side_effect=lambda ev, blocking=False: codex_calls.append(ev)):
            worker.cancel_project("proj_a")

        self.assertTrue(ev_a.is_set())
        self.assertTrue(ev_pref_a.is_set())
        self.assertFalse(ev_b.is_set())
        self.assertIn(ev_a, agy_calls)
        self.assertIn(ev_pref_a, agy_calls)
        self.assertNotIn(ev_b, agy_calls)
        self.assertIn(ev_a, codex_calls)
        self.assertIn(ev_pref_a, codex_calls)
        self.assertNotIn(ev_b, codex_calls)

    def test_important_2_import_zip_security_and_roundtrip(self) -> None:
        import zipfile
        from bp2sw.project_store import ProjectStoreError

        dest = self.root / "imports"
        dest.mkdir(parents=True, exist_ok=True)

        # 1) Valid export -> import roundtrip
        src_pkg_dir = _make_package(
            self.root / "SrcPkg.bp2sw",
            "SrcPkg",
            [TaskRecord(task_id="z1", drawing_number="Z-01", part_name="端盖", image_path="")],
        )
        zip_ok = self.root / "valid.zip"
        pkg_obj = EquipmentProjectPackage(src_pkg_dir, create_if_missing=False, auto_backup_on_open=False, decorate=False)
        try:
            pkg_obj.export_zip(zip_ok)
        finally:
            pkg_obj.close()

        imported_dir = EquipmentProjectPackage.import_zip(zip_ok, dest)
        self.assertTrue(imported_dir.is_dir())
        imp_pkg = EquipmentProjectPackage(imported_dir, create_if_missing=False, auto_backup_on_open=False, decorate=False)
        try:
            loaded = imp_pkg.load_tasks()
            self.assertEqual([t.drawing_number for t in loaded], ["Z-01"])
        finally:
            imp_pkg.close()

        clean_dest = self.root / "clean_imports"
        clean_dest.mkdir(parents=True, exist_ok=True)

        # 2) Zip Slip rejected, zero leftovers
        z_slip = self.root / "slip.zip"
        with zipfile.ZipFile(z_slip, "w") as zf:
            zf.writestr("../evil.txt", "boom")
        with self.assertRaises(ProjectStoreError):
            EquipmentProjectPackage.import_zip(z_slip, clean_dest)
        self.assertEqual(list(clean_dest.iterdir()), [])

        # 3) Colon / NTFS ADS rejected, zero leftovers
        z_colon = self.root / "colon.zip"
        with zipfile.ZipFile(z_colon, "w") as zf:
            zf.writestr("Pkg/file:stream.txt", "ads")
        with self.assertRaises(ProjectStoreError):
            EquipmentProjectPackage.import_zip(z_colon, clean_dest)
        self.assertEqual(list(clean_dest.iterdir()), [])

        # 4) Unix symlink rejected, zero leftovers
        z_sym = self.root / "symlink.zip"
        with zipfile.ZipFile(z_sym, "w") as zf:
            zi = zipfile.ZipInfo("Pkg/link")
            zi.external_attr = 0o120777 << 16
            zf.writestr(zi, "/etc/passwd")
        with self.assertRaises(ProjectStoreError):
            EquipmentProjectPackage.import_zip(z_sym, clean_dest)
        self.assertEqual(list(clean_dest.iterdir()), [])

        # 5) Single-file invalid ZIP leaves zero leftovers
        z_single = self.root / "single.zip"
        with zipfile.ZipFile(z_single, "w") as zf:
            zf.writestr("random.txt", "not a package")
        with self.assertRaises(ProjectStoreError):
            EquipmentProjectPackage.import_zip(z_single, clean_dest)
        self.assertEqual(list(clean_dest.iterdir()), [])

        # 6) Size bound enforcement
        with self.assertRaises(ProjectStoreError):
            EquipmentProjectPackage.import_zip(zip_ok, clean_dest, max_total_bytes=16)
        self.assertEqual(list(clean_dest.iterdir()), [])

    def test_important_3_embedded_sw_actions_reset_project_cancel_only(self) -> None:
        plate_json = BlueprintSpec(
            drawing_number="P-01",
            part_name="板",
            material="45",
            category="plate_with_holes",
            plate=PlateSpec(length_mm=50, width_mm=30, thickness_mm=10),
        ).model_dump_json()
        pkg_a = _make_package(
            self.root / "RunA.bp2sw",
            "RunA",
            [TaskRecord(task_id="r1", drawing_number="P-01", image_path="", spec_json=plate_json)],
        )
        # Ensure SW build actions are enabled cross-platform (macOS defaults sw_execution_mode to "disabled")
        AppConfig(sw_execution_mode="local", output_dir=str(self.root / "out")).save()
        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(skip_startup_restore=True, skip_auto_update_check=True)
            try:
                win = shell.open_project_tab(str(pkg_a))
                t = win.task_map["r1"]
                win._stop_queues()
                self.assertTrue(win._project_cancel_event.is_set())
                self.assertTrue(win._is_cli_engine_cancelled())

                with patch.object(AntigravityCLIAgent, "reset_cancel") as mock_agy_reset, \
                     patch.object(CodexCLIAgent, "reset_cancel") as mock_codex_reset:
                    win._run_single_sw_for_task(t)
                    mock_agy_reset.assert_not_called()
                    mock_codex_reset.assert_not_called()
                    self.assertFalse(win._project_cancel_event.is_set())
                    self.assertFalse(win._is_cli_engine_cancelled())

                    win._stop_queues()
                    self.assertTrue(win._project_cancel_event.is_set())
                    win._check_table_all(True) if hasattr(win, "_check_table_all") else win._batch_check("all")
                    win._run_batch_sw()
                    mock_agy_reset.assert_not_called()
                    mock_codex_reset.assert_not_called()
                    self.assertFalse(win._project_cancel_event.is_set())
                    self.assertFalse(win._is_cli_engine_cancelled())
                win._stop_queues()
            finally:
                try:
                    win._stop_queues()
                except Exception:
                    pass
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_project_tab_close_buttons_index_shift_accent_and_theme_refresh(self) -> None:
        pkg_a = _make_package(
            self.root / "TabA.bp2sw",
            "TabA",
            [TaskRecord(task_id="ta1", drawing_number="TA-01", image_path="")],
        )
        pkg_b = _make_package(
            self.root / "TabB.bp2sw",
            "TabB",
            [TaskRecord(task_id="tb1", drawing_number="TB-01", image_path="")],
        )
        pkg_c = _make_package(
            self.root / "TabC.bp2sw",
            "TabC",
            [TaskRecord(task_id="tc1", drawing_number="TC-01", image_path="")],
        )

        # QSS assertions across all themes
        for tid in THEME_ORDER:
            palette = get_theme_palette(tid)
            qss = _build_shell_tab_qss(palette)
            self.assertIn("border-top: 2px solid #3b82f6;", qss)
            self.assertIn("QTabBar#projectTabBar::close-button", qss)
            self.assertIn("QToolButton#projectTabCloseBtn", qss)
            self.assertIn("background-color: transparent;", qss)
            self.assertNotIn(f"border-color: {palette.accent};", qss)

            app_qss = get_theme_qss(tid)
            self.assertIn(f"border-bottom: 1px solid {palette.border};", app_qss)
            self.assertIn("QTabWidget#workspaceTabs > QTabBar::tab:selected", app_qss)

        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(skip_startup_restore=True, skip_auto_update_check=True)
            try:
                shell.open_project_tab(str(pkg_a))
                shell.close_project_tab(0, confirm=False)
                shell.open_project_tab(str(pkg_b))
                shell.open_project_tab(str(pkg_c))

                bar = shell.project_tab_bar
                self.assertTrue(bar.tabsClosable())
                self.assertEqual(bar.count(), 3)

                close_btns: list[QToolButton] = []
                for i in range(bar.count()):
                    btn = bar.tabButton(i, QTabBar.ButtonPosition.RightSide)
                    self.assertIsInstance(btn, QToolButton)
                    assert isinstance(btn, QToolButton)
                    self.assertEqual(btn.objectName(), "projectTabCloseBtn")
                    self.assertFalse(btn.icon().isNull())
                    close_btns.append(btn)

                # Theme switch updates tab_strip QSS and refreshes close button icons
                shell._apply_shell_theme("dark_cad", sync_children=True)
                dark_cache_key_active = close_btns[bar.currentIndex()].icon().cacheKey()
                shell._apply_shell_theme("solidworks_light", sync_children=True)
                light_cache_key_active = close_btns[bar.currentIndex()].icon().cacheKey()
                self.assertIn("#ffffff", shell.tab_strip.styleSheet())
                self.assertNotEqual(dark_cache_key_active, light_cache_key_active)

                # Track tabCloseRequested emissions while closing shifted tabs
                emitted_indices: list[int] = []
                bar.tabCloseRequested.connect(emitted_indices.append)

                # Click close on TabA (index 0); TabB shifts to 0 and TabC shifts to 1
                close_btns[0].click()
                self.assertEqual(emitted_indices[-1], 0)
                self.assertEqual(bar.count(), 2)
                self.assertIn("TabB.bp2sw", bar.tabText(0))
                self.assertIn("TabC.bp2sw", bar.tabText(1))

                # Click close on TabC (originally index 2, now index 1)
                close_btns[2].click()
                self.assertEqual(emitted_indices[-1], 1)
                self.assertEqual(bar.count(), 1)
                self.assertIn("TabB.bp2sw", bar.tabText(0))
            finally:
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_zero_scrollbar_six_tabs_status_dots_and_all_projects_menu(self) -> None:
        app = _get_app()
        pkgs = [
            _make_package(
                self.root / f"LongProjectName_{i:02d}.bp2sw",
                f"LongProjectName_{i:02d}",
                [TaskRecord(task_id=f"p{i}_1", drawing_number=f"P{i}-01", image_path="")],
            )
            for i in range(6)
        ]
        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(skip_startup_restore=True, skip_auto_update_check=True)
            try:
                shell.resize(1280, 760)
                shell.show()
                shell.open_project_tab(str(pkgs[0]))
                shell.close_project_tab(0, confirm=False)
                for p in pkgs[1:]:
                    shell.open_project_tab(str(p))
                app.processEvents()

                bar = shell.project_tab_bar
                self.assertEqual(bar.count(), 6)
                self.assertFalse(bar.usesScrollButtons())
                self.assertEqual(bar.elideMode(), Qt.TextElideMode.ElideRight)
                self.assertLessEqual(bar.width(), shell.tab_strip.width())
                self.assertLessEqual(
                    bar.x() + bar.width(),
                    shell.btn_add_project.x() + 2,
                )

                # All tabs have non-null status dot icons; close buttons tightened to 20px width
                for i in range(bar.count()):
                    self.assertFalse(bar.tabIcon(i).isNull())
                    close_btn = bar.tabButton(i, QTabBar.ButtonPosition.RightSide)
                    self.assertIsInstance(close_btn, QToolButton)
                    assert isinstance(close_btn, QToolButton)
                    self.assertEqual(close_btn.width(), 20)

                # Theme switch refreshes status dot icons cleanly
                shell._apply_shell_theme("dark_cad", sync_children=True)
                dark_keys = [bar.tabIcon(i).cacheKey() for i in range(bar.count())]
                shell._apply_shell_theme("solidworks_light", sync_children=True)
                light_keys = [bar.tabIcon(i).cacheKey() for i in range(bar.count())]
                self.assertEqual(len(dark_keys), 6)
                self.assertEqual(len(light_keys), 6)
                for i in range(bar.count()):
                    self.assertFalse(bar.tabIcon(i).isNull())

                # All-projects menu lists all 6 projects with checkable actions
                self.assertEqual(shell.btn_all_projects.text(), "全部 (6)")
                shell._rebuild_all_projects_menu()
                proj_actions = [
                    a for a in shell.btn_all_projects_menu.actions()
                    if not a.isSeparator() and a.isCheckable()
                ]
                self.assertEqual(len(proj_actions), 6)
                for i, act in enumerate(proj_actions):
                    self.assertIn(f"LongProjectName_{i:02d}.bp2sw", act.text())
                    self.assertFalse(act.icon().isNull())
            finally:
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_activity_rail_four_section_routing_and_global_exit(self) -> None:
        pkg_a = _make_package(
            self.root / "RailA.bp2sw",
            "RailA",
            [TaskRecord(task_id="ra1", drawing_number="RA-01", image_path="")],
        )
        pkg_b = _make_package(
            self.root / "RailB.bp2sw",
            "RailB",
            [TaskRecord(task_id="rb1", drawing_number="RB-01", image_path="")],
        )
        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(skip_startup_restore=True, skip_auto_update_check=True)
            try:
                win_a = shell.open_project_tab(str(pkg_a))
                shell.close_project_tab(0, confirm=False)
                shell.open_project_tab(str(pkg_b))
                shell.project_tab_bar.setCurrentIndex(0)

                # Verify 4-module left activity rail
                self.assertEqual(shell.btn_rail_blueprint.text(), "蓝图SW")
                self.assertEqual(shell.btn_rail_process.text(), "工艺")
                self.assertEqual(shell.btn_rail_cost.text(), "报价")
                self.assertEqual(shell.btn_rail_master.text(), "基础库")
                self.assertFalse(shell.btn_rail_cost.icon().isNull())

                # Switch to "process" (pure process & hours workbench)
                shell.set_active_section("process")
                wb = win_a.quote_workbench
                self.assertIsNotNone(wb)
                assert wb is not None
                self.assertEqual(shell._current_section, "process")
                self.assertTrue(shell.btn_rail_process.isChecked())
                self.assertTrue(wb.kpi_strip.isHidden())
                self.assertFalse(wb.compact_summary_bar.isHidden())
                self.assertEqual(wb.btn_goto_cost_analysis.text(), "前往报价")
                self.assertTrue(wb.statusBar().isHidden())
                self.assertEqual(wb.tabs.tabText(0), "1. 零件工艺与核算")
                self.assertEqual(wb.tabs.tabText(1), "2. 全工序明细表")
                for idx in (0, 1):
                    self.assertTrue(wb.tabs.isTabVisible(idx))
                for idx in (2, 3, 4, 5):
                    self.assertFalse(wb.tabs.isTabVisible(idx))
                self.assertTrue(shell.lbl_global_scope_badge.isHidden())

                # Ultra-clean compact "process" toolbar: 项目库, 费率方案, presets, theme, AND scheme/quote controls ALL hidden
                self.assertFalse(wb._act_btn_project_library.isVisible())
                self.assertFalse(wb._act_cb_rate_profile.isVisible())
                self.assertFalse(wb._act_btn_presets.isVisible())
                self.assertFalse(wb._act_btn_theme_menu.isVisible())
                self.assertFalse(wb._act_lbl_cost_scheme.isVisible())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_cost_schemes.isVisible())
                self.assertFalse(wb._act_btn_include_all_quote.isVisible())
                self.assertFalse(wb._act_spacer_cost.isVisible())
                self.assertFalse(wb._act_btn_toggle_quote_aux.isVisible())
                self.assertFalse(wb._act_btn_save_quote.isVisible())
                self.assertFalse(wb._act_btn_quote_export.isVisible())
                self.assertTrue(wb._act_btn_import_menu.isVisible())
                self.assertTrue(wb._act_btn_save_reviews.isVisible())
                self.assertTrue(wb._act_btn_recalc.isVisible())
                self.assertTrue(wb._act_btn_export_menu.isVisible())
                self.assertFalse(win_a.quote_sync_bar.isHidden())
                self.assertTrue(win_a.lbl_token_stats.isHidden())
                self.assertTrue(win_a.lbl_stats.isHidden())
                self.assertFalse(win_a.lbl_quote_status_unified.isHidden())

                # Sync bar omits redundant project-package prefix in embedded shell mode
                win_a._refresh_quote_sync_bar()
                self.assertNotIn("已关联项目包：", win_a.lbl_quote_sync_status.text())
                self.assertIn("可同步", win_a.lbl_quote_sync_status.text())

                # Clicking "前往报价" switches rail cleanly from "process" to "cost" (Tab 3)
                wb.btn_goto_cost_analysis.click()
                self.assertEqual(shell._current_section, "cost")
                self.assertTrue(shell.btn_rail_cost.isChecked())
                self.assertEqual(win_a._shell_section, "cost")
                self.assertEqual(win_a._last_quote_section, "cost")
                self.assertEqual(wb.tabs.currentIndex(), 3)
                self.assertEqual(wb.tabs.tabText(3), "1. BOM 组件打包报价")
                self.assertEqual(wb.tabs.tabText(5), "2. 外购件与标准件")
                for idx in (3, 5):
                    self.assertTrue(wb.tabs.isTabVisible(idx))
                for idx in (0, 1, 2, 4):
                    self.assertFalse(wb.tabs.isTabVisible(idx))
                self.assertTrue(wb.kpi_strip.isHidden())
                self.assertTrue(wb.compact_summary_bar.isHidden())
                self.assertTrue(wb.bom_quote_panel.action_bar.isHidden())
                self.assertTrue(win_a.quote_sync_bar.isHidden())
                self.assertTrue(win_a.lbl_token_stats.isHidden())
                self.assertTrue(win_a.lbl_stats.isHidden())
                self.assertFalse(win_a.lbl_quote_status_unified.isHidden())

                # Compact "cost" Tab 3 with aux panel open: scheme controls live in right aux panel, summary on left toolbar
                self.assertFalse(wb._act_btn_import_menu.isVisible())
                self.assertFalse(wb._act_btn_save_reviews.isVisible())
                self.assertFalse(wb._act_btn_recalc.isVisible())
                self.assertFalse(wb._act_btn_export_menu.isVisible())
                self.assertFalse(wb._act_btn_project_library.isVisible())
                self.assertFalse(wb._act_cb_rate_profile.isVisible())
                self.assertFalse(wb._act_btn_presets.isVisible())
                self.assertFalse(wb._act_btn_theme_menu.isVisible())
                self.assertTrue(wb.bom_quote_panel.is_aux_panel_visible())
                self.assertTrue(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertIn("报价方案：", wb.lbl_quote_toolbar_summary.text())
                self.assertFalse(wb._act_lbl_cost_scheme.isVisible())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_cost_schemes.isVisible())
                self.assertFalse(wb._act_btn_include_all_quote.isVisible())
                self.assertTrue(wb._act_btn_save_quote.isVisible())
                self.assertTrue(wb._act_btn_quote_export.isVisible())
                self.assertEqual(wb.btn_save_quote.text(), "保存方案")
                self.assertNotEqual(wb.btn_save_quote.objectName(), "primaryBtn")
                self.assertEqual(wb.btn_quote_export.objectName(), "primaryBtn")
                self.assertEqual(wb.btn_cost_schemes.text(), "方案管理")
                self.assertEqual(wb.bom_quote_panel.btn_aux_scheme_menu.text(), "管理")

                # Verify 1280x760 compact quote toolbar fits summary + right-aligned buttons without overlap
                shell.resize(1280, 760)
                shell.show()
                QCoreApplication.processEvents()
                self.assertTrue(wb.bom_quote_panel.aux_scheme_card.isVisible())
                self.assertTrue(wb.bom_quote_panel.cb_aux_cost_scheme.isVisible())
                self.assertTrue(wb.bom_quote_panel.btn_aux_scheme_menu.isVisible())
                tb_rect = wb.main_toolbar.rect()
                sum_geo = wb.lbl_quote_toolbar_summary.geometry()
                save_geo = wb.btn_save_quote.geometry()
                exp_geo = wb.btn_quote_export.geometry()
                self.assertGreater(save_geo.width(), 0)
                self.assertGreater(exp_geo.width(), 0)
                self.assertFalse(sum_geo.intersects(wb.btn_toggle_quote_aux.geometry()))
                self.assertLessEqual(save_geo.right(), exp_geo.left())
                self.assertFalse(save_geo.intersects(exp_geo))
                self.assertGreaterEqual(save_geo.left(), tb_rect.left())
                self.assertLessEqual(exp_geo.right(), tb_rect.right())
                self.assertGreaterEqual(save_geo.top(), tb_rect.top())
                self.assertLessEqual(save_geo.bottom(), tb_rect.bottom())
                self.assertGreaterEqual(exp_geo.top(), tb_rect.top())
                self.assertLessEqual(exp_geo.bottom(), tb_rect.bottom())

                # Collapsing aux panel restores top toolbar scheme controls and hides summary label
                wb.btn_toggle_quote_aux.click()
                QCoreApplication.processEvents()
                self.assertFalse(wb.bom_quote_panel.is_aux_panel_visible())
                self.assertFalse(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertTrue(wb._act_lbl_cost_scheme.isVisible())
                self.assertTrue(wb._act_cb_cost_scheme.isVisible())
                self.assertTrue(wb._act_btn_cost_schemes.isVisible())
                self.assertTrue(wb._act_btn_include_all_quote.isVisible())
                wb.btn_toggle_quote_aux.click()
                QCoreApplication.processEvents()
                self.assertTrue(wb.bom_quote_panel.is_aux_panel_visible())
                self.assertTrue(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())

                # Verify clicking btn_save_quote triggers act_save_reviews / save_all_reviews_and_rates
                with patch.object(wb, "save_all_reviews_and_rates", return_value=(self.root / "r.json", self.root / "s.json")) as mock_save, \
                     patch("mfg_quote.gui.main_window.QMessageBox.information") as mock_info:
                    wb.btn_save_quote.click()
                    QCoreApplication.processEvents()
                    mock_save.assert_called_once()
                    mock_info.assert_called_once()
                    self.assertIn("报价方案、人工复审、基础参数预置库与本地数据库已保存：", mock_info.call_args[0][2])

                # Switching to Tab 5 inside "cost" restores top toolbar scheme controls and keeps compact_summary_bar hidden
                wb.tabs.setCurrentIndex(5)
                QCoreApplication.processEvents()
                self.assertEqual(shell._current_section, "cost")
                self.assertTrue(wb.compact_summary_bar.isHidden())
                self.assertFalse(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertTrue(wb._act_lbl_cost_scheme.isVisible())
                self.assertTrue(wb._act_cb_cost_scheme.isVisible())
                self.assertTrue(wb._act_btn_cost_schemes.isVisible())
                self.assertTrue(wb._act_btn_include_all_quote.isVisible())
                # Returning to Tab 3 moves scheme controls back into aux panel
                wb.tabs.setCurrentIndex(3)
                QCoreApplication.processEvents()
                self.assertEqual(shell._current_section, "cost")
                self.assertEqual(wb.tabs.currentIndex(), 3)
                self.assertTrue(wb.compact_summary_bar.isHidden())
                self.assertTrue(wb._act_lbl_quote_toolbar_summary.isVisible())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())

                # Switching back to "blueprint" restores SW-only status bar counters
                shell.set_active_section("blueprint")
                self.assertFalse(win_a.lbl_token_stats.isHidden())
                self.assertFalse(win_a.lbl_stats.isHidden())
                self.assertTrue(win_a.lbl_quote_status_unified.isHidden())
                shell.set_active_section("cost")
                self.assertTrue(win_a.lbl_token_stats.isHidden())
                self.assertTrue(win_a.lbl_stats.isHidden())
                self.assertFalse(win_a.lbl_quote_status_unified.isHidden())

                # Switch to "master" from "cost"
                shell.set_active_section("master")
                self.assertTrue(win_a.quote_sync_bar.isHidden())
                self.assertTrue(wb.main_toolbar.isHidden())
                self.assertTrue(wb.kpi_strip.isHidden())
                self.assertFalse(wb._act_lbl_cost_scheme.isVisible())
                self.assertFalse(wb._act_cb_cost_scheme.isVisible())
                self.assertFalse(wb._act_btn_cost_schemes.isVisible())
                self.assertFalse(wb._act_btn_include_all_quote.isVisible())
                self.assertFalse(wb._act_btn_save_quote.isVisible())
                self.assertFalse(wb._act_btn_quote_export.isVisible())
                self.assertTrue(wb.tabs.tabBar().isHidden())
                self.assertTrue(wb.statusBar().isHidden())
                self.assertFalse(shell.lbl_global_scope_badge.isHidden())
                self.assertEqual(wb.tabs.currentIndex(), 2)

                # Clicking the already-selected project tab via tabBarClicked exits "master" back to "cost" (sync bar stays hidden)
                shell.project_tab_bar.tabBarClicked.emit(shell.project_tab_bar.currentIndex())
                self.assertEqual(shell._current_section, "cost")
                self.assertTrue(shell.btn_rail_cost.isChecked())
                self.assertTrue(shell.lbl_global_scope_badge.isHidden())
                self.assertTrue(win_a.quote_sync_bar.isHidden())

                # Re-opening the already active package while in "master" exits back to "cost" (sync bar stays hidden)
                shell.set_active_section("master")
                reused = shell.open_project_tab(str(pkg_a))
                self.assertIs(reused, win_a)
                self.assertEqual(shell._current_section, "cost")
                self.assertTrue(shell.lbl_global_scope_badge.isHidden())
                self.assertTrue(win_a.quote_sync_bar.isHidden())

                # Switching project tab while in "master" exits "master" back to "cost"
                shell.set_active_section("master")
                self.assertFalse(shell.lbl_global_scope_badge.isHidden())
                shell.project_tab_bar.setCurrentIndex(1)
                self.assertEqual(shell._current_section, "cost")
                self.assertTrue(shell.lbl_global_scope_badge.isHidden())

                # Switching to "process" -> "master" -> tabBarClicked exits back to "process" (sync bar restored visible)
                active_b = shell.active_window()
                self.assertIsNotNone(active_b)
                assert active_b is not None
                shell.set_active_section("process")
                self.assertFalse(active_b.quote_sync_bar.isHidden())
                shell.set_active_section("master")
                self.assertTrue(active_b.quote_sync_bar.isHidden())
                shell.project_tab_bar.tabBarClicked.emit(shell.project_tab_bar.currentIndex())
                self.assertEqual(shell._current_section, "process")
                self.assertTrue(shell.btn_rail_process.isChecked())
                self.assertTrue(shell.lbl_global_scope_badge.isHidden())
                self.assertFalse(active_b.quote_sync_bar.isHidden())
            finally:
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_rate_settings_anti_rainbow_zero_scrollbars_and_hairline_tables(self) -> None:
        from mfg_quote.gui.rate_settings import RateSettingsWidget

        rs = RateSettingsWidget(config_dir=self.root / "rs_cfg")
        try:
            sub_bar = rs.sub_tabs.tabBar()
            self.assertFalse(sub_bar.usesScrollButtons())
            self.assertEqual(sub_bar.elideMode(), Qt.TextElideMode.ElideRight)
            self.assertFalse(sub_bar.expanding())
            self.assertEqual(
                rs.mat_card_scroll.horizontalScrollBarPolicy(),
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
            )

            # Top profile bar anti-rainbow
            self.assertEqual(rs.btn_apply.objectName(), "softAccentBtn")
            self.assertNotEqual(rs.btn_workshop.objectName(), "primaryBtn")
            self.assertEqual(rs.btn_workshop.property("presetBtn"), "true")
            self.assertEqual(rs.btn_flat40.property("presetBtn"), "true")
            self.assertEqual(rs.btn_high_tier.property("presetBtn"), "true")
            self.assertEqual(rs.btn_workshop.property("presetActive"), "true")
            self.assertEqual(rs.btn_flat40.property("presetActive"), "false")

            rs.apply_flat40_preset()
            self.assertEqual(rs.btn_workshop.property("presetActive"), "false")
            self.assertEqual(rs.btn_flat40.property("presetActive"), "true")
            self.assertEqual(rs.btn_high_tier.property("presetActive"), "false")

            # Sub-tab CRUD bars anti-rainbow
            for add_btn in (rs.btn_add_equip, rs.btn_add_mat, rs.btn_add_treat, rs.btn_add_op):
                self.assertEqual(add_btn.objectName(), "primaryBtn")
            for del_btn in (rs.btn_del_equip, rs.btn_del_mat, rs.btn_del_treat, rs.btn_del_op):
                self.assertEqual(del_btn.objectName(), "mutedDangerBtn")
            for save_btn in (rs.btn_save_equip, rs.btn_save_mat, rs.btn_save_treat, rs.btn_save_op):
                self.assertEqual(save_btn.objectName(), "")
            self.assertEqual(rs.btn_upload_equip_img.objectName(), "")
            self.assertEqual(rs.btn_clear_equip_img.objectName(), "mutedDangerBtn")

            # Horizontal hairline tables (grid off)
            for tbl in (rs.equip_table, rs.mat_table, rs.treat_table, rs.op_table):
                self.assertFalse(tbl.showGrid())

            # Stylesheet contains new restrained selectors across all themes
            from mfg_quote.gui.styles import get_theme_qss as get_mfg_theme_qss

            for tid in THEME_ORDER:
                for mod_qss in (get_theme_qss(tid), get_mfg_theme_qss(tid)):
                    self.assertIn("QPushButton#mutedDangerBtn", mod_qss)
                    self.assertIn("QPushButton#softAccentBtn", mod_qss)
                    self.assertIn('QPushButton[presetBtn="true"]', mod_qss)
                    self.assertIn("QFrame#compactSummaryBar", mod_qss)
        finally:
            rs.close()
            rs.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_zero_emojis_in_phase2a_gui_files(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        for rel in (
            "mfg_quote/gui/rate_settings.py",
            "bp2sw/gui/styles.py",
            "mfg_quote/gui/styles.py",
            "bp2sw/gui/multi_project_window.py",
            "bp2sw/gui/main_window.py",
            "mfg_quote/gui/main_window.py",
        ):
            text = (repo_root / rel).read_text(encoding="utf-8")
            m = _EMOJI_RE.search(text)
            self.assertIsNone(m, f"Forbidden emoji {m.group(0) if m else None!r} in {rel}")

    def test_embedded_lazy_first_click_rate_settings_and_charts(self) -> None:
        from mfg_quote.models import PartItem

        pkg = _make_package(
            self.root / "LazyPerf.bp2sw",
            "LazyPerf",
            [TaskRecord(task_id="lp1", drawing_number="LP-01", image_path="")],
        )
        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(skip_startup_restore=True, skip_auto_update_check=True)
            try:
                win = shell.open_project_tab(str(pkg))
                shell.set_active_section("process")
                wb = win.quote_workbench
                self.assertIsNotNone(wb)
                assert wb is not None

                # Load sample part so cost chart has data when eventually opened
                wb.load_external_parts(
                    [
                        PartItem(
                            safe_id="LP-01",
                            drawing_no="LP-01",
                            name="连接板",
                            module="机架",
                            category="钢件",
                            material="Q235-A",
                            qty=2,
                            nominal_weight_kg=4.5,
                            part_type="plate",
                            geometry_dims={"length": 200.0, "width": 120.0, "thickness": 16.0},
                        )
                    ],
                    project_name="LazyPerf",
                    export_dir=self.root / "lazy_exp",
                )

                # First click on process leaves heavy tables & matplotlib canvases unbuilt
                self.assertFalse(wb.rate_settings._tables_populated)
                self.assertEqual(wb.rate_settings.equip_table.rowCount(), 0)
                self.assertIsNone(wb.cost_charts._canvas)
                self.assertIsNone(wb.schedule_charts._canvas)

                # collect_rates() still returns accurate rates while deferred
                collected = wb.rate_settings.collect_rates()
                self.assertGreater(len(collected.equipment_catalog), 0)
                self.assertGreater(len(collected.material_catalog), 0)
                self.assertEqual(collected.preset_name, wb._rates.preset_name)

                # Switching to cost (sub-tab 0) still keeps charts & rate tables deferred
                shell.set_active_section("cost")
                self.assertEqual(wb.bom_quote_panel.detail_tabs.currentIndex(), 0)
                self.assertFalse(wb.rate_settings._tables_populated)
                self.assertIsNone(wb.cost_charts._canvas)
                self.assertIsNone(wb.schedule_charts._canvas)
                self.assertTrue(wb._cost_chart_dirty)

                # Switching to sub-tab 1 lazily creates cost_charts canvas and draws cleanly
                self.assertEqual(wb.bom_quote_panel.detail_tabs.count(), 2)
                wb.bom_quote_panel.detail_tabs.setCurrentIndex(1)
                self.assertIsNotNone(wb.cost_charts._canvas)
                self.assertFalse(wb._cost_chart_dirty)
                self.assertIsNone(wb.schedule_charts._canvas)

                # Switching to master populates all 5 rate_settings tables cleanly
                shell.set_active_section("master")
                self.assertTrue(wb.rate_settings._tables_populated)
                self.assertGreater(wb.rate_settings.equip_table.rowCount(), 0)
                self.assertGreater(wb.rate_settings.mat_table.rowCount(), 0)
                self.assertGreater(wb.rate_settings.treat_table.rowCount(), 0)
                self.assertGreater(wb.rate_settings.op_table.rowCount(), 0)
                self.assertGreater(wb.rate_settings.wc_table.rowCount(), 0)
            finally:
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_recalc_button_syncs_unanalyzed_quote_workbench_once_with_feedback(self) -> None:
        from mfg_quote.engine import analyze_project as real_analyze_project

        pkg = _make_package(
            self.root / "RecalcSync.bp2sw",
            "RecalcSync",
            [
                TaskRecord(
                    task_id="rs1",
                    drawing_number="RS-01",
                    part_name="底板",
                    material="Q235-A",
                    bom_qty="2",
                    calculated_mass_kg=3.5,
                    image_path="",
                ),
                TaskRecord(
                    task_id="rs2",
                    drawing_number="RS-02",
                    part_name="支架",
                    material="45",
                    bom_qty="1",
                    calculated_mass_kg=1.8,
                    image_path="",
                ),
            ],
        )
        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(skip_startup_restore=True, skip_auto_update_check=True)
            try:
                win = shell.open_project_tab(str(pkg))
                shell.set_active_section("process")
                wb = win.quote_workbench
                self.assertIsNotNone(wb)
                assert wb is not None
                self.assertIsNone(wb.result)
                self.assertEqual(wb.parts_table.rowCount(), 0)

                with patch(
                    "mfg_quote.gui.main_window.analyze_project",
                    side_effect=real_analyze_project,
                ) as mock_analyze:
                    wb.btn_recalc.click()
                    QCoreApplication.processEvents()

                self.assertEqual(mock_analyze.call_count, 1)
                self.assertIsNotNone(wb.result)
                assert wb.result is not None
                self.assertEqual(wb.result.total_part_types, 2)
                self.assertEqual(wb.parts_table.rowCount(), 2)
                self.assertTrue(wb.btn_recalc.text().startswith("已重算"))

                wb._restore_recalc_button_label()
                self.assertEqual(wb.btn_recalc.text(), "重新计算")
            finally:
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_startup_restores_folder_mode_state_when_no_packages_open(self) -> None:
        out_dir = self.root / "folder_out"
        out_dir.mkdir(parents=True, exist_ok=True)
        expected_tasks = [
            TaskRecord(task_id="fm1", drawing_number="FM-01", part_name="底板", image_path=""),
            TaskRecord(task_id="fm2", drawing_number="FM-02", part_name="支架", image_path=""),
        ]
        state_file = out_dir / "bp2sw_project_state.json"
        state_file.write_text(
            json.dumps([t.model_dump() for t in expected_tasks], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        AppConfig(
            output_dir=str(out_dir),
            active_package_path="",
            open_project_tabs=[],
        ).save()

        with patch.object(SolidWorksQueueWorker, "start", return_value=None):
            shell = MultiProjectShellWindow(
                skip_startup_restore=False,
                skip_auto_update_check=True,
            )
            try:
                self.assertEqual(shell.tab_count(), 1)
                active = shell.active_window()
                self.assertIsNotNone(active)
                assert active is not None
                self.assertEqual(len(active.tasks), 2)
                self.assertEqual(
                    [t.drawing_number for t in active.tasks],
                    ["FM-01", "FM-02"],
                )
            finally:
                shell.close()
                shell.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                AntigravityCLIAgent.reset_cancel()
                CodexCLIAgent.reset_cancel()

            shell2 = MultiProjectShellWindow(
                skip_startup_restore=True,
                skip_auto_update_check=True,
            )
            try:
                self.assertEqual(shell2.tab_count(), 1)
                active2 = shell2.active_window()
                self.assertIsNotNone(active2)
                assert active2 is not None
                self.assertEqual(len(active2.tasks), 0)
            finally:
                shell2.close()
                shell2.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                AntigravityCLIAgent.reset_cancel()
                CodexCLIAgent.reset_cancel()

            shell3 = MultiProjectShellWindow(
                skip_startup_restore=False,
                skip_auto_update_check=True,
                initial_package_paths=[],
            )
            try:
                self.assertEqual(shell3.tab_count(), 1)
                active3 = shell3.active_window()
                self.assertIsNotNone(active3)
                assert active3 is not None
                self.assertEqual(len(active3.tasks), 0)
            finally:
                shell3.close()
                shell3.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                AntigravityCLIAgent.reset_cancel()
                CodexCLIAgent.reset_cancel()


if __name__ == "__main__":
    unittest.main()
