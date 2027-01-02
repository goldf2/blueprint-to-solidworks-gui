"""Unit tests for the Workspace & Preview Refresh (F5) feature."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QApplication

import bp2sw.config as cfg_mod
import bp2sw.gui.main_window as mw_mod
from bp2sw.antigravity_agent import AntigravityCLIAgent
from bp2sw.config import AppConfig
from bp2sw.gui.icons import ICONS, make_icon
from bp2sw.gui.image_viewer import ImageViewerWidget
from bp2sw.gui.styles import THEME_ORDER
from bp2sw.schemas import TaskRecord
from bp2sw.project_store import EquipmentProjectPackage
from bp2sw.workers import SolidWorksQueueWorker

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_task(
    task_id: str,
    drawing_no: str,
    part_name: str,
    *,
    image_path: str = "",
    preview_3d_path: str = "",
    calculated_mass_kg: float | None = None,
    qa_status: str = "未质检",
    notes: str = "",
    spec_json: str = "",
) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        source_path=image_path or f"{drawing_no}.png",
        image_path=image_path,
        drawing_number=drawing_no,
        part_name=part_name,
        material="45#",
        analyze_status="完成" if spec_json else "待识图",
        sw_status="完成" if calculated_mass_kg is not None else "待建模",
        qa_status=qa_status,
        calculated_mass_kg=calculated_mass_kg,
        preview_3d_path=preview_3d_path,
        notes=notes,
        spec_json=spec_json,
    )


def _make_spec_json(drawing_no: str, part_name: str, note: str = "v1") -> str:
    return json.dumps(
        {
            "drawing_number": drawing_no,
            "part_name": part_name,
            "category": "revolved_flange",
            "material": "45#",
            "confidence": 0.92,
            "notes": note,
        },
        ensure_ascii=False,
    )


class _DummySWWorker(SolidWorksQueueWorker):
    def start(self, *_a, **_kw):
        return None

    def shutdown(self, timeout_ms: int = 4000) -> bool:
        return True


class TestWorkspaceRefresh(unittest.TestCase):
    def setUp(self) -> None:
        _get_app()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.out_dir = self.root / "out"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.cfg_path = self.root / "cfg.json"
        self.img_path = self.root / "part_a.png"
        self.img_path.write_bytes(_TINY_PNG)
        self.preview_3d = self.out_dir / "part_a_3d.png"
        self.preview_3d.write_bytes(_TINY_PNG)

        self.cfg = AppConfig(
            output_dir=str(self.out_dir),
            auto_check_updates=False,
            ai_engine="antigravity_cli",
            sw_prefetch_custom_scripts=False,
            active_package_path="",
        )
        with patch.object(cfg_mod, "CONFIG_PATH", self.cfg_path):
            self.cfg.save()

        self._patches = [
            patch.object(cfg_mod, "CONFIG_PATH", self.cfg_path),
            patch.object(AppConfig, "save", lambda _self, *_a, **_kw: None),
            patch.object(AppConfig, "save_preserving_shell_session", lambda _self, *_a, **_kw: None),
            patch.object(mw_mod, "SolidWorksQueueWorker", _DummySWWorker),
            patch.object(mw_mod.MainWindow, "_check_for_updates", lambda _self, silent=False: None),
            patch.object(AntigravityCLIAgent, "is_available", return_value=(True, r"C:\fake\agy.exe")),
        ]
        for p in self._patches:
            p.start()

        self.win = mw_mod.MainWindow()
        self.win._skip_startup_restore = True
        self.win.cfg = self.cfg
        self.win.tasks = []
        self.win.task_map = {}

    def tearDown(self) -> None:
        try:
            self.win._closing = True
            self.win.save_and_prepare_close()
        except Exception:
            pass
        if getattr(self.win, "_active_package", None) is not None:
            try:
                self.win._active_package.close()
            except Exception:
                pass
            self.win._active_package = None
        self.win.deleteLater()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _seed_folder_state(self, tasks: list[TaskRecord]) -> Path:
        sf = self.win._state_file()
        sf.write_text(
            json.dumps([t.model_dump() for t in tasks], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return sf

    def _install_tasks(self, tasks: list[TaskRecord], select_id: str | None = None) -> None:
        self.win.tasks = list(tasks)
        self.win.task_map = {t.task_id: t for t in self.win.tasks}
        self.win.current_task_id = select_id
        self.win._state_dirty = False
        self.win._rebuild_table(refresh_fs=True)

    def test_refresh_icon_and_ui_wiring_and_toolbar_1280(self) -> None:
        self.assertIn("refresh", ICONS)
        icon = make_icon("refresh", "#cccccc", disabled_color="#666666", size=14)
        self.assertFalse(icon.isNull())

        self.assertTrue(hasattr(self.win, "btn_banner_refresh"))
        self.assertEqual(self.win.btn_banner_refresh.text(), "刷新")
        self.assertTrue(hasattr(self.win, "act_refresh_workspace"))
        self.assertEqual(self.win.act_refresh_workspace.shortcut(), QKeySequence("F5"))
        self.assertEqual(len(THEME_ORDER), 4)

        view_menu = None
        for act in self.win.menuBar().actions():
            if act.text() == "视图(&V)":
                view_menu = act.menu()
                break
        self.assertIsNotNone(view_menu)
        view_actions = view_menu.actions()
        self.assertGreaterEqual(len(view_actions), 2)
        self.assertIs(view_actions[0], self.win.act_refresh_workspace)
        self.assertTrue(view_actions[1].isSeparator())

        banner_layout = self.win.workspace_banner.layout()
        self.assertIsNotNone(banner_layout)
        idx_refresh = banner_layout.indexOf(self.win.btn_banner_refresh)
        idx_primary = banner_layout.indexOf(self.win.btn_banner_primary)
        self.assertGreaterEqual(idx_refresh, 0)
        self.assertGreaterEqual(idx_primary, 0)
        self.assertLess(idx_refresh, idx_primary)

        for tid in THEME_ORDER:
            self.win._apply_theme(tid, save=False)
            self.assertFalse(self.win.act_refresh_workspace.icon().isNull())
            self.assertFalse(self.win.btn_banner_refresh.icon().isNull())
            self.win.main_toolbar.ensurePolished()
            width = self.win.main_toolbar.sizeHint().width()
            self.assertLessEqual(
                width,
                1280,
                f"main_toolbar width {width} exceeds 1280px in theme {tid}",
            )

    def test_refresh_idle_folder_mode_reloads_external_state_and_clears_preview_cache(self) -> None:
        t1 = _make_task(
            "t1",
            "DEMO-001",
            "法兰盘",
            image_path=str(self.img_path),
            preview_3d_path=str(self.preview_3d),
            calculated_mass_kg=0.786,
            qa_status="未通过(3D:72)",
            notes="old note",
            spec_json=_make_spec_json("DEMO-001", "法兰盘", "old"),
        )
        t2 = _make_task(
            "t2",
            "DEMO-002",
            "衬套",
            image_path=str(self.img_path),
            calculated_mass_kg=0.215,
            qa_status="通过(92)",
            notes="second",
        )
        self._install_tasks([t1, t2], select_id="t1")

        # External process updates state JSON and touches preview image.
        t1_ext = t1.model_copy(
            update={
                "calculated_mass_kg": 0.842,
                "qa_status": "待复检",
                "notes": "updated from disk",
                "spec_json": _make_spec_json("DEMO-001", "法兰盘", "new"),
            }
        )
        self._seed_folder_state([t1_ext, t2])
        self.preview_3d.write_bytes(_TINY_PNG)
        stat = self.preview_3d.stat()
        os.utime(self.preview_3d, (stat.st_atime + 2.0, stat.st_mtime + 2.0))

        with patch.object(ImageViewerWidget, "clear_preview_cache", wraps=ImageViewerWidget.clear_preview_cache) as mock_clear:
            self.win._refresh_workspace()
            mock_clear.assert_called_once()

        reloaded_t1 = self.win.task_map["t1"]
        self.assertEqual(reloaded_t1.calculated_mass_kg, 0.842)
        self.assertEqual(reloaded_t1.qa_status, "待复检")
        self.assertEqual(reloaded_t1.notes, "updated from disk")
        self.assertIn("new", reloaded_t1.spec_json)
        self.assertEqual(self.win.current_task_id, "t1")
        self.assertIn("0.842 kg", self.win.lbl_summary.text())

    def test_refresh_idle_package_mode_reloads_from_sqlite(self) -> None:
        pkg_dir = self.root / "demo_pkg"
        t1 = _make_task(
            "p1",
            "PKG-001",
            "轴套",
            image_path=str(self.img_path),
            calculated_mass_kg=1.100,
            qa_status="未通过(3D:68)",
            notes="pkg old",
            spec_json=_make_spec_json("PKG-001", "轴套", "old"),
        )
        pkg = EquipmentProjectPackage(
            pkg_dir,
            create_if_missing=True,
            auto_backup_on_open=False,
            project_name="demo_pkg",
            decorate=False,
        )
        pkg.save_tasks([t1])
        self.win._active_package = pkg
        self._install_tasks([t1], select_id="p1")

        # Update SQLite from a second handle.
        pkg_ext = EquipmentProjectPackage(
            pkg_dir,
            create_if_missing=False,
            auto_backup_on_open=False,
            decorate=False,
        )
        try:
            t1_ext = t1.model_copy(
                update={
                    "calculated_mass_kg": 1.255,
                    "qa_status": "待复检",
                    "notes": "pkg updated",
                }
            )
            pkg_ext.save_tasks([t1_ext])
        finally:
            pkg_ext.close()

        self.win._refresh_workspace()

        reloaded = self.win.task_map["p1"]
        self.assertEqual(reloaded.calculated_mass_kg, 1.255)
        self.assertEqual(reloaded.qa_status, "待复检")
        self.assertEqual(reloaded.notes, "pkg updated")
        self.assertEqual(self.win.current_task_id, "p1")
        self.assertIn("1.255 kg", self.win.lbl_summary.text())

    def test_refresh_busy_queue_preserves_in_memory_tasks_and_refreshes_previews(self) -> None:
        t1 = _make_task(
            "b1",
            "BUSY-001",
            "底座",
            image_path=str(self.img_path),
            calculated_mass_kg=2.000,
            qa_status="未质检",
            notes="in memory",
        )
        self._install_tasks([t1], select_id="b1")
        self._seed_folder_state(
            [t1.model_copy(update={"calculated_mass_kg": 9.999, "notes": "disk change"})]
        )
        self.win._running_jobs[("sw", "b1")] = object()

        logs: list[str] = []
        with patch.object(self.win, "log", side_effect=logs.append), \
             patch.object(ImageViewerWidget, "clear_preview_cache", wraps=ImageViewerWidget.clear_preview_cache) as mock_clear:
            self.win._refresh_workspace()
            mock_clear.assert_called_once()

        self.assertIs(self.win.task_map["b1"], t1)
        self.assertEqual(self.win.task_map["b1"].calculated_mass_kg, 2.000)
        self.assertEqual(self.win.task_map["b1"].notes, "in memory")
        self.assertTrue(any("队列运行中" in msg for msg in logs))

    def test_refresh_corrupt_or_empty_disk_state_never_wipes_tasks(self) -> None:
        t1 = _make_task(
            "s1",
            "SAFE-001",
            "垫块",
            image_path=str(self.img_path),
            calculated_mass_kg=0.500,
            notes="keep me",
        )
        self._install_tasks([t1], select_id="s1")

        # Case 1: corrupt JSON
        sf = self.win._state_file()
        sf.write_text("{not valid json", encoding="utf-8")
        logs: list[str] = []
        with patch.object(self.win, "log", side_effect=logs.append):
            self.win._refresh_workspace()
        self.assertEqual(len(self.win.tasks), 1)
        self.assertEqual(self.win.task_map["s1"].notes, "keep me")
        self.assertTrue(any("[刷新失败]" in msg for msg in logs))

        # Case 2: empty list on disk while tasks are present and not user-cleared
        sf.write_text("[]", encoding="utf-8")
        logs.clear()
        with patch.object(self.win, "log", side_effect=logs.append):
            self.win._refresh_workspace()
        self.assertEqual(len(self.win.tasks), 1)
        self.assertEqual(self.win.task_map["s1"].notes, "keep me")
        self.assertTrue(any("磁盘状态文件为空" in msg for msg in logs))

    def test_refresh_with_unsaved_dirty_state_preserves_in_memory_edits(self) -> None:
        t1 = _make_task(
            "d1",
            "DIRTY-001",
            "导套",
            image_path=str(self.img_path),
            calculated_mass_kg=0.610,
            notes="unsaved edit",
        )
        self._install_tasks([t1], select_id="d1")
        self._seed_folder_state(
            [t1.model_copy(update={"calculated_mass_kg": 0.999, "notes": "stale disk"})]
        )
        self.win._state_dirty = True

        logs: list[str] = []
        with patch.object(self.win, "log", side_effect=logs.append):
            self.win._refresh_workspace()

        self.assertIs(self.win.task_map["d1"], t1)
        self.assertEqual(self.win.task_map["d1"].notes, "unsaved edit")
        self.assertEqual(self.win.task_map["d1"].calculated_mass_kg, 0.610)
        self.assertTrue(any("尚未落盘" in msg for msg in logs))

    def test_refresh_sw_worker_queued_build_triggers_live_view_and_excludes_reconcile(self) -> None:
        t1 = _make_task(
            "q1",
            "QUE-001",
            "安装座",
            image_path=str(self.img_path),
            notes="queued in sw_worker",
            spec_json=_make_spec_json("QUE-001", "安装座", "v1"),
        )
        # Ensure neutral status text (no "排队中") and nothing in _running_jobs.
        t1.sw_status = "待建模"
        self._install_tasks([t1], select_id="q1")
        self.assertFalse(self.win._has_active_or_queued_jobs())
        self._seed_folder_state([t1.model_copy(update={"notes": "disk overwrite"})])

        self.win.sw_worker.enqueue_build(t1)
        self.assertTrue(self.win.sw_worker.is_busy_with_builds())
        self.assertTrue(
            any(r.get("task_id") == "q1" and r.get("state") == "queued" for r in self.win.sw_worker.list_queue_snapshot())
        )

        captured_excludes: list[set[str]] = []
        logs: list[str] = []

        def _fake_reconcile(tasks, cfg, exclude_task_ids=None, **_kw):
            captured_excludes.append(set(exclude_task_ids or ()))
            return 0

        with patch.object(mw_mod, "reconcile_tasks_with_disk_outputs", side_effect=_fake_reconcile), \
             patch.object(self.win, "log", side_effect=logs.append):
            self.win._refresh_workspace()

        self.assertEqual(len(captured_excludes), 1)
        self.assertIn("q1", captured_excludes[0])
        self.assertIs(self.win.task_map["q1"], t1)
        self.assertEqual(self.win.task_map["q1"].notes, "queued in sw_worker")
        self.assertTrue(any("队列运行中" in msg for msg in logs))

    def test_refresh_async_save_timeout_alive_thread_falls_back_to_live_view(self) -> None:
        t1 = _make_task(
            "t_save",
            "SAVE-001",
            "连接板",
            image_path=str(self.img_path),
            calculated_mass_kg=0.777,
            notes="latest in memory",
        )
        self._install_tasks([t1], select_id="t_save")
        self._seed_folder_state(
            [t1.model_copy(update={"calculated_mass_kg": 0.111, "notes": "stale on disk"})]
        )

        release_evt = threading.Event()
        saver_th = threading.Thread(target=release_evt.wait, kwargs={"timeout": 5.0}, daemon=True)
        saver_th.start()
        try:
            with self.win._save_state_lock:
                self.win._save_state_thread = saver_th
            self.win._state_dirty = False
            self.win._saving_state = False

            logs: list[str] = []
            with patch.object(self.win, "_wait_for_async_save_state", return_value=None), \
                 patch.object(self.win, "log", side_effect=logs.append):
                self.win._refresh_workspace()

            self.assertIs(self.win.task_map["t_save"], t1)
            self.assertEqual(self.win.task_map["t_save"].calculated_mass_kg, 0.777)
            self.assertEqual(self.win.task_map["t_save"].notes, "latest in memory")
            self.assertTrue(any("后台状态保存尚未完成" in msg for msg in logs))
        finally:
            release_evt.set()
            saver_th.join(timeout=2.0)
            with self.win._save_state_lock:
                self.win._save_state_thread = None


if __name__ == "__main__":
    unittest.main()
