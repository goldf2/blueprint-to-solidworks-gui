"""Standalone dual-source auto-updater for MfgQuote Studio (Con01 relay + GitHub Releases).

This module is strictly self-contained (Python stdlib + mfg_quote.__version__ only)
with zero Qt, bp2sw, sw_server, or sw_relay dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import platform as _platform_mod
import posixpath
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from mfg_quote import __version__

logger = logging.getLogger(__name__)

DEFAULT_UPDATE_RELAY_URL = "https://sw.oaktechz.com"
GITHUB_REPO = "goldf2/blueprint-to-solidworks-gui"
GITHUB_RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=20"
GITHUB_RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases"
QUOTE_TAG_PREFIX = "quote-studio-v"
VALID_UPDATE_SOURCES: tuple[str, ...] = ("auto", "relay", "github")
MAX_UPDATE_ASSET_BYTES = 512 * 1024 * 1024
MAX_SHA256_BYTES = 64 * 1024
MAX_SYMLINK_TARGET_BYTES = 4096
DOWNLOAD_CHUNK_BYTES = 256 * 1024
DEFAULT_HTTP_TIMEOUT_S = 10.0
DEFAULT_DOWNLOAD_TIMEOUT_S = 120.0
MACOS_UPDATE_LOG_PATH = "/tmp/mfg_quote_auto_update.log"
UPDATE_USER_AGENT = f"MfgQuoteStudio-Updater/{__version__}"

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_BSD_SHA256_RE = re.compile(
    r"^SHA256\s*\((?P<name>.+)\)\s*=\s*(?P<digest>[0-9a-fA-F]{64})\s*$",
    re.IGNORECASE,
)
_STD_SHA256_RE = re.compile(
    r"^(?P<digest>[0-9a-fA-F]{64})(?:\s+\*?(?P<name>.+))?\s*$"
)
_SEMVER_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_DEFAULT_SEED_CONFIG_FILES: tuple[str, ...] = (
    "equipment_catalog.json",
    "material_catalog.json",
    "operation_presets.json",
    "shop_rates.json",
    "treatment_catalog.json",
)


class UpdateError(RuntimeError):
    """Base error for auto-update operations."""


class UpdateVerificationError(UpdateError):
    """Raised when SHA-256 or archive safety verification fails (fail closed)."""


class UpdateCancelledError(UpdateError):
    """Raised when a download or verification is cancelled by the user."""


@dataclass(frozen=True)
class QuoteUpdateInfo:
    """Normalized metadata describing a downloadable MfgQuote Studio release."""

    version: str
    tag_name: str
    name: str
    published_at: str
    is_prerelease: bool
    release_notes: str
    html_url: str
    asset_name: str
    asset_size: int
    sha256: str
    download_url: str
    github_download_url: str
    sha256_url: str
    source_used: str
    platform: str


def is_frozen_quote_app() -> bool:
    """Return True when running inside a PyInstaller-frozen MfgQuote Studio bundle."""
    return bool(getattr(sys, "frozen", False))


def detect_quote_platform() -> str:
    """Detect the release asset platform slug ('macos-arm64' or 'win64')."""
    if sys.platform == "darwin":
        machine = (_platform_mod.machine() or "").strip().lower()
        if machine in ("arm64", "aarch64"):
            return "macos-arm64"
        return f"macos-{machine or 'unknown'}"
    if sys.platform in ("win32", "cygwin"):
        return "win64"
    machine = (_platform_mod.machine() or "").strip().lower()
    return f"{sys.platform}-{machine or 'unknown'}"


def strip_version_prefix(raw: str) -> str:
    """Strip quote-studio / v prefixes from a release tag or version string."""
    s = str(raw or "").strip()
    lower = s.lower()
    if lower.startswith("quote-studio-v"):
        return s[len("quote-studio-v"):].strip()
    if lower.startswith("quote-studio-"):
        return s[len("quote-studio-"):].strip()
    if lower.startswith("v") and len(s) > 1 and s[1].isdigit():
        return s[1:].strip()
    return s


def parse_semver(
    raw: str,
) -> Optional[Tuple[int, int, int, Tuple[str, ...]]]:
    """Parse a SemVer 2.0 version (or quote-studio-v* tag) into core tuple + prerelease ids."""
    cleaned = strip_version_prefix(raw)
    if not cleaned:
        return None
    m = _SEMVER_RE.match(cleaned)
    if not m:
        return None
    major = int(m.group("major"))
    minor = int(m.group("minor"))
    patch = int(m.group("patch"))
    pre_raw = m.group("pre")
    pre_ids: Tuple[str, ...] = tuple(pre_raw.split(".")) if pre_raw else ()
    return (major, minor, patch, pre_ids)


def normalize_version(raw: str) -> str:
    """Return canonical SemVer string without tag prefix (or stripped input if unparseable)."""
    parsed = parse_semver(raw)
    if parsed is None:
        return strip_version_prefix(raw)
    major, minor, patch, pre_ids = parsed
    base = f"{major}.{minor}.{patch}"
    return f"{base}-{'.'.join(pre_ids)}" if pre_ids else base


def compare_versions(version_a: str, version_b: str) -> int:
    """Compare two SemVer 2.0 versions (-1 if a < b, 0 if equal, +1 if a > b)."""
    pa = parse_semver(version_a)
    pb = parse_semver(version_b)
    if pa is None or pb is None:
        raise ValueError(f"Invalid SemVer comparison: {version_a!r} vs {version_b!r}")
    core_a, pre_a = pa[:3], pa[3]
    core_b, pre_b = pb[:3], pb[3]
    if core_a != core_b:
        return -1 if core_a < core_b else 1
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1
    for id_a, id_b in zip(pre_a, pre_b):
        if id_a == id_b:
            continue
        num_a = id_a.isdigit()
        num_b = id_b.isdigit()
        if num_a and num_b:
            return -1 if int(id_a) < int(id_b) else 1
        if num_a != num_b:
            return -1 if num_a else 1
        return -1 if id_a < id_b else 1
    if len(pre_a) == len(pre_b):
        return 0
    return -1 if len(pre_a) < len(pre_b) else 1


def is_newer_version(remote_version: str, current_version: str) -> bool:
    """Return True if remote_version is strictly newer than current_version per SemVer 2.0."""
    if parse_semver(remote_version) is None or parse_semver(current_version) is None:
        return False
    return compare_versions(remote_version, current_version) > 0


def _validate_http_url(url: str, *, allow_empty: bool = False) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError("URL must not be empty.")
    if any(ch in cleaned for ch in ("\r", "\n", "\t", "\x00", " ")):
        raise ValueError(f"URL contains unsafe whitespace or control characters: {url!r}")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported or invalid URL scheme (expected http/https): {url!r}")
    return cleaned


def normalize_relay_url(raw: str) -> str:
    """Normalize and validate the Con01 relay base URL, defaulting when blank."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return DEFAULT_UPDATE_RELAY_URL
    validated = _validate_http_url(cleaned)
    return validated.rstrip("/")


