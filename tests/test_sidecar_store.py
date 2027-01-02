"""Unit tests for companion sidecar folder storage layout, scanner isolation, and engine/worker routing."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bp2sw.config import AppConfig, OUTPUT_LAYOUT_MODES
from bp2sw.folder_scanner import is_ignored_dir_name, is_ignored_file_name, scan_folders
from bp2sw.schemas import BlueprintSpec, PlateSpec, TaskRecord
from bp2sw.sidecar_store import (
    PREVIEW_DIR_NAME,
    SIDECAR_SCHEMA_VERSION,
    SIDECAR_SUFFIX,
    compute_file_sha256,
    ensure_companion_dirs,
    hydrate_task_from_sidecar,
    is_companion_output_dir,
    load_sidecar_json,
    resolve_companion_layout,
    sanitize_companion_stem,
    save_sidecar_dict_atomic,
    save_sidecar_json,
    scan_blueprints_with_sidecars,
    sync_sidecars_for_tasks,
    verify_sidecar_freshness,
)
from bp2sw.sw_engine import SolidWorksEngine
from bp2sw.sw_remote import _resolve_output_subdirs
from bp2sw.workers import _resolve_reannotate_output_paths


def _sample_spec(dno: str = "DEMO-001", name: str = "安装板") -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number=dno,
        part_name=name,
        material="Q235B",
        category="plate_with_holes",
        plate=PlateSpec(length_mm=100.0, width_mm=60.0, thickness_mm=8.0),
    )


class TestSidecarStore(unittest.TestCase):
    def test_config_output_layout_mode_default_and_validation(self) -> None:
        self.assertIn("centralized", OUTPUT_LAYOUT_MODES)
        self.assertIn("sidecar", OUTPUT_LAYOUT_MODES)
        self.assertEqual(AppConfig().output_layout_mode, "centralized")
        self.assertEqual(AppConfig(output_layout_mode="sidecar").output_layout_mode, "sidecar")
        self.assertEqual(AppConfig(output_layout_mode="unknown_mode").output_layout_mode, "centralized")

    def test_sanitize_companion_stem_cross_platform_and_reserved(self) -> None:
        self.assertEqual(sanitize_companion_stem('A<>:"/\\|?*B\x01\x1f'), "AB")
        self.assertEqual(sanitize_companion_stem("plate_01...   "), "plate_01")
        self.assertEqual(sanitize_companion_stem("   "), "Part")
        self.assertEqual(sanitize_companion_stem("..."), "Part")
        for reserved in ("CON", "prn", "Aux", "NUL", "COM1", "com9", "LPT1", "lpt9"):
            sanitized = sanitize_companion_stem(reserved)
            self.assertEqual(sanitized, f"{reserved}_part")
        self.assertEqual(sanitize_companion_stem("nul.txt"), "nul.txt_part")
        self.assertEqual(sanitize_companion_stem("CON. "), "CON_part")

    def test_resolve_companion_layout_conflict_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # Guard 1: existing non-empty user folder -> <stem>_bp2sw
            src_a = root / "P-001.dwg"
            src_a.write_bytes(b"dwg-a")
            user_dir = root / "P-001"
            user_dir.mkdir()
            (user_dir / "notes.txt").write_text("user file", encoding="utf-8")

            layout_a = resolve_companion_layout(src_a)
            self.assertEqual(layout_a.companion_dir.name, "P-001_bp2sw")
            self.assertEqual(layout_a.meta_json_path.name, f"P-001_bp2sw{SIDECAR_SUFFIX}")
            self.assertEqual(layout_a.preview_dir.name, PREVIEW_DIR_NAME)

            # Save sidecar for P-001.dwg inside P-001_bp2sw so it is recognized as companion dir
            task_a = TaskRecord(task_id="ta", image_path=str(src_a), source_path=str(src_a), drawing_number="P-001")
            ok, err = save_sidecar_json(task_a, layout=layout_a)
            self.assertTrue(ok, err)
            self.assertTrue(is_companion_output_dir(layout_a.companion_dir))
            self.assertFalse(is_companion_output_dir(user_dir))

            # Guard 2: same stem different extension -> <stem>_<ext>
            src_b = root / "P-002.dwg"
            src_c = root / "P-002.jpg"
            src_b.write_bytes(b"dwg-b")
            src_c.write_bytes(b"jpg-c")
            layout_b = resolve_companion_layout(src_b)
            self.assertEqual(layout_b.companion_dir.name, "P-002")
            task_b = TaskRecord(task_id="tb", image_path=str(src_b), source_path=str(src_b), drawing_number="P-002")
            ok_b, err_b = save_sidecar_json(task_b, layout=layout_b)
            self.assertTrue(ok_b, err_b)

            layout_c = resolve_companion_layout(src_c)
            self.assertEqual(layout_c.companion_dir.name, "P-002_jpg")
            self.assertEqual(layout_c.sldprt_path.name, "P-002_jpg.SLDPRT")

            # Re-resolving P-002.dwg still matches its own companion folder P-002
            layout_b_again = resolve_companion_layout(src_b)
            self.assertEqual(layout_b_again.companion_dir.name, "P-002")

    def test_ensure_companion_dirs_handles_readonly_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "RO-01.png"
            src.write_bytes(b"img")
            layout = resolve_companion_layout(src)

            with patch.object(Path, "mkdir", side_effect=PermissionError("read-only")):
                ok, err = ensure_companion_dirs(layout)
            self.assertFalse(ok)
            self.assertIn("read-only", err)

    def test_save_load_hydrate_roundtrip_sha256_and_traversal_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "PLATE-10.png"
            src.write_bytes(b"original-blueprint-bytes")
            outside = root / "secret_outside.SLDPRT"
            outside.write_bytes(b"outside")

            layout = resolve_companion_layout(src)
            ok, err = ensure_companion_dirs(layout)
            self.assertTrue(ok, err)
            layout.sldprt_path.write_bytes(b"prt")
            layout.step_path.write_bytes(b"stp")
            layout.slddrw_path.write_bytes(b"drw")
            layout.pdf_path.write_bytes(b"pdf")
            layout.dwg_path.write_bytes(b"dwg")
            layout.preview_3d_png.write_bytes(b"png3d")
            layout.preview_3d_back_png.write_bytes(b"png3db")
            layout.preview_drw_png.write_bytes(b"pngdrw")
            layout.preview_stl_path.write_bytes(b"stl")
            layout.preview_upright_png.write_bytes(b"upr")

            spec = _sample_spec("PLATE-10", "支架板")
            task = TaskRecord(
                task_id="t10",
                drawing_number="PLATE-10",
                part_name="支架板",
                material="Q235B",
                bom_qty="2",
                bom_weight_kg=0.38,
                image_path=str(src),
                source_path=str(src),
                rotation_deg=90,
                analyze_status="完成",
                sw_status="完成",
                qa_status="通过(92)",
                spec_json=spec.model_dump_json(indent=2),
                custom_script="print('ok')",
                calculated_mass_kg=0.377,
                mass_diff_pct=-0.8,
                part_path=str(layout.sldprt_path),
                step_path=str(outside),  # Outside companion_dir -> must NOT be emitted
                drawing_path=str(layout.slddrw_path),
                pdf_path=str(layout.pdf_path),
                dwg_path=str(layout.dwg_path),
                preview_3d_path=str(layout.preview_3d_png),
                preview_3d_back_path=str(layout.preview_3d_back_png),
                preview_drw_path=str(layout.preview_drw_png),
                qa_score=92,
                qa_3d_score=95,
                qa_2d_score=88,
                qa_orig_dim_count=10,
                qa_gen_dim_count=9,
                qa_repair_round=1,
                qa_reannotate_round=1,
                qa_summary="摘要OK",
                qa_issues_json=json.dumps([{"severity": "minor", "description": "d"}], ensure_ascii=False),
                qa_last_issues="last issue",
                ai_input_tokens=100,
                ai_output_tokens=50,
                ai_thinking_tokens=20,
                ai_cache_read_tokens=10,
                ai_total_tokens=170,
                ai_call_count=2,
                ai_elapsed_sec=12.5,
                ai_model_used="gemini-4-neon",
                notes="ok",
                custom_group="机架",
                tags=["重点件"],
                manual_non_part=False,
            )

            ok_save, save_err = save_sidecar_json(task, layout=layout)
            self.assertTrue(ok_save, save_err)

            data = load_sidecar_json(src)
            self.assertIsNotNone(data)
            assert data is not None
            self.assertEqual(data["schema_version"], SIDECAR_SCHEMA_VERSION)
            self.assertEqual(data["source_sha256"], compute_file_sha256(src))
            self.assertEqual(data["artifacts"]["sldprt"], "PLATE-10.SLDPRT")
            self.assertEqual(data["artifacts"]["step"], "")
            self.assertEqual(data["artifacts"]["preview_3d"], f"{PREVIEW_DIR_NAME}/PLATE-10_3d.png")
            self.assertEqual(data["artifacts"]["preview_stl"], f"{PREVIEW_DIR_NAME}/PLATE-10.stl")
            self.assertEqual(data["artifacts"]["preview_upright"], f"{PREVIEW_DIR_NAME}/PLATE-10_upright.png")
            self.assertEqual(data["ai_usage"]["total_tokens"], 170)
            self.assertEqual(data["qa"]["reannotate_round"], 1)

            # Hydrate unchanged file
            fresh = TaskRecord(task_id="fresh", image_path=str(src), source_path=str(src))
            self.assertTrue(hydrate_task_from_sidecar(fresh))
            self.assertEqual(fresh.md5_state, "unchanged")
            self.assertEqual(fresh.drawing_number, "PLATE-10")
            self.assertEqual(fresh.rotation_deg, 90)
            self.assertEqual(fresh.part_path, str(layout.sldprt_path.resolve()))
            self.assertEqual(fresh.preview_3d_back_path, str(layout.preview_3d_back_png.resolve()))
            self.assertEqual(fresh.qa_last_issues, "last issue")
            self.assertEqual(fresh.qa_reannotate_round, 1)
            self.assertEqual(fresh.ai_model_used, "gemini-4-neon")
            self.assertEqual(fresh.tags, ["重点件"])

            # Tamper artifacts with traversal path and modify source bytes
            tampered = dict(data)
            tampered["artifacts"] = dict(data["artifacts"])
            tampered["artifacts"]["sldprt"] = "../secret_outside.SLDPRT"
            tampered["artifacts"]["pdf"] = str(outside)
            layout.meta_json_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
            src.write_bytes(b"modified-blueprint-bytes")

            fresh2 = TaskRecord(task_id="fresh2", image_path=str(src), source_path=str(src))
            self.assertTrue(hydrate_task_from_sidecar(fresh2))
            self.assertEqual(fresh2.md5_state, "modified")
            self.assertEqual(fresh2.part_path, "")
            self.assertEqual(fresh2.pdf_path, "")

            # Corrupt JSON returns None
            layout.meta_json_path.write_text("{not valid json", encoding="utf-8")
            self.assertIsNone(load_sidecar_json(src))

            # Batch sync ignores tasks without source_path and collects failures
            warnings = sync_sidecars_for_tasks(
                [TaskRecord(task_id="no_src", image_path="")]
            )
            self.assertEqual(warnings, [])

    def test_folder_scanner_skips_preview_sidecar_json_and_companion_dirs(self) -> None:
        self.assertTrue(is_ignored_dir_name(PREVIEW_DIR_NAME))
        self.assertTrue(is_ignored_file_name(f"DEMO-01{SIDECAR_SUFFIX}"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "DEMO-01.png"
            src.write_bytes(b"src-img")
            layout = resolve_companion_layout(src)
            ensure_companion_dirs(layout)
            # Generated DWG/PDF inside companion folder MUST NOT be scanned back in
            layout.dwg_path.write_bytes(b"generated-dwg")
            layout.pdf_path.write_bytes(b"generated-pdf")
            layout.preview_drw_png.write_bytes(b"preview-png")
            task = TaskRecord(task_id="d1", image_path=str(src), source_path=str(src))
            save_sidecar_json(task, layout=layout)

            # Real user subfolder should still be scanned
            sub = root / "sub_parts"
            sub.mkdir()
            src2 = sub / "DEMO-02.png"
            src2.write_bytes(b"src-img-2")

            scan = scan_folders([str(root)])
            found_paths = {Path(f.path).resolve() for r in scan.roots for f in r.iter_files()}
            self.assertEqual(found_paths, {src.resolve(), src2.resolve()})
            self.assertGreaterEqual(scan.skipped_junk_dirs, 1)

    def test_resolve_reannotate_output_paths_sidecar_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "RA-01.png"
            src.write_bytes(b"img")
            out_dir = root / "out"
            out_dir.mkdir()
            spec = _sample_spec("RA-01", "连板")
            task = TaskRecord(
                task_id="ra1",
                drawing_number="RA-01",
                part_name="连板",
                image_path=str(src),
                source_path=str(src),
            )
            cfg = AppConfig(
                output_dir=str(out_dir),
                output_layout_mode="sidecar",
                export_slddrw=True,
                export_pdf=True,
                export_dwg=True,
            )
            drw, pdf, dwg, prev_drw = _resolve_reannotate_output_paths(cfg, task, spec)
            layout = resolve_companion_layout(src)
            self.assertEqual(Path(drw), layout.slddrw_path)
            self.assertEqual(Path(pdf), layout.pdf_path)
            self.assertEqual(Path(dwg), layout.dwg_path)
            self.assertEqual(Path(prev_drw), layout.preview_drw_png)

            # Fallback to centralized when ensure_companion_dirs fails
            with patch("bp2sw.sidecar_store.ensure_companion_dirs", return_value=(False, "readonly")):
                drw_fb, _pdf_fb, _dwg_fb, prev_fb = _resolve_reannotate_output_paths(cfg, task, spec)
            self.assertTrue(Path(drw_fb).is_relative_to(out_dir))
            self.assertTrue(Path(prev_fb).is_relative_to(out_dir / "_previews"))

    def test_sw_remote_resolve_output_subdirs_sidecar_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "RM-01.dwg"
            src.write_bytes(b"dwg")
            out_dir = root / "central"
            out_dir.mkdir()
            spec = _sample_spec("RM-01", "压板")
            cfg = AppConfig(output_dir=str(out_dir), output_layout_mode="sidecar")

            _o, parts_d, drws_d, prev_d, base, prev_suf = _resolve_output_subdirs(
                cfg, spec, source_path=str(src)
            )
            layout = resolve_companion_layout(src)
            self.assertEqual(parts_d, layout.companion_dir)
            self.assertEqual(drws_d, layout.companion_dir)
            self.assertEqual(prev_d, layout.preview_dir)
            self.assertEqual(base, "RM-01")
            self.assertEqual(prev_suf, "")

            with patch("bp2sw.sidecar_store.ensure_companion_dirs", return_value=(False, "denied")):
                _o2, parts_fb, _drws_fb, prev_fb, _b2, _ps2 = _resolve_output_subdirs(
                    cfg, spec, source_path=str(src)
                )
            self.assertTrue(parts_fb.is_relative_to(out_dir))
            self.assertEqual(prev_fb, out_dir / "_previews")

    def test_sw_engine_build_part_and_drawing_sidecar_routing_mocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "EN-01.png"
            src.write_bytes(b"img")
            out_dir = root / "central_out"
            out_dir.mkdir()
            tpl = root / "gb_part.prtdot"
            tpl.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(out_dir),
                output_layout_mode="sidecar",
                export_sldprt=True,
                export_step=True,
                export_slddrw=True,
                export_pdf=True,
                export_dwg=False,
                part_template=str(tpl),
            )
            engine = SolidWorksEngine(cfg)
            fake_doc = MagicMock()
            fake_doc.FirstFeature = None
            engine.sw = SimpleNamespace(NewDocument=lambda *args: fake_doc)
            engine.ensure_connected = lambda: None  # type: ignore[assignment]
            engine._resolve_template = lambda *a, **kw: str(tpl)  # type: ignore[assignment]
            engine._build_plate = lambda *a, **kw: None  # type: ignore[assignment]
            engine._compute_mass_kg = lambda *a, **kw: 0.42  # type: ignore[assignment]
            engine._save_doc_silent = lambda *a, **kw: None  # type: ignore[assignment]
            engine._safe_close_doc = lambda *a, **kw: None  # type: ignore[assignment]
            engine._export_3d_preview_png = lambda *a, **kw: ""  # type: ignore[assignment]
            engine._create_gb_drawing = lambda part_p, vn, sp, drw_p, pdf_p, dwg_p, prev_p, lg: prev_p  # type: ignore[assignment]
            engine._apply_material = lambda *a, **kw: None  # type: ignore[assignment]
            engine._set_part_custom_props = lambda *a, **kw: None  # type: ignore[assignment]
            engine._count_unconsumed_sketches = lambda *a, **kw: 0  # type: ignore[assignment]

            from contextlib import nullcontext

            engine._headless_build_guard = lambda *a, **kw: nullcontext()  # type: ignore[assignment]

            fake_pythoncom = SimpleNamespace(VT_BYREF=16384, VT_I4=3)
            fake_win32com = SimpleNamespace(
                client=SimpleNamespace(VARIANT=lambda vt, val: SimpleNamespace(value=val))
            )
            with patch("bp2sw.sw_engine.pythoncom", fake_pythoncom), patch(
                "bp2sw.sw_engine.win32com", fake_win32com
            ):
                out = engine.build_part_and_drawing(_sample_spec("EN-01", "底座"), source_path=str(src))
                layout = resolve_companion_layout(src)
                self.assertEqual(Path(out.part_path), layout.sldprt_path)
                self.assertEqual(Path(out.step_path), layout.step_path)
                self.assertEqual(Path(out.drawing_path), layout.slddrw_path)
                self.assertEqual(Path(out.pdf_path), layout.pdf_path)
                self.assertEqual(Path(out.preview_drw_path), layout.preview_drw_png)
                self.assertEqual(Path(out.preview_3d_path), layout.preview_3d_png)

                # Fallback when companion dir cannot be created
                logs = []
                with patch("bp2sw.sidecar_store.ensure_companion_dirs", return_value=(False, "readonly")):
                    out_fb = engine.build_part_and_drawing(
                        _sample_spec("EN-01", "底座"),
                        source_path=str(src),
                        log_cb=logs.append,
                    )
                self.assertTrue(Path(out_fb.part_path).is_relative_to(out_dir))
                self.assertTrue(any("回退" in line for line in logs))

    def test_save_sidecar_deleted_source_parent_returns_false_without_recreating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "gone_folder"
            src_dir.mkdir()
            src = src_dir / "DEL-01.png"
            src.write_bytes(b"img")
            layout = resolve_companion_layout(src)
            src.unlink()
            src_dir.rmdir()
            self.assertFalse(src_dir.exists())

            task = TaskRecord(task_id="del1", image_path=str(src), source_path=str(src))
            ok, err = save_sidecar_json(task, layout=layout)
            self.assertFalse(ok)
            self.assertIn("不存在", err)
            self.assertFalse(src_dir.exists())
            self.assertFalse(layout.companion_dir.exists())

    def test_ensure_companion_dirs_rejects_escaping_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "src"
            outside_dir = root / "outside"
            src_dir.mkdir()
            outside_dir.mkdir()
            src = src_dir / "SYM-01.png"
            src.write_bytes(b"img")
            layout = resolve_companion_layout(src)

            orig_is_symlink = Path.is_symlink
            orig_resolve = Path.resolve

            # Case 1: companion_dir is a symlink escaping source_path.parent
            def fake_is_symlink_comp(self_p: Path) -> bool:
                if self_p == layout.companion_dir:
                    return True
                return orig_is_symlink(self_p)

            def fake_resolve_comp(self_p: Path, strict: bool = False) -> Path:
                if self_p == layout.companion_dir:
                    return outside_dir.resolve()
                return orig_resolve(self_p, strict=strict)

            with patch.object(Path, "is_symlink", fake_is_symlink_comp), patch.object(
                Path, "resolve", fake_resolve_comp
            ):
                ok_c, err_c = ensure_companion_dirs(layout)
            self.assertFalse(ok_c)
            self.assertIn("符号链接", err_c)

            # Case 2: .preview is a symlink escaping source_path.parent
            def fake_is_symlink_prev(self_p: Path) -> bool:
                if self_p == layout.preview_dir:
                    return True
                return orig_is_symlink(self_p)

            def fake_resolve_prev(self_p: Path, strict: bool = False) -> Path:
                if self_p == layout.preview_dir:
                    return (outside_dir / ".preview").resolve()
                return orig_resolve(self_p, strict=strict)

            with patch.object(Path, "is_symlink", fake_is_symlink_prev), patch.object(
                Path, "resolve", fake_resolve_prev
            ):
                ok_p, err_p = ensure_companion_dirs(layout)
            self.assertFalse(ok_p)
            self.assertIn("符号链接", err_p)

    def test_save_sidecar_reuses_cached_sha256_when_size_and_mtime_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "HASH-01.png"
            src.write_bytes(b"immutable-blueprint-content")
            st = src.stat()
            layout = resolve_companion_layout(src)
            task = TaskRecord(
                task_id="h1",
                image_path=str(src),
                source_path=str(src),
                file_size=int(st.st_size),
                file_mtime_ns=int(st.st_mtime_ns),
            )

            ok1, err1 = save_sidecar_json(task, layout=layout)
            self.assertTrue(ok1, err1)
            expected_sha = compute_file_sha256(src)

            # Second save with unchanged (st_size, st_mtime_ns) must reuse cached SHA-256
            with patch("bp2sw.sidecar_store.compute_file_sha256") as mock_hash:
                ok2, err2 = save_sidecar_json(task, layout=layout)
            self.assertTrue(ok2, err2)
            mock_hash.assert_not_called()
            data = load_sidecar_json(src)
            assert data is not None
            self.assertEqual(data["source_sha256"], expected_sha)

            # force_rehash=True forces recomputation
            with patch("bp2sw.sidecar_store.compute_file_sha256", return_value="deadbeef") as mock_force:
                ok3, err3 = save_sidecar_json(task, layout=layout, force_rehash=True)
            self.assertTrue(ok3, err3)
            mock_force.assert_called_once()

    def test_preview_dxf_symlink_guards_and_extra_fields_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "EXT-01.dwg"
            src.write_bytes(b"dwg-v1")
            layout = resolve_companion_layout(src)
            self.assertEqual(layout.preview_dxf_path, layout.preview_dir / "EXT-01.dxf")

            ok, err = save_sidecar_dict_atomic(
                layout,
                {
                    "source_filename": src.name,
                    "source_sha256": compute_file_sha256(src),
                    "source_kind": "dwg",
                    "vector_summary": "12 lines",
                    "title_block_attrs": {"图号": "EXT-01"},
                    "theoretical_mass_kg": 1.25,
                    "failed_boss_count": 1,
                    "failed_cut_count": 2,
                    "failed_feature_details": ["Cut1 failed"],
                    "unconsumed_sketch_count": 1,
                    "drawing_only": True,
                    "artifacts": {"dxf": f"{PREVIEW_DIR_NAME}/EXT-01.dxf"},
                },
            )
            self.assertTrue(ok, err)
            loaded = load_sidecar_json(src)
            assert loaded is not None
            self.assertEqual(loaded["schema_version"], SIDECAR_SCHEMA_VERSION)
            self.assertEqual(verify_sidecar_freshness(src, loaded), "fresh")

            # Re-saving via TaskRecord must preserve artifacts.dxf and extra metadata keys
            task = TaskRecord(task_id="e1", image_path=str(src), source_path=str(src), drawing_number="EXT-01")
            ok_t, err_t = save_sidecar_json(task, layout=layout)
            self.assertTrue(ok_t, err_t)
            reloaded = load_sidecar_json(src)
            assert reloaded is not None
            self.assertEqual(reloaded["artifacts"].get("dxf"), f"{PREVIEW_DIR_NAME}/EXT-01.dxf")
            self.assertEqual(reloaded["source_kind"], "dwg")
            self.assertEqual(reloaded["vector_summary"], "12 lines")
            self.assertEqual(reloaded["title_block_attrs"], {"图号": "EXT-01"})
            self.assertEqual(reloaded["theoretical_mass_kg"], 1.25)
            self.assertEqual(reloaded["failed_boss_count"], 1)
            self.assertEqual(reloaded["failed_cut_count"], 2)
            self.assertEqual(reloaded["failed_feature_details"], ["Cut1 failed"])
            self.assertEqual(reloaded["unconsumed_sketch_count"], 1)
            self.assertTrue(reloaded["drawing_only"])

            # Freshness states
            self.assertEqual(verify_sidecar_freshness(src, None), "none")
            self.assertEqual(verify_sidecar_freshness(src, {"source_sha256": ""}), "stale_source_modified")
            src.write_bytes(b"dwg-v2")
            self.assertEqual(verify_sidecar_freshness(src, reloaded), "stale_source_modified")
            self.assertEqual(verify_sidecar_freshness(root / "missing.dwg", reloaded), "missing_source")

            # Symlinked artifact inside companion_dir must be rejected by hydrate
            outside_file = root / "outside.SLDPRT"
            outside_file.write_bytes(b"secret")
            sym_part = layout.companion_dir / "sym.SLDPRT"
            sym_part.symlink_to(outside_file)
            tampered = dict(reloaded)
            tampered["artifacts"] = dict(reloaded["artifacts"], sldprt="sym.SLDPRT")
            save_sidecar_dict_atomic(layout, tampered)
            hyd = TaskRecord(task_id="h_sym", image_path=str(src), source_path=str(src))
            self.assertTrue(hydrate_task_from_sidecar(hyd))
            self.assertEqual(hyd.part_path, "")

            # Symlinked meta_json_path must be rejected by load_sidecar_json
            real_meta = root / "real_meta.json"
            real_meta.write_text(layout.meta_json_path.read_text(encoding="utf-8"), encoding="utf-8")
            layout.meta_json_path.unlink()
            layout.meta_json_path.symlink_to(real_meta)
            self.assertIsNone(load_sidecar_json(src))

            # Symlinked companion_dir targeting a sibling dir INSIDE parent must also be rejected
            sym_src = root / "SYMDIR-01.dwg"
            sym_src.write_bytes(b"dwg-sym")
            real_sibling = root / "real_sibling_dir"
            real_sibling.mkdir()
            (real_sibling / "SYMDIR-01.bp2sw.json").write_text(
                json.dumps(
                    {
                        "schema_version": SIDECAR_SCHEMA_VERSION,
                        "source_filename": sym_src.name,
                        "source_sha256": compute_file_sha256(sym_src),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (root / "SYMDIR-01").symlink_to(real_sibling, target_is_directory=True)
            self.assertIsNone(load_sidecar_json(sym_src))

    def test_scan_blueprints_with_sidecars_skips_outputs_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            outer = Path(td)
            secret = outer / "secret.png"
            secret.write_bytes(b"secret")
            root = outer / "ws"
            root.mkdir()
            src = root / "SC-01.png"
            src.write_bytes(b"img-1")
            layout = resolve_companion_layout(src)
            ensure_companion_dirs(layout)
            layout.pdf_path.write_bytes(b"generated-pdf")
            layout.dwg_path.write_bytes(b"generated-dwg")
            save_sidecar_dict_atomic(
                layout,
                {
                    "source_filename": src.name,
                    "source_sha256": compute_file_sha256(src),
                    "artifacts": {"pdf": "SC-01.pdf", "dwg": "SC-01.dwg"},
                },
            )
            (root / "linked_secret.png").symlink_to(secret)
            entries = scan_blueprints_with_sidecars(root, recursive=True)
            self.assertEqual([e.source_path.name for e in entries], ["SC-01.png"])
            self.assertEqual(entries[0].freshness, "fresh")
            self.assertEqual(entries[0].sidecar_path, layout.meta_json_path)

    def test_sw_engine_sidecar_stl_preview_path_alignment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "STL-ALIGN.png"
            src.write_bytes(b"img")
            out_dir = root / "out"
            out_dir.mkdir()
            tpl = root / "gb_part.prtdot"
            tpl.write_bytes(b"tpl")
            cfg = AppConfig(
                output_dir=str(out_dir),
                output_layout_mode="sidecar",
                export_sldprt=True,
                export_slddrw=False,
                export_pdf=False,
                export_step=False,
                export_stl_preview=True,
                part_template=str(tpl),
            )
            engine = SolidWorksEngine(cfg)
            fake_doc = MagicMock()
            fake_doc.FirstFeature = None
            engine.sw = SimpleNamespace(NewDocument=lambda *args: fake_doc)
            engine.ensure_connected = lambda: None  # type: ignore[assignment]
            engine._resolve_template = lambda *a, **kw: str(tpl)  # type: ignore[assignment]
            engine._build_plate = lambda *a, **kw: None  # type: ignore[assignment]
            engine._compute_mass_kg = lambda *a, **kw: 0.42  # type: ignore[assignment]
            def _save_fake(doc, path, logs=None, **kw):
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_bytes(b"solid a\nendsolid a\n")
            engine._save_doc_silent = _save_fake  # type: ignore[assignment]
            engine._safe_close_doc = lambda *a, **kw: None  # type: ignore[assignment]
            engine._export_3d_preview_png = lambda *a, **kw: ""  # type: ignore[assignment]
            engine._apply_material = lambda *a, **kw: None  # type: ignore[assignment]
            engine._set_part_custom_props = lambda *a, **kw: None  # type: ignore[assignment]
            engine._count_unconsumed_sketches = lambda *a, **kw: 0  # type: ignore[assignment]
            from contextlib import nullcontext
            engine._headless_build_guard = lambda *a, **kw: nullcontext()  # type: ignore[assignment]
            fake_pythoncom = SimpleNamespace(VT_BYREF=16384, VT_I4=3)
            fake_win32com = SimpleNamespace(
                client=SimpleNamespace(VARIANT=lambda vt, val: SimpleNamespace(value=val))
            )
            layout = resolve_companion_layout(src)
            with patch("bp2sw.sw_engine.pythoncom", fake_pythoncom), patch(
                "bp2sw.sw_engine.win32com", fake_win32com
            ):
                out = engine.build_part_and_drawing(_sample_spec("STL-ALIGN", "板"), source_path=str(src))
            self.assertEqual(Path(out.stl_preview_path), layout.preview_stl_path)
            self.assertEqual(layout.preview_stl_path.name, "STL-ALIGN.stl")


if __name__ == "__main__":
    unittest.main(verbosity=2)
