"""Industrial CAD dark theme stylesheet for PySide6."""

DARK_CAD_QSS = """
QMainWindow, QDialog {
    background-color: #0f141c;
    color: #e5e9f0;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}

QWidget {
    color: #e5e9f0;
}

QToolBar {
    background-color: #151c27;
    border-bottom: 1px solid #263244;
    padding: 6px 8px;
    spacing: 6px;
}

QToolButton, QPushButton {
    background-color: #1e293b;
    color: #e2e8f0;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 12px;
    font-weight: 500;
}

QToolButton:hover, QPushButton:hover {
    background-color: #283548;
    border-color: #475569;
}

QToolButton:pressed, QPushButton:pressed {
    background-color: #172030;
}

QPushButton#primaryBtn {
    background-color: #2563eb;
    border-color: #3b82f6;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#primaryBtn:hover {
    background-color: #1d4ed8;
}

QPushButton#successBtn {
    background-color: #059669;
    border-color: #10b981;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#successBtn:hover {
    background-color: #047857;
}

QPushButton#dangerBtn {
    background-color: #dc2626;
    border-color: #ef4444;
    color: #ffffff;
}
QPushButton#dangerBtn:hover {
    background-color: #b91c1c;
}

QPushButton#accentBtn {
    background-color: #7c3aed;
    border-color: #8b5cf6;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#accentBtn:hover {
    background-color: #6d28d9;
}

QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox {
    background-color: #111822;
    color: #e2e8f0;
    border: 1px solid #2b384c;
    border-radius: 5px;
    padding: 5px 8px;
    selection-background-color: #2563eb;
}

QPlainTextEdit#codeEditor {
    font-family: "Consolas", "Cascadia Code", monospace;
    font-size: 12px;
    line-height: 1.4;
}

QPlainTextEdit#logBox {
    font-family: "Consolas", "Microsoft YaHei UI", monospace;
    font-size: 12px;
    background-color: #0b0f16;
    border: 1px solid #1f2937;
}

QTableWidget {
    background-color: #121822;
    alternate-background-color: #161e2b;
    gridline-color: #222e40;
    border: 1px solid #263244;
    border-radius: 6px;
    selection-background-color: #1d4ed8;
    selection-color: #ffffff;
}

QHeaderView::section {
    background-color: #1a2433;
    color: #cbd5e1;
    border: none;
    border-right: 1px solid #263244;
    border-bottom: 1px solid #263244;
    padding: 6px;
    font-weight: 600;
}

QTabWidget::pane {
    border: 1px solid #263244;
    border-radius: 6px;
    background-color: #131a24;
    top: -1px;
}

QTabBar::tab {
    background-color: #192230;
    color: #94a3b8;
    border: 1px solid #263244;
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    padding: 7px 14px;
    margin-right: 2px;
}

QTabBar::tab:selected {
    background-color: #131a24;
    color: #f8fafc;
    border-bottom: 2px solid #3b82f6;
    font-weight: 600;
}

QGroupBox {
    border: 1px solid #263244;
    border-radius: 6px;
    margin-top: 10px;
    padding-top: 10px;
    font-weight: 600;
    color: #93c5fd;
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 5px;
}

QSplitter::handle {
    background-color: #1e293b;
}

QStatusBar {
    background-color: #151c27;
    border-top: 1px solid #263244;
    color: #cbd5e1;
}

QProgressBar {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 4px;
    text-align: center;
    color: #f8fafc;
    height: 16px;
}

QProgressBar::chunk {
    background-color: #2563eb;
    border-radius: 3px;
}
"""
