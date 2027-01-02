"""Zero-Qt dual-source update checker, downloader, verifier, and platform applier."""

from __future__ import annotations

import hashlib
import json
import os
import platform as py_platform
import plistlib
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Dict, List, Optional, Tuple

from bp2sw.version import (
    APP_VERSION,
    GITHUB_OWNER,
    GITHUB_REPO,
    compare_versions,
    is_newer_version,
    is_prerelease_version,
)

VALID_UPDATE_SOURCES: Tuple[str, ...] = ("auto", "relay", "github")
MAX_UPDATE_ASSET_BYTES: int = 512 * 1024 * 1024
DEFAULT_RELAY_URL: str = "https://sw.oaktechz.com"
_STUDIO_APP_ID: str = "sw-studio"
_STUDIO_TAG_PREFIX: str = "sw-studio-v"
_STREAM_CHUNK_BYTES: int = 65536
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9._+-]{1,200}$")
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s]+)@")
_USER_AGENT: str = "bp2sw-studio-updater/1.0"
_MAX_JSON_BYTES: int = 8 * 1024 * 1024
_MAX_SHA256_BYTES: int = 64 * 1024

_ASSET_PATTERNS: Dict[str, Tuple[re.Pattern[str], ...]] = {
    "macos-arm64": (
        re.compile(r"^SWStudio-.+-macos-arm64\.zip$", re.IGNORECASE),
    ),
    "win64": (
        re.compile(r"^SWStudio-.+-win64-setup\.exe$", re.IGNORECASE),
        re.compile(r"^SWStudio-.+-win64\.msi$", re.IGNORECASE),
    ),
    "sw-server-win64": (
        re.compile(r"^SWModelingServer-.+-win64\.zip$", re.IGNORECASE),
    ),
}

ProgressCallback = Callable[[int, int, str], None]


@dataclass
class StudioUpdateInfo:
    version: str = ""
    tag_name: str = ""
    name: str = ""
    published_at: str = ""
    is_prerelease: bool = False
    release_notes: str = ""
    html_url: str = ""
    asset_name: str = ""
    asset_size: int = 0
    sha256: str = ""
    download_url: str = ""
    github_download_url: str = ""
    sha256_url: str = ""
    app: str = _STUDIO_APP_ID
    platform: str = ""
    source: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "tag_name": self.tag_name,
            "name": self.name,
            "published_at": self.published_at,
            "is_prerelease": bool(self.is_prerelease),
            "release_notes": self.release_notes,
            "html_url": self.html_url,
            "asset_name": self.asset_name,
            "asset_size": int(self.asset_size),
            "sha256": self.sha256,
            "download_url": self.download_url,
            "github_download_url": self.github_download_url,
            "sha256_url": self.sha256_url,
            "app": self.app,
            "platform": self.platform,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StudioUpdateInfo":
        if not isinstance(data, dict):
            raise ValueError("StudioUpdateInfo data must be a dict")
        raw_size = data.get("asset_size", 0)
        try:
            asset_size = max(0, int(raw_size))
        except (TypeError, ValueError):
            asset_size = 0
        return cls(
            version=str(data.get("version") or "").strip(),
            tag_name=str(data.get("tag_name") or "").strip(),
            name=str(data.get("name") or "").strip(),
            published_at=str(data.get("published_at") or "").strip(),
            is_prerelease=bool(data.get("is_prerelease", False)),
            release_notes=str(data.get("release_notes") or ""),
            html_url=str(data.get("html_url") or "").strip(),
            asset_name=str(data.get("asset_name") or "").strip(),
            asset_size=asset_size,
            sha256=str(data.get("sha256") or "").strip().lower(),
            download_url=str(data.get("download_url") or "").strip(),
            github_download_url=str(data.get("github_download_url") or "").strip(),
            sha256_url=str(data.get("sha256_url") or "").strip(),
            app=str(data.get("app") or _STUDIO_APP_ID).strip(),
            platform=str(data.get("platform") or "").strip(),
            source=str(data.get("source") or "").strip(),
        )


def detect_studio_platform() -> str:
    """Detect the update platform key for the current OS and CPU architecture."""
    machine = (py_platform.machine() or "").strip().lower()
    if sys.platform == "darwin":
        if machine in ("arm64", "aarch64"):
            return "macos-arm64"
        return f"macos-{machine or 'unknown'}"
    if sys.platform == "win32":
        return "win64"
    return f"{sys.platform}-{machine or 'unknown'}"


