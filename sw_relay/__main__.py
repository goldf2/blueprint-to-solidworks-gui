"""CLI entrypoint: python -m sw_relay."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading

from . import RELAY_VERSION
from .config import load_config_from_env
from .server import RelayHTTPServer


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
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = load_config_from_env()
    server = RelayHTTPServer(cfg)
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (OSError, ValueError):
            pass

    host, port = server.start_in_background()
    sys.stdout.write(
        f"SW Cloud Relay v{RELAY_VERSION} listening on http://{host}:{port} "
        f"(public_origin={cfg.public_origin}, casdoor_configured={cfg.casdoor_configured})\n"
    )
    sys.stdout.flush()

    try:
        while not stop_event.wait(0.5):
            continue
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write("Stopping SW Cloud Relay...\n")
        sys.stdout.flush()
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
