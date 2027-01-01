"""Standalone zero-Qt SolidWorks modeling server wrappers and CLI entrypoint."""

from __future__ import annotations

from typing import List

from bp2sw.sw_remote import (
    SERVER_PROTOCOL_VERSION,
    RemoteSWClient,
    RemoteSWModelingServer,
    run_sw_server_cli,
)

__all__ = [
    "SERVER_PROTOCOL_VERSION",
    "RemoteSWClient",
    "RemoteSWModelingServer",
    "run_standalone_server_cli",
    "run_sw_server_cli",
]


def run_standalone_server_cli(argv: List[str]) -> int:
    """Delegate directly to bp2sw.sw_remote.run_sw_server_cli with zero logic duplication."""
    return run_sw_server_cli(argv)
