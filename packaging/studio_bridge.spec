# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for the zero-Qt bp2sw-studio-bridge sidecar (onedir)."""

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent

datas = collect_data_files("ezdxf")

hiddenimports = [
    "bp2sw.studio_bridge",
    "bp2sw.studio_updater",
    "bp2sw.sidecar_store",
    "bp2sw.sw_remote",
    "bp2sw.sw_engine",
    "bp2sw.cad_ingest",
    "bp2sw.model_router",
    "bp2sw.task_queue",
    "bp2sw.antigravity_agent",
    "bp2sw.openai_agent",
    "bp2sw.gemini_agent",
    "bp2sw.physics_validator",
    "bp2sw.image_utils",
    "bp2sw.config",
    "bp2sw.schemas",
    "bp2sw.version",
    "sw_server.relay_worker",
    "sw_server.relay_interface",
    "pymupdf",
    "ezdxf.recover",
    "PIL.WmfImagePlugin",
    "PIL.BmpImagePlugin",
    "PIL.JpegImagePlugin",
    "PIL.PngImagePlugin",
    "PIL.TiffImagePlugin",
    "PIL.WebPImagePlugin",
    "matplotlib.backends.backend_agg",
    "pydantic",
]
hiddenimports += collect_submodules("ezdxf.addons.drawing")
hiddenimports += collect_submodules("google.genai")

excludes = [
    "PySide6",
    "shiboken6",
    "mfg_quote",
    "tkinter",
    "PyQt5",
    "PyQt6",
    "pytest",
    "IPython",
    "jupyter",
]

if sys.platform == "win32":
    hiddenimports += [
        "win32com.client",
        "win32com.gen_py",
        "pythoncom",
        "pywintypes",
    ]
else:
    excludes += [
        "win32com",
        "pythoncom",
        "pywintypes",
    ]

a = Analysis(
    [str(ROOT / "bp2sw" / "studio_bridge.py")],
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

exe_kwargs = {}
if sys.platform == "win32":
    ICON_ICO = ROOT / "assets" / "icons" / "sw_studio" / "sw_studio.ico"
    if ICON_ICO.is_file():
        exe_kwargs["icon"] = str(ICON_ICO)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="bp2sw-studio-bridge",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    **exe_kwargs,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="bp2sw-studio-bridge",
)
