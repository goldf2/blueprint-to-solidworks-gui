"""Stdlib-only dual-source update feed cache and SSRF-safe asset proxy helpers."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

MAX_UPDATE_ASSET_BYTES: int = 512 * 1024 * 1024
MAX_JSON_RESPONSE_BYTES: int = 8 * 1024 * 1024
MAX_SHA256_RESPONSE_BYTES: int = 64 * 1024
DEFAULT_GITHUB_REPO: str = "goldf2/blueprint-to-solidworks-gui"
DEFAULT_UPDATE_CACHE_TTL_SEC: int = 300
MIN_UPDATE_CACHE_TTL_SEC: int = 30
MAX_UPDATE_CACHE_TTL_SEC: int = 3600
_DEFAULT_HTTP_TIMEOUT_SEC: float = 15.0
_MAX_REDIRECTS: int = 5
_USER_AGENT: str = "sw-relay-updater/1.0"

ALLOWED_UPSTREAM_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9._+-]{1,200}$")
_SAFE_TAG_RE = re.compile(r"^[A-Za-z0-9._+-]{1,128}$")

APP_TAG_PREFIXES: Dict[str, str] = {
    "sw-studio": "sw-studio-v",
    "quote-studio": "quote-studio-v",
}

APP_PLATFORM_ASSET_PATTERNS: Dict[Tuple[str, str], Tuple[re.Pattern[str], ...]] = {
    ("sw-studio", "macos-arm64"): (
        re.compile(r"^SWStudio-.+-macos-arm64\.zip$", re.IGNORECASE),
    ),
    ("sw-studio", "win64"): (
        re.compile(r"^SWStudio-.+-win64-setup\.exe$", re.IGNORECASE),
        re.compile(r"^SWStudio-.+-win64\.msi$", re.IGNORECASE),
    ),
    ("sw-studio", "sw-server-win64"): (
        re.compile(r"^SWModelingServer-.+-win64\.zip$", re.IGNORECASE),
    ),
    ("quote-studio", "macos-arm64"): (
        re.compile(r"^MfgQuoteStudio-.+-macos-arm64\.zip$", re.IGNORECASE),
    ),
    ("quote-studio", "win64"): (
        re.compile(r"^MfgQuoteStudio-.+-win64\.zip$", re.IGNORECASE),
    ),
}


def extract_prerelease_identifiers(raw: str) -> Tuple[str, ...]:
    """Return SemVer 2.0 dot-separated prerelease identifiers, ignoring +build metadata."""
    s = str(raw or "").strip().lstrip("vV")
    without_build = s.split("+", 1)[0]
    if "-" not in without_build:
        return ()
    core, pre = without_build.split("-", 1)
    if not core.strip():
        return ()
    pre = pre.strip()
    if not pre:
        return ()
    return tuple(part.strip() for part in pre.split(".") if part.strip())


def parse_semver_core(raw: str) -> Tuple[int, ...]:
    """Parse a version string like '1.2.3-rc.1+build.4' into a core integer tuple."""
    s = str(raw or "").strip().lstrip("vV")
    core = s.split("+", 1)[0].split("-", 1)[0]
    nums = re.findall(r"\d+", core)
    if not nums:
        return (0, 0, 0)
    parts = [int(n) for n in nums[:4]]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_prerelease_version(raw: str) -> bool:
    """Return True when raw carries a non-empty SemVer prerelease suffix."""
    return bool(extract_prerelease_identifiers(raw))


def compare_semver(ver_a: str, ver_b: str) -> int:
    """Compare two SemVer 2.0 strings, returning -1, 0, or 1."""
    core_a = parse_semver_core(ver_a)
    core_b = parse_semver_core(ver_b)
    if core_a != core_b:
        return 1 if core_a > core_b else -1

    pre_a = extract_prerelease_identifiers(ver_a)
    pre_b = extract_prerelease_identifiers(ver_b)
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1

    for id_a, id_b in zip(pre_a, pre_b):
        num_a = id_a.isascii() and id_a.isdigit()
        num_b = id_b.isascii() and id_b.isdigit()
        if num_a and num_b:
            int_a, int_b = int(id_a), int(id_b)
            if int_a != int_b:
                return 1 if int_a > int_b else -1
        elif num_a != num_b:
            return -1 if num_a else 1
        else:
            low_a, low_b = id_a.lower(), id_b.lower()
            if low_a != low_b:
                return 1 if low_a > low_b else -1

    if len(pre_a) != len(pre_b):
        return 1 if len(pre_a) > len(pre_b) else -1
    return 0


def strip_tag_prefix(tag_name: str, prefix: str) -> Optional[str]:
    """Return the version substring when tag_name begins with prefix, else None."""
    tag = str(tag_name or "").strip()
    if not tag.startswith(prefix):
        return None
    ver = tag[len(prefix) :].strip()
    if not ver:
        return None
    return ver


def validate_app_platform(app: str, platform: str) -> Tuple[str, str]:
    """Validate supported (app, platform) pair and return normalized tuple."""
    norm_app = str(app or "").strip().lower()
    norm_platform = str(platform or "").strip().lower()
    if norm_app not in APP_TAG_PREFIXES:
        supported = ", ".join(sorted(APP_TAG_PREFIXES.keys()))
        raise ValueError(f"Unsupported app {app!r} (expected one of: {supported})")
    if (norm_app, norm_platform) not in APP_PLATFORM_ASSET_PATTERNS:
        supported_plats = ", ".join(
            sorted(p for a, p in APP_PLATFORM_ASSET_PATTERNS.keys() if a == norm_app)
        )
        raise ValueError(
            f"Unsupported platform {platform!r} for app {norm_app!r} "
            f"(expected one of: {supported_plats})"
        )
    return norm_app, norm_platform


def safe_asset_basename(name: str) -> str:
    """Return a sanitized basename safe for Content-Disposition and filesystem paths."""
    raw = str(name or "").strip()
    base = PurePosixPath(raw.replace("\\", "/")).name
    if (
        not base
        or base in (".", "..")
        or "/" in base
        or "\\" in base
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in base)
        or not _SAFE_ASSET_NAME_RE.fullmatch(base)
    ):
        raise ValueError(f"Invalid asset filename: {name!r}")
    return base


def validate_upstream_url(url: str, *, allow_loopback: bool = False) -> str:
    """Enforce SSRF allowlist on upstream GitHub release/asset URLs."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Upstream URL is empty")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise ValueError("Upstream URL contains invalid whitespace or control characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Upstream URL contains illegal control characters")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Upstream URL is missing hostname")
    if "@" in (parsed.netloc or ""):
        raise ValueError("Upstream URL must not contain userinfo")
    # Force port parsing check.
    _ = parsed.port

    if allow_loopback and host in _LOOPBACK_HOSTS:
        if scheme not in ("http", "https"):
            raise ValueError(f"Unsupported upstream scheme: {scheme!r}")
        return cleaned

    if scheme != "https":
        raise ValueError(f"Upstream URL must use https:// (got {scheme!r})")
    if host not in ALLOWED_UPSTREAM_HOSTS:
        raise ValueError(f"Upstream host is not allowlisted: {host!r}")
    return cleaned


