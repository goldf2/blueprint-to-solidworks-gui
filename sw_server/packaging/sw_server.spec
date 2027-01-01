# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build spec for standalone zero-Qt SWModelingServer.exe (Windows x64)."""

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parents[1]

datas = [
    (str(ROOT / "sw_server" / "README.md"), "."),
]
datas += collect_data_files("ezdxf")

hiddenimports = [
    "sw_server",
    "sw_server.server",
    "sw_server.relay_interface",
    "sw_server.relay_worker",
    "bp2sw.sw_remote",
    "bp2sw.sw_engine",
    "bp2sw.cad_ingest",
    "bp2sw.config",
    "bp2sw.schemas",
    "bp2sw.version",
    "pymupdf",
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

excludes = [
    "PySide6",
    "shiboken6",
    "mfg_quote",
    "tkinter",
    "pytest",
    "IPython",
    "jupyter",
    "PyQt5",
    "PyQt6",
]

a = Analysis(
    [str(ROOT / "sw_server" / "__main__.py")],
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
    "debug": False,
    "bootloader_ignore_signals": False,
    "strip": False,
    "upx": False,
    "console": True,
}
if sys.platform == "win32":
    ICON_ICO = ROOT / "assets" / "icons" / "sw_studio" / "sw_studio.ico"
    if ICON_ICO.is_file():
        exe_kwargs["icon"] = str(ICON_ICO)

exe = EXE(pyz, a.scripts, [], name="SWModelingServer", **exe_kwargs)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="SWModelingServer",
)
