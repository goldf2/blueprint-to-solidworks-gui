"""Standalone zero-Qt SolidWorks modeling server wrappers and CLI entrypoint."""

from __future__ import annotations

from typing import List

from bp2sw.sw_remote import (
    SERVER_PROTOCOL_VERSION,
    RemoteSWClient,
    RemoteSWModelingServer,
    run_sw_server_cli,
)

from .relay_worker import (
    DEFAULT_RELAY_URL,
    DEFAULT_SW_SERVER_RELAY_CONFIG_PATH,
    CloudRelayClient,
    HttpRelayTransport,
    OutboundRelayWorker,
    load_relay_session,
    save_relay_session_atomic,
)

__all__ = [
    "CloudRelayClient",
    "DEFAULT_RELAY_URL",
    "DEFAULT_SW_SERVER_RELAY_CONFIG_PATH",
    "HttpRelayTransport",
    "OutboundRelayWorker",
    "SERVER_PROTOCOL_VERSION",
    "RemoteSWClient",
    "RemoteSWModelingServer",
    "load_relay_session",
    "run_standalone_server_cli",
    "run_sw_server_cli",
    "save_relay_session_atomic",
]


def run_standalone_server_cli(argv: List[str]) -> int:
    """Delegate directly to bp2sw.sw_remote.run_sw_server_cli with zero logic duplication."""
    return run_sw_server_cli(argv)