def parse_sha256_text(raw_text: str, *, expected_asset_name: str = "") -> str:
    """Parse and strictly validate a 64-char lowercase SHA-256 hex digest."""
    lines = [ln.strip() for ln in str(raw_text or "").splitlines() if ln.strip()]
    if not lines:
        raise ValueError("SHA-256 checksum content is empty")

    target_lower = expected_asset_name.strip().lower()
    chosen_line = lines[0]
    if target_lower and len(lines) > 1:
        for ln in lines:
            parts = ln.split(None, 1)
            if len(parts) == 2:
                fname = parts[1].strip().lstrip("*").strip()
                if PurePosixPath(fname.replace("\\", "/")).name.lower() == target_lower:
                    chosen_line = ln
                    break

    first_token = chosen_line.split()[0].strip()
    if not SHA256_HEX_RE.fullmatch(first_token):
        raise ValueError("SHA-256 digest must be exactly 64 lowercase hex characters")
    return first_token


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable urllib auto-redirects so each hop is validated against the SSRF allowlist."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _build_no_redirect_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler())


def _default_http_get(
    url: str,
    headers: Dict[str, str],
    timeout_s: float,
    *,
    max_bytes: int = MAX_JSON_RESPONSE_BYTES,
) -> bytes:
    """Fetch bounded bytes from an HTTP(S) URL with explicit timeout."""
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw_len = resp.headers.get("Content-Length")
        if raw_len is not None:
            try:
                if int(raw_len.strip()) > max_bytes:
                    raise ValueError(f"Upstream response exceeds {max_bytes} bytes")
            except ValueError as exc:
                if "exceeds" in str(exc):
                    raise
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Upstream response exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)


