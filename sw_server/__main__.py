"""CLI module entrypoint: python -m sw_server --host 0.0.0.0 --port 8765 --headless --parallel 1."""

from __future__ import annotations

import os
import sys

from sw_server.server import run_standalone_server_cli


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main() -> int:
    _configure_utf8_stdio()
    os.environ.setdefault("PYTHONUTF8", "1")
    return run_standalone_server_cli(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
