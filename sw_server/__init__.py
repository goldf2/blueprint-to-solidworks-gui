"""Decoupled standalone zero-Qt SolidWorks modeling server package."""

from __future__ import annotations

from .relay_interface import AbstractRelayTransport
from .server import (
    SERVER_PROTOCOL_VERSION,
    RemoteSWClient,
    RemoteSWModelingServer,
    run_sw_server_cli,
)

__all__ = [
    "AbstractRelayTransport",
    "RemoteSWClient",
    "RemoteSWModelingServer",
    "SERVER_PROTOCOL_VERSION",
    "run_sw_server_cli",
]