def _redact_url_creds(text: str) -> str:
    return _URL_USERINFO_RE.sub(r"\1", str(text or ""))


def _validate_http_url(raw: str, label: str = "URL") -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise ValueError(f"{label} is empty")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise ValueError(f"{label} contains invalid whitespace or control characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{label} contains illegal control characters")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{label} must be a valid http:// or https:// URL")
    _ = parsed.port
    return cleaned


def _safe_asset_basename(name: str) -> str:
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
        raise ValueError(f"Invalid update asset filename: {name!r}")
    return base


def _build_opener(http_proxy: str = "") -> urllib.request.OpenerDirector:
    cleaned = str(http_proxy or "").strip()
    if not cleaned:
        return urllib.request.build_opener()
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    _validate_http_url(cleaned, "http_proxy")
    handler = urllib.request.ProxyHandler({"http": cleaned, "https": cleaned})
    return urllib.request.build_opener(handler)


def _http_get_bounded(
    url: str,
    *,
    timeout_s: float,
    max_bytes: int,
    http_proxy: str = "",
    accept: str = "*/*",
) -> bytes:
    validated = _validate_http_url(url)
    opener = _build_opener(http_proxy)
    req = urllib.request.Request(
        validated,
        headers={"User-Agent": _USER_AGENT, "Accept": accept},
        method="GET",
    )
    try:
        with opener.open(req, timeout=max(1.0, float(timeout_s))) as resp:
            raw_len = resp.headers.get("Content-Length") if resp.headers else None
            if raw_len is not None:
                try:
                    if int(str(raw_len).strip()) > max_bytes:
                        raise ValueError(f"Response exceeds {max_bytes} bytes")
                except ValueError as exc:
                    if "exceeds" in str(exc):
                        raise
            chunks: List[bytes] = []
            total = 0
            while True:
                chunk = resp.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Response exceeds {max_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks)
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        try:
            exc.close()
        except Exception:
            pass
        raise RuntimeError(f"HTTP {code} from {_redact_url_creds(validated)}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error: {_redact_url_creds(str(exc.reason))}") from exc


def _parse_sha256_text(raw_text: str, *, expected_asset_name: str = "") -> str:
    lines = [ln.strip() for ln in str(raw_text or "").splitlines() if ln.strip()]
    if not lines:
        raise ValueError("SHA-256 checksum content is empty")
    target_lower = expected_asset_name.strip().lower()
    chosen = lines[0]
    if target_lower and len(lines) > 1:
        for ln in lines:
            parts = ln.split(None, 1)
            if len(parts) == 2:
                fname = parts[1].strip().lstrip("*").strip()
                if PurePosixPath(fname.replace("\\", "/")).name.lower() == target_lower:
                    chosen = ln
                    break
    token = chosen.split()[0].strip().lower()
    if not _SHA256_HEX_RE.fullmatch(token):
        raise ValueError("SHA-256 digest is missing or malformed")
    return token


def _strip_studio_tag(tag_name: str) -> Optional[str]:
    tag = str(tag_name or "").strip()
    if not tag.startswith(_STUDIO_TAG_PREFIX):
        return None
    ver = tag[len(_STUDIO_TAG_PREFIX) :].strip()
    return ver or None


