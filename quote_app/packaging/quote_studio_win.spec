# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for MfgQuote Studio (Windows x64 onedir)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent.parent

datas = []
for src_rel, dst_rel in [
    ("config/equipment_catalog.json", "config"),
    ("config/material_catalog.json", "config"),
    ("config/operation_presets.json", "config"),
    ("config/shop_rates.json", "config"),
    ("config/treatment_catalog.json", "config"),
    ("assets/icons/quote_studio/quote_studio.ico", "assets/icons/quote_studio"),
    ("assets/icons/quote_studio/quote_studio.png", "assets/icons/quote_studio"),
    ("assets/app_icon.ico", "assets"),
    ("assets/equipment", "assets/equipment"),
]:
    src = ROOT / src_rel
    if src.exists():
        datas.append((str(src), dst_rel))

hiddenimports = [
    "PySide6.QtSvg",
    "shiboken6",
    "pydantic",
    "openpyxl",
    "pymupdf",
    "matplotlib.backends.backend_agg",
    "PIL.BmpImagePlugin",
    "PIL.JpegImagePlugin",
    "PIL.PngImagePlugin",
    "PIL.TiffImagePlugin",
    "PIL.WebPImagePlugin",
]
hiddenimports += collect_submodules("mfg_quote")

excludes = [
    "bp2sw",
    "sw_server",
    "win32com",
    "pythoncom",
    "pywintypes",
    "ezdxf",
    "google.genai",
    "tkinter",
    "PyQt5",
    "PyQt6",
    "pytest",
]

a = Analysis(
    [str(ROOT / "mfg_quote" / "__main__.py")],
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

_dedicated_icon = ROOT / "assets" / "icons" / "quote_studio" / "quote_studio.ico"
_fallback_icon = ROOT / "assets" / "app_icon.ico"
icon_path = _dedicated_icon if _dedicated_icon.is_file() else _fallback_icon
exe_kwargs = {
    "exclude_binaries": True,
    "name": "MfgQuoteStudio",
    "debug": False,
    "bootloader_ignore_signals": False,
    "strip": False,
    "upx": False,
    "console": False,
}
if icon_path.is_file():
    exe_kwargs["icon"] = str(icon_path)

exe = EXE(pyz, a.scripts, [], **exe_kwargs)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MfgQuoteStudio",
)
