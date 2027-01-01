"""Standalone entry point for MfgQuote Studio (zero bp2sw / SolidWorks dependency)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import traceback
from typing import TYPE_CHECKING, Optional, Sequence, Tuple

import mfg_quote

if TYPE_CHECKING:
    from PySide6.QtCore import QLockFile

WINDOW_TITLE = "制造工艺与核价报价工作台 (MfgQuote Studio)"
DEFAULT_LOCK_FILENAME = ".mfg_quote_studio.lock"


def _safe_write_line(text: str, *, stream=None) -> None:
    target = sys.stdout if stream is None else stream
    if target is None:
        return
    try:
        target.write(text + "\n")
        target.flush()
    except Exception:
        try:
            target.write(text.encode("ascii", errors="replace").decode("ascii") + "\n")
            target.flush()
        except Exception:
            pass


def acquire_single_instance_lock(
    lock_path: Optional[Path] = None,
) -> Tuple[Optional[QLockFile], Optional[int]]:
    """Acquire an OS-backed single-instance lock file for the standalone quoting GUI."""
    from PySide6.QtCore import QLockFile

    target = Path(lock_path) if lock_path is not None else (Path.home() / DEFAULT_LOCK_FILENAME)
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


def _run_smoke_check(out_file: str) -> int:
    out_path = Path(out_file)
    try:
        import matplotlib  # noqa: F401
        import openpyxl  # noqa: F401
        import pydantic  # noqa: F401
        import pymupdf  # noqa: F401
        import PySide6  # noqa: F401
        import shiboken6  # noqa: F401
        from mfg_quote.gui.main_window import MainWindow  # noqa: F401
        from mfg_quote.ingestor import load_parts_from_sidecar_dir  # noqa: F401

        paths = mfg_quote.resolve_runtime_paths()
        rates_cfg = paths.config_dir / "shop_rates.json"
        rates_res = paths.resource_root / "config" / "shop_rates.json"
        has_rates = rates_cfg.is_file() or (paths.is_frozen and rates_res.is_file())
        if not has_rates:
            raise FileNotFoundError(
                f"Missing shop_rates.json (checked {rates_cfg}"
                + (f" and {rates_res}" if paths.is_frozen else "")
                + ")"
            )

        forbidden_loaded = [m for m in ("bp2sw", "sw_server") if m in sys.modules]
        if forbidden_loaded:
            raise AssertionError(
                f"Standalone mfg_quote must not import {forbidden_loaded}"
            )

        msg = f"QUOTE_SMOKE_OK v{mfg_quote.__version__}"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(msg + "\n", encoding="utf-8")
        _safe_write_line(msg)
        return 0
    except Exception:
        err_text = "QUOTE_SMOKE_ERROR:\n" + traceback.format_exc()
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(err_text, encoding="utf-8")
        except OSError:
            pass
        _safe_write_line(err_text, stream=sys.stderr)
        return 1


def _resolve_app_icon_path() -> Optional[Path]:
    """Return the first existing MfgQuote Studio icon candidate, or None."""
    for rel_path in (
        "assets/icons/quote_studio/quote_studio.png",
        "assets/icons/quote_studio/quote_studio.ico",
        "assets/app_icon.ico",
    ):
        try:
            candidate = mfg_quote.resource_path(rel_path)
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    return None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mfg_quote",
        description="Standalone process planning, cost quoting, and scheduling workbench.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="store_true",
        help="Print version and exit.",
    )
    parser.add_argument(
        "--smoke-check",
        metavar="OUT_FILE",
        default=None,
        help="Verify standalone imports, runtime config, and zero bp2sw/sw_server imports.",
    )
    parser.add_argument(
        "--open-sidecar-dir",
        metavar="DIR",
        default=None,
        help="Open a directory containing *.bp2sw.json companion sidecars on launch.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    os.environ.setdefault("PYTHONUTF8", "1")
    args = _build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))

    if args.version:
        _safe_write_line(f"MfgQuoteStudio v{mfg_quote.__version__}")
        return 0

    if args.smoke_check is not None:
        return _run_smoke_check(args.smoke_check)

    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication, QMessageBox
    from mfg_quote.gui.main_window import MainWindow

    lock, holder_pid = acquire_single_instance_lock()
    app = QApplication(sys.argv)
    app.setApplicationName("MfgQuoteStudio")
    app.setApplicationVersion(mfg_quote.__version__)

    if lock is None:
        detail = f"（进程 PID: {holder_pid}）" if holder_pid else ""
        QMessageBox.information(
            None,
            WINDOW_TITLE,
            f"检测到 MfgQuote Studio 正在运行中{detail}，请直接切换到已有窗口。",
        )
        return 0

    try:
        icon_path = _resolve_app_icon_path()
        if icon_path is not None:
            app.setWindowIcon(QIcon(str(icon_path)))

        sidecar_dir = Path(args.open_sidecar_dir) if args.open_sidecar_dir else None
        win = MainWindow(embedded=False, auto_load_default=(sidecar_dir is None))
        win.setWindowTitle(WINDOW_TITLE)
        win.show()

        if sidecar_dir is not None:
            try:
                win.open_sidecar_folder(sidecar_dir)
            except Exception as exc:
                win.append_log(f"[启动导入伴生图纸目录失败] {exc}")
                QMessageBox.warning(
                    win,
                    "导入伴生图纸目录失败",
                    f"无法从目录载入伴生数据：\n{sidecar_dir}\n\n{exc}",
                )

        return app.exec()
    finally:
        try:
            lock.unlock()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