def open_validated_upstream_stream(
    url: str,
    *,
    allow_loopback_upstream: bool = False,
    timeout_s: float = 30.0,
    max_redirects: int = _MAX_REDIRECTS,
) -> Tuple[Any, Optional[int]]:
    """Open an upstream asset URL while enforcing the host allowlist on every redirect hop."""
    current_url = validate_upstream_url(url, allow_loopback=allow_loopback_upstream)
    opener = _build_no_redirect_opener()

    for _hop in range(max_redirects + 1):
        req = urllib.request.Request(
            current_url,
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "application/octet-stream",
            },
            method="GET",
        )
        try:
            resp = opener.open(req, timeout=timeout_s)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = str(exc.headers.get("Location") or "").strip() if exc.headers else ""
                try:
                    exc.close()
                except Exception:
                    pass
                if not location:
                    raise ValueError(f"Upstream redirect ({exc.code}) missing Location header") from exc
                next_url = urllib.parse.urljoin(current_url, location)
                current_url = validate_upstream_url(
                    next_url, allow_loopback=allow_loopback_upstream
                )
                continue
            try:
                exc.close()
            except Exception:
                pass
            raise RuntimeError(f"Upstream download failed with HTTP {exc.code}") from exc

        content_length: Optional[int] = None
        raw_len = resp.headers.get("Content-Length") if resp.headers else None
        if raw_len is not None:
            try:
                parsed_len = int(str(raw_len).strip())
                if parsed_len >= 0:
                    content_length = parsed_len
            except ValueError:
                content_length = None
        return resp, content_length

    raise ValueError(f"Upstream exceeded maximum redirect hops ({max_redirects})")


def _empty_latest_response(app: str, platform: str) -> Dict[str, Any]:
    return {
        "ok": True,
        "available": False,
        "source": "relay",
        "app": app,
        "platform": platform,
        "version": "",
        "tag_name": "",
        "name": "",
        "published_at": "",
        "is_prerelease": False,
        "release_notes": "",
        "html_url": "",
        "asset_name": "",
        "asset_size": 0,
        "sha256": "",
        "download_url": "",
        "github_download_url": "",
        "sha256_url": "",
    }


