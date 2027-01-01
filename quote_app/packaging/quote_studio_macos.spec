# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for MfgQuote Studio (macOS Apple Silicon .app bundle)."""

import ast
import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent.parent


def _read_app_version() -> str:
    init_file = ROOT / "mfg_quote" / "__init__.py"
    tree = ast.parse(init_file.read_text(encoding="utf-8"), filename=str(init_file))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value.strip()
    raise RuntimeError(f"__version__ not found in {init_file}")


APP_VERSION = _read_app_version()

TARGET_ARCH = os.environ.get("MFG_QUOTE_MAC_ARCH", "arm64").strip() or "arm64"
if TARGET_ARCH not in {"arm64", "x86_64"}:
    raise ValueError(
        f"Unsupported MFG_QUOTE_MAC_ARCH={TARGET_ARCH!r}; expected 'arm64' or 'x86_64'."
    )

_DEDICATED_ICON_ICNS = ROOT / "assets" / "icons" / "quote_studio" / "quote_studio.icns"
_FALLBACK_ICON_ICNS = ROOT / "assets" / "app_icon.icns"
ICON_ICNS = _DEDICATED_ICON_ICNS if _DEDICATED_ICON_ICNS.is_file() else _FALLBACK_ICON_ICNS
ICON_PATH = str(ICON_ICNS) if ICON_ICNS.is_file() else None

datas = []
for src_rel, dst_rel in [
    ("config/equipment_catalog.json", "config"),
    ("config/material_catalog.json", "config"),
    ("config/operation_presets.json", "config"),
    ("config/shop_rates.json", "config"),
    ("config/treatment_catalog.json", "config"),
    ("assets/icons/quote_studio/quote_studio.png", "assets/icons/quote_studio"),
    ("assets/icons/quote_studio/quote_studio.ico", "assets/icons/quote_studio"),
    ("assets/icons/quote_studio/quote_studio.icns", "assets/icons/quote_studio"),
    ("assets/app_icon.ico", "assets"),
    ("assets/app_icon.icns", "assets"),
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

exe_kwargs = {
    "exclude_binaries": True,
    "name": "MfgQuoteStudio",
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
    name="MfgQuoteStudio",
)

bundle_kwargs = {
    "name": "MfgQuoteStudio.app",
    "bundle_identifier": "com.yufeng.mfgquotestudio",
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