def _match_platform_assets(
    assets: List[Dict[str, Any]],
    platform_key: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    patterns = _ASSET_PATTERNS.get(platform_key)
    if not patterns:
        return None, None
    by_name_lower: Dict[str, Dict[str, Any]] = {}
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if name:
            by_name_lower[name.lower()] = item
    for pat in patterns:
        for item in assets:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name or name.lower().endswith(".sha256"):
                continue
            if pat.fullmatch(name):
                return item, by_name_lower.get(f"{name.lower()}.sha256")
    return None, None


def _check_via_relay(
    *,
    relay_url: str,
    platform_key: str,
    include_prereleases: bool,
    timeout_s: float,
    http_proxy: str,
) -> Optional[StudioUpdateInfo]:
    base = _validate_http_url(relay_url, "relay_url").rstrip("/")
    qs = urllib.parse.urlencode(
        {
            "app": _STUDIO_APP_ID,
            "platform": platform_key,
            "include_prerelease": "1" if include_prereleases else "0",
        }
    )
    url = f"{base}/updates/v1/latest?{qs}"
    raw = _http_get_bounded(
        url,
        timeout_s=timeout_s,
        max_bytes=_MAX_JSON_BYTES,
        http_proxy=http_proxy,
        accept="application/json",
    )
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError("Relay returned invalid update response")
    if not data.get("available"):
        return None
    version = str(data.get("version") or "").strip()
    if not version:
        tag_name = str(data.get("tag_name") or "").strip()
        version = _strip_studio_tag(tag_name) or ""
    if not version:
        raise RuntimeError("Relay update response is missing version")
    info = StudioUpdateInfo.from_dict({**data, "version": version, "source": "relay"})
    if not info.asset_name or (not info.download_url and not info.github_download_url):
        raise RuntimeError("Relay update response is missing asset download metadata")
    return info


def _check_via_github(
    *,
    platform_key: str,
    include_prereleases: bool,
    timeout_s: float,
    http_proxy: str,
    github_api_override: str,
) -> Optional[StudioUpdateInfo]:
    api_url = (
        github_api_override.strip()
        if github_api_override.strip()
        else f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases?per_page=30"
    )
    raw = _http_get_bounded(
        api_url,
        timeout_s=timeout_s,
        max_bytes=_MAX_JSON_BYTES,
        http_proxy=http_proxy,
        accept="application/vnd.github+json",
    )
    releases = json.loads(raw.decode("utf-8"))
    if not isinstance(releases, list):
        raise RuntimeError("GitHub releases response must be a JSON array")

    candidates: List[Tuple[str, Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]] = []
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag_name = str(rel.get("tag_name") or "").strip()
        ver = _strip_studio_tag(tag_name)
        if not ver:
            continue
        is_pre = bool(rel.get("prerelease", False)) or is_prerelease_version(ver)
        if is_pre and not include_prereleases:
            continue
        raw_assets = rel.get("assets")
        if not isinstance(raw_assets, list):
            continue
        asset, sha_asset = _match_platform_assets(raw_assets, platform_key)
        if asset is None:
            continue
        candidates.append((ver, rel, asset, sha_asset))

    if not candidates:
        return None

    best_ver, best_rel, best_asset, best_sha_asset = candidates[0]
    for cand in candidates[1:]:
        if compare_versions(cand[0], best_ver) > 0:
            best_ver, best_rel, best_asset, best_sha_asset = cand

    asset_name = _safe_asset_basename(str(best_asset.get("name") or ""))
    dl_url = str(best_asset.get("browser_download_url") or "").strip()
    if not dl_url:
        raise RuntimeError("GitHub release asset is missing browser_download_url")
    sha_url = (
        str(best_sha_asset.get("browser_download_url") or "").strip()
        if isinstance(best_sha_asset, dict)
        else ""
    )
    sha256_hex = ""
    if sha_url:
        sha_raw = _http_get_bounded(
            sha_url,
            timeout_s=timeout_s,
            max_bytes=_MAX_SHA256_BYTES,
            http_proxy=http_proxy,
            accept="text/plain",
        )
        sha256_hex = _parse_sha256_text(
            sha_raw.decode("utf-8", errors="replace"),
            expected_asset_name=asset_name,
        )

    raw_size = best_asset.get("size", 0)
    try:
        asset_size = max(0, int(raw_size))
    except (TypeError, ValueError):
        asset_size = 0

    tag_name = str(best_rel.get("tag_name") or "").strip()
    is_pre = bool(best_rel.get("prerelease", False)) or is_prerelease_version(best_ver)
    return StudioUpdateInfo(
        version=best_ver,
        tag_name=tag_name,
        name=str(best_rel.get("name") or tag_name).strip(),
        published_at=str(best_rel.get("published_at") or "").strip(),
        is_prerelease=is_pre,
        release_notes=str(best_rel.get("body") or ""),
        html_url=str(best_rel.get("html_url") or "").strip(),
        asset_name=asset_name,
        asset_size=asset_size,
        sha256=sha256_hex,
        download_url=dl_url,
        github_download_url=dl_url,
        sha256_url=sha_url,
        app=_STUDIO_APP_ID,
        platform=platform_key,
        source="github",
    )


def check_studio_updates(
    current_version: str = APP_VERSION,
    *,
    source: str = "auto",
    relay_url: str = DEFAULT_RELAY_URL,
    include_prereleases: bool = False,
    platform: Optional[str] = None,
    timeout_s: float = 10.0,
    http_proxy: str = "",
    github_api_override: str = "",
) -> Dict[str, Any]:
    """Check for updates using relay, direct GitHub Releases, or auto dual-source fallback."""
    norm_source = str(source or "auto").strip().lower()
    if norm_source not in VALID_UPDATE_SOURCES:
        raise ValueError(
            f"Unsupported update source {source!r} (expected one of {VALID_UPDATE_SOURCES})"
        )
    platform_key = (platform or detect_studio_platform()).strip().lower()
    eff_relay = str(relay_url or DEFAULT_RELAY_URL).strip() or DEFAULT_RELAY_URL

    latest: Optional[StudioUpdateInfo] = None
    source_used = ""
    fallback_used = False
    errors: List[str] = []

    if norm_source in ("auto", "relay"):
        try:
            latest = _check_via_relay(
                relay_url=eff_relay,
                platform_key=platform_key,
                include_prereleases=bool(include_prereleases),
                timeout_s=timeout_s,
                http_proxy=http_proxy,
            )
            source_used = "relay"
        except Exception as exc:
            errors.append(f"relay: {_redact_url_creds(str(exc))}")
            if norm_source == "relay":
                return {
                    "ok": False,
                    "has_update": False,
                    "current_version": current_version,
                    "source_used": "relay",
                    "fallback_used": False,
                    "message": f"更新检查失败（中继源）: {errors[-1]}",
                    "latest": None,
                }

    if not source_used and norm_source in ("auto", "github"):
        if norm_source == "auto" and errors:
            fallback_used = True
        try:
            latest = _check_via_github(
                platform_key=platform_key,
                include_prereleases=bool(include_prereleases),
                timeout_s=timeout_s,
                http_proxy=http_proxy,
                github_api_override=github_api_override,
            )
            source_used = "github"
        except Exception as exc:
            errors.append(f"github: {_redact_url_creds(str(exc))}")
            return {
                "ok": False,
                "has_update": False,
                "current_version": current_version,
                "source_used": "github",
                "fallback_used": fallback_used,
                "message": "更新检查失败: " + "; ".join(errors),
                "latest": None,
            }

    if latest is None:
        return {
            "ok": True,
            "has_update": False,
            "current_version": current_version,
            "source_used": source_used,
            "fallback_used": fallback_used,
            "message": "当前暂无可用更新版本。",
            "latest": None,
        }

    has_update = is_newer_version(latest.version, current_version)
    if has_update:
        msg = f"发现新版本 {latest.version}（当前 {current_version}）。"
    else:
        msg = f"当前已是最新版本（{current_version}）。"
    return {
        "ok": True,
        "has_update": has_update,
        "current_version": current_version,
        "source_used": source_used,
        "fallback_used": fallback_used,
        "message": msg,
        "latest": latest.to_dict(),
    }


def _resolve_expected_sha256(
    info: StudioUpdateInfo,
    *,
    timeout_s: float = 15.0,
    http_proxy: str = "",
) -> str:
    if info.sha256:
        candidate = info.sha256.strip().lower()
        if not _SHA256_HEX_RE.fullmatch(candidate):
            raise RuntimeError("更新元数据中的 SHA-256 校验值格式无效，已中止下载安装。")
        return candidate
    if info.sha256_url:
        raw = _http_get_bounded(
            info.sha256_url,
            timeout_s=timeout_s,
            max_bytes=_MAX_SHA256_BYTES,
            http_proxy=http_proxy,
            accept="text/plain",
        )
        return _parse_sha256_text(
            raw.decode("utf-8", errors="replace"),
            expected_asset_name=info.asset_name,
        )
    raise RuntimeError("更新包缺少 SHA-256 校验值，已拒绝下载安装（fail-closed）。")


def _stream_url_to_temp(
    url: str,
    tmp_path: Path,
    *,
    expected_total_bytes: int = 0,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    http_proxy: str = "",
    timeout_s: float = 60.0,
) -> int:
    validated = _validate_http_url(url, "download_url")
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("下载已取消")

    opener = _build_opener(http_proxy)
    req = urllib.request.Request(
        validated,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/octet-stream"},
        method="GET",
    )
    downloaded = 0
    try:
        with opener.open(req, timeout=max(5.0, float(timeout_s))) as resp:
            total = expected_total_bytes if expected_total_bytes > 0 else 0
            raw_len = resp.headers.get("Content-Length") if resp.headers else None
            if raw_len is not None:
                try:
                    parsed_len = int(str(raw_len).strip())
                    if parsed_len > MAX_UPDATE_ASSET_BYTES:
                        raise RuntimeError(
                            f"更新包大小超过上限 ({MAX_UPDATE_ASSET_BYTES // (1024 * 1024)} MB)"
                        )
                    if parsed_len > 0:
                        total = parsed_len
                except ValueError:
                    pass
            with open(tmp_path, "wb") as out_fh:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("下载已取消")
                    chunk = resp.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_UPDATE_ASSET_BYTES:
                        raise RuntimeError(
                            f"更新包大小超过上限 ({MAX_UPDATE_ASSET_BYTES // (1024 * 1024)} MB)"
                        )
                    out_fh.write(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total, "downloading")
                out_fh.flush()
                os.fsync(out_fh.fileno())
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        try:
            exc.close()
        except Exception:
            pass
        raise RuntimeError(f"HTTP {code} from {_redact_url_creds(validated)}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error: {_redact_url_creds(str(exc.reason))}") from exc
    return downloaded


def _unlink_quiet(path: Path) -> None:
    try:
        if path.exists() or path.is_symlink():
            path.unlink()
    except OSError:
        pass


def download_and_verify_update(
    info: StudioUpdateInfo,
    dest_dir: Path,
    *,
    source: str = "auto",
    progress_cb: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
    http_proxy: str = "",
) -> Path:
    """Download an update package atomically and fail closed on SHA-256 verification."""
    norm_source = str(source or "auto").strip().lower()
    if norm_source not in VALID_UPDATE_SOURCES:
        raise ValueError(
            f"Unsupported update source {source!r} (expected one of {VALID_UPDATE_SOURCES})"
        )
    safe_name = _safe_asset_basename(info.asset_name)
    dest_root = Path(dest_dir)
    dest_root.mkdir(parents=True, exist_ok=True)
    dest_path = dest_root / safe_name

    # Resolve candidate URLs according to selected source.
    candidates: List[str] = []
    if norm_source == "github":
        if info.github_download_url:
            candidates.append(info.github_download_url)
    elif norm_source == "relay":
        if info.download_url:
            candidates.append(info.download_url)
    else:
        for cand in (info.download_url, info.github_download_url):
            if cand and cand not in candidates:
                candidates.append(cand)
    if not candidates:
        raise RuntimeError("更新包缺少可用的下载地址。")

    # Fail closed before or after download if SHA-256 metadata is absent/malformed.
    expected_sha = _resolve_expected_sha256(info, http_proxy=http_proxy)

    tmp_path = dest_root / f".{safe_name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part"
    last_err: Optional[Exception] = None
    downloaded = 0
    try:
        for url in candidates:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("下载已取消")
            _unlink_quiet(tmp_path)
            try:
                downloaded = _stream_url_to_temp(
                    url,
                    tmp_path,
                    expected_total_bytes=int(info.asset_size or 0),
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                    http_proxy=http_proxy,
                )
                last_err = None
                break
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("下载已取消") from exc
                last_err = exc
                continue

        if last_err is not None:
            raise RuntimeError(f"更新包下载失败: {_redact_url_creds(str(last_err))}") from last_err

        if progress_cb is not None:
            progress_cb(downloaded, max(downloaded, int(info.asset_size or 0)), "verifying")

        hasher = hashlib.sha256()
        with open(tmp_path, "rb") as fh:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("下载已取消")
                block = fh.read(_STREAM_CHUNK_BYTES)
                if not block:
                    break
                hasher.update(block)
        actual_sha = hasher.hexdigest().lower()
        if actual_sha != expected_sha:
            raise RuntimeError(
                f"更新包 SHA-256 校验不匹配（期望 {expected_sha[:12]}...，实际 {actual_sha[:12]}...），已删除损坏文件。"
            )
        os.replace(str(tmp_path), str(dest_path))
        return dest_path
    except Exception:
        _unlink_quiet(tmp_path)
        _unlink_quiet(dest_path)
        raise


def validate_zip_no_traversal(zip_path: Path) -> None:
    """Reject Zip Slip path traversal, absolute paths, drive prefixes, and escaping symlinks."""
    zp = Path(zip_path)
    if not zp.is_file():
        raise FileNotFoundError(f"Zip archive not found: {zp}")

    virtual_root = "/__bp2sw_extract_root__"
    with zipfile.ZipFile(zp, "r") as zf:
        for info in zf.infolist():
            raw_name = str(info.filename or "")
            if "\x00" in raw_name:
                raise ValueError("Zip entry contains null byte")
            norm_sep = raw_name.replace("\\", "/")
            if (
                norm_sep.startswith("/")
                or PurePosixPath(norm_sep).is_absolute()
                or PureWindowsPath(raw_name).is_absolute()
                or bool(PureWindowsPath(raw_name).drive)
            ):
                raise ValueError(f"Zip entry uses absolute path: {raw_name!r}")
            parts = [p for p in norm_sep.split("/") if p and p != "."]
            if ".." in parts:
                raise ValueError(f"Zip entry contains path traversal: {raw_name!r}")
            if not parts:
                continue

            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                target_bytes = zf.read(info)
                try:
                    link_target = target_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError(f"Zip symlink target is not valid UTF-8: {raw_name!r}") from exc
                if "\x00" in link_target:
                    raise ValueError(f"Zip symlink target contains null byte: {raw_name!r}")
                link_norm = link_target.replace("\\", "/")
                if (
                    link_norm.startswith("/")
                    or PurePosixPath(link_norm).is_absolute()
                    or PureWindowsPath(link_target).is_absolute()
                    or bool(PureWindowsPath(link_target).drive)
                ):
                    raise ValueError(
                        f"Zip symlink points to absolute path: {raw_name!r} -> {link_target!r}"
                    )
                parent_rel = "/".join(parts[:-1])
                base_dir = f"{virtual_root}/{parent_rel}" if parent_rel else virtual_root
                resolved_target = posixpath.normpath(f"{base_dir}/{link_norm}")
                if resolved_target != virtual_root and not resolved_target.startswith(
                    virtual_root + "/"
                ):
                    raise ValueError(
                        f"Zip symlink escapes extraction root: {raw_name!r} -> {link_target!r}"
                    )


def _find_extracted_app_bundle(extract_dir: Path, preferred_name: str) -> Path:
    preferred = extract_dir / preferred_name
    if preferred.is_dir() and preferred.suffix == ".app":
        return preferred
    top_apps = sorted(
        p for p in extract_dir.iterdir() if p.is_dir() and p.suffix == ".app"
    )
    if top_apps:
        return top_apps[0]
    nested_apps = sorted(
        p for p in extract_dir.rglob("*.app") if p.is_dir() and p.parent.parent == extract_dir
    )
    if nested_apps:
        return nested_apps[0]
    raise RuntimeError("解压后的更新包中未找到有效的 .app 应用包。")


def _verify_app_info_plist(app_bundle: Path) -> None:
    plist_path = app_bundle / "Contents" / "Info.plist"
    if not plist_path.is_file():
        raise RuntimeError(f"更新包缺少 Contents/Info.plist: {app_bundle.name}")
    plutil_bin = "/usr/bin/plutil"
    if os.path.isfile(plutil_bin) and os.access(plutil_bin, os.X_OK):
        proc = subprocess.run(
            [plutil_bin, "-lint", str(plist_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"更新包 Info.plist 校验失败: {(proc.stderr or proc.stdout).strip()}"
            )
    else:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
        if not isinstance(data, dict):
            raise RuntimeError("更新包 Info.plist 格式无效")


def _build_macos_apply_script(
    *,
    new_app: Path,
    target_app: Path,
    stage_dir: Path,
    host_pid: int,
    bridge_pid: Optional[int],
) -> str:
    q_new = shlex.quote(str(new_app))
    q_target = shlex.quote(str(target_app))
    q_stage = shlex.quote(str(stage_dir))
    q_backup = shlex.quote(f"{target_app}.bak.{int(host_pid)}")
    q_bridge_pid = str(int(bridge_pid)) if bridge_pid and int(bridge_pid) > 0 else "0"
    lines = [
        "#!/bin/sh",
        "set -u",
        'LOG_FILE="/tmp/sw_studio_auto_update.log"',
        'log() { printf "%s %s\\n" "$(date "+%Y-%m-%dT%H:%M:%S")" "$1" >> "$LOG_FILE"; }',
        f"HOST_PID={int(host_pid)}",
        f"BRIDGE_PID={q_bridge_pid}",
        f"NEW_APP={q_new}",
        f"TARGET_APP={q_target}",
        f"BACKUP_APP={q_backup}",
        f"STAGE_DIR={q_stage}",
        'log "Starting macOS update swap for $TARGET_APP"',
        "wait_pid() {",
        '  PID="$1"',
        '  [ "$PID" -gt 0 ] 2>/dev/null || return 0',
        "  WAITED=0",
        '  while kill -0 "$PID" 2>/dev/null; do',
        '    if [ "$WAITED" -ge 60 ]; then',
        '      log "Timed out waiting for PID $PID to exit"',
        "      break",
        "    fi",
        "    sleep 0.5",
        "    WAITED=$((WAITED + 1))",
        "  done",
        "}",
        'wait_pid "$HOST_PID"',
        'wait_pid "$BRIDGE_PID"',
        'if [ ! -d "$NEW_APP" ]; then',
        '  log "ERROR: Staged app missing: $NEW_APP"',
        "  exit 1",
        "fi",
        'rm -rf "$BACKUP_APP"',
        'if [ -e "$TARGET_APP" ]; then',
        '  if ! mv "$TARGET_APP" "$BACKUP_APP"; then',
        '    log "ERROR: Failed to back up $TARGET_APP to $BACKUP_APP"',
        "    exit 1",
        "  fi",
        "fi",
        'if ! mv "$NEW_APP" "$TARGET_APP"; then',
        '  log "ERROR: Failed to move new app into $TARGET_APP; rolling back"',
        '  if [ -e "$BACKUP_APP" ]; then',
        '    mv "$BACKUP_APP" "$TARGET_APP" || log "ERROR: Rollback failed"',
        "  fi",
        "  exit 1",
        "fi",
        'rm -rf "$BACKUP_APP"',
        'touch "$TARGET_APP" 2>/dev/null || true',
        'LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"',
        'if [ "${SW_STUDIO_UPDATER_SKIP_RELAUNCH:-0}" != "1" ]; then',
        '  if [ -x "$LSREG" ]; then',
        '    "$LSREG" -f "$TARGET_APP" >> "$LOG_FILE" 2>&1 || true',
        "  fi",
        '  /usr/bin/open "$TARGET_APP" >> "$LOG_FILE" 2>&1 || log "WARN: open failed"',
        "fi",
        'rm -rf "$STAGE_DIR"',
        'log "Update completed successfully"',
        "exit 0",
        "",
    ]
    return "\n".join(lines)


def prepare_and_launch_macos_app_update(
    zip_path: Path,
    *,
    target_app_bundle: Path,
    host_pid: int,
    bridge_pid: Optional[int] = None,
    stage_dir: Optional[Path] = None,
    launch: bool = True,
) -> Path:
    """Validate, extract with ditto, generate LF apply script, and optionally launch detached."""
    zp = Path(zip_path)
    validate_zip_no_traversal(zp)

    target_app = Path(target_app_bundle).resolve()
    if target_app.suffix != ".app":
        raise ValueError(f"target_app_bundle must end with .app: {target_app}")
    parent_dir = target_app.parent
    if not parent_dir.is_dir() or not os.access(str(parent_dir), os.W_OK):
        raise PermissionError(f"目标应用目录不可写: {parent_dir}")

    if stage_dir is None:
        stage_root = Path(tempfile.mkdtemp(prefix="sw_studio_update_"))
    else:
        stage_root = Path(stage_dir)
        stage_root.mkdir(parents=True, exist_ok=True)
    extract_dir = stage_root / "extracted"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)

    ditto_bin = "/usr/bin/ditto"
    if os.path.isfile(ditto_bin) and os.access(ditto_bin, os.X_OK):
        proc = subprocess.run(
            [ditto_bin, "-x", "-k", str(zp), str(extract_dir)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"ditto 解压失败: {(proc.stderr or proc.stdout).strip()}")
    else:
        raise RuntimeError("未找到 /usr/bin/ditto，无法安全解压 macOS .app 更新包。")

    new_app = _find_extracted_app_bundle(extract_dir, target_app.name)
    _verify_app_info_plist(new_app)

    script_path = stage_root / "apply_sw_studio_update.sh"
    script_text = _build_macos_apply_script(
        new_app=new_app,
        target_app=target_app,
        stage_dir=stage_root,
        host_pid=int(host_pid),
        bridge_pid=bridge_pid,
    )
    with open(script_path, "wb") as fh:
        fh.write(script_text.encode("utf-8"))
    os.chmod(str(script_path), 0o700)

    if launch:
        subprocess.Popen(
            ["/bin/sh", str(script_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    return script_path


def _ps_quote(value: str) -> str:
    cleaned = str(value or "").replace("\x00", "").replace("\r", "").replace("\n", "")
    return "'" + cleaned.replace("'", "''") + "'"


def _build_windows_apply_script(
    *,
    installer_path: Path,
    stage_dir: Path,
    host_pid: int,
    bridge_pid: Optional[int],
    relaunch_exe: str,
) -> str:
    q_installer = _ps_quote(str(installer_path))
    q_stage = _ps_quote(str(stage_dir))
    q_relaunch = _ps_quote(str(relaunch_exe or ""))
    bridge_pid_val = int(bridge_pid) if bridge_pid and int(bridge_pid) > 0 else 0
    lines = [
        "$ErrorActionPreference = 'Continue'",
        "$LogFile = Join-Path $env:TEMP 'sw_studio_auto_update.log'",
        "function Write-UpdateLog([string]$msg) {",
        "  $ts = (Get-Date).ToString('yyyy-MM-ddTHH:mm:ss')",
        '  Add-Content -Path $LogFile -Value "$ts $msg" -Encoding UTF8',
        "}",
        f"$HostPid = {int(host_pid)}",
        f"$BridgePid = {bridge_pid_val}",
        f"$Installer = {q_installer}",
        f"$RelaunchExe = {q_relaunch}",
        f"$StageDir = {q_stage}",
        "Write-UpdateLog \"Starting Windows installer update: $Installer\"",
        "function Wait-PidExit([int]$targetPid) {",
        "  if ($targetPid -le 0) { return }",
        "  $waited = 0",
        "  while ($waited -lt 60) {",
        "    $proc = Get-Process -Id $targetPid -ErrorAction SilentlyContinue",
        "    if (-not $proc) { break }",
        "    Start-Sleep -Milliseconds 500",
        "    $waited++",
        "  }",
        "}",
        "Wait-PidExit $HostPid",
        "Wait-PidExit $BridgePid",
        "if (-not (Test-Path -LiteralPath $Installer)) {",
        '  $err = "Installer not found: $Installer"',
        "  Write-UpdateLog \"ERROR: $err\"",
        "  Add-Type -AssemblyName System.Windows.Forms",
        "  [System.Windows.Forms.MessageBox]::Show($err, 'SW Studio Update Error') | Out-Null",
        "  exit 1",
        "}",
        "& $Installer /S",
        "$exitCode = $LASTEXITCODE",
        "if ($exitCode -ne 0) {",
        '  $err = "Installer exited with code $exitCode"',
        "  Write-UpdateLog \"ERROR: $err\"",
        "  Add-Type -AssemblyName System.Windows.Forms",
        "  [System.Windows.Forms.MessageBox]::Show($err, 'SW Studio Update Error') | Out-Null",
        "  exit $exitCode",
        "}",
        "if ($RelaunchExe -and (Test-Path -LiteralPath $RelaunchExe)) {",
        "  Start-Process -FilePath $RelaunchExe | Out-Null",
        "}",
        "if (Test-Path -LiteralPath $StageDir) {",
        "  Remove-Item -LiteralPath $StageDir -Recurse -Force -ErrorAction SilentlyContinue",
        "}",
        'Write-UpdateLog "Windows update completed successfully"',
        "exit 0",
        "",
    ]
    return "\r\n".join(lines)


def prepare_and_launch_windows_installer_update(
    installer_path: Path,
    *,
    host_pid: int,
    bridge_pid: Optional[int] = None,
    relaunch_exe: str = "",
    stage_dir: Optional[Path] = None,
    launch: bool = True,
) -> Path:
    """Generate CRLF UTF-8-BOM PowerShell installer script and optionally launch hidden."""
    inst = Path(installer_path)
    if stage_dir is None:
        stage_root = Path(tempfile.mkdtemp(prefix="sw_studio_win_update_"))
    else:
        stage_root = Path(stage_dir)
        stage_root.mkdir(parents=True, exist_ok=True)

    script_path = stage_root / "apply_sw_studio_update.ps1"
    script_text = _build_windows_apply_script(
        installer_path=inst,
        stage_dir=stage_root,
        host_pid=int(host_pid),
        bridge_pid=bridge_pid,
        relaunch_exe=relaunch_exe,
    )
    with open(script_path, "wb") as fh:
        fh.write(b"\xef\xbb\xbf" + script_text.encode("utf-8"))

    if launch:
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        create_new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=create_no_window | create_new_group,
            close_fds=True,
        )
    return script_path
