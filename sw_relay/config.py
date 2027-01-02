"""Environment configuration for the Casdoor-backed cloud relay server."""

from __future__ import annotations

import os
import urllib.parse
from dataclasses import dataclass, field
from typing import Mapping, Optional

from . import DEFAULT_RELAY_URL
from .updates import (
    DEFAULT_GITHUB_REPO,
    DEFAULT_UPDATE_CACHE_TTL_SEC,
    GITHUB_REPO_RE,
    MAX_UPDATE_CACHE_TTL_SEC,
    MIN_UPDATE_CACHE_TTL_SEC,
)


def _validate_http_origin(raw: str, field_name: str) -> str:
    cleaned = str(raw or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise ValueError(f"{field_name} contains invalid whitespace or control characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{field_name} contains illegal control characters")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{field_name} must be a valid http:// or https:// URL")
    _ = parsed.port
    return cleaned


def _clamp_int(raw: Optional[str], default: int, lo: int, hi: int) -> int:
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"Expected integer configuration value, got {raw!r}") from exc
    return max(lo, min(hi, val))


def _parse_strict_bool(raw: Optional[str], default: bool = False) -> bool:
    if raw is None:
        return default
    cleaned = str(raw).strip().lower()
    if cleaned in ("1", "true", "yes"):
        return True
    if cleaned in ("0", "false", "no", ""):
        return False
    return default


@dataclass
class RelayServerConfig:
    """Validated runtime settings for RelayHTTPServer."""

    host: str = "0.0.0.0"
    port: int = 8788
    public_origin: str = DEFAULT_RELAY_URL
    data_dir: str = "/data"
    casdoor_endpoint: str = "https://casdoor.xiangshu.me"
    casdoor_org: str = "oaktechz-saas"
    casdoor_app: str = "sw-studio"
    casdoor_client_id: str = ""
    casdoor_client_secret: str = field(default="", repr=False)
    token_ttl_days: int = 30
    node_offline_sec: int = 45
    job_ttl_sec: int = 1800
    poll_timeout_sec: int = 20
    allow_dev_login: bool = False
    github_repo: str = DEFAULT_GITHUB_REPO
    github_token: str = field(default="", repr=False)
    update_cache_ttl_sec: int = DEFAULT_UPDATE_CACHE_TTL_SEC

    def __post_init__(self) -> None:
        self.host = str(self.host or "0.0.0.0").strip()
        self.port = max(0, min(65535, int(self.port)))
        self.public_origin = _validate_http_origin(self.public_origin, "RELAY_PUBLIC_ORIGIN")
        self.data_dir = str(self.data_dir or "/data").strip()
        if not self.data_dir:
            raise ValueError("RELAY_DATA_DIR cannot be empty")
        self.casdoor_endpoint = _validate_http_origin(self.casdoor_endpoint, "CASDOOR_ENDPOINT")
        self.casdoor_org = str(self.casdoor_org or "").strip()
        self.casdoor_app = str(self.casdoor_app or "").strip()
        self.casdoor_client_id = str(self.casdoor_client_id or "").strip()
        self.casdoor_client_secret = str(self.casdoor_client_secret or "").strip()
        self.token_ttl_days = max(1, min(365, int(self.token_ttl_days)))
        self.node_offline_sec = max(10, min(300, int(self.node_offline_sec)))
        self.job_ttl_sec = max(60, min(86400, int(self.job_ttl_sec)))
        self.poll_timeout_sec = max(1, min(25, int(self.poll_timeout_sec)))
        self.allow_dev_login = bool(self.allow_dev_login)
        self.github_repo = str(self.github_repo or DEFAULT_GITHUB_REPO).strip()
        if not GITHUB_REPO_RE.fullmatch(self.github_repo):
            raise ValueError(f"RELAY_GITHUB_REPO must match owner/repo, got {self.github_repo!r}")
        self.github_token = str(self.github_token or "").strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in self.github_token):
            raise ValueError("RELAY_GITHUB_TOKEN contains illegal control characters")
        self.update_cache_ttl_sec = max(
            MIN_UPDATE_CACHE_TTL_SEC,
            min(MAX_UPDATE_CACHE_TTL_SEC, int(self.update_cache_ttl_sec)),
        )

    @property
    def casdoor_configured(self) -> bool:
        """True when endpoint, client ID, and client secret are all populated."""
        return bool(
            self.casdoor_endpoint
            and self.casdoor_client_id
            and self.casdoor_client_secret
        )


def load_config_from_env(environ: Optional[Mapping[str, str]] = None) -> RelayServerConfig:
    """Load and validate RelayServerConfig from environment variables."""
    env = os.environ if environ is None else environ
    return RelayServerConfig(
        host=env.get("RELAY_HOST", "0.0.0.0"),
        port=_clamp_int(env.get("RELAY_PORT"), 8788, 1, 65535),
        public_origin=env.get("RELAY_PUBLIC_ORIGIN", DEFAULT_RELAY_URL),
        data_dir=env.get("RELAY_DATA_DIR", "/data"),
        casdoor_endpoint=env.get("CASDOOR_ENDPOINT", "https://casdoor.xiangshu.me"),
        casdoor_org=env.get("CASDOOR_ORG", "oaktechz-saas"),
        casdoor_app=env.get("CASDOOR_APP", "sw-studio"),
        casdoor_client_id=env.get("CASDOOR_CLIENT_ID", ""),
        casdoor_client_secret=env.get("CASDOOR_CLIENT_SECRET", ""),
        token_ttl_days=_clamp_int(env.get("RELAY_TOKEN_TTL_DAYS"), 30, 1, 365),
        node_offline_sec=_clamp_int(env.get("RELAY_NODE_OFFLINE_SEC"), 45, 10, 300),
        job_ttl_sec=_clamp_int(env.get("RELAY_JOB_TTL_SEC"), 1800, 60, 86400),
        poll_timeout_sec=_clamp_int(env.get("RELAY_POLL_TIMEOUT_SEC"), 20, 1, 25),
        allow_dev_login=_parse_strict_bool(env.get("RELAY_ALLOW_DEV_LOGIN"), default=False),
        github_repo=env.get("RELAY_GITHUB_REPO", DEFAULT_GITHUB_REPO),
        github_token=env.get("RELAY_GITHUB_TOKEN", ""),
        update_cache_ttl_sec=_clamp_int(
            env.get("RELAY_UPDATE_CACHE_TTL_SEC"),
            DEFAULT_UPDATE_CACHE_TTL_SEC,
            MIN_UPDATE_CACHE_TTL_SEC,
            MAX_UPDATE_CACHE_TTL_SEC,
        ),
    )
