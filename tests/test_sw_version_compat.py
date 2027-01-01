"""Unit tests for SolidWorks 2016-2026 (v24-v34) multi-version compatibility."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from bp2sw.config import (
    SW_MAX_SUPPORTED_YEAR,
    SW_MIN_SUPPORTED_YEAR,
    SW_PREFERRED_VERSIONS,
    SW_SUPPORTED_YEARS,
    AppConfig,
    detect_solidworks_templates,
    solidworks_major_from_year,
    solidworks_year_from_revision,
    solidworks_year_from_template_path,
)
import bp2sw.sw_engine as sw_mod
from bp2sw.sw_engine import (
    SW_PROG_IDS,
    SolidWorksEngine,
    detect_installed_solidworks_versions,
    find_sldworks_executable,
    resolve_sw_prog_ids,
)


def _create_tpl_dir(pd: Path, year: int, files: tuple[str, ...]) -> Path:
    tpl_dir = pd / "SOLIDWORKS" / f"SOLIDWORKS {year}" / "templates"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    for name in files:
        (tpl_dir / name).write_text("tpl", encoding="utf-8")
    return tpl_dir


class TestSolidWorksVersionMapping(unittest.TestCase):
    def test_revision_and_major_mapping_2016_to_2026(self) -> None:
        self.assertEqual(SW_MIN_SUPPORTED_YEAR, 2016)
        self.assertEqual(SW_MAX_SUPPORTED_YEAR, 2026)
        self.assertEqual(SW_SUPPORTED_YEARS, tuple(range(2026, 2015, -1)))
        self.assertIn("auto", SW_PREFERRED_VERSIONS)

        for year in range(2016, 2027):
            major = year - 1992
            self.assertEqual(solidworks_year_from_revision(f"{major}.0.0"), year)
            self.assertEqual(solidworks_year_from_revision(f"{major}.4.1"), year)
            self.assertEqual(solidworks_major_from_year(year), major)
            self.assertIn(str(year), SW_PREFERRED_VERSIONS)

        self.assertIsNone(solidworks_year_from_revision("23.0.0"))
        self.assertIsNone(solidworks_year_from_revision("61.0.0"))
        self.assertIsNone(solidworks_year_from_revision("bad"))
        self.assertIsNone(solidworks_year_from_revision(""))
        self.assertIsNone(solidworks_major_from_year(2015))
        self.assertIsNone(solidworks_major_from_year(2053))
        self.assertIsNone(solidworks_major_from_year(True))  # type: ignore[arg-type]

    def test_year_from_template_path(self) -> None:
        self.assertEqual(
            solidworks_year_from_template_path(
                r"C:\ProgramData\SOLIDWORKS\SOLIDWORKS 2018\templates\gb_part.prtdot"
            ),
            2018,
        )
        self.assertEqual(
            solidworks_year_from_template_path(
                "c:/programdata/solidworks/SOLIDWORKS 2026/templates/gb_a3.drwdot"
            ),
            2026,
        )
        self.assertIsNone(
            solidworks_year_from_template_path(r"D:\custom_templates\gb_part.prtdot")
        )
        self.assertIsNone(solidworks_year_from_template_path(""))

    def test_prog_ids_and_resolution(self) -> None:
        for major in range(24, 35):
            self.assertIn(f"SldWorks.Application.{major}", SW_PROG_IDS)
        self.assertEqual(resolve_sw_prog_ids("auto"), SW_PROG_IDS)
        self.assertEqual(resolve_sw_prog_ids(""), SW_PROG_IDS)
        self.assertEqual(resolve_sw_prog_ids("1999"), SW_PROG_IDS)
        self.assertEqual(resolve_sw_prog_ids("2016"), ("SldWorks.Application.24",))
        self.assertEqual(resolve_sw_prog_ids("2018"), ("SldWorks.Application.26",))
        self.assertEqual(resolve_sw_prog_ids("2026"), ("SldWorks.Application.34",))

    def test_app_config_normalizes_sw_preferred_version(self) -> None:
        self.assertEqual(AppConfig().sw_preferred_version, "auto")
        self.assertEqual(AppConfig(sw_preferred_version="2018").sw_preferred_version, "2018")
        self.assertEqual(AppConfig(sw_preferred_version="invalid").sw_preferred_version, "auto")
        self.assertEqual(AppConfig(sw_preferred_version="2015").sw_preferred_version, "auto")


class TestSolidWorksTemplateCompatibility(unittest.TestCase):
    def test_detect_templates_respects_max_year(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pd = Path(td)
            tpl_2016 = _create_tpl_dir(pd, 2016, ("gb_part.prtdot", "gb_a3.drwdot", "gb_a4.drwdot"))
            tpl_2018 = _create_tpl_dir(pd, 2018, ("gb_part.prtdot", "gb_a3.drwdot"))
            _create_tpl_dir(pd, 2025, ("gb_part.prtdot", "gb_a3.drwdot", "gb_a4.drwdot"))
            _create_tpl_dir(pd, 2026, ("gb_part.prtdot", "gb_a3.drwdot", "gb_a4.drwdot"))

            res = detect_solidworks_templates(
                preferred_year=2018,
                program_data_dir=pd,
                max_year=2018,
            )
            self.assertEqual(res["year"], "2018")
            self.assertEqual(Path(res["part"]), tpl_2018 / "gb_part.prtdot")
            self.assertEqual(Path(res["a3"]), tpl_2018 / "gb_a3.drwdot")
            self.assertNotIn("2025", str(res))
            self.assertNotIn("2026", str(res))
            self.assertTrue(Path(res["a4"]).is_file())
            self.assertEqual(solidworks_year_from_template_path(res["a4"]), None)
            # With only a part template in 2018, a4 falls back to 2016 (still <= max_year)
            (tpl_2018 / "gb_a3.drwdot").unlink()
            res2 = detect_solidworks_templates(
                preferred_year=2018,
                program_data_dir=pd,
                max_year=2018,
            )
            self.assertEqual(Path(res2["a4"]), tpl_2016 / "gb_a4.drwdot")

            empty_res = detect_solidworks_templates(program_data_dir=pd, max_year=2015)
            self.assertEqual(empty_res, {"year": ""})

    def test_resolve_template_rejects_newer_version_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pd = Path(td) / "ProgramData"
            tpl_2016 = _create_tpl_dir(pd, 2016, ("gb_part.prtdot", "gb_a3.drwdot"))
            tpl_2025 = _create_tpl_dir(pd, 2025, ("gb_part.prtdot",))
            cfg_2025 = tpl_2025 / "gb_part.prtdot"

            eng = SolidWorksEngine(AppConfig(output_dir=td), manage_com=False)
            eng.connected_year = 2018
            logs: list[str] = []

            orig_detect = sw_mod.detect_solidworks_templates
            with patch.object(
                sw_mod,
                "detect_solidworks_templates",
                side_effect=lambda preferred_year=None, max_year=None: orig_detect(
                    preferred_year=preferred_year,
                    program_data_dir=pd,
                    max_year=max_year,
                ),
            ):
                resolved = eng._resolve_template(str(cfg_2025), "part", logs=logs)
            self.assertEqual(Path(resolved), tpl_2016 / "gb_part.prtdot")
            self.assertTrue(any("SolidWorks 2025" in line and "SolidWorks 2018" in line for line in logs))

            # Fallback to GetUserPreferenceStringValue then GetDocumentTemplate
            com_tpl = pd / "sw_fallback.prtdot"
            com_tpl.write_text("tpl", encoding="utf-8")
            eng.sw = MagicMock()
            eng.sw.GetUserPreferenceStringValue.return_value = str(cfg_2025)
            eng.sw.GetDocumentTemplate.return_value = str(com_tpl)
            logs_com: list[str] = []
            with patch.object(sw_mod, "detect_solidworks_templates", return_value={"year": ""}):
                resolved_com = eng._resolve_template(str(cfg_2025), "part", logs=logs_com)
            self.assertEqual(Path(resolved_com), com_tpl)
            self.assertTrue(any("跳过不兼容的高版本默认模板" in line for line in logs_com))
            eng.sw.GetDocumentTemplate.assert_called_once_with(1, "", 0, 0.0, 0.0)

            # Raises FileNotFoundError when both COM fallbacks return newer-version templates
            eng.sw.GetDocumentTemplate.return_value = str(cfg_2025)
            logs_fail: list[str] = []
            with patch.object(sw_mod, "detect_solidworks_templates", return_value={"year": ""}):
                with self.assertRaises(FileNotFoundError):
                    eng._resolve_template(str(cfg_2025), "part", logs=logs_fail)
            self.assertTrue(any("跳过 GetDocumentTemplate 返回的不兼容高版本模板" in line for line in logs_fail))


class TestSolidWorksComCompatibilityWrappers(unittest.TestCase):
    def test_compute_doc_mass_kg_across_versions(self) -> None:
        eng = SolidWorksEngine(AppConfig(), manage_com=False)

        # SW 2018: CreateMassProperty2 absent -> uses CreateMassProperty with UseSystemUnits = True (MKS kg)
        eng.connected_year = 2018
        mp1 = SimpleNamespace(UseSystemUnits=False, Mass=2.45)

        class _Ext2018:
            def CreateMassProperty(self):
                return mp1

        doc_2018 = SimpleNamespace(Extension=_Ext2018())
        self.assertAlmostEqual(eng._compute_doc_mass_kg(doc_2018), 2.45)
        self.assertTrue(mp1.UseSystemUnits)

        # Fallback to GetMassProperties2 array[5]
        class _ExtArr2:
            def GetMassProperties2(self, _acc, _status, _use_cached):
                return (0.0, 0.0, 0.0, 0.0, 0.0, 3.75)

        with patch.object(sw_mod.win32com.client, "VARIANT", return_value=0):
            self.assertAlmostEqual(
                eng._compute_doc_mass_kg(SimpleNamespace(Extension=_ExtArr2())),
                3.75,
            )

        # Fallback to GetMassProperties array[5]
        class _ExtArr1:
            def GetMassProperties(self, _acc, _status):
                return (0.0, 0.0, 0.0, 0.0, 0.0, 1.25)

        with patch.object(sw_mod.win32com.client, "VARIANT", return_value=0):
            self.assertAlmostEqual(
                eng._compute_doc_mass_kg(SimpleNamespace(Extension=_ExtArr1())),
                1.25,
            )

        # SW 2024: prefers CreateMassProperty2
        eng.connected_year = 2024
        called_order: list[str] = []

        class _Ext2024:
            def CreateMassProperty2(self):
                called_order.append("mp2")
                return SimpleNamespace(Recalculate=lambda: True, Mass=4.2)

            def CreateMassProperty(self):
                called_order.append("mp1")
                return SimpleNamespace(UseSystemUnits=True, Mass=9.9)

        self.assertAlmostEqual(
            eng._compute_doc_mass_kg(SimpleNamespace(Extension=_Ext2024())),
            4.2,
        )
        self.assertEqual(called_order, ["mp2"])

    def test_set_view_display_mode_across_versions(self) -> None:
        eng = SolidWorksEngine(AppConfig(), manage_com=False)

        # SW 2018: only SetDisplayMode3 exists
        eng.connected_year = 2018
        v_old = MagicMock(spec=["SetDisplayMode3"])
        eng._set_view_display_mode(v_old, False, 3, False, True, False)
        v_old.SetDisplayMode3.assert_called_once_with(False, 3, False, True)

        # SW 2024: prefers SetDisplayMode4
        eng.connected_year = 2024
        v_new = MagicMock(spec=["SetDisplayMode4", "SetDisplayMode3"])
        eng._set_view_display_mode(v_new, False, 1, False, True, False)
        v_new.SetDisplayMode4.assert_called_once_with(False, 1, False, True, False)
        v_new.SetDisplayMode3.assert_not_called()

        # SW 2024 fallback to SetDisplayMode3 when SetDisplayMode4 raises
        v_fb = MagicMock(spec=["SetDisplayMode4", "SetDisplayMode3"])
        v_fb.SetDisplayMode4.side_effect = AttributeError("missing")
        eng._set_view_display_mode(v_fb, False, 3, False, True, False)
        v_fb.SetDisplayMode3.assert_called_once_with(False, 3, False, True)

    def test_save_doc_silent_headless_version_chain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig(output_dir=td, sw_headless_mode=True, sw_suppress_dialogs=True)
            eng = SolidWorksEngine(cfg, manage_com=False)

            with patch.object(sw_mod.win32com.client, "VARIANT", return_value=0):
                # SW 2022 -> SaveAs3
                eng.connected_year = 2022
                p22 = root / "p22.pdf"

                class _Ext22:
                    def SaveAs3(self, path, _ver, _opt, _e1, _e2, _errs, _warns):
                        Path(path).write_bytes(b"%PDF-1.4\n22")
                        return True

                doc22 = SimpleNamespace(Extension=_Ext22(), SaveAs=MagicMock(return_value=1))
                self.assertTrue(eng._save_doc_silent(doc22, str(p22), [], required=True))
                doc22.SaveAs.assert_not_called()

                # SW 2019 -> SaveAs2 (8 args)
                eng.connected_year = 2019
                p19 = root / "p19.pdf"
                seen_args: list[int] = []

                class _Ext19:
                    def SaveAs2(self, path, _ver, _opt, _e1, _e2, _copy, _errs, _warns):
                        seen_args.append(8)
                        Path(path).write_bytes(b"%PDF-1.4\n19")
                        return True

                doc19 = SimpleNamespace(Extension=_Ext19(), SaveAs=MagicMock(return_value=1))
                self.assertTrue(eng._save_doc_silent(doc19, str(p19), [], required=True))
                self.assertEqual(seen_args, [8])
                doc19.SaveAs.assert_not_called()

                # SW 2018 -> skips SaveAs2 and calls Extension.SaveAs directly (6 args)
                eng.connected_year = 2018
                p18 = root / "p18.pdf"
                save_as2_2018 = MagicMock(return_value=True)

                class _Ext18:
                    SaveAs2 = save_as2_2018

                    def SaveAs(self, path, _ver, _opt, _e1, _errs, _warns):
                        seen_args.append(6)
                        Path(path).write_bytes(b"%PDF-1.4\n18")
                        return True

                doc18 = SimpleNamespace(Extension=_Ext18(), SaveAs=MagicMock(return_value=1))
                self.assertTrue(eng._save_doc_silent(doc18, str(p18), [], required=True))
                self.assertEqual(seen_args, [8, 6])
                save_as2_2018.assert_not_called()
                doc18.SaveAs.assert_not_called()

                # SW 2019 SaveAs2 error reports "SaveAs2 err=..." (never mislabeled SaveAs3)
                eng.connected_year = 2019
                p19_err = root / "p19_err.pdf"

                class _ErrVar:
                    value = 0

                class _Ext19Fail:
                    def SaveAs2(self, _path, _ver, _opt, _e1, _e2, _copy, errs, _warns):
                        errs.value = 32
                        return False

                    def SaveAs(self, _path, _ver, _opt, _e1, errs, _warns):
                        errs.value = 64
                        return False

                doc19_err = SimpleNamespace(Extension=_Ext19Fail(), SaveAs=MagicMock(return_value=512))
                with patch.object(sw_mod.win32com.client, "VARIANT", side_effect=lambda _vt, _v: _ErrVar()):
                    with self.assertRaises(RuntimeError) as ctx_19:
                        eng._save_doc_silent(doc19_err, str(p19_err), [], required=True, label="PDF")
                self.assertIn("SaveAs2 err=32", str(ctx_19.exception))
                self.assertNotIn("SaveAs3", str(ctx_19.exception))

                # Explicit False on SaveAs3 breaks straight to doc.SaveAs (never calls SaveAs2)
                eng.connected_year = 2024
                pf = root / "pf.pdf"
                doc_false = MagicMock()
                doc_false.Extension.SaveAs3.return_value = False

                def _legacy_save(p):
                    Path(p).write_bytes(b"%PDF-1.4\nLEGACY")
                    return 0

                doc_false.SaveAs.side_effect = _legacy_save
                logs_f: list[str] = []
                self.assertTrue(eng._save_doc_silent(doc_false, str(pf), logs_f, required=True))
                doc_false.Extension.SaveAs2.assert_not_called()
                self.assertTrue(any("SaveAs3 返回 False" in line for line in logs_f))

                # Unconfigured MagicMock on SaveAs2 does not falsely short-circuit doc.SaveAs
                eng.connected_year = 2019
                pm = root / "pm.pdf"
                doc_mock = MagicMock()
                doc_mock.SaveAs.side_effect = _legacy_save
                self.assertTrue(eng._save_doc_silent(doc_mock, str(pm), [], required=True))
                doc_mock.SaveAs.assert_called_once_with(str(pm))

    def test_sheet_properties_and_custom_property_fallbacks(self) -> None:
        sheet_new = SimpleNamespace(GetProperties2=lambda: (0, 0, 1, 1, 0, 0.42, 0.297))
        self.assertEqual(SolidWorksEngine._get_sheet_properties(sheet_new)[5], 0.42)

        sheet_old = SimpleNamespace(GetProperties=lambda: (0, 0, 1, 1, 0, 0.297, 0.21))
        self.assertEqual(SolidWorksEngine._get_sheet_properties(sheet_old)[5], 0.297)

        cpm_new = MagicMock(spec=["Add3"])
        SolidWorksEngine._set_custom_property(cpm_new, "名称", "法兰盘")
        cpm_new.Add3.assert_called_once_with("名称", 30, "法兰盘", 1)

        cpm_old = MagicMock(spec=["Add2", "Set"])
        SolidWorksEngine._set_custom_property(cpm_old, "材料", "Q235")
        cpm_old.Add2.assert_called_once_with("材料", 30, "Q235")
        cpm_old.Set.assert_called_once_with("材料", "Q235")


class TestSolidWorksDiscoveryAndSettings(unittest.TestCase):
    def test_find_sldworks_executable_respects_pinned_year(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root1 = Path(td) / "root1"
            root2 = Path(td) / "root2"
            exe_2018 = root2 / "SOLIDWORKS Corp" / "SOLIDWORKS 2018" / "SLDWORKS.exe"
            exe_2026 = root1 / "SOLIDWORKS Corp" / "SOLIDWORKS 2026" / "SLDWORKS.exe"
            exe_2018.parent.mkdir(parents=True, exist_ok=True)
            exe_2026.parent.mkdir(parents=True, exist_ok=True)
            exe_2018.write_bytes(b"mz")
            exe_2026.write_bytes(b"mz")

            with patch.object(sw_mod, "winreg", None), patch.object(
                sw_mod, "_solidworks_install_roots", return_value=[str(root1), str(root2)]
            ):
                # Finds SW 2018 in root2 even when SW 2026 exists in root1
                self.assertEqual(Path(find_sldworks_executable("2018") or ""), exe_2018)
                self.assertEqual(Path(find_sldworks_executable("auto") or ""), exe_2026)

                installed = detect_installed_solidworks_versions()
                self.assertEqual([item["year"] for item in installed], [2026, 2018])
                self.assertEqual([item["major"] for item in installed], [34, 26])

            # Strictly returns None when pinned year is absent (never falls back to SW 2026)
            with patch.object(sw_mod, "winreg", None), patch.object(
                sw_mod, "_solidworks_install_roots", return_value=[str(root1)]
            ):
                self.assertIsNone(find_sldworks_executable("2018"))

    def test_connect_rejects_mismatched_live_version_when_pinned(self) -> None:
        live_2025 = MagicMock()
        live_2025.RevisionNumber = "33.0.0"
        target_2018 = MagicMock()
        target_2018.RevisionNumber = "26.0.0"

        eng = SolidWorksEngine(AppConfig(sw_preferred_version="2018"), manage_com=False)
        eng.sw = live_2025
        eng._owns_sw_process = False
        eng.connected_year = 2025
        eng.connected_version = "33.0.0"

        with patch.object(eng, "_is_sw_alive", return_value=True), patch.object(
            sw_mod.win32com.client, "VARIANT", return_value=None
        ), patch.object(
            sw_mod.win32com.client,
            "GetObject",
            side_effect=lambda Class: target_2018 if Class == "SldWorks.Application.26" else (_ for _ in ()).throw(RuntimeError("miss")),
        ):
            ok, msg = eng.connect()

        self.assertTrue(ok)
        self.assertEqual(eng.sw, target_2018)
        self.assertEqual(eng.connected_year, 2018)
        self.assertIn("2018", msg)
        live_2025.ExitApp.assert_not_called()

    def test_settings_dialog_preferred_version_roundtrip_and_detect(self) -> None:
        from PySide6.QtWidgets import QApplication, QMessageBox
        from bp2sw.gui.settings_dialog import SettingsDialog

        app = QApplication.instance() or QApplication([])
        _ = app
        cfg = AppConfig(sw_preferred_version="2018")
        with patch(
            "bp2sw.sw_engine.detect_installed_solidworks_versions",
            return_value=[{"year": 2018, "major": 26, "prog_id": "SldWorks.Application.26", "exe_path": "x"}],
        ):
            dlg = SettingsDialog(cfg)
        try:
            self.assertEqual(dlg.cb_sw_preferred_version.currentData(), "2018")
            self.assertIn("(已安装)", dlg.cb_sw_preferred_version.currentText())

            with patch(
                "bp2sw.gui.settings_dialog.detect_solidworks_templates",
                return_value={"year": "2018", "part": r"C:\SW2018\gb_part.prtdot"},
            ) as mock_detect, patch.object(QMessageBox, "information"):
                dlg._detect_sw_templates()
                mock_detect.assert_called_once_with(preferred_year=2018, max_year=2018)

            idx_2020 = dlg.cb_sw_preferred_version.findData("2020")
            self.assertGreaterEqual(idx_2020, 0)
            dlg.cb_sw_preferred_version.setCurrentIndex(idx_2020)
            with patch.object(cfg, "save_preserving_shell_session"):
                dlg._on_accept()
            self.assertEqual(cfg.sw_preferred_version, "2020")
        finally:
            dlg.close()


if __name__ == "__main__":
    unittest.main()
