"""CLI module entrypoint: python -m sw_server --host 0.0.0.0 --port 8765 --headless --parallel 1."""

from __future__ import annotations

import os
import sys

from .server import run_standalone_server_cli


def main() -> int:
    os.environ.setdefault("PYTHONUTF8", "1")
    return run_standalone_server_cli(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
