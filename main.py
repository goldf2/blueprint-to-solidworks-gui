"""Application entry point for Blueprint-to-SolidWorks Studio."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from bp2sw.version import APP_NAME, APP_VERSION


def _resource_path(rel: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / rel


def _safe_print(text: str) -> None:
    if sys.stdout is None:
        return
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except Exception:
        try:
            sys.stdout.write(text.encode("ascii", errors="replace").decode("ascii") + "\n")
            sys.stdout.flush()
        except Exception:
            pass


def main() -> int:
    os.environ.setdefault("PYTHONUTF8", "1")

    if "--headless" in sys.argv[1:]:
        from bp2sw.headless_runner import run_headless_cli

        return run_headless_cli(sys.argv[1:])

    if "--smoke-check" in sys.argv:
        import traceback

        idx = sys.argv.index("--smoke-check")
        out_file = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else ""
        try:
            # Verify core bundled runtime imports inside frozen PyInstaller builds without requiring GUI/SolidWorks
            import ezdxf  # noqa: F401
            import matplotlib  # noqa: F401
            import openpyxl  # noqa: F401
            import pydantic  # noqa: F401
            import pymupdf  # noqa: F401
            from google import genai  # noqa: F401
            from PIL import Image  # noqa: F401
            from PySide6.QtSvg import QSvgRenderer  # noqa: F401
            from PySide6.QtWidgets import QApplication  # noqa: F401
            from bp2sw.cad_ingest import ALL_SUPPORTED_EXTS  # noqa: F401
            from bp2sw.headless_runner import HeadlessCADRunner, run_headless_cli  # noqa: F401
            from bp2sw.updater import check_for_updates  # noqa: F401

            msg = f"SMOKE_OK v{APP_VERSION} exts={len(ALL_SUPPORTED_EXTS)}"
            if out_file:
                Path(out_file).write_text(msg, encoding="utf-8")
            _safe_print(msg)
            return 0
        except BaseException:
            tb = traceback.format_exc()
            if out_file:
                Path(out_file).write_text("SMOKE_ERROR:\n" + tb, encoding="utf-8")
            _safe_print(tb)
            return 1

    if "--version" in sys.argv or "-V" in sys.argv:
        _safe_print(f"Blueprint2SolidWorksStudio v{APP_VERSION}")
        return 0

    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from bp2sw.config import AppConfig
    from bp2sw.gui.main_window import MainWindow
    from bp2sw.gui.styles import get_theme_qss

    cfg = AppConfig.load()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    ico = _resource_path("assets/app_icon.ico")
    if ico.exists():
        app.setWindowIcon(QIcon(str(ico)))
    app.setStyleSheet(get_theme_qss(cfg.theme))

    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
