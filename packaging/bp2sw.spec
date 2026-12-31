# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for Blueprint-to-SolidWorks Studio (Windows x64 portable app)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent

datas = [
    (str(ROOT / "assets" / "app_icon.ico"), "assets"),
    (str(ROOT / "assets" / "equipment"), "assets/equipment"),
    (str(ROOT / "config" / "equipment_catalog.json"), "config"),
    (str(ROOT / "config" / "material_catalog.json"), "config"),
    (str(ROOT / "config" / "operation_presets.json"), "config"),
    (str(ROOT / "config" / "shop_rates.json"), "config"),
    (str(ROOT / "config" / "treatment_catalog.json"), "config"),
    (str(ROOT / "README.md"), "."),
]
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
    "win32com.client",
    "win32com.gen_py",
    "pythoncom",
    "pywintypes",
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

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Blueprint2SolidWorksStudio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(ROOT / "assets" / "app_icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Blueprint2SolidWorksStudio",
)
