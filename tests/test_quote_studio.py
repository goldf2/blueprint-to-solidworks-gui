"""Tests for standalone MfgQuote Studio packaging, CLI, sidecar v1 interop, and GUI import."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parent.parent

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U0000FE0F"
    "]"
)


def _extract_spec_excludes(spec_path: Path) -> set[str]:
    tree = ast.parse(spec_path.read_text(encoding="utf-8"), filename=str(spec_path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "excludes":
                    val = ast.literal_eval(node.value)
                    if isinstance(val, (list, tuple, set)):
                        return {str(x) for x in val}
    raise AssertionError(f"excludes list not found in {spec_path}")


class TestQuoteStudioCLI(unittest.TestCase):
    def test_cli_version(self) -> None:
        import mfg_quote

        res = subprocess.run(
            [sys.executable, "-m", "mfg_quote", "--version"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stdout.strip(), f"MfgQuoteStudio v{mfg_quote.__version__}")

    def test_cli_smoke_check_zero_bp2sw(self) -> None:
        import mfg_quote

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "smoke.txt"
            env = dict(os.environ)
            env["QT_QPA_PLATFORM"] = "offscreen"
            res = subprocess.run(
                [sys.executable, "-m", "mfg_quote", "--smoke-check", str(out_file)],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr + "\n" + res.stdout)
            self.assertTrue(out_file.is_file())
            self.assertEqual(
                out_file.read_text(encoding="utf-8").strip(),
                f"QUOTE_SMOKE_OK v{mfg_quote.__version__}",
            )

    def test_gui_import_does_not_load_bp2sw_or_sw_server(self) -> None:
        code = (
            "import sys; "
            "import mfg_quote.ingestor; "
            "import mfg_quote.gui.main_window; "
            "assert 'bp2sw' not in sys.modules, 'bp2sw loaded'; "
            "assert 'sw_server' not in sys.modules, 'sw_server loaded'; "
            "print('CLEAN')"
        )
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        res = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + "\n" + res.stdout)
        self.assertEqual(res.stdout.strip(), "CLEAN")


class TestSidecarV1Interop(unittest.TestCase):
    def _create_source_png(self, path: Path, payload: bytes = b"fake-png-content") -> Path:
        path.write_bytes(payload)
        return path

    def test_canonical_v1_roundtrip_via_save_sidecar_json(self) -> None:
        from bp2sw.schemas import TaskRecord
        from bp2sw.sidecar_store import resolve_companion_layout, save_sidecar_json
        from mfg_quote.ingestor import load_parts_from_sidecar_dir

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = self._create_source_png(root / "42201.png", b"png-v1-bytes")
            layout = resolve_companion_layout(src)
            layout.preview_dir.mkdir(parents=True, exist_ok=True)
            layout.preview_upright_png.write_bytes(b"upright-png")
            layout.sldprt_path.write_bytes(b"fake-sldprt")

            spec = {
                "drawing_number": "42201",
                "part_name": "导轨压板",
                "material": "45#",
                "category": "plate_with_holes",
                "blueprint_weight_kg": 2.5,
                "default_roughness": "Ra6.3",
                "plate": {
                    "length_mm": 200,
                    "width_mm": 100,
                    "thickness_mm": 12,
                    "holes": [{"x": 20, "y": 20, "diameter_mm": 10}],
                    "slots": [],
                },
                "technical_notes": ["调质 T235", "未注公差 GB/T 1804-m"],
            }
            task = TaskRecord(
                task_id="t1",
                drawing_number="42201",
                part_name="导轨压板",
                material="45#",
                bom_qty="4",
                bom_weight_kg=3.1,
                calculated_mass_kg=3.4567,
                image_path=str(src),
                source_path=str(src),
                part_path=str(layout.sldprt_path),
                spec_json=json.dumps(spec, ensure_ascii=False),
                custom_group="M4_导轨板",
                tags=["重点件", "精加工"],
                notes="人工备注测试",
            )
            ok, err = save_sidecar_json(task, layout=layout)
            self.assertTrue(ok, msg=err)

            parts = load_parts_from_sidecar_dir(root, recursive=True)
            self.assertEqual(len(parts), 1)
            part = parts[0]
            self.assertEqual(part.drawing_no, "42201")
            self.assertEqual(part.name, "导轨压板")
            self.assertEqual(part.material, "45#")
            self.assertEqual(part.qty, 4)
            self.assertAlmostEqual(part.verified_weight_kg or 0.0, 3.4567, places=4)
            self.assertEqual(part.weight_source, "SW 3D实测质量")
            self.assertEqual(part.module_group, "M4_导轨板")
            self.assertEqual(part.tags, ["重点件", "精加工"])
            self.assertEqual(part.reviewer_note, "人工备注测试")
            self.assertTrue(part.has_3d_model)
            self.assertEqual(part.upright_image, str(layout.preview_upright_png.resolve()))
            self.assertEqual(part.blueprint_path, str(src.resolve()))
            self.assertEqual(part.verification_notes, "")
            self.assertEqual(part.part_type, "plate")
            self.assertEqual(part.geometry_dims.get("length_mm"), 200.0)

    def test_weight_priority_and_non_part_filtering(self) -> None:
        from mfg_quote.ingestor import load_parts_from_sidecar_dir

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = [
                ("P1", {"calculated_mass_kg": 5.0, "bom_weight_kg": 4.0, "spec": {"blueprint_weight_kg": 3.0}}, 5.0, "SW 3D实测质量"),
                ("P2", {"calculated_mass_kg": 0.0, "bom_weight_kg": 4.0, "spec": {"blueprint_weight_kg": 3.0}}, 4.0, "BOM清单单重"),
                ("P3", {"calculated_mass_kg": None, "bom_weight_kg": 0.0, "spec": {"blueprint_weight_kg": 3.0}}, 3.0, "图纸标题栏单重"),
                ("P4", {"calculated_mass_kg": 0.0, "bom_weight_kg": None, "spec": {}}, None, "未提供单重"),
            ]
            for stem, extra, _, _ in cases:
                src = self._create_source_png(root / f"{stem}.png")
                cdir = root / stem
                cdir.mkdir()
                payload = {
                    "schema_version": 1,
                    "source_filename": src.name,
                    "source_sha256": "",
                    "drawing_number": stem,
                    "part_name": f"Part {stem}",
                    "material": "Q235-A",
                }
                payload.update(extra)
                (cdir / f"{stem}.bp2sw.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )

            # Non-part cases that must be skipped
            for stem, extra in [
                ("NP1", {"manual_non_part": True}),
                ("NP2", {"spec": {"is_non_part": True}}),
                ("NP3", {"spec": {"category": "non_part"}}),
                ("BOOL_VER", {"schema_version": True}),
            ]:
                cdir = root / stem
                cdir.mkdir()
                payload = {"schema_version": 1, "drawing_number": stem, "source_filename": f"{stem}.png"}
                payload.update(extra)
                (cdir / f"{stem}.bp2sw.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )

            parts = load_parts_from_sidecar_dir(root, recursive=True)
            by_dno = {p.drawing_no: p for p in parts}
            self.assertEqual(set(by_dno.keys()), {"P1", "P2", "P3", "P4"})
            for stem, _, exp_wt, exp_src in cases:
                p = by_dno[stem]
                self.assertEqual(p.weight_source, exp_src)
                if exp_wt is None:
                    self.assertIsNone(p.verified_weight_kg)
                    self.assertEqual(p.effective_weight_kg, 0.0)
                else:
                    self.assertAlmostEqual(p.verified_weight_kg or 0.0, exp_wt, places=4)

    def test_freshness_checks_and_corrupt_json_warning(self) -> None:
        from bp2sw.schemas import TaskRecord
        from bp2sw.sidecar_store import save_sidecar_json
        from mfg_quote.ingestor import load_parts_from_sidecar_dir

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Stale source
            stale_src = self._create_source_png(root / "STALE.png", b"original")
            save_sidecar_json(
                TaskRecord(task_id="t1", drawing_number="STALE", part_name="Stale", image_path=str(stale_src), source_path=str(stale_src))
            )
            stale_src.write_bytes(b"modified-content")

            # Missing source
            miss_dir = root / "MISS"
            miss_dir.mkdir()
            (miss_dir / "MISS.bp2sw.json").write_text(
                json.dumps({"schema_version": 1, "drawing_number": "MISS", "source_filename": "MISS.png", "source_sha256": "abc"}),
                encoding="utf-8",
            )

            # Empty sha256
            self._create_source_png(root / "NOSHA.png", b"abc")
            nosha_dir = root / "NOSHA"
            nosha_dir.mkdir()
            (nosha_dir / "NOSHA.bp2sw.json").write_text(
                json.dumps({"schema_version": 1, "drawing_number": "NOSHA", "source_filename": "NOSHA.png", "source_sha256": ""}),
                encoding="utf-8",
            )

            # Corrupt JSON sibling
            bad_dir = root / "BAD"
            bad_dir.mkdir()
            (bad_dir / "BAD.bp2sw.json").write_text("{not valid json", encoding="utf-8")

            with self.assertLogs("mfg_quote.ingestor", level="WARNING") as cm:
                parts = load_parts_from_sidecar_dir(root, recursive=True)
            self.assertTrue(any("BAD.bp2sw.json" in line for line in cm.output))

            by_dno = {p.drawing_no: p for p in parts}
            self.assertEqual(set(by_dno.keys()), {"STALE", "MISS", "NOSHA"})
            self.assertIn("源图纸已变更，伴生数据可能过期", by_dno["STALE"].verification_notes)
            self.assertIn("源图纸缺失", by_dno["MISS"].verification_notes)
            self.assertIn("缺少源图哈希", by_dno["NOSHA"].verification_notes)

    def test_symlink_and_traversal_rejected_and_malformed_fields_safe(self) -> None:
        from mfg_quote.ingestor import load_parts_from_sidecar_dir

        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            root = Path(tmp)
            ext_file = Path(outside) / "secret.png"
            ext_file.write_bytes(b"secret")
            ext_json = Path(outside) / "ext.bp2sw.json"
            ext_json.write_text(
                json.dumps({"schema_version": 1, "drawing_number": "EXT", "source_filename": "secret.png"}),
                encoding="utf-8",
            )

            # Symlinked sidecar file (must be rejected)
            sym_dir = root / "SYM"
            sym_dir.mkdir()
            (sym_dir / "SYM.bp2sw.json").symlink_to(ext_json)

            # Part with symlinked artifacts, traversal preview, bad source_filename, malformed fields
            pdir = root / "SAFE"
            pdir.mkdir()
            sym_img = pdir / "link_upright.png"
            sym_img.symlink_to(ext_file)
            sym_prt = pdir / "link.SLDPRT"
            sym_prt.symlink_to(ext_file)
            payload = {
                "schema_version": 1,
                "drawing_number": "SAFE",
                "part_name": "SafePart",
                "source_filename": "../secret.png",
                "source_sha256": "deadbeef",
                "tags": "not-a-list",
                "title_block_attrs": ["not-a-dict"],
                "spec": {
                    "technical_notes": {"not": "a-list"},
                    "category": "plate_with_holes",
                },
                "artifacts": {
                    "preview_upright": "link_upright.png",
                    "sldprt": "link.SLDPRT",
                },
            }
            (pdir / "SAFE.bp2sw.json").write_text(json.dumps(payload), encoding="utf-8")

            # Part with symlinked source file inside root
            sdir = root / "SYMSRC"
            sdir.mkdir()
            (root / "sym_src.png").symlink_to(ext_file)
            (sdir / "SYMSRC.bp2sw.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "drawing_number": "SYMSRC",
                        "source_filename": "sym_src.png",
                        "source_sha256": "abcd",
                        "artifacts": {"preview_upright": "../sym_src.png"},
                    }
                ),
                encoding="utf-8",
            )

            parts = load_parts_from_sidecar_dir(root, recursive=True)
            by_dno = {p.drawing_no: p for p in parts}
            self.assertEqual(set(by_dno.keys()), {"SAFE", "SYMSRC"})

            safe_p = by_dno["SAFE"]
            self.assertEqual(safe_p.tags, [])
            self.assertEqual(safe_p.tech_notes, [])
            self.assertIsNone(safe_p.upright_image)
            self.assertFalse(safe_p.has_3d_model)
            self.assertIn("无效", safe_p.verification_notes)
            self.assertIn("拦截", safe_p.verification_notes)

            sym_src_p = by_dno["SYMSRC"]
            self.assertIsNone(sym_src_p.blueprint_path)
            self.assertIsNone(sym_src_p.upright_image)
            self.assertIn("符号链接", sym_src_p.verification_notes)

    def test_legacy_sidecar_v1_read_compat(self) -> None:
        from mfg_quote.ingestor import load_parts_from_sidecar_dir

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = self._create_source_png(root / "LEG01.png", b"legacy")
            cdir = root / "LEG01"
            cdir.mkdir()
            legacy_payload = {
                "schema_version": "bp2sw.sidecar.v1",
                "output_layout": "per_file_folder",
                "source": {
                    "filename": src.name,
                    "rel_path_from_sidecar": "../LEG01.png",
                    "sha256": "",
                    "is_non_part": False,
                },
                "spec": {
                    "drawing_number": "LEG01",
                    "part_name": "Legacy Plate",
                    "material": "Q235-A",
                    "blueprint_weight_kg": 1.25,
                },
                "modeling": {
                    "calculated_mass_kg": 0.0,
                    "artifacts": {},
                },
            }
            (cdir / "LEG01.bp2sw.json").write_text(
                json.dumps(legacy_payload), encoding="utf-8"
            )
            parts = load_parts_from_sidecar_dir(root, recursive=True)
            self.assertEqual(len(parts), 1)
            self.assertEqual(parts[0].drawing_no, "LEG01")
            self.assertAlmostEqual(parts[0].verified_weight_kg or 0.0, 1.25, places=4)
            self.assertEqual(parts[0].weight_source, "图纸标题栏单重")


class TestMainWindowSidecarIntegration(unittest.TestCase):
    def test_open_sidecar_folder_and_fallback(self) -> None:
        from PySide6.QtWidgets import QApplication
        from bp2sw.schemas import TaskRecord
        from bp2sw.sidecar_store import save_sidecar_json
        from mfg_quote.gui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        _ = app
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as cfg_tmp:
            root = Path(tmp)
            src = root / "42209.png"
            src.write_bytes(b"dwg-bytes")
            ok, err = save_sidecar_json(
                TaskRecord(
                    task_id="t9",
                    drawing_number="42209",
                    part_name="支架",
                    material="Q235-A",
                    bom_qty="2",
                    calculated_mass_kg=1.8,
                    image_path=str(src),
                    source_path=str(src),
                )
            )
            self.assertTrue(ok, msg=err)

            win = MainWindow(config_dir=Path(cfg_tmp), auto_load_default=False, embedded=False)
            try:
                self.assertTrue(hasattr(win, "act_open_sidecar_folder"))
                file_menu_actions = []
                for act in win.menuBar().actions():
                    menu = act.menu()
                    if menu and "文件" in act.text():
                        file_menu_actions = menu.actions()
                        break
                self.assertIn(win.act_open_sidecar_folder, file_menu_actions)
                self.assertIn(win.act_open_sidecar_folder, win.btn_import_menu.menu().actions())

                count = win.open_sidecar_folder(root)
                self.assertEqual(count, 1)
                self.assertIsNotNone(win.result)
                self.assertEqual(len(win.result.parts), 1)
                self.assertEqual(win.result.parts[0].drawing_no, "42209")

                # open_drawing_folder falls back cleanly to open_sidecar_folder
                self.assertTrue(win.open_drawing_folder(root))
                # Nonexistent directory returns False
                self.assertFalse(win.open_drawing_folder(root / "does_not_exist"))
            finally:
                win.close()

            emb_win = MainWindow(config_dir=Path(cfg_tmp), auto_load_default=False, embedded=True)
            try:
                self.assertNotIn(emb_win.act_open_sidecar_folder, emb_win.btn_import_menu.menu().actions())
            finally:
                emb_win.close()


class TestPackagingAndHygiene(unittest.TestCase):
    def test_spec_excludes_forbidden_modules(self) -> None:
        required_excludes = {"bp2sw", "sw_server", "win32com"}
        for spec_rel in (
            "quote_app/packaging/quote_studio_win.spec",
            "quote_app/packaging/quote_studio_macos.spec",
        ):
            spec_path = REPO_ROOT / spec_rel
            self.assertTrue(spec_path.is_file(), msg=f"Missing {spec_path}")
            excludes = _extract_spec_excludes(spec_path)
            self.assertTrue(
                required_excludes.issubset(excludes),
                msg=f"{spec_rel} missing excludes: {required_excludes - excludes}",
            )

    def test_zero_emojis_and_line_endings(self) -> None:
        text_exts = {".py", ".spec", ".sh", ".ps1", ".yml", ".yaml", ".md", ".json", ".txt"}
        targets = [
            REPO_ROOT / "quote_app",
            REPO_ROOT / "mfg_quote" / "__main__.py",
            REPO_ROOT / ".github" / "workflows" / "release-quote-studio.yml",
            REPO_ROOT / "tests" / "test_quote_studio.py",
        ]
        for root in targets:
            files = [root] if root.is_file() else sorted(root.rglob("*"))
            for p in files:
                if not p.is_file():
                    continue
                if p.suffix.lower() not in text_exts:
                    continue
                data = p.read_bytes()
                text = data.decode("utf-8")
                self.assertIsNone(_EMOJI_RE.search(text), msg=f"Emoji detected in {p}")
                if p.suffix == ".ps1":
                    self.assertNotIn(b"\n", data.replace(b"\r\n", b""), msg=f"Bare LF in {p}")
                if p.suffix in {".sh", ".yml"}:
                    self.assertNotIn(b"\r", data, msg=f"CR detected in {p}")

    def test_quote_studio_icons_and_spec_wiring(self) -> None:
        icon_specs = [
            ("assets/icons/quote_studio/quote_studio.png", b"\x89PNG\r\n\x1a\n"),
            ("assets/icons/quote_studio/quote_studio.icns", b"icns"),
            ("assets/icons/quote_studio/quote_studio.ico", b"\x00\x00\x01\x00"),
        ]
        for rel_path, magic in icon_specs:
            p = REPO_ROOT / rel_path
            self.assertTrue(p.is_file(), msg=f"Missing icon: {p}")
            data = p.read_bytes()
            self.assertGreater(len(data), len(magic), msg=f"Empty icon: {p}")
            self.assertTrue(data.startswith(magic), msg=f"Bad magic header in {p}")

        mac_spec = (REPO_ROOT / "quote_app/packaging/quote_studio_macos.spec").read_text(encoding="utf-8")
        win_spec = (REPO_ROOT / "quote_app/packaging/quote_studio_win.spec").read_text(encoding="utf-8")
        self.assertIn("quote_studio.icns", mac_spec)
        self.assertIn("quote_studio.ico", win_spec)

    def test_resolve_app_icon_path_standalone(self) -> None:
        code = (
            "import sys; "
            "from mfg_quote.__main__ import _resolve_app_icon_path; "
            "p = _resolve_app_icon_path(); "
            "assert p is not None and p.is_file(), f'Bad icon path: {p}'; "
            "assert p.name == 'quote_studio.png', f'Unexpected icon: {p}'; "
            "assert 'bp2sw' not in sys.modules, 'bp2sw loaded'; "
            "assert 'sw_server' not in sys.modules, 'sw_server loaded'; "
            "print(p.name)"
        )
        res = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + "\n" + res.stdout)
        self.assertEqual(res.stdout.strip(), "quote_studio.png")

    def test_workflow_yaml_valid(self) -> None:
        wf_path = REPO_ROOT / ".github" / "workflows" / "release-quote-studio.yml"
        self.assertTrue(wf_path.is_file())
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError:
            self.skipTest("PyYAML not installed in environment")
        parsed = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        self.assertIsInstance(parsed, dict)
        self.assertIn("jobs", parsed)
        for job_name in (
            "test-quote-studio",
            "build-quote-macos-arm64",
            "build-quote-win64",
            "publish-release",
        ):
            self.assertIn(job_name, parsed["jobs"])


if __name__ == "__main__":
    unittest.main()
