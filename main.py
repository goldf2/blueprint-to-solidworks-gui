"""Application entry point for Blueprint-to-SolidWorks Studio."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from bp2sw.version import APP_NAME, APP_VERSION


def _resource_path(rel: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / rel


def main() -> int:
    if "--version" in sys.argv or "-V" in sys.argv:
        print(f"{APP_NAME} v{APP_VERSION}")
        return 0

    os.environ.setdefault("PYTHONUTF8", "1")
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from bp2sw.gui.main_window import MainWindow
    from bp2sw.gui.styles import DARK_CAD_QSS

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    ico = _resource_path("assets/app_icon.ico")
    if ico.exists():
        app.setWindowIcon(QIcon(str(ico)))
    app.setStyleSheet(DARK_CAD_QSS)

    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
