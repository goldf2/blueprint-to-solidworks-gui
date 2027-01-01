"""Unit tests for Phase 2C macOS (Apple Silicon arm64) compatibility and packaging."""

from __future__ import annotations

import ast
import builtins
import ctypes
import importlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U0000FE0F"
    "]"
)

_PHASE_2C_FILES = [
    "main.py",
    "bp2sw/platform_utils.py",
    "bp2sw/sw_engine.py",
    "bp2sw/cad_ingest.py",
    "bp2sw/project_store.py",
    "bp2sw/sw_remote.py",
    "bp2sw/workers.py",
    "bp2sw/config.py",
    "bp2sw/gui/duplicate_dialog.py",
    "bp2sw/gui/settings_dialog.py",
    "bp2sw/gui/main_window.py",
    "mfg_quote/gui/main_window.py",
    "packaging/bp2sw.spec",
    "packaging/bp2sw_macos.spec",
    "scripts/build_macos.sh",
    ".github/workflows/build-macos.yml",
    "tests/test_macos_compat.py",
]


class TestPlatformUtils(unittest.TestCase):
    def test_platform_helpers(self) -> None:
        from bp2sw import platform_utils

        with patch.object(platform_utils.sys, "platform", "win32"):
            self.assertTrue(platform_utils.is_windows())
            self.assertFalse(platform_utils.is_macos())
        with patch.object(platform_utils.sys, "platform", "darwin"):
            self.assertFalse(platform_utils.is_windows())
            self.assertTrue(platform_utils.is_macos())
        with patch.object(platform_utils.sys, "platform", "linux"):
            self.assertFalse(platform_utils.is_windows())
            self.assertFalse(platform_utils.is_macos())

    def test_open_path_in_os_dispatches_per_platform(self) -> None:
        from bp2sw import platform_utils

        sample = Path("/tmp/demo_file.pdf")

        with patch.object(platform_utils.sys, "platform", "win32"), patch.object(
            platform_utils.os, "startfile", create=True
        ) as mock_start:
            platform_utils.open_path_in_os(sample)
            mock_start.assert_called_once_with(str(sample))

        with patch.object(platform_utils.sys, "platform", "darwin"), patch.object(
            platform_utils.subprocess, "Popen"
        ) as mock_popen:
            platform_utils.open_path_in_os(sample)
            mock_popen.assert_called_once_with(
                ["open", str(sample)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        with patch.object(platform_utils.sys, "platform", "linux"), patch.object(
            platform_utils.subprocess, "Popen"
        ) as mock_popen:
            platform_utils.open_path_in_os(sample)
            mock_popen.assert_called_once_with(
                ["xdg-open", str(sample)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def test_open_path_in_os_rejects_invalid_paths(self) -> None:
        from bp2sw import platform_utils

        for bad in ("", "   ", "\t\n", "a\x00b", Path("bad\x00path.pdf")):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    platform_utils.open_path_in_os(bad)

    def test_default_sw_execution_mode(self) -> None:
        from bp2sw import platform_utils

        with patch.object(platform_utils.sys, "platform", "win32"):
            self.assertEqual(platform_utils.default_sw_execution_mode(""), "local")
            self.assertEqual(
                platform_utils.default_sw_execution_mode("http://192.168.1.5:8765"),
                "local",
            )

        with patch.object(platform_utils.sys, "platform", "darwin"):
            self.assertEqual(platform_utils.default_sw_execution_mode(""), "disabled")
            self.assertEqual(platform_utils.default_sw_execution_mode("   "), "disabled")
            self.assertEqual(
                platform_utils.default_sw_execution_mode("http://192.168.1.5:8765"),
                "remote",
            )

        with patch.object(platform_utils.sys, "platform", "linux"):
            self.assertEqual(platform_utils.default_sw_execution_mode(""), "disabled")
            self.assertEqual(
                platform_utils.default_sw_execution_mode("https://sw.local:8765"),
                "remote",
            )


class TestWin32Guards(unittest.TestCase):
    def test_sw_engine_and_remote_import_without_pywin32(self) -> None:
        script = (
            "import builtins, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "blocked = {'pythoncom', 'win32com', 'win32com.client', 'pywintypes'}\n"
            "real_import = builtins.__import__\n"
            "def fake_import(name, globals=None, locals=None, fromlist=(), level=0):\n"
            "    if name in blocked or any(name.startswith(b + '.') for b in blocked):\n"
            "        raise ImportError(f'Blocked Windows-only module: {name}')\n"
            "    return real_import(name, globals, locals, fromlist, level)\n"
            "builtins.__import__ = fake_import\n"
            "import bp2sw.sw_engine as sw_engine_mod\n"
            "import bp2sw.sw_remote as sw_remote_mod\n"
            "assert sw_engine_mod.pythoncom is None\n"
            "assert sw_engine_mod.win32com is None\n"
            "assert hasattr(sw_remote_mod, 'RemoteSWClient')\n"
            "assert hasattr(sw_remote_mod, 'RemoteSWModelingServer')\n"
            "from bp2sw.config import AppConfig\n"
            "eng = sw_engine_mod.SolidWorksEngine(AppConfig())\n"
            "try:\n"
            "    eng.connect()\n"
            "    raise AssertionError('connect() must raise without pywin32')\n"
            "except RuntimeError as exc:\n"
            "    assert 'Windows' in str(exc) and '远程 SW 建模机' in str(exc), str(exc)\n"
            "try:\n"
            "    sw_engine_mod.SolidWorksEngine._bind_rot_moniker_for_pid(1234)\n"
            "    raise AssertionError('_bind_rot_moniker_for_pid() must raise without pywin32')\n"
            "except RuntimeError:\n"
            "    pass\n"
            "eng._coinitialized = True\n"
            "eng.shutdown()\n"
            "assert eng._coinitialized is False\n"
            "print('ISOLATED_NO_PYWIN32_OK')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("ISOLATED_NO_PYWIN32_OK", proc.stdout)

    def test_sw_engine_connect_raises_when_com_none(self) -> None:
        from bp2sw import sw_engine
        from bp2sw.config import AppConfig

        eng = sw_engine.SolidWorksEngine(AppConfig())
        with patch.object(sw_engine, "pythoncom", None), patch.object(
            sw_engine, "win32com", None
        ):
            with self.assertRaises(RuntimeError) as ctx:
                eng.connect()
            self.assertIn("SolidWorks COM", str(ctx.exception))

    def test_cad_ingest_non_windows_and_no_windll(self) -> None:
        from bp2sw import cad_ingest

        non_ascii_dir = Path("/tmp/bp2sw_测试_cad")
        with patch.object(cad_ingest.sys, "platform", "darwin"), patch.object(
            cad_ingest.tempfile, "mkdtemp", return_value=str(non_ascii_dir)
        ), patch.object(cad_ingest, "ctypes", spec=[]):
            result = cad_ingest._create_ascii_staging_dir()
            self.assertEqual(result, non_ascii_dir)

        fake_ctypes = MagicMock(spec=["create_unicode_buffer"])
        with patch.object(cad_ingest.sys, "platform", "win32"), patch.object(
            cad_ingest, "ctypes", fake_ctypes
        ), patch.object(cad_ingest.tempfile, "mkdtemp", return_value=str(non_ascii_dir)), patch.object(
            cad_ingest.shutil, "rmtree"
        ), patch.object(Path, "mkdir"):
            res = cad_ingest._create_ascii_staging_dir()
            self.assertIsInstance(res, Path)

    def test_project_store_win32_attr_guards_non_windows(self) -> None:
        from bp2sw import project_store

        dummy = Path("/tmp/dummy_bp2sw")
        with patch.object(project_store.sys, "platform", "darwin"), patch.object(
            project_store, "ctypes", spec=[]
        ):
            project_store._clear_win_hidden_system_ro(dummy)
            project_store._set_win_attributes(dummy, 0x2)
            project_store._add_win_dir_readonly(dummy)

        with patch.object(project_store.sys, "platform", "win32"), patch.object(
            project_store, "ctypes", spec=[]
        ):
            project_store._clear_win_hidden_system_ro(dummy)
            project_store._set_win_attributes(dummy, 0x2)
            project_store._add_win_dir_readonly(dummy)
        self.assertTrue(hasattr(ctypes, "CDLL"))

    def test_config_default_sw_execution_mode_by_platform(self) -> None:
        from bp2sw import config as cfg_mod
        from bp2sw import platform_utils

        with patch.object(platform_utils.sys, "platform", "win32"):
            self.assertEqual(cfg_mod.AppConfig().sw_execution_mode, "local")
            self.assertEqual(
                cfg_mod.AppConfig(sw_remote_url="http://127.0.0.1:8765").sw_execution_mode,
                "local",
            )

        with patch.object(platform_utils.sys, "platform", "darwin"):
            self.assertEqual(cfg_mod.AppConfig().sw_execution_mode, "disabled")
            self.assertEqual(
                cfg_mod.AppConfig(sw_remote_url="http://127.0.0.1:8765").sw_execution_mode,
                "remote",
            )
            self.assertEqual(
                cfg_mod.AppConfig(sw_execution_mode="local").sw_execution_mode,
                "local",
            )

            with tempfile.TemporaryDirectory() as td:
                fake_cfg = Path(td) / "cfg.json"
                fake_cfg.write_text(
                    json.dumps({"sw_remote_url": "http://192.168.1.9:8765"}),
                    encoding="utf-8",
                )
                with patch.object(cfg_mod, "CONFIG_PATH", fake_cfg):
                    loaded = cfg_mod.AppConfig.load()
                self.assertEqual(loaded.sw_execution_mode, "remote")


class TestNoBareStartfileAndZeroEmoji(unittest.TestCase):
    def test_no_bare_os_startfile_calls(self) -> None:
        allowed = {
            (REPO_ROOT / "bp2sw" / "platform_utils.py").resolve(),
            (REPO_ROOT / "mfg_quote" / "gui" / "main_window.py").resolve(),
        }
        offenders = []
        for root_name in ("bp2sw", "mfg_quote"):
            root = REPO_ROOT / root_name
            for py_file in root.rglob("*.py"):
                if py_file.resolve() in allowed:
                    continue
                text = py_file.read_text(encoding="utf-8")
                for idx, line in enumerate(text.splitlines(), start=1):
                    if "os.startfile(" in line:
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{idx}")
        self.assertEqual(offenders, [], f"Found bare os.startfile calls: {offenders}")

        # Ensure mfg_quote/gui/main_window.py only calls os.startfile inside its self-contained open_path_in_os helper (decoupled from bp2sw).
        mq_text = (REPO_ROOT / "mfg_quote" / "gui" / "main_window.py").read_text(encoding="utf-8")
        self.assertEqual(mq_text.count("os.startfile("), 1)
        self.assertIn("def open_path_in_os(", mq_text)
        self.assertNotIn("from bp2sw.", mq_text)

    def test_zero_emojis_in_phase_2c_files(self) -> None:
        hits = []
        for rel in _PHASE_2C_FILES:
            path = REPO_ROOT / rel
            self.assertTrue(path.is_file(), f"Missing expected file: {rel}")
            text = path.read_text(encoding="utf-8")
            m = _EMOJI_RE.search(text)
            if m:
                line_no = text.count("\n", 0, m.start()) + 1
                hits.append(f"{rel}:{line_no} ({repr(m.group(0))})")
        self.assertEqual(hits, [], f"Unexpected emojis found: {hits}")


class TestMacOSPackagingArtifacts(unittest.TestCase):
    def test_windows_spec_includes_platform_utils(self) -> None:
        spec_text = (REPO_ROOT / "packaging" / "bp2sw.spec").read_text(encoding="utf-8")
        self.assertIn('"bp2sw.platform_utils"', spec_text)

    def test_macos_spec_ast_and_contract(self) -> None:
        spec_path = REPO_ROOT / "packaging" / "bp2sw_macos.spec"
        spec_text = spec_path.read_text(encoding="utf-8")
        tree = ast.parse(spec_text, filename=str(spec_path))

        hidden_values = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "hiddenimports":
                        if isinstance(node.value, (ast.List, ast.Tuple)):
                            for elt in node.value.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    hidden_values.add(elt.value)

        self.assertIn("bp2sw.platform_utils", hidden_values)
        self.assertIn("bp2sw.sw_remote", hidden_values)
        self.assertIn("bp2sw.headless_runner", hidden_values)
        self.assertIn("bp2sw.gui.sw_server_dialog", hidden_values)
        self.assertIn("bp2sw.gui.multi_project_window", hidden_values)
        for win_mod in ("win32com", "win32com.client", "win32com.gen_py", "pythoncom", "pywintypes"):
            self.assertNotIn(win_mod, hidden_values)

        for token in (
            "BUNDLE(",
            "Blueprint2SolidWorksStudio.app",
            "com.goldf2.bp2sw.studio",
            "CFBundleShortVersionString",
            "CFBundleVersion",
            "NSHighResolutionCapable",
            "LSMinimumSystemVersion",
            "NSPrincipalClass",
            "BP2SW_MAC_ARCH",
            "app_icon.icns",
        ):
            self.assertIn(token, spec_text)

    def test_build_macos_sh_contract_and_lf(self) -> None:
        sh_path = REPO_ROOT / "scripts" / "build_macos.sh"
        raw = sh_path.read_bytes()
        self.assertNotIn(b"\r\n", raw, "scripts/build_macos.sh must use LF line endings")
        text = raw.decode("utf-8")
        for token in (
            "set -euo pipefail",
            "Darwin",
            "bp2sw_macos.spec",
            "--smoke-check",
            "ditto -c -k --sequesterRsrc --keepParent",
            "shasum -a 256",
            "APP_VERSION",
        ):
            self.assertIn(token, text)

    def test_main_smoke_check_runs_on_darwin_without_pywin32(self) -> None:
        main_text = (REPO_ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('from bp2sw.platform_utils import open_path_in_os', main_text)

        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "smoke.txt"
            script = (
                "import builtins, platform, sys\n"
                f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                "blocked = {'pythoncom', 'win32com', 'win32com.client', 'pywintypes'}\n"
                "real_import = builtins.__import__\n"
                "def fake_import(name, globals=None, locals=None, fromlist=(), level=0):\n"
                "    if name in blocked or any(name.startswith(b + '.') for b in blocked):\n"
                "        raise ImportError(f'Blocked Windows-only module: {name}')\n"
                "    return real_import(name, globals, locals, fromlist, level)\n"
                "import urllib.request\n"  # preload before mocking platform='darwin' (avoids _scproxy on Windows)
                "builtins.__import__ = fake_import\n"
                "import main as main_mod\n"
                "main_mod.sys.platform = 'darwin'\n"
                f"main_mod.sys.argv = ['main.py', '--smoke-check', {str(out_file)!r}]\n"
                "platform.mac_ver = lambda: ('14.0', ('', '', ''), 'arm64')\n"
                "raise SystemExit(main_mod.main())\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            out_txt = out_file.read_text(encoding="utf-8") if out_file.exists() else ""
            self.assertEqual(proc.returncode, 0, f"out={out_txt}\nstdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("SMOKE_OK", out_txt)

    def test_github_workflow_contract_and_lf(self) -> None:
        wf_path = REPO_ROOT / ".github" / "workflows" / "build-macos.yml"
        raw = wf_path.read_bytes()
        self.assertNotIn(b"\r\n", raw, ".github/workflows/build-macos.yml must use LF line endings")
        text = raw.decode("utf-8")
        for token in (
            "workflow_dispatch",
            "macos-14",
            "bp2sw_macos.spec",
            "--smoke-check",
            "APP_VERSION",
            "actions/upload-artifact@v4",
            "gh release view",
            "gh release create",
            "--prerelease",
            "gh release upload --clobber",
            "ditto -c -k --sequesterRsrc --keepParent",
            "shasum -a 256",
            "contents: write",
        ):
            self.assertIn(token, text)


class TestPhase3MacMigrationArtifacts(unittest.TestCase):
    def test_setup_macos_dev_sh_lf_zero_emoji_and_syntax(self) -> None:
        import shutil

        sh_path = REPO_ROOT / "scripts" / "setup_macos_dev.sh"
        self.assertTrue(sh_path.is_file(), "Missing scripts/setup_macos_dev.sh")
        raw = sh_path.read_bytes()
        self.assertNotIn(b"\r", raw, "scripts/setup_macos_dev.sh must use LF only (zero CR bytes)")
        text = raw.decode("utf-8")
        self.assertIsNone(_EMOJI_RE.search(text), "scripts/setup_macos_dev.sh must contain zero emojis")
        for token in (
            "set -euo pipefail",
            "Darwin",
            "arm64",
            "requirements.txt",
            "pyinstaller",
            "compileall",
            "tests.test_macos_compat",
            "tests.test_sw_remote",
            "build_macos.sh",
        ):
            self.assertIn(token, text)
        bash_bin = shutil.which("bash")
        if bash_bin:
            proc = subprocess.run(
                [bash_bin, "-n", str(sh_path)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_start_sw_server_ps1_crlf_zero_emoji(self) -> None:
        gitattr = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("*.sh text eol=lf", gitattr)
        self.assertIn("*.ps1 text eol=crlf", gitattr)
        ps1_path = REPO_ROOT / "scripts" / "start_sw_server.ps1"
        self.assertTrue(ps1_path.is_file(), "Missing scripts/start_sw_server.ps1")
        raw = ps1_path.read_bytes()
        self.assertIn(b"\r\n", raw, "scripts/start_sw_server.ps1 must use CRLF line endings")
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""), "scripts/start_sw_server.ps1 must not have bare LF")
        text = raw.decode("utf-8")
        self.assertIsNone(_EMOJI_RE.search(text), "scripts/start_sw_server.ps1 must contain zero emojis")
        for token in (
            "$BindHost",
            "$Port",
            "$Token",
            "$Parallel",
            "$NoHeadless",
            "$ExePath",
            "--sw-server",
            "New-NetFirewallRule",
            "BP2SW Remote SW Server",
        ):
            self.assertIn(token, text)

    def test_mac_migration_doc_exists_zero_emoji(self) -> None:
        doc_path = REPO_ROOT / "docs" / "MAC_MIGRATION_AND_REMOTE_SW.md"
        self.assertTrue(doc_path.is_file(), "Missing docs/MAC_MIGRATION_AND_REMOTE_SW.md")
        text = doc_path.read_text(encoding="utf-8")
        self.assertIsNone(_EMOJI_RE.search(text), "docs/MAC_MIGRATION_AND_REMOTE_SW.md must contain zero emojis")
        for token in (
            "setup_macos_dev.sh",
            "start_sw_server.ps1",
            "build_macos.sh",
            "Tailscale",
            "ZeroTier",
            "sw_engine.py",
            "WAL",
        ):
            self.assertIn(token, text)


if __name__ == "__main__":
    unittest.main()
