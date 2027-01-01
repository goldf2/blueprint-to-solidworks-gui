"""Phase 2 tests for dedicated Trash (`99_回收站_Trash/`), empty dir pruning,
synced in-app file & folder manager (`Sources + Parts + Drawings + DB`), and `ProjectFileManagerDialog`."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel

from bp2sw.dedup import (
    FOLDER_QUARANTINE_DIR_NAME,
    FOLDER_TRASH_DIR_NAME,
    PACKAGE_QUARANTINE_DIR_NAME,
    PACKAGE_TRASH_DIR_NAME,
    QUARANTINE_MANIFEST_NAME,
    TRASH_MANIFEST_NAME,
    empty_all_trash,
    empty_trash_batch,
    find_duplicate_disk_models,
    find_duplicate_tasks,
    list_trash_batches,
    quarantine_disk_model_duplicates,
    quarantine_duplicate_tasks,
    resolve_quarantine_root,
    resolve_trash_root,
    restore_quarantine_batch,
)
from bp2sw.folder_scanner import is_ignored_dir_name
from bp2sw.gui.file_manager_dialog import ProjectFileManagerDialog
from bp2sw.gui.styles import get_theme_palette
from bp2sw.project_store import (
    EquipmentProjectPackage,
    ProjectStoreError,
    TRASH_DIR_NAME,
)
from bp2sw.schemas import TaskRecord

_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u23F0-\u23FA\u2460-\u2473]")


class TestDedupTrashAndEmptyDirPruning(unittest.TestCase):
    """Test dedicated Trash root, manifest naming, empty dir pruning, and restore."""

    def test_trash_constants_and_scanner_ignore(self) -> None:
        self.assertEqual(PACKAGE_TRASH_DIR_NAME, "99_回收站_Trash")
        self.assertEqual(FOLDER_TRASH_DIR_NAME, "_回收站_Trash")
        self.assertEqual(TRASH_MANIFEST_NAME, "trash_manifest.json")
        self.assertEqual(TRASH_DIR_NAME, PACKAGE_TRASH_DIR_NAME)
        self.assertTrue(is_ignored_dir_name(PACKAGE_TRASH_DIR_NAME))
        self.assertTrue(is_ignored_dir_name(FOLDER_TRASH_DIR_NAME))
        self.assertTrue(is_ignored_dir_name(PACKAGE_QUARANTINE_DIR_NAME))
        self.assertTrue(is_ignored_dir_name(FOLDER_QUARANTINE_DIR_NAME))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "Demo.bp2sw"
            out = root / "Out"
            self.assertEqual(
                resolve_trash_root(active_package_root=pkg, output_dir=out),
                pkg.resolve() / PACKAGE_TRASH_DIR_NAME,
            )
            self.assertEqual(
                resolve_trash_root(active_package_root=None, output_dir=out),
                out.resolve() / FOLDER_TRASH_DIR_NAME,
            )
            self.assertEqual(
                resolve_quarantine_root(active_package_root=pkg, output_dir=out),
                pkg.resolve() / PACKAGE_QUARANTINE_DIR_NAME,
            )

    def test_dedup_prunes_empty_new_folder_and_restores_both_files_and_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_root = root / "Machine.bp2sw"
            with EquipmentProjectPackage(pkg_root, create_if_missing=True, decorate=False) as pkg:
                m_src = pkg.sources_dir / "Frame" / "P-001.png"
                m_prt = pkg.parts_dir / "Frame" / "P-001.SLDPRT"
                d_dir = pkg.sources_dir / "Frame" / "新建文件夹"
                d_src = d_dir / "P-001.png"
                d_prt_dir = pkg.parts_dir / "新建文件夹"
                d_prt = d_prt_dir / "P-001.SLDPRT"
                for fp, data in (
                    (m_src, b"same-drawing"),
                    (m_prt, b"master-part"),
                    (d_src, b"same-drawing"),
                    (d_prt, b"dup-part"),
                ):
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_bytes(data)

                md5 = "1" * 32
                t_master = TaskRecord(
                    task_id="m1",
                    drawing_number="P-001",
                    source_group="Frame",
                    source_path=str(m_src),
                    image_path=str(m_src),
                    part_path=str(m_prt),
                    file_md5=md5,
                    sw_status="完成",
                    analyze_status="完成",
                )
                t_dup = TaskRecord(
                    task_id="d1",
                    drawing_number="P-001",
                    source_group="Frame/新建文件夹",
                    source_path=str(d_src),
                    image_path=str(d_src),
                    part_path=str(d_prt),
                    file_md5=md5,
                )
                dup_rep = find_duplicate_tasks([t_master, t_dup])
                self.assertEqual(len(dup_rep.groups), 1)

                trash_root = resolve_trash_root(active_package_root=pkg.root)
                q_rep = quarantine_duplicate_tasks(
                    dup_rep.groups,
                    [t_master, t_dup],
                    trash_root,
                    isolate_sources=True,
                    isolate_models=True,
                    active_package_root=pkg.root,
                    prune_empty_source_dirs=True,
                )
                self.assertEqual(Path(q_rep.manifest_path).name, TRASH_MANIFEST_NAME)
                self.assertFalse(d_src.exists())
                self.assertFalse(d_prt.exists())
                self.assertFalse(d_dir.exists(), "Emptied 新建文件夹 in Sources should be pruned")
                self.assertFalse(d_prt_dir.exists(), "Emptied 新建文件夹 in Parts should be pruned")
                self.assertTrue(pkg.sources_dir.is_dir())
                self.assertTrue(pkg.parts_dir.is_dir())
                self.assertTrue(m_src.is_file())
                self.assertTrue(m_prt.is_file())
                self.assertGreaterEqual(len(q_rep.removed_empty_dirs), 2)

                manifest_data = json.loads(Path(q_rep.manifest_path).read_text(encoding="utf-8"))
                self.assertEqual(manifest_data["removed_empty_dirs"], q_rep.removed_empty_dirs)

                # Create a legacy quarantine batch alongside Trash and verify unified listing
                legacy_root = resolve_quarantine_root(active_package_root=pkg.root)
                leg_batch = legacy_root / "batch_20250101_000000_aaaaaa"
                leg_batch.mkdir(parents=True, exist_ok=True)
                (leg_batch / QUARANTINE_MANIFEST_NAME).write_text(
                    json.dumps(
                        {
                            "schema_version": "1.0",
                            "created_at": "2025-01-01T00:00:00+00:00",
                            "batch_name": leg_batch.name,
                            "entries": [],
                        }
                    ),
                    encoding="utf-8",
                )
                unified = list_trash_batches(trash_root, legacy_quarantine_root=legacy_root)
                self.assertEqual(len(unified), 2)
                kinds = {b["source_root_kind"] for b in unified}
                self.assertEqual(kinds, {"trash", "legacy_quarantine"})

                # Restore trash batch -> both files AND 新建文件夹 recreated
                rest_rep = restore_quarantine_batch(q_rep.batch_dir)
                self.assertEqual(rest_rep.restored_count, 2)
                self.assertEqual(rest_rep.failed, [])
                self.assertTrue(d_dir.is_dir())
                self.assertTrue(d_prt_dir.is_dir())
                self.assertTrue(d_src.is_file())
                self.assertTrue(d_prt.is_file())

    def test_disk_model_dedup_prunes_empty_folder_and_skips_trash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parts = root / "parts"
            a = parts / "P-02.SLDPRT"
            b = parts / "新建文件夹" / "P-02.SLDPRT"
            a.parent.mkdir(parents=True, exist_ok=True)
            b.parent.mkdir(parents=True, exist_ok=True)
            a.write_bytes(b"identical-model")
            b.write_bytes(b"identical-model")
            trash = root / FOLDER_TRASH_DIR_NAME
            rep = find_duplicate_disk_models([parts], quarantine_root=trash)
            self.assertEqual(len(rep.groups), 1)
            q_rep = quarantine_disk_model_duplicates(rep.groups, trash, prune_empty_source_dirs=True)
            self.assertEqual(Path(q_rep.manifest_path).name, TRASH_MANIFEST_NAME)
            self.assertFalse(b.parent.exists())
            self.assertTrue(parts.is_dir())
            # Rescan must ignore Trash
            rep2 = find_duplicate_disk_models([root], quarantine_root=trash)
            self.assertEqual(len(rep2.groups), 0)


class TestSyncedPackageFileManager(unittest.TestCase):
    """Test EquipmentProjectPackage synced folder/file/trash/restore operations."""

    def _setup_pkg_with_tasks(self, root: Path):
        pkg = EquipmentProjectPackage(root / "Proj.bp2sw", create_if_missing=True, decorate=False)
        s1 = pkg.sources_dir / "Frame" / "Sub" / "A-01.png"
        p1 = pkg.parts_dir / "Frame" / "Sub" / "A-01.SLDPRT"
        d1 = pkg.drawings_dir / "A-01.SLDDRW"  # flat drawing to verify sync relocation
        shared_step = pkg.parts_dir / "COMMON.STEP"
        s2 = pkg.sources_dir / "Other" / "B-01.png"
        for fp, data in (
            (s1, b"src-a01"),
            (p1, b"prt-a01"),
            (d1, b"drw-a01"),
            (shared_step, b"shared-step"),
            (s2, b"src-b01"),
        ):
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(data)

        t1 = TaskRecord(
            task_id="t1",
            drawing_number="A-01",
            part_name="底板",
            source_group="Frame/Sub",
            custom_group="Frame/Sub",
            source_path=str(s1),
            image_path=str(s1),
            part_path=str(p1),
            step_path=str(shared_step),
            drawing_path=str(d1),
        )
        t2 = TaskRecord(
            task_id="t2",
            drawing_number="B-01",
            part_name="支架",
            source_group="Other",
            source_path=str(s2),
            image_path=str(s2),
            step_path=str(shared_step),
        )
        pkg.save_tasks([t1, t2])
        return pkg, [t1, t2], s1, p1, d1, shared_step, s2

    def test_rename_or_move_folder_syncs_all_three_dirs_and_db_with_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pkg, tasks, s1, p1, d1, shared_step, _s2 = self._setup_pkg_with_tasks(Path(td))
            try:
                # Reject traversal, reserved names, move-into-self, non-empty collision
                with self.assertRaises(ProjectStoreError):
                    pkg.create_source_folder("../escape")
                with self.assertRaises(ProjectStoreError):
                    pkg.create_source_folder("CON")
                self.assertEqual(pkg.rename_or_move_folder("Frame", "Frame/Sub2", tasks)["status"], "error")
                self.assertEqual(pkg.rename_or_move_folder("Frame", "Other", tasks)["status"], "error")

                # Valid rename syncing Sources + Parts + Drawings (incl. flat drawing) + DB
                res = pkg.rename_or_move_folder("Frame", "Chassis", tasks)
                self.assertEqual(res["status"], "ok")
                self.assertEqual(res["updated_tasks"], 1)
                t1 = tasks[0]
                self.assertEqual(t1.source_group, "Chassis/Sub")
                self.assertEqual(t1.custom_group, "Chassis/Sub")
                self.assertTrue((pkg.sources_dir / "Chassis" / "Sub" / "A-01.png").is_file())
                self.assertTrue((pkg.parts_dir / "Chassis" / "Sub" / "A-01.SLDPRT").is_file())
                self.assertTrue((pkg.drawings_dir / "Chassis" / "A-01.SLDDRW").is_file())
                # Shared file must stay untouched in its original place
                self.assertTrue(shared_step.is_file())
                self.assertEqual(Path(t1.step_path).resolve(), shared_step.resolve())
                # Old folder pruned
                self.assertFalse((pkg.sources_dir / "Frame").exists())
                self.assertFalse((pkg.parts_dir / "Frame").exists())
                # Verify DB persistence after reload
                loaded = pkg.load_tasks(reingest_missing_previews=False)
                lt1 = next(x for x in loaded if x.task_id == "t1")
                self.assertEqual(lt1.source_group, "Chassis/Sub")
                self.assertEqual(Path(lt1.source_path).resolve(), (pkg.sources_dir / "Chassis" / "Sub" / "A-01.png").resolve())
            finally:
                pkg.close()

    def test_move_tasks_to_folder_and_rename_source_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pkg, tasks, _s1, _p1, _d1, shared_step, _s2 = self._setup_pkg_with_tasks(Path(td))
            try:
                t1 = tasks[0]
                mv = pkg.move_tasks_to_folder([t1], "Assembly/Base", tasks)
                self.assertEqual(mv["status"], "ok")
                self.assertEqual(t1.source_group, "Assembly/Base")
                self.assertTrue((pkg.sources_dir / "Assembly" / "Base" / "A-01.png").is_file())
                self.assertTrue((pkg.parts_dir / "Assembly" / "Base" / "A-01.SLDPRT").is_file())
                self.assertTrue((pkg.drawings_dir / "Assembly" / "Base" / "A-01.SLDDRW").is_file())
                self.assertTrue(shared_step.is_file())
                self.assertFalse((pkg.sources_dir / "Frame").exists())

                # Invalid renames
                self.assertEqual(pkg.rename_task_source_file(t1, "bad/name.png", tasks)["status"], "error")
                self.assertEqual(pkg.rename_task_source_file(t1, "NUL", tasks)["status"], "error")

                # Valid rename omitting suffix -> preserves .png and updates drawing_number
                ren = pkg.rename_task_source_file(t1, "A-99_基座板", tasks, update_drawing_number=True)
                self.assertEqual(ren["status"], "ok")
                self.assertEqual(ren["new_filename"], "A-99_基座板.png")
                self.assertTrue(Path(t1.source_path).is_file())
                self.assertEqual(Path(t1.source_path).name, "A-99_基座板.png")
                self.assertEqual(t1.image_path, t1.source_path)

                # Collision rejection
                coll = pkg.sources_dir / "Assembly" / "Base" / "DUP.png"
                coll.write_bytes(b"other")
                self.assertEqual(pkg.rename_task_source_file(t1, "DUP.png", tasks)["status"], "error")
            finally:
                pkg.close()

    def test_trash_tasks_and_folder_restore_and_empty_safety_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg, tasks, s1, p1, d1, shared_step, s2 = self._setup_pkg_with_tasks(root)
            try:
                # 1. Trash single task t1 -> files moved, shared_step protected, empty dir pruned, snapshot saved
                tr = pkg.move_tasks_to_trash([tasks[0]], tasks, reason="manual_delete")
                self.assertEqual(tr["status"], "ok")
                self.assertEqual(tr["removed_task_ids"], ["t1"])
                self.assertFalse(s1.exists())
                self.assertFalse(p1.exists())
                self.assertFalse(d1.exists())
                self.assertTrue(shared_step.is_file())
                self.assertFalse((pkg.sources_dir / "Frame").exists())

                rem_tasks = tr["remaining_tasks"]
                self.assertEqual([t.task_id for t in rem_tasks], ["t2"])

                # 2. Restore batch into package -> restores files, dirs, AND TaskRecord t1 into DB
                rest = pkg.restore_trash_batch_into_package(tr["batch_dir"], rem_tasks)
                self.assertEqual(rest["status"], "ok")
                self.assertEqual(rest["restored_tasks"], 1)
                self.assertTrue(s1.is_file())
                self.assertTrue(p1.is_file())
                self.assertTrue(d1.is_file())
                reloaded = pkg.load_tasks(reingest_missing_previews=False)
                self.assertEqual({t.task_id for t in reloaded}, {"t1", "t2"})

                # 3. Trash folder "Other" (contains t2 + stray file)
                stray = pkg.sources_dir / "Other" / "extra.pdf"
                stray.write_bytes(b"stray")
                tr_f = pkg.move_folder_to_trash("Other", reloaded)
                self.assertEqual(tr_f["status"], "ok")
                self.assertFalse(s2.exists())
                self.assertFalse(stray.exists())
                self.assertFalse((pkg.sources_dir / "Other").exists())
                self.assertTrue(shared_step.is_file())

                # 4. Security check: empty_trash_batch must refuse paths outside allowed_roots
                outside_dir = root / "OutsideDir"
                outside_dir.mkdir()
                (outside_dir / "keep.txt").write_text("do-not-delete", encoding="utf-8")
                bad = empty_trash_batch(outside_dir, [pkg.trash_dir])
                self.assertEqual(bad["status"], "error")
                self.assertTrue((outside_dir / "keep.txt").is_file())

                # Refuse emptying trash_root itself
                bad_root = empty_trash_batch(pkg.trash_dir, [pkg.trash_dir])
                self.assertEqual(bad_root["status"], "error")

                # Empty all valid batches cleanly
                emptied = empty_all_trash(pkg.trash_dir, legacy_quarantine_root=pkg.quarantine_dir)
                self.assertEqual(emptied["status"], "ok")
                self.assertEqual(emptied["deleted_batches"], 1)
                self.assertEqual(list_trash_batches(pkg.trash_dir), [])
            finally:
                pkg.close()


class TestFileManagerDialogGUI(unittest.TestCase):
    """Headless Qt smoke test for ProjectFileManagerDialog (both tabs, zero emoji)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_dialog_both_tabs_and_zero_emojis(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with EquipmentProjectPackage(root / "GuiDemo.bp2sw", create_if_missing=True, decorate=False) as pkg:
                s1 = pkg.sources_dir / "Rack" / "R-01.png"
                s1.parent.mkdir(parents=True, exist_ok=True)
                s1.write_bytes(b"img")
                t1 = TaskRecord(
                    task_id="g1",
                    drawing_number="R-01",
                    part_name="立柱",
                    source_group="Rack",
                    source_path=str(s1),
                    image_path=str(s1),
                )
                tasks = [t1]
                pkg.save_tasks(tasks)

                dlg = ProjectFileManagerDialog(
                    active_package=pkg,
                    tasks=tasks,
                    trash_root=pkg.trash_dir,
                    legacy_quarantine_root=pkg.quarantine_dir,
                    initial_tab=0,
                    palette=get_theme_palette("dark_cad"),
                )
                try:
                    dlg.show()
                    self.app.processEvents()
                    self.assertEqual(dlg.tabs.count(), 2)
                    self.assertEqual(dlg.tabs.currentIndex(), 0)
                    self.assertEqual(dlg.file_table.rowCount(), 1)
                    self.assertEqual(dlg.tabs.tabText(0), "项目目录与原图管理")
                    self.assertIn("99_回收站_Trash", dlg.tabs.tabText(1))
                    dlg.tabs.setCurrentIndex(1)
                    self.app.processEvents()

                    # Verify zero emojis on all visible labels and buttons
                    for w in [*dlg.findChildren(QLabel), *dlg.findChildren(QAbstractButton)]:
                        txt = w.text() if hasattr(w, "text") else ""
                        self.assertIsNone(_EMOJI_RE.search(txt), f"Unexpected emoji in UI text: {txt!r}")
                finally:
                    dlg.close()


class TestPhase2ReworkRegressions(unittest.TestCase):
    """Regression tests for Round 1 rework findings."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_trash_last_task_in_dialog_does_not_resurrect(self) -> None:
        from unittest.mock import patch
        from PySide6.QtWidgets import QMessageBox

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with EquipmentProjectPackage(root / "LastTask.bp2sw", create_if_missing=True, decorate=False) as pkg:
                s1 = pkg.sources_dir / "Solo" / "S-01.png"
                s1.parent.mkdir(parents=True, exist_ok=True)
                s1.write_bytes(b"solo")
                t1 = TaskRecord(
                    task_id="solo1",
                    drawing_number="S-01",
                    source_group="Solo",
                    source_path=str(s1),
                    image_path=str(s1),
                )
                tasks = [t1]
                pkg.save_tasks(tasks)

                dlg = ProjectFileManagerDialog(
                    active_package=pkg,
                    tasks=tasks,
                    trash_root=pkg.trash_dir,
                    palette=get_theme_palette("dark_cad"),
                )
                try:
                    dlg.file_table.selectRow(0)
                    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                        dlg._on_trash_selected_files()
                    self.assertEqual(tasks, [])
                    self.assertEqual(pkg.load_tasks(reingest_missing_previews=False), [])
                    self.assertFalse(s1.exists())
                finally:
                    dlg.close()

    def test_external_dir_not_pruned_and_recreate_dirs_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "out"
            out_dir.mkdir()
            ext_dir = root / "external_src"
            ext_dir.mkdir()
            m_src = ext_dir / "M.png"
            d_src = root / "external_dup" / "D.png"
            d_src.parent.mkdir()
            m_src.write_bytes(b"same")
            d_src.write_bytes(b"same")

            tm = TaskRecord(task_id="m", drawing_number="E-01", source_path=str(m_src), image_path=str(m_src), file_md5="a" * 32)
            td_rec = TaskRecord(task_id="d", drawing_number="E-01", source_path=str(d_src), image_path=str(d_src), file_md5="a" * 32)
            trash_root = resolve_trash_root(output_dir=out_dir)
            rep = quarantine_duplicate_tasks(
                find_duplicate_tasks([tm, td_rec]).groups,
                [tm, td_rec],
                trash_root,
                isolate_sources=True,
                isolate_models=False,
            )
            self.assertFalse(d_src.exists())
            self.assertTrue(d_src.parent.is_dir(), "External folder outside output_dir must NOT be pruned")

            # Inject an out-of-root directory into removed_empty_dirs and verify restore ignores it
            rogue_dir = root / "rogue_should_not_exist"
            mf_path = Path(rep.manifest_path)
            mf_data = json.loads(mf_path.read_text(encoding="utf-8"))
            mf_data["removed_empty_dirs"] = [str(rogue_dir)]
            mf_data["active_package_root"] = str(root)
            mf_path.write_text(json.dumps(mf_data), encoding="utf-8")

            restore_quarantine_batch(rep.batch_dir)
            self.assertFalse(rogue_dir.exists(), "Manifest entry outside derived allowed_root must be ignored")

    def test_case_only_rename_succeeds(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            with EquipmentProjectPackage(Path(td) / "Case.bp2sw", create_if_missing=True, decorate=False) as pkg:
                s1 = pkg.sources_dir / "Grp" / "a-01.png"
                s1.parent.mkdir(parents=True, exist_ok=True)
                s1.write_bytes(b"img")
                other = pkg.sources_dir / "Grp" / "b-02.png"
                other.write_bytes(b"other")
                t1 = TaskRecord(task_id="c1", drawing_number="a-01", source_group="Grp", source_path=str(s1), image_path=str(s1))
                tasks = [t1]
                pkg.save_tasks(tasks)

                # Exact-case distinct file collision must be rejected on all filesystems
                res_exact_distinct = pkg.rename_task_source_file(t1, "b-02.png", tasks, update_drawing_number=True)
                self.assertEqual(res_exact_distinct["status"], "error")

                # Exact-case symlink target collision must be rejected on all filesystems
                sym = pkg.sources_dir / "Grp" / "sym-03.png"
                try:
                    os.symlink(str(other), str(sym))
                except (OSError, NotImplementedError):
                    sym = None
                if sym is not None:
                    res_exact_sym = pkg.rename_task_source_file(t1, "sym-03.png", tasks, update_drawing_number=True)
                    self.assertEqual(res_exact_sym["status"], "error")

                # Detect filesystem case-sensitivity dynamically
                is_ci = (pkg.sources_dir / "Grp" / "A-01.png").exists()
                if is_ci:
                    # Case-insensitive FS (Windows / macOS APFS):
                    # 1) Simulated dual-entry collision in os.listdir must be rejected
                    with patch("bp2sw.project_store.os.listdir", return_value=["a-01.png", "A-01.png", "b-02.png"]):
                        res_cs_coll = pkg.rename_task_source_file(t1, "A-01.png", tasks, update_drawing_number=True)
                    self.assertEqual(res_cs_coll["status"], "error")
                    # 2) Case-folded distinct file and symlink collisions must be rejected
                    res_ci_distinct = pkg.rename_task_source_file(t1, "B-02.png", tasks, update_drawing_number=True)
                    self.assertEqual(res_ci_distinct["status"], "error")
                    if sym is not None:
                        res_ci_sym = pkg.rename_task_source_file(t1, "SYM-03.png", tasks, update_drawing_number=True)
                        self.assertEqual(res_ci_sym["status"], "error")
                else:
                    # Case-sensitive FS (Linux / Case-Sensitive APFS):
                    # A genuinely distinct A-01.png file must block renaming a-01.png -> A-01.png
                    colliding = pkg.sources_dir / "Grp" / "A-01.png"
                    colliding.write_bytes(b"distinct-upper")
                    try:
                        res_cs_real = pkg.rename_task_source_file(t1, "A-01.png", tasks, update_drawing_number=True)
                        self.assertEqual(res_cs_real["status"], "error")
                    finally:
                        colliding.unlink(missing_ok=True)

                # Genuine case-only rename succeeds on APFS / Windows / POSIX
                res = pkg.rename_task_source_file(t1, "A-01.png", tasks, update_drawing_number=True)
                self.assertEqual(res["status"], "ok")
                self.assertEqual(res["new_filename"], "A-01.png")
                self.assertEqual(Path(t1.source_path).name, "A-01.png")
                reloaded = pkg.load_tasks(reingest_missing_previews=False)
                self.assertEqual(Path(reloaded[0].source_path).name, "A-01.png")
                self.assertIn("A-01.png", [p.name for p in (pkg.sources_dir / "Grp").iterdir()])

    def test_trash_rollback_and_restore_containment_and_db_failure_safety(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with EquipmentProjectPackage(root / "Safety.bp2sw", create_if_missing=True, decorate=False) as pkg:
                s1 = pkg.sources_dir / "Sub" / "X-01.png"
                s1.parent.mkdir(parents=True, exist_ok=True)
                s1.write_bytes(b"x01-bytes")
                t1 = TaskRecord(task_id="x1", drawing_number="X-01", source_group="Sub", source_path=str(s1), image_path=str(s1))
                tasks = [t1]
                pkg.save_tasks(tasks)

                # 1) save_tasks failure during move_tasks_to_trash must roll back file & dir & manifest
                with patch.object(pkg, "save_tasks", side_effect=ProjectStoreError("simulated db fail")):
                    tr_fail = pkg.move_tasks_to_trash([t1], tasks)
                self.assertEqual(tr_fail["status"], "error")
                self.assertEqual(tr_fail["moved_count"], 0)
                self.assertEqual(tr_fail["removed_task_ids"], [])
                self.assertTrue(s1.is_file())
                self.assertEqual(list_trash_batches(pkg.trash_dir), [])

                # 2) Valid trash, then reject restoring an outside directory
                outside = root / "not_in_trash"
                outside.mkdir()
                bad_rest = pkg.restore_trash_batch_into_package(outside, tasks)
                self.assertEqual(bad_rest["status"], "error")

                tr_ok = pkg.move_tasks_to_trash([t1], tasks)
                self.assertEqual(tr_ok["status"], "ok")
                rem = list(tr_ok["remaining_tasks"])
                self.assertEqual(rem, [])

                # 3) File conflict prevents restoring that task snapshot
                s1.parent.mkdir(parents=True, exist_ok=True)
                s1.write_bytes(b"conflicting-new-file")
                conf_rest = pkg.restore_trash_batch_into_package(tr_ok["batch_dir"], rem)
                self.assertEqual(conf_rest["restored_tasks"], 0)
                self.assertEqual(rem, [])
                self.assertEqual(s1.read_bytes(), b"conflicting-new-file")

                # 4) Remove conflict, then fail save_tasks -> all_tasks must NOT retain unpersisted task
                s1.unlink()
                with patch.object(pkg, "save_tasks", side_effect=ProjectStoreError("simulated restore db fail")):
                    db_fail_rest = pkg.restore_trash_batch_into_package(tr_ok["batch_dir"], rem)
                self.assertEqual(db_fail_rest["restored_tasks"], 0)
                self.assertEqual(rem, [])

    def test_excel_tracker_ignores_trash_dirs(self) -> None:
        from bp2sw.excel_tracker import _valid_output_file

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_pkg_trash = root / PACKAGE_TRASH_DIR_NAME / "batch_1" / "X.SLDPRT"
            p_fld_trash = root / FOLDER_TRASH_DIR_NAME / "batch_1" / "Y.SLDPRT"
            p_ok = root / "01_零件_Parts" / "Z.SLDPRT"
            for fp in (p_pkg_trash, p_fld_trash, p_ok):
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(b"data")
            self.assertFalse(_valid_output_file(p_pkg_trash))
            self.assertFalse(_valid_output_file(p_fld_trash))
            self.assertTrue(_valid_output_file(p_ok))


if __name__ == "__main__":
    unittest.main()