def _match_platform_assets(
    assets: List[Dict[str, Any]],
    app: str,
    platform: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Return (primary_asset, sha256_asset) matching the (app, platform) pattern priority."""
    patterns = APP_PLATFORM_ASSET_PATTERNS[(app, platform)]
    by_name_lower: Dict[str, Dict[str, Any]] = {}
    for item in assets:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "").strip()
        if raw_name:
            by_name_lower[raw_name.lower()] = item

    for pat in patterns:
        for item in assets:
            if not isinstance(item, dict):
                continue
            raw_name = str(item.get("name") or "").strip()
            if not raw_name or raw_name.lower().endswith(".sha256"):
                continue
            if pat.fullmatch(raw_name):
                sha_asset = by_name_lower.get(f"{raw_name.lower()}.sha256")
                return item, sha_asset
    return None, None


@dataclass(frozen=True)
class _CachedReleaseEntry:
    app: str
    platform: str
    tag_name: str
    version: str
    name: str
    published_at: str
    is_prerelease: bool
    release_notes: str
    html_url: str
    asset_name: str
    asset_size: int
    github_download_url: str
    sha256_url: str


HttpGetFn = Callable[[str, Dict[str, str], float], bytes]


class UpdateFeedCache:
    """Thread-safe TTL cache over GitHub Releases with stale fallback and SSRF-safe lookups."""

    def __init__(
        self,
        *,
        github_repo: str = DEFAULT_GITHUB_REPO,
        github_token: str = "",
        public_origin: str = "https://sw.oaktechz.com",
        cache_ttl_sec: int = DEFAULT_UPDATE_CACHE_TTL_SEC,
        http_get_fn: Optional[HttpGetFn] = None,
        github_api_url: Optional[str] = None,
        allow_loopback_upstream: bool = False,
        clock: Callable[[], float] = time.time,
        timeout_s: float = _DEFAULT_HTTP_TIMEOUT_SEC,
    ) -> None:
        repo = str(github_repo or DEFAULT_GITHUB_REPO).strip()
        if not GITHUB_REPO_RE.fullmatch(repo):
            raise ValueError(f"Invalid GitHub repository slug: {repo!r}")
        self.github_repo = repo
        self._github_token = str(github_token or "").strip()
        self.public_origin = str(public_origin or "https://sw.oaktechz.com").strip().rstrip("/")
        self.cache_ttl_sec = max(
            MIN_UPDATE_CACHE_TTL_SEC,
            min(MAX_UPDATE_CACHE_TTL_SEC, int(cache_ttl_sec)),
        )
        self._http_get_fn = http_get_fn
        self._github_api_url = (
            str(github_api_url).strip()
            if github_api_url
            else f"https://api.github.com/repos/{self.github_repo}/releases?per_page=30"
        )
        self.allow_loopback_upstream = bool(allow_loopback_upstream)
        self._clock = clock
        self._timeout_s = max(1.0, float(timeout_s))

        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._fetched_at: float = 0.0
        self._entries: Dict[Tuple[str, str], List[_CachedReleaseEntry]] = {}
        self._by_tag: Dict[Tuple[str, str, str], _CachedReleaseEntry] = {}
        self._sha256_cache: Dict[str, str] = {}

    def _http_get_bytes(self, url: str, headers: Dict[str, str], *, max_bytes: int) -> bytes:
        if self._http_get_fn is not None:
            data = self._http_get_fn(url, dict(headers), self._timeout_s)
            if len(data) > max_bytes:
                raise ValueError(f"Upstream response exceeds {max_bytes} bytes")
            return data
        return _default_http_get(url, headers, self._timeout_s, max_bytes=max_bytes)

    def _build_api_headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": _USER_AGENT,
        }
        if self._github_token:
            headers["Authorization"] = f"Bearer {self._github_token}"
        return headers

    def _parse_releases(
        self, releases: Any
    ) -> Tuple[Dict[Tuple[str, str], List[_CachedReleaseEntry]], Dict[Tuple[str, str, str], _CachedReleaseEntry]]:
        if not isinstance(releases, list):
            raise ValueError("GitHub releases API response must be a JSON array")

        grouped: Dict[Tuple[str, str], List[_CachedReleaseEntry]] = {}
        by_tag: Dict[Tuple[str, str, str], _CachedReleaseEntry] = {}

        for rel in releases:
            if not isinstance(rel, dict):
                continue
            if rel.get("draft"):
                continue
            tag_name = str(rel.get("tag_name") or "").strip()
            if not tag_name or not _SAFE_TAG_RE.fullmatch(tag_name):
                continue
            raw_assets = rel.get("assets")
            if not isinstance(raw_assets, list):
                continue
            assets = [a for a in raw_assets if isinstance(a, dict)]
            rel_pre_flag = bool(rel.get("prerelease", False))
            rel_name = str(rel.get("name") or tag_name).strip()
            published_at = str(rel.get("published_at") or "").strip()
            release_notes = str(rel.get("body") or "")
            html_url = str(rel.get("html_url") or "").strip()

            for app, prefix in APP_TAG_PREFIXES.items():
                version = strip_tag_prefix(tag_name, prefix)
                if version is None:
                    continue
                is_pre = rel_pre_flag or is_prerelease_version(version)
                for (entry_app, platform) in APP_PLATFORM_ASSET_PATTERNS.keys():
                    if entry_app != app:
                        continue
                    asset, sha_asset = _match_platform_assets(assets, app, platform)
                    if asset is None:
                        continue
                    try:
                        asset_name = safe_asset_basename(str(asset.get("name") or ""))
                        dl_url = validate_upstream_url(
                            str(asset.get("browser_download_url") or ""),
                            allow_loopback=self.allow_loopback_upstream,
                        )
                    except ValueError as exc:
                        logger.debug("Skipping release asset %s/%s (%s): %s", app, platform, tag_name, exc)
                        continue
                    raw_size = asset.get("size", 0)
                    try:
                        asset_size = max(0, int(raw_size))
                    except (TypeError, ValueError):
                        asset_size = 0
                    sha_url = ""
                    if sha_asset is not None:
                        cand_sha_url = str(sha_asset.get("browser_download_url") or "").strip()
                        if cand_sha_url:
                            try:
                                sha_url = validate_upstream_url(
                                    cand_sha_url,
                                    allow_loopback=self.allow_loopback_upstream,
                                )
                            except ValueError:
                                sha_url = ""
                    entry = _CachedReleaseEntry(
                        app=app,
                        platform=platform,
                        tag_name=tag_name,
                        version=version,
                        name=rel_name,
                        published_at=published_at,
                        is_prerelease=is_pre,
                        release_notes=release_notes,
                        html_url=html_url,
                        asset_name=asset_name,
                        asset_size=asset_size,
                        github_download_url=dl_url,
                        sha256_url=sha_url,
                    )
                    key = (app, platform)
                    grouped.setdefault(key, []).append(entry)
                    by_tag[(app, platform, tag_name)] = entry

        return grouped, by_tag

    def _ensure_fresh_cache(self) -> None:
        now = float(self._clock())
        with self._lock:
            has_cache = self._fetched_at > 0.0
            if has_cache and (now - self._fetched_at) < self.cache_ttl_sec:
                return

        with self._refresh_lock:
            now = float(self._clock())
            with self._lock:
                has_cache = self._fetched_at > 0.0
                if has_cache and (now - self._fetched_at) < self.cache_ttl_sec:
                    return
            try:
                raw_bytes = self._http_get_bytes(
                    self._github_api_url,
                    self._build_api_headers(),
                    max_bytes=MAX_JSON_RESPONSE_BYTES,
                )
                parsed = json.loads(raw_bytes.decode("utf-8"))
                grouped, by_tag = self._parse_releases(parsed)
                with self._lock:
                    self._entries = grouped
                    self._by_tag = by_tag
                    self._fetched_at = float(self._clock())
            except Exception as exc:
                with self._lock:
                    has_stale = self._fetched_at > 0.0
                if has_stale:
                    # Never include token/headers in log output.
                    logger.warning("GitHub releases refresh failed; using stale cache: %s", type(exc).__name__)
                    return
                raise RuntimeError(f"Failed to fetch GitHub releases feed: {exc}") from exc

    def _fetch_sha256_for_entry(self, entry: _CachedReleaseEntry) -> str:
        if not entry.sha256_url:
            raise RuntimeError(f"Release {entry.tag_name} is missing .sha256 checksum asset")
        with self._lock:
            cached = self._sha256_cache.get(entry.sha256_url)
            if cached:
                return cached
        validated_url = validate_upstream_url(
            entry.sha256_url,
            allow_loopback=self.allow_loopback_upstream,
        )
        raw_bytes = self._http_get_bytes(
            validated_url,
            {"User-Agent": _USER_AGENT, "Accept": "text/plain"},
            max_bytes=MAX_SHA256_RESPONSE_BYTES,
        )
        digest = parse_sha256_text(
            raw_bytes.decode("utf-8", errors="replace"),
            expected_asset_name=entry.asset_name,
        )
        with self._lock:
            self._sha256_cache[entry.sha256_url] = digest
        return digest

    def _build_proxy_download_url(self, app: str, platform: str, tag_name: str) -> str:
        qs = urllib.parse.urlencode({"app": app, "platform": platform, "tag": tag_name})
        return f"{self.public_origin}/updates/v1/download?{qs}"

    def get_latest(
        self,
        app: str,
        platform: str,
        include_prerelease: bool = False,
    ) -> Dict[str, Any]:
        """Return latest matching release metadata with verified SHA-256 digest."""
        norm_app, norm_platform = validate_app_platform(app, platform)
        self._ensure_fresh_cache()

        with self._lock:
            candidates = list(self._entries.get((norm_app, norm_platform), ()))

        if not include_prerelease:
            candidates = [c for c in candidates if not c.is_prerelease]

        if not candidates:
            return _empty_latest_response(norm_app, norm_platform)

        best = candidates[0]
        for cand in candidates[1:]:
            if compare_semver(cand.version, best.version) > 0:
                best = cand

        sha256_hex = self._fetch_sha256_for_entry(best)
        return {
            "ok": True,
            "available": True,
            "source": "relay",
            "app": best.app,
            "platform": best.platform,
            "version": best.version,
            "tag_name": best.tag_name,
            "name": best.name,
            "published_at": best.published_at,
            "is_prerelease": best.is_prerelease,
            "release_notes": best.release_notes,
            "html_url": best.html_url,
            "asset_name": best.asset_name,
            "asset_size": best.asset_size,
            "sha256": sha256_hex,
            "download_url": self._build_proxy_download_url(best.app, best.platform, best.tag_name),
            "github_download_url": best.github_download_url,
            "sha256_url": best.sha256_url,
        }

    def resolve_download_target(self, app: str, platform: str, tag: str) -> Tuple[str, str, int]:
        """Resolve an SSRF-verified (upstream_url, safe_basename, asset_size) from cache."""
        norm_app, norm_platform = validate_app_platform(app, platform)
        cleaned_tag = str(tag or "").strip()
        if not cleaned_tag or not _SAFE_TAG_RE.fullmatch(cleaned_tag):
            raise ValueError(f"Invalid release tag: {tag!r}")
        prefix = APP_TAG_PREFIXES[norm_app]
        if strip_tag_prefix(cleaned_tag, prefix) is None:
            raise ValueError(f"Tag {cleaned_tag!r} does not match app {norm_app!r}")

        self._ensure_fresh_cache()
        with self._lock:
            entry = self._by_tag.get((norm_app, norm_platform, cleaned_tag))
        if entry is None:
            raise KeyError(f"Release asset not found for {norm_app}/{norm_platform} tag={cleaned_tag}")

        validated_url = validate_upstream_url(
            entry.github_download_url,
            allow_loopback=self.allow_loopback_upstream,
        )
        safe_name = safe_asset_basename(entry.asset_name)
        if entry.asset_size > MAX_UPDATE_ASSET_BYTES:
            raise OverflowError(
                f"Release asset exceeds maximum allowed size ({MAX_UPDATE_ASSET_BYTES} bytes)"
            )
        return validated_url, safe_name, entry.asset_size
