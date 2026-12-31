# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for Blueprint-to-SolidWorks Studio (macOS .app bundle)."""

import ast
import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent


def _read_app_version() -> str:
    version_file = ROOT / "bp2sw" / "version.py"
    tree = ast.parse(version_file.read_text(encoding="utf-8"), filename=str(version_file))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "APP_VERSION":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value.strip()
    raise RuntimeError(f"APP_VERSION not found in {version_file}")


APP_VERSION = _read_app_version()

TARGET_ARCH = os.environ.get("BP2SW_MAC_ARCH", "arm64").strip() or "arm64"
if TARGET_ARCH not in {"arm64", "x86_64"}:
    raise ValueError(
        f"Unsupported BP2SW_MAC_ARCH={TARGET_ARCH!r}; expected 'arm64' or 'x86_64'."
    )

ICON_ICNS = ROOT / "assets" / "app_icon.icns"
ICON_PATH = str(ICON_ICNS) if ICON_ICNS.is_file() else None

datas = []
for src_rel, dst_rel in [
    ("assets/app_icon.ico", "assets"),
    ("assets/app_icon.icns", "assets"),
    ("assets/equipment", "assets/equipment"),
    ("config/equipment_catalog.json", "config"),
    ("config/material_catalog.json", "config"),
    ("config/operation_presets.json", "config"),
    ("config/shop_rates.json", "config"),
    ("config/treatment_catalog.json", "config"),
    ("README.md", "."),
]:
    src = ROOT / src_rel
    if src.exists():
        datas.append((str(src), dst_rel))

datas += collect_data_files("ezdxf")

hiddenimports = [
    "PySide6.QtSvg",
    "bp2sw.platform_utils",
    "bp2sw.headless_runner",
    "bp2sw.sw_remote",
    "bp2sw.gui.sw_server_dialog",
    "bp2sw.gui.multi_project_window",
    "pymupdf",
    "shiboken6",
    "ezdxf.recover",
    "PIL.WmfImagePlugin",
    "PIL.BmpImagePlugin",
    "PIL.JpegImagePlugin",
    "PIL.PngImagePlugin",
    "PIL.TiffImagePlugin",
    "PIL.WebPImagePlugin",
    "matplotlib.backends.backend_agg",
]
hiddenimports += collect_submodules("ezdxf.addons.drawing")
hiddenimports += collect_submodules("google.genai")
hiddenimports += collect_submodules("mfg_quote")

excludes = [
    "win32com",
    "pythoncom",
    "pywintypes",
    "tkinter",
    "pytest",
    "IPython",
    "jupyter",
    "PyQt5",
    "PyQt6",
]

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe_kwargs = {
    "exclude_binaries": True,
    "name": "Blueprint2SolidWorksStudio",
    "debug": False,
    "bootloader_ignore_signals": False,
    "strip": False,
    "upx": False,
    "console": False,
    "target_arch": TARGET_ARCH,
}
if ICON_PATH is not None:
    exe_kwargs["icon"] = ICON_PATH

exe = EXE(pyz, a.scripts, [], **exe_kwargs)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Blueprint2SolidWorksStudio",
)

bundle_kwargs = {
    "name": "Blueprint2SolidWorksStudio.app",
    "bundle_identifier": "com.goldf2.bp2sw.studio",
    "info_plist": {
        "CFBundleShortVersionString": APP_VERSION,
        "CFBundleVersion": APP_VERSION,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "12.0",
        "NSPrincipalClass": "NSApplication",
    },
}
if ICON_PATH is not None:
    bundle_kwargs["icon"] = ICON_PATH

app = BUNDLE(coll, **bundle_kwargs)
