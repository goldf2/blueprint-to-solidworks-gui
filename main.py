"""Application entry point for Blueprint-to-SolidWorks Studio."""

from __future__ import annotations

import os
import sys

from pathlib import Path
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from bp2sw.gui.main_window import MainWindow
from bp2sw.gui.styles import DARK_CAD_QSS


def main() -> int:
    os.environ.setdefault("PYTHONUTF8", "1")
    app = QApplication(sys.argv)
    app.setApplicationName("蓝图转SolidWorks智能工作台")
    ico = Path(__file__).parent / "assets" / "app_icon.ico"
    if ico.exists():
        app.setWindowIcon(QIcon(str(ico)))
    app.setStyleSheet(DARK_CAD_QSS)

    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
