"""Application entry point for Blueprint-to-SolidWorks Studio."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Tuple

from bp2sw.version import APP_NAME, APP_VERSION

if TYPE_CHECKING:
    from PySide6.QtCore import QLockFile


def acquire_single_instance_lock(
    lock_path: Optional[Path] = None,
) -> Tuple[Optional[QLockFile], Optional[int]]:
    """Acquire an OS-backed single-instance lock file for the GUI process.

    Returns `(lock, None)` on success, or `(None, holder_pid)` if another live
    instance already holds the lock.
    """
    from PySide6.QtCore import QLockFile

    target = Path(lock_path) if lock_path is not None else (Path.home() / ".bp2sw_gui.lock")
    lock = QLockFile(str(target))
    lock.setStaleLockTime(0)
    if lock.tryLock(100):
        return lock, None

    holder_pid: Optional[int] = None
    try:
        info = lock.getLockInfo()
        if isinstance(info, tuple) and info:
            if isinstance(info[0], bool):
                raw_pid = info[1] if (info[0] and len(info) >= 2) else None
            else:
                raw_pid = info[0]
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
                holder_pid = raw_pid
    except (RuntimeError, TypeError, ValueError, AttributeError):
        holder_pid = None
    return None, holder_pid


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

    if "--sw-server" in sys.argv[1:]:
        from bp2sw.sw_remote import run_sw_server_cli

        return run_sw_server_cli([a for a in sys.argv[1:] if a != "--sw-server"])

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
            import ezdxf.addons.drawing.matplotlib  # noqa: F401
            import ezdxf.recover  # noqa: F401
            import matplotlib  # noqa: F401
            import matplotlib.backends.backend_agg  # noqa: F401
            import openpyxl  # noqa: F401
            import pydantic  # noqa: F401
            import pymupdf  # noqa: F401
            import shiboken6  # noqa: F401
            if sys.platform == "win32":
                import pythoncom  # noqa: F401
                import win32com.client  # noqa: F401
            from google import genai  # noqa: F401
            from PIL import Image  # noqa: F401
            import PySide6.QtSvg  # noqa: F401
            from PySide6.QtCore import QByteArray
            from PySide6.QtSvg import QSvgRenderer
            from PySide6.QtWidgets import QApplication  # noqa: F401
            from bp2sw.cad_ingest import ALL_SUPPORTED_EXTS  # noqa: F401
            from bp2sw.platform_utils import open_path_in_os  # noqa: F401
            from bp2sw.folder_scanner import scan_folders  # noqa: F401
            from bp2sw.gui.folder_import_dialog import MultiFolderImportDialog  # noqa: F401
            from bp2sw.gui.icons import ICONS  # noqa: F401
            from bp2sw.gui.main_window import MainWindow  # noqa: F401
            from bp2sw.gui.multi_project_window import MultiProjectShellWindow  # noqa: F401
            from bp2sw.gui.sw_server_dialog import SWRemoteServerDialog  # noqa: F401
            from bp2sw.headless_runner import HeadlessCADRunner, run_headless_cli  # noqa: F401
            from bp2sw.quote_bridge import task_records_to_part_items  # noqa: F401
            from bp2sw.sw_engine import SolidWorksEngine  # noqa: F401
            from bp2sw.sw_remote import RemoteSWClient, RemoteSWModelingServer, run_sw_server_cli  # noqa: F401
            from bp2sw.updater import check_for_updates  # noqa: F401
            import mfg_quote  # noqa: F401
            from mfg_quote.gui.main_window import MainWindow as QuoteMainWindow  # noqa: F401

            ico = _resource_path("assets/app_icon.ico")
            if not ico.exists():
                raise FileNotFoundError(f"Missing required icon resource: {ico}")

            svg_body = ICONS["cube"].format(color="#3b82f6")
            svg_xml = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
                'fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
                f"{svg_body}</svg>"
            )
            renderer = QSvgRenderer(QByteArray(svg_xml.encode("utf-8")))
            if not renderer.isValid():
                raise RuntimeError("QSvgRenderer failed to parse built-in SVG icon.")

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

    import tempfile
    import traceback

    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication, QMessageBox

    from bp2sw.config import AppConfig
    from bp2sw.gui.multi_project_window import MultiProjectShellWindow
    from bp2sw.gui.styles import get_theme_qss

    def _global_excepthook(exc_type, exc_value, exc_tb):
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        log_path = Path(tempfile.gettempdir()) / "bp2sw_crash.log"
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n=== Unhandled Exception ({APP_VERSION}) ===\n{tb_text}\n")
        except OSError:
            pass
        if QApplication.instance() is not None:
            try:
                QMessageBox.critical(
                    None,
                    "程序发生未捕获异常",
                    f"{exc_type.__name__}: {exc_value}\n\n详细信息已写入：\n{log_path}",
                )
            except Exception:
                pass
        else:
            _safe_print(tb_text)

    sys.excepthook = _global_excepthook

    cfg = AppConfig.load()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    ico = _resource_path("assets/app_icon.ico")
    if ico.exists():
        app.setWindowIcon(QIcon(str(ico)))
    app.setStyleSheet(get_theme_qss(cfg.theme))

    instance_lock, holder_pid = acquire_single_instance_lock()
    if instance_lock is None:
        pid_hint = f"（当前实例 PID={holder_pid}）" if holder_pid is not None else ""
        QMessageBox.warning(
            None,
            APP_NAME,
            f"检测到「蓝图转 SolidWorks 智能工作台」已在运行{pid_hint}。\n\n"
            "同时开启两个工作台窗口会争用同一 SolidWorks 会话，导致 RPC 异常或文件锁冲突。\n"
            "请先关闭已有窗口后再重新启动。",
        )
        return 0

    try:
        win = MultiProjectShellWindow()
        win.show()
        return app.exec()
    finally:
        instance_lock.unlock()


if __name__ == "__main__":
    sys.exit(main())
