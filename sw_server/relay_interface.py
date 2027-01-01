"""Outbound cloud-relay transport seam for future NAT-traversal deployment."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional


class AbstractRelayTransport(ABC):
    """Minimal transport interface reserving outbound cloud-relay integration."""

    @abstractmethod
    def connect(self) -> None:
        """Establish an outbound connection to the relay endpoint."""

    @abstractmethod
    def poll_next_job(self, timeout_sec: float = 15.0) -> Optional[Dict[str, Any]]:
        """Block up to timeout_sec waiting for the next queued modeling job payload."""

    @abstractmethod
    def report_progress(self, job_id: str, logs: List[str], status: str = "running") -> None:
        """Push incremental progress logs and state for an active job."""

    @abstractmethod
    def upload_result(
        self,
        job_id: str,
        result: Dict[str, Any],
        artifacts_zip: Optional[bytes] = None,
    ) -> None:
        """Upload final job metadata and optional artifacts.zip bundle."""

    @abstractmethod
    def close(self) -> None:
        """Close the relay transport and release underlying resources."""