def _safe_basename(name: str) -> str:
    cleaned = str(name or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise UpdateVerificationError(f"Invalid empty or NUL asset name: {name!r}")
    if cleaned in (".", ".."):
        raise UpdateVerificationError(f"Unsafe asset name: {name!r}")
    if "/" in cleaned or "\\" in cleaned:
        raise UpdateVerificationError(f"Asset name must be a basename without separators: {name!r}")
    if _WINDOWS_DRIVE_RE.match(cleaned):
        raise UpdateVerificationError(f"Asset name must not include a drive prefix: {name!r}")
    if cleaned.endswith((".", " ")):
        raise UpdateVerificationError(f"Asset name ends with unsafe character: {name!r}")
    return cleaned


def _build_opener(http_proxy: str = "") -> urllib.request.OpenerDirector:
    proxy = str(http_proxy or "").strip()
    handlers: List[urllib.request.BaseHandler] = []
    if proxy:
        validated = _validate_http_url(proxy)
        handlers.append(urllib.request.ProxyHandler({"http": validated, "https": validated}))
    return urllib.request.build_opener(*handlers)


def _http_get_bytes(
    url: str,
    *,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
    http_proxy: str = "",
    max_bytes: int = 8 * 1024 * 1024,
    accept: str = "application/json",
) -> bytes:
    validated_url = _validate_http_url(url)
    req = urllib.request.Request(
        validated_url,
        headers={
            "User-Agent": UPDATE_USER_AGENT,
            "Accept": accept,
        },
        method="GET",
    )
    opener = _build_opener(http_proxy)
    with opener.open(req, timeout=max(1.0, float(timeout_s))) as resp:
        raw_len = resp.headers.get("Content-Length")
        if raw_len is not None:
            try:
                content_len = int(raw_len.strip())
            except ValueError:
                content_len = -1
            if content_len > max_bytes:
                raise UpdateError(
                    f"Response exceeds maximum allowed size ({content_len} > {max_bytes} bytes)."
                )
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = resp.read(min(64 * 1024, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise UpdateError(f"Response exceeds maximum allowed size ({max_bytes} bytes).")
            chunks.append(chunk)
        return b"".join(chunks)


def _asset_matches_platform(asset_name: str, plat: str) -> bool:
    low = asset_name.lower()
    suffix = f"-{plat.lower()}.zip"
    return low.startswith("mfgquotestudio-") and low.endswith(suffix)


def _find_sha256_asset(assets: List[Dict[str, Any]], zip_asset_name: str) -> Optional[Dict[str, Any]]:
    target_exact = f"{zip_asset_name}.sha256".lower()
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        aname = str(asset.get("name") or "").strip().lower()
        if aname == target_exact:
            return asset
    stem = zip_asset_name[:-4].lower() if zip_asset_name.lower().endswith(".zip") else zip_asset_name.lower()
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        aname = str(asset.get("name") or "").strip().lower()
        if aname.endswith(".sha256") and stem in aname:
            return asset
    return None


def _parse_github_release(
    rel: Dict[str, Any],
    *,
    plat: str,
    include_prereleases: bool,
) -> Optional[QuoteUpdateInfo]:
    if not isinstance(rel, dict):
        return None
    if bool(rel.get("draft", False)):
        return None
    tag_name = str(rel.get("tag_name") or "").strip()
    if not tag_name.startswith(QUOTE_TAG_PREFIX):
        return None
    parsed = parse_semver(tag_name)
    if parsed is None:
        return None
    is_pre = bool(rel.get("prerelease", False)) or bool(parsed[3])
    if is_pre and not include_prereleases:
        return None

    assets_raw = rel.get("assets")
    if not isinstance(assets_raw, list):
        return None
    assets = [a for a in assets_raw if isinstance(a, dict)]

    zip_asset: Optional[Dict[str, Any]] = None
    for asset in assets:
        aname = str(asset.get("name") or "").strip()
        if _asset_matches_platform(aname, plat):
            zip_asset = asset
            break
    if zip_asset is None:
        return None

    asset_name = _safe_basename(str(zip_asset.get("name") or ""))
    dl_url = _validate_http_url(str(zip_asset.get("browser_download_url") or ""))
    raw_size = zip_asset.get("size", 0)
    asset_size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else 0

    sha_asset = _find_sha256_asset(assets, asset_name)
    sha256_url = ""
    if sha_asset is not None:
        sha256_url = _validate_http_url(str(sha_asset.get("browser_download_url") or ""), allow_empty=True)

    sha256_inline = ""
    digest_field = zip_asset.get("digest")
    if isinstance(digest_field, str) and digest_field.strip():
        cand = digest_field.strip()
        if cand.lower().startswith("sha256:"):
            cand = cand[7:].strip()
        if _SHA256_HEX_RE.match(cand):
            sha256_inline = cand.lower()

    html_url = _validate_http_url(
        str(rel.get("html_url") or GITHUB_RELEASES_URL),
        allow_empty=True,
    ) or GITHUB_RELEASES_URL

    return QuoteUpdateInfo(
        version=normalize_version(tag_name),
        tag_name=tag_name,
        name=str(rel.get("name") or tag_name).strip(),
        published_at=str(rel.get("published_at") or "").strip(),
        is_prerelease=is_pre,
        release_notes=str(rel.get("body") or ""),
        html_url=html_url,
        asset_name=asset_name,
        asset_size=asset_size,
        sha256=sha256_inline,
        download_url=dl_url,
        github_download_url=dl_url,
        sha256_url=sha256_url,
        source_used="github",
        platform=plat,
    )


def _resolve_maybe_relative_url(raw: str, base_url: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("/"):
        parsed = urllib.parse.urlsplit(base_url)
        return _validate_http_url(f"{parsed.scheme}://{parsed.netloc}{cleaned}")
    return _validate_http_url(cleaned)


def _parse_relay_payload(
    data: Any,
    *,
    relay_base: str,
    plat: str,
    include_prereleases: bool,
) -> Optional[QuoteUpdateInfo]:
    if not isinstance(data, dict):
        raise UpdateError("Relay returned non-object JSON payload.")
    if data.get("ok") is False:
        raise UpdateError(str(data.get("message") or data.get("error") or "Relay returned ok=false."))

    if "latest" in data:
        item = data.get("latest")
    elif "release" in data:
        item = data.get("release")
    elif "update" in data:
        item = data.get("update")
    elif data.get("tag_name") or data.get("version"):
        item = data
    else:
        item = None

    if item is None:
        return None
    if not isinstance(item, dict):
        raise UpdateError("Relay 'latest' field must be an object or null.")

    tag_name = str(item.get("tag_name") or "").strip()
    version_raw = str(item.get("version") or tag_name).strip()
    if not version_raw:
        raise UpdateError("Relay release object missing version/tag_name.")
    parsed = parse_semver(version_raw)
    if parsed is None:
        raise UpdateError(f"Relay returned invalid SemVer version: {version_raw!r}")
    version = normalize_version(version_raw)
    if not tag_name:
        tag_name = f"{QUOTE_TAG_PREFIX}{version}"

    is_pre = bool(item.get("is_prerelease", item.get("prerelease", False))) or bool(parsed[3])
    if is_pre and not include_prereleases:
        return None

    raw_asset_name = str(item.get("asset_name") or "").strip()
    raw_dl = str(item.get("download_url") or item.get("relay_download_url") or "").strip()
    raw_gh_dl = str(item.get("github_download_url") or "").strip()
    raw_sha_url = str(item.get("sha256_url") or "").strip()
    raw_sha = str(item.get("sha256") or "").strip()

    dl_url = _resolve_maybe_relative_url(raw_dl, relay_base)
    gh_dl_url = _resolve_maybe_relative_url(raw_gh_dl, relay_base) if raw_gh_dl else ""
    sha256_url = _resolve_maybe_relative_url(raw_sha_url, relay_base) if raw_sha_url else ""

    if not dl_url:
        if gh_dl_url:
            dl_url = gh_dl_url
        else:
            raise UpdateError("Relay release object missing download_url.")

    if not raw_asset_name:
        url_path = urllib.parse.urlsplit(dl_url).path
        raw_asset_name = posixpath.basename(url_path)
    asset_name = _safe_basename(raw_asset_name)

    if raw_sha:
        if raw_sha.lower().startswith("sha256:"):
            raw_sha = raw_sha[7:].strip()
        if not _SHA256_HEX_RE.match(raw_sha):
            raise UpdateError(f"Relay returned malformed sha256 value: {raw_sha!r}")
        raw_sha = raw_sha.lower()

    raw_size = item.get("asset_size", item.get("size", 0))
    asset_size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else 0

    html_url = _resolve_maybe_relative_url(
        str(item.get("html_url") or GITHUB_RELEASES_URL),
        relay_base,
    ) or GITHUB_RELEASES_URL

    return QuoteUpdateInfo(
        version=version,
        tag_name=tag_name,
        name=str(item.get("name") or tag_name).strip(),
        published_at=str(item.get("published_at") or "").strip(),
        is_prerelease=is_pre,
        release_notes=str(item.get("release_notes") or item.get("body") or ""),
        html_url=html_url,
        asset_name=asset_name,
        asset_size=asset_size,
        sha256=raw_sha,
        download_url=dl_url,
        github_download_url=gh_dl_url,
        sha256_url=sha256_url,
        source_used="relay",
        platform=str(item.get("platform") or plat).strip() or plat,
    )


def _fetch_latest_from_relay(
    *,
    relay_url: str,
    plat: str,
    include_prereleases: bool,
    timeout_s: float,
    http_proxy: str,
) -> Optional[QuoteUpdateInfo]:
    base = normalize_relay_url(relay_url)
    query = urllib.parse.urlencode(
        {
            "app": "quote-studio",
            "platform": plat,
            "include_prerelease": "true" if include_prereleases else "false",
        }
    )
    endpoint = f"{base}/updates/v1/latest?{query}"
    raw = _http_get_bytes(endpoint, timeout_s=timeout_s, http_proxy=http_proxy)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError(f"Relay returned invalid JSON: {exc}") from exc
    return _parse_relay_payload(
        payload,
        relay_base=base,
        plat=plat,
        include_prereleases=include_prereleases,
    )


def _fetch_latest_from_github(
    *,
    plat: str,
    include_prereleases: bool,
    timeout_s: float,
    http_proxy: str,
    github_api_override: str = "",
) -> Optional[QuoteUpdateInfo]:
    api_url = _validate_http_url(github_api_override) if github_api_override.strip() else GITHUB_RELEASES_API
    raw = _http_get_bytes(
        api_url,
        timeout_s=timeout_s,
        http_proxy=http_proxy,
        accept="application/vnd.github+json",
    )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError(f"GitHub API returned invalid JSON: {exc}") from exc

    if isinstance(payload, dict):
        releases = [payload]
    elif isinstance(payload, list):
        releases = [r for r in payload if isinstance(r, dict)]
    else:
        raise UpdateError("GitHub Releases API returned unexpected JSON type.")

    best: Optional[QuoteUpdateInfo] = None
    for rel in releases:
        info = _parse_github_release(rel, plat=plat, include_prereleases=include_prereleases)
        if info is None:
            continue
        if best is None or compare_versions(info.version, best.version) > 0:
            best = info
    return best


def check_for_updates(
    current_version: str = __version__,
    *,
    source: str = "auto",
    relay_url: str = DEFAULT_UPDATE_RELAY_URL,
    include_prereleases: bool = False,
    platform: Optional[str] = None,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
    http_proxy: str = "",
    github_api_override: str = "",
) -> Dict[str, Any]:
    """Check Con01 relay and/or GitHub Releases for a newer MfgQuote Studio release."""
    cur_norm = normalize_version(current_version)
    src = str(source or "auto").strip().lower()
    if src not in VALID_UPDATE_SOURCES:
        return {
            "ok": False,
            "has_update": False,
            "current_version": cur_norm,
            "source_used": "",
            "fallback_used": False,
            "message": f"不支持的更新源：{source!r}",
            "latest": None,
        }

    plat = (platform or detect_quote_platform()).strip()
    latest: Optional[QuoteUpdateInfo] = None
    source_used = ""
    fallback_used = False
    relay_error = ""

    if src in ("auto", "relay"):
        try:
            latest = _fetch_latest_from_relay(
                relay_url=relay_url,
                plat=plat,
                include_prereleases=include_prereleases,
                timeout_s=timeout_s,
                http_proxy=http_proxy,
            )
            source_used = "relay"
        except Exception as exc:
            relay_error = f"{type(exc).__name__}: {exc}"
            logger.warning("Con01 relay update check failed (%s).", relay_error)
            if src == "relay":
                return {
                    "ok": False,
                    "has_update": False,
                    "current_version": cur_norm,
                    "source_used": "relay",
                    "fallback_used": False,
                    "message": f"Con01 更新源检查失败：{relay_error}",
                    "latest": None,
                }

    if src == "github" or (src == "auto" and not source_used):
        fallback_used = src == "auto" and bool(relay_error)
        try:
            latest = _fetch_latest_from_github(
                plat=plat,
                include_prereleases=include_prereleases,
                timeout_s=timeout_s,
                http_proxy=http_proxy,
                github_api_override=github_api_override,
            )
            source_used = "github"
        except Exception as exc:
            gh_err = f"{type(exc).__name__}: {exc}"
            logger.warning("GitHub Releases update check failed (%s).", gh_err)
            msg = (
                f"Con01 与 GitHub 更新源均检查失败（Con01: {relay_error}; GitHub: {gh_err}）"
                if fallback_used
                else f"GitHub Releases 检查失败：{gh_err}"
            )
            return {
                "ok": False,
                "has_update": False,
                "current_version": cur_norm,
                "source_used": "github",
                "fallback_used": fallback_used,
                "message": msg,
                "latest": None,
            }

    if latest is None:
        return {
            "ok": True,
            "has_update": False,
            "current_version": cur_norm,
            "source_used": source_used,
            "fallback_used": fallback_used,
            "message": f"当前平台 ({plat}) 暂无可用发布包。",
            "latest": None,
        }

    has_update = is_newer_version(latest.version, cur_norm)
    src_label = "Con01 加速源" if source_used == "relay" else "GitHub Releases"
    if fallback_used:
        src_label = f"{src_label}（Con01 失败后自动回退）"
    if has_update:
        msg = f"发现新版本 v{latest.version}（来源：{src_label}）"
    else:
        msg = f"当前已是最新版本 v{cur_norm}（来源：{src_label}）"

    return {
        "ok": True,
        "has_update": has_update,
        "current_version": cur_norm,
        "source_used": source_used,
        "fallback_used": fallback_used,
        "message": msg,
        "latest": latest,
    }


def parse_sha256_text(text: str, *, expected_filename: str = "") -> Optional[str]:
    """Parse a sha256sum / BSD SHA256 text file, matching expected_filename when present."""
    exp_base = os.path.basename(expected_filename).lower() if expected_filename else ""
    bare_matches: List[str] = []
    named_matches: List[Tuple[str, str]] = []

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_bsd = _BSD_SHA256_RE.match(line)
        if m_bsd:
            named_matches.append(
                (os.path.basename(m_bsd.group("name").strip()).lower(), m_bsd.group("digest").lower())
            )
            continue
        m_std = _STD_SHA256_RE.match(line)
        if m_std:
            digest = m_std.group("digest").lower()
            raw_name = (m_std.group("name") or "").strip()
            if raw_name:
                named_matches.append((os.path.basename(raw_name).lower(), digest))
            else:
                bare_matches.append(digest)

    if exp_base and named_matches:
        for fname, digest in named_matches:
            if fname == exp_base:
                return digest
        return None
    if len(named_matches) == 1 and not exp_base:
        return named_matches[0][1]
    if len(bare_matches) == 1 and not named_matches:
        return bare_matches[0]
    return None


def compute_file_sha256(
    path: Path,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> str:
    """Compute lowercase SHA-256 hex digest of a local file."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise UpdateCancelledError("SHA-256 校验已取消。")
            chunk = fh.read(DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _resolve_expected_sha256(
    info: QuoteUpdateInfo,
    *,
    timeout_s: float,
    http_proxy: str,
) -> str:
    inline = str(info.sha256 or "").strip()
    if inline:
        if inline.lower().startswith("sha256:"):
            inline = inline[7:].strip()
        if not _SHA256_HEX_RE.match(inline):
            raise UpdateVerificationError(f"发布元数据中的 SHA-256 格式无效：{inline!r}")
        return inline.lower()

    sha_url = str(info.sha256_url or "").strip()
    if not sha_url:
        raise UpdateVerificationError("缺少 SHA-256 校验值与 .sha256 校验文件地址（已拒绝安装）。")

    try:
        raw = _http_get_bytes(
            sha_url,
            timeout_s=min(timeout_s, 30.0),
            http_proxy=http_proxy,
            max_bytes=MAX_SHA256_BYTES,
            accept="text/plain, */*",
        )
        text = raw.decode("utf-8", errors="strict")
    except Exception as exc:
        raise UpdateVerificationError(f"无法获取 SHA-256 校验文件：{exc}") from exc

    parsed = parse_sha256_text(text, expected_filename=info.asset_name)
    if not parsed:
        raise UpdateVerificationError(
            f"SHA-256 校验文件内容无效或未匹配 {info.asset_name}（已拒绝安装）。"
        )
    return parsed


def _download_single_url_to_temp(
    url: str,
    dest_dir: Path,
    *,
    expected_size: int,
    progress_cb: Optional[Callable[[int, int, str], None]],
    cancel_event: Optional[threading.Event],
    http_proxy: str,
    timeout_s: float,
    source_label: str,
) -> Path:
    validated_url = _validate_http_url(url)
    if expected_size > MAX_UPDATE_ASSET_BYTES:
        raise UpdateVerificationError(
            f"更新包声明大小超过上限 ({expected_size} > {MAX_UPDATE_ASSET_BYTES} bytes)。"
        )

    dest_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mfg_quote_dl_", suffix=".part", dir=str(dest_dir))
    tmp_path = Path(tmp_name)
    os.close(fd)

    try:
        req = urllib.request.Request(
            validated_url,
            headers={"User-Agent": UPDATE_USER_AGENT},
            method="GET",
        )
        opener = _build_opener(http_proxy)
        with opener.open(req, timeout=max(5.0, float(timeout_s))) as resp:
            total = expected_size if expected_size > 0 else 0
            raw_len = resp.headers.get("Content-Length")
            if raw_len is not None:
                try:
                    header_len = int(raw_len.strip())
                except ValueError:
                    header_len = -1
                if header_len > MAX_UPDATE_ASSET_BYTES:
                    raise UpdateVerificationError(
                        f"更新包 Content-Length 超过上限 ({header_len} > {MAX_UPDATE_ASSET_BYTES} bytes)。"
                    )
                if header_len > 0:
                    total = header_len

            downloaded = 0
            with tmp_path.open("wb") as out_fh:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise UpdateCancelledError("下载已取消。")
                    chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_UPDATE_ASSET_BYTES:
                        raise UpdateVerificationError(
                            f"更新包实际大小超过上限 ({MAX_UPDATE_ASSET_BYTES} bytes)。"
                        )
                    out_fh.write(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total, f"正在从 {source_label} 下载更新包...")
                out_fh.flush()
                os.fsync(out_fh.fileno())
        return tmp_path
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def download_and_verify_update(
    info: QuoteUpdateInfo,
    dest_dir: Path,
    *,
    source: str = "auto",
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    http_proxy: str = "",
    timeout_s: float = DEFAULT_DOWNLOAD_TIMEOUT_S,
) -> Path:
    """Download update archive and enforce fail-closed SHA-256 verification before returning."""
    src = str(source or "auto").strip().lower()
    if src not in VALID_UPDATE_SOURCES:
        raise ValueError(f"Unsupported update source: {source!r}")

    safe_name = _safe_basename(info.asset_name)
    if info.asset_size > MAX_UPDATE_ASSET_BYTES:
        raise UpdateVerificationError(
            f"更新包大小超过上限 ({info.asset_size} > {MAX_UPDATE_ASSET_BYTES} bytes)。"
        )

    candidates: List[Tuple[str, str]] = []
    if src == "auto":
        if info.download_url:
            lbl = "Con01 加速源" if info.source_used == "relay" else "GitHub Releases"
            candidates.append((info.download_url, lbl))
        if info.github_download_url and info.github_download_url != info.download_url:
            candidates.append((info.github_download_url, "GitHub Releases"))
    elif src == "relay":
        if info.download_url:
            candidates.append((info.download_url, "Con01 加速源"))
    else:  # github
        if info.github_download_url:
            candidates.append((info.github_download_url, "GitHub Releases"))
        elif info.download_url and info.source_used == "github":
            candidates.append((info.download_url, "GitHub Releases"))

    if not candidates:
        raise UpdateError(f"更新源 '{src}' 没有可用的下载链接。")

    dest_path = Path(dest_dir) / safe_name
    tmp_path: Optional[Path] = None
    last_error: Optional[Exception] = None

    for idx, (dl_url, label) in enumerate(candidates):
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError("下载已取消。")
        try:
            tmp_path = _download_single_url_to_temp(
                dl_url,
                Path(dest_dir),
                expected_size=info.asset_size,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                http_proxy=http_proxy,
                timeout_s=timeout_s,
                source_label=label,
            )
            last_error = None
            break
        except (UpdateCancelledError, UpdateVerificationError):
            raise
        except Exception as exc:
            last_error = exc
            logger.warning("Download from %s failed (%s).", label, exc)
            if idx + 1 < len(candidates) and progress_cb is not None:
                progress_cb(0, info.asset_size, f"{label} 下载失败，正在回退到 {candidates[idx + 1][1]}...")

    if tmp_path is None:
        raise UpdateError(f"更新包下载失败：{last_error}") from last_error

    try:
        if progress_cb is not None:
            progress_cb(0, 0, "正在执行 SHA-256 完整性校验...")
        expected_sha = _resolve_expected_sha256(info, timeout_s=timeout_s, http_proxy=http_proxy)
        actual_sha = compute_file_sha256(tmp_path, cancel_event=cancel_event)
        if not hmac.compare_digest(actual_sha.lower(), expected_sha.lower()):
            raise UpdateVerificationError(
                f"SHA-256 校验不匹配（期望 {expected_sha[:12]}...，实际 {actual_sha[:12]}...），已删除文件。"
            )
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError("校验后操作已取消。")
        os.replace(tmp_path, dest_path)
        tmp_path = None
        if progress_cb is not None:
            progress_cb(1, 1, "下载与 SHA-256 校验完成。")
        return dest_path
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def validate_zip_no_traversal(zip_path: Path) -> None:
    """Reject Zip Slip, absolute paths, drive prefixes, and escaping symlinks."""
    if not zip_path.is_file():
        raise UpdateVerificationError(f"更新压缩包不存在：{zip_path}")

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise UpdateVerificationError("更新压缩包为空。")
        for info in infos:
            raw_name = info.filename
            if not raw_name or "\x00" in raw_name:
                raise UpdateVerificationError(f"压缩包包含非法文件名：{raw_name!r}")
            norm_sep = raw_name.replace("\\", "/")
            if norm_sep.startswith("/") or _WINDOWS_DRIVE_RE.match(norm_sep):
                raise UpdateVerificationError(f"压缩包包含绝对路径或盘符：{raw_name!r}")
            parts = [p for p in norm_sep.split("/") if p]
            if any(p == ".." for p in parts):
                raise UpdateVerificationError(f"压缩包包含目录穿越路径：{raw_name!r}")

            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                if info.file_size > MAX_SYMLINK_TARGET_BYTES:
                    raise UpdateVerificationError(f"压缩包符号链接目标过长：{raw_name!r}")
                target_bytes = zf.read(info)
                try:
                    target = target_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise UpdateVerificationError(f"压缩包符号链接编码无效：{raw_name!r}") from exc
                if not target or "\x00" in target:
                    raise UpdateVerificationError(f"压缩包符号链接目标无效：{raw_name!r}")
                t_norm_sep = target.replace("\\", "/")
                if t_norm_sep.startswith("/") or _WINDOWS_DRIVE_RE.match(t_norm_sep):
                    raise UpdateVerificationError(
                        f"压缩包符号链接指向绝对路径：{raw_name!r} -> {target!r}"
                    )
                parent_rel = posixpath.dirname(norm_sep.rstrip("/"))
                resolved = posixpath.normpath(posixpath.join(parent_rel, t_norm_sep))
                if resolved == ".." or resolved.startswith("../"):
                    raise UpdateVerificationError(
                        f"压缩包符号链接逃逸解压根目录：{raw_name!r} -> {target!r}"
                    )


def detect_macos_app_bundle(
    executable_path: Optional[Path] = None,
    *,
    frozen: Optional[bool] = None,
) -> Optional[Path]:
    """Return the enclosing *.app bundle when running as a frozen macOS application."""
    is_frozen = is_frozen_quote_app() if frozen is None else bool(frozen)
    if not is_frozen:
        return None
    exe = Path(sys.executable if executable_path is None else executable_path).resolve()
    for parent in exe.parents:
        if parent.suffix == ".app":
            if (parent / "Contents" / "Info.plist").is_file() or parent.is_dir():
                return parent
    return None


def _locate_extracted_app_bundle(extract_dir: Path) -> Path:
    candidates: List[Path] = []
    for entry in sorted(extract_dir.iterdir()):
        if entry.is_dir() and entry.suffix == ".app":
            candidates.append(entry)
    if not candidates:
        for entry in sorted(extract_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith("__MACOSX"):
                for child in sorted(entry.iterdir()):
                    if child.is_dir() and child.suffix == ".app":
                        candidates.append(child)
    if len(candidates) != 1:
        raise UpdateVerificationError(
            f"解压目录中应恰好包含 1 个 .app 包，实际找到 {len(candidates)} 个。"
        )
    return candidates[0]


def prepare_and_launch_macos_update(
    zip_path: Path,
    *,
    target_app_bundle: Path,
    host_pid: int,
    stage_dir: Optional[Path] = None,
    launch: bool = True,
) -> Path:
    """Validate, stage, verify, and generate a safe macOS .app atomic-replacement script."""
    zip_file = Path(zip_path)
    target_app = Path(target_app_bundle).resolve()
    if target_app.suffix != ".app":
        raise ValueError(f"目标路径不是 .app 应用包：{target_app}")
    parent_dir = target_app.parent
    if not parent_dir.is_dir() or not os.access(parent_dir, os.W_OK):
        raise PermissionError(f"应用目录不可写：{parent_dir}")
    if int(host_pid) <= 0:
        raise ValueError(f"无效的 host_pid：{host_pid!r}")

    validate_zip_no_traversal(zip_file)

    stg = Path(stage_dir) if stage_dir is not None else Path(tempfile.mkdtemp(prefix="mfg_quote_upd_"))
    stg.mkdir(parents=True, exist_ok=True)
    extract_dir = stg / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)

    ditto_res = subprocess.run(
        ["/usr/bin/ditto", "-x", "-k", str(zip_file), str(extract_dir)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if ditto_res.returncode != 0:
        raise UpdateError(f"ditto 解压失败：{ditto_res.stderr.strip() or ditto_res.stdout.strip()}")

    new_app = _locate_extracted_app_bundle(extract_dir)
    info_plist = new_app / "Contents" / "Info.plist"
    if not info_plist.is_file():
        raise UpdateVerificationError(f"新应用包缺少 Contents/Info.plist：{new_app}")

    plutil_res = subprocess.run(
        ["/usr/bin/plutil", "-lint", str(info_plist)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if plutil_res.returncode != 0:
        raise UpdateVerificationError(
            f"新应用包 Info.plist 校验失败：{plutil_res.stderr.strip() or plutil_res.stdout.strip()}"
        )

    backup_app = Path(f"{target_app}.bak.{int(host_pid)}")
    script_path = stg / "apply_quote_macos_update.sh"
    script_lines = [
        "#!/bin/bash",
        "set -euo pipefail",
        "",
        f"LOG_FILE={shlex.quote(MACOS_UPDATE_LOG_PATH)}",
        f"HOST_PID={int(host_pid)}",
        f"NEW_APP={shlex.quote(str(new_app))}",
        f"TARGET_APP={shlex.quote(str(target_app))}",
        f"BACKUP_APP={shlex.quote(str(backup_app))}",
        f"STAGE_DIR={shlex.quote(str(stg))}",
        "LSREGISTER='/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister'",
        "",
        'log() { printf "[%s] %s\\n" "$(date "+%Y-%m-%d %H:%M:%S")" "$*" >> "$LOG_FILE"; }',
        "",
        'log "Starting MfgQuoteStudio macOS update for PID=$HOST_PID"',
        "",
        "waited=0",
        'while kill -0 "$HOST_PID" 2>/dev/null; do',
        "    if [ \"$waited\" -ge 60 ]; then",
        '        log "ERROR: Host PID $HOST_PID did not exit within 30 seconds; aborting update."',
        "        exit 1",
        "    fi",
        "    sleep 0.5",
        "    waited=$((waited + 1))",
        "done",
        "",
        'if [ ! -d "$NEW_APP" ]; then',
        '    log "ERROR: Staged app missing: $NEW_APP"',
        "    exit 1",
        "fi",
        "",
        'rm -rf "$BACKUP_APP"',
        'if [ -d "$TARGET_APP" ]; then',
        '    log "Backing up $TARGET_APP -> $BACKUP_APP"',
        '    mv "$TARGET_APP" "$BACKUP_APP"',
        "fi",
        "",
        'if ! mv "$NEW_APP" "$TARGET_APP"; then',
        '    log "ERROR: Failed to move new app into place; rolling back."',
        '    if [ -d "$BACKUP_APP" ]; then',
        '        mv "$BACKUP_APP" "$TARGET_APP" || true',
        "    fi",
        "    exit 1",
        "fi",
        "",
        'rm -rf "$BACKUP_APP"',
        'touch "$TARGET_APP" || true',
        'if [ -x "$LSREGISTER" ]; then',
        '    "$LSREGISTER" -f "$TARGET_APP" >/dev/null 2>&1 || true',
        "fi",
        "",
        'log "Swap complete; relaunching $TARGET_APP"',
        '/usr/bin/open "$TARGET_APP" || log "WARNING: open returned non-zero"',
        'rm -rf "$STAGE_DIR"',
        'log "Update finished successfully."',
        "",
    ]
    content = "\n".join(script_lines)
    with script_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.chmod(script_path, 0o700)

    if launch:
        subprocess.Popen(
            ["/bin/bash", str(script_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    return script_path


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _safe_extract_zip(zip_path: Path, extract_dir: Path) -> None:
    """Safely extract validated zip archive ensuring every resolved path stays inside extract_dir."""
    root_resolved = extract_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            rel = info.filename.replace("\\", "/")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                continue
            target = (root_resolved / rel).resolve()
            if not target.is_relative_to(root_resolved):
                raise UpdateVerificationError(f"解压目标逃逸根目录：{info.filename!r}")
            if info.is_dir() or rel.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_fh, target.open("wb") as dst_fh:
                while True:
                    chunk = src_fh.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    dst_fh.write(chunk)


def _locate_extracted_windows_root(extract_dir: Path) -> Path:
    if (extract_dir / "MfgQuoteStudio.exe").is_file() or (extract_dir / "_internal").is_dir():
        return extract_dir
    subdirs = [d for d in sorted(extract_dir.iterdir()) if d.is_dir()]
    if len(subdirs) == 1:
        return subdirs[0]
    return extract_dir


def prepare_and_launch_windows_update(
    zip_path: Path,
    *,
    target_app_dir: Path,
    host_pid: int,
    stage_dir: Optional[Path] = None,
    launch: bool = True,
) -> Path:
    """Validate, stage, and generate a pure-CRLF UTF-8-BOM PowerShell updater for Windows."""
    zip_file = Path(zip_path)
    target_dir = Path(target_app_dir)
    if int(host_pid) <= 0:
        raise ValueError(f"无效的 host_pid：{host_pid!r}")

    validate_zip_no_traversal(zip_file)

    stg = Path(stage_dir) if stage_dir is not None else Path(tempfile.mkdtemp(prefix="mfg_quote_upd_"))
    stg.mkdir(parents=True, exist_ok=True)
    extract_dir = stg / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    _safe_extract_zip(zip_file, extract_dir)
    payload_root = _locate_extracted_windows_root(extract_dir)

    seed_names_ps = ", ".join(_ps_quote(name) for name in _DEFAULT_SEED_CONFIG_FILES)
    script_path = stg / "apply_quote_win_update.ps1"
    ps_lines = [
        "$ErrorActionPreference = 'Stop'",
        f"$HostPid = {int(host_pid)}",
        f"$SourceDir = {_ps_quote(str(payload_root))}",
        f"$TargetDir = {_ps_quote(str(target_dir))}",
        f"$StageDir = {_ps_quote(str(stg))}",
        "$LogFile = Join-Path $env:TEMP 'mfg_quote_auto_update.log'",
        f"$SeedFiles = @({seed_names_ps})",
        "",
        "function Write-UpdateLog([string]$Message) {",
        "    $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'",
        "    Add-Content -Path $LogFile -Value \"[$ts] $Message\" -Encoding UTF8",
        "}",
        "",
        "function Invoke-RobocopyChecked([string[]]$RoboArgs, [string]$Label) {",
        "    Write-UpdateLog \"Running robocopy ($Label): $($RoboArgs -join ' ')\"",
        "    & robocopy.exe @RoboArgs | Out-Null",
        "    $code = $LASTEXITCODE",
        "    if ($code -ge 8) {",
        "        throw \"robocopy ($Label) failed with exit code $code\"",
        "    }",
        "}",
        "",
        "try {",
        "    Write-UpdateLog \"Starting MfgQuoteStudio Windows update for PID=$HostPid\"",
        "    $waited = 0",
        "    while ($waited -lt 60) {",
        "        $proc = Get-Process -Id $HostPid -ErrorAction SilentlyContinue",
        "        if ($null -eq $proc) { break }",
        "        Start-Sleep -Milliseconds 500",
        "        $waited++",
        "    }",
        "    if ($null -ne (Get-Process -Id $HostPid -ErrorAction SilentlyContinue)) {",
        "        throw \"Host process PID $HostPid did not exit within 30 seconds.\"",
        "    }",
        "",
        "    if (-not (Test-Path -LiteralPath $SourceDir)) {",
        "        throw \"Staged payload directory missing: $SourceDir\"",
        "    }",
        "    if (-not (Test-Path -LiteralPath $TargetDir)) {",
        "        New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null",
        "    }",
        "",
        "    $SrcInternal = Join-Path $SourceDir '_internal'",
        "    $DstInternal = Join-Path $TargetDir '_internal'",
        "    if (Test-Path -LiteralPath $SrcInternal) {",
        "        Invoke-RobocopyChecked @($SrcInternal, $DstInternal, '/MIR', '/R:3', '/W:1', '/NFL', '/NDL', '/NP', '/NJH', '/NJS') 'mirror _internal'",
        "    }",
        "",
        "    Invoke-RobocopyChecked @($SourceDir, $TargetDir, '/E', '/XD', 'config', '_internal', '/XF', 'mfg_quote.db*', 'ui_settings.json', '/R:3', '/W:1', '/NFL', '/NDL', '/NP', '/NJH', '/NJS') 'copy root binaries'",
        "",
        "    $SrcConfig = Join-Path $SourceDir 'config'",
        "    $DstConfig = Join-Path $TargetDir 'config'",
        "    if (Test-Path -LiteralPath $SrcConfig) {",
        "        if (-not (Test-Path -LiteralPath $DstConfig)) {",
        "            New-Item -ItemType Directory -Path $DstConfig -Force | Out-Null",
        "        }",
        "        Get-ChildItem -LiteralPath $SrcConfig -Filter '*.json' -File | ForEach-Object {",
        "            $dstJson = Join-Path $DstConfig $_.Name",
        "            if (-not (Test-Path -LiteralPath $dstJson)) {",
        "                Copy-Item -LiteralPath $_.FullName -Destination $dstJson -Force",
        "                Write-UpdateLog \"Seeded missing default config: $($_.Name)\"",
        "            }",
        "        }",
        "    }",
        "",
        "    $ExePath = Join-Path $TargetDir 'MfgQuoteStudio.exe'",
        "    if (Test-Path -LiteralPath $ExePath) {",
        "        Write-UpdateLog \"Relaunching $ExePath\"",
        "        Start-Process -FilePath $ExePath -WorkingDirectory $TargetDir",
        "    } else {",
        "        Write-UpdateLog \"WARNING: Relaunch executable not found: $ExePath\"",
        "    }",
        "    Write-UpdateLog 'Update finished successfully.'",
        "} catch {",
        "    $errMsg = $_.Exception.Message",
        "    Write-UpdateLog \"ERROR: $errMsg\"",
        "    try {",
        "        Add-Type -AssemblyName System.Windows.Forms",
        "        [System.Windows.Forms.MessageBox]::Show(\"MfgQuote Studio 自动更新失败：`r`n$errMsg`r`n日志：$LogFile\", 'MfgQuote Studio 更新错误', [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Error) | Out-Null",
        "    } catch {",
        "        Write-UpdateLog \"Failed to display error dialog: $($_.Exception.Message)\"",
        "    }",
        "    exit 1",
        "} finally {",
        "    if (Test-Path -LiteralPath $StageDir) {",
        "        try {",
        "            Remove-Item -LiteralPath $StageDir -Recurse -Force -ErrorAction SilentlyContinue",
        "        } catch {}",
        "    }",
        "}",
        "",
    ]
    crlf_bytes = ("\r\n".join(ps_lines)).encode("utf-8")
    script_path.write_bytes(b"\xef\xbb\xbf" + crlf_bytes)

    if launch:
        popen_kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            )
        else:
            popen_kwargs["start_new_session"] = True
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-WindowStyle",
                "Hidden",
                "-File",
                str(script_path),
            ],
            **popen_kwargs,
        )
    return script_path
