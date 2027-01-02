"""Cross-platform OS helpers for Windows, macOS, and Linux."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def is_windows() -> bool:
    """Return True when running on Windows."""
    return sys.platform == "win32"


def is_macos() -> bool:
    """Return True when running on macOS."""
    return sys.platform == "darwin"


def open_path_in_os(path: Path | str) -> None:
    """Open a file or directory using the OS default application."""
    if isinstance(path, str) and not path.strip():
        raise ValueError("Path must not be empty or whitespace.")
    raw = str(path)
    if not raw or "\x00" in raw:
        raise ValueError("Path must not be empty or contain NUL characters.")
    target = Path(path)
    if "\x00" in str(target):
        raise ValueError("Path must not contain NUL characters.")

    if sys.platform == "win32":
        os.startfile(str(target))
    elif sys.platform == "darwin":
        subprocess.Popen(
            ["open", str(target)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        subprocess.Popen(
            ["xdg-open", str(target)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def default_sw_execution_mode(remote_url: str = "") -> str:
    """Return the default SolidWorks execution mode for the current OS."""
    if sys.platform == "win32":
        return "local"
    return "remote" if (remote_url or "").strip() else "disabled"
