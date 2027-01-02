"""GitHub Releases version checker and one-click auto-updater (supports both frozen .exe and source runs).

Strictly headless: zero PySide6/shiboken6 imports.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Sequence, Tuple, TypeVar

try:
    import httpx  # type: ignore[import-not-found]
except ImportError:
    try:
        import httpx2 as httpx  # type: ignore[import-not-found]
    except ImportError:
        httpx = None  # type: ignore[assignment]

from .version import (
    APP_VERSION,
    GITHUB_LATEST_RELEASE_API,
    GITHUB_RELEASES_API,
    GITHUB_RELEASES_URL,
    compare_versions,
    is_newer_version,
    is_prerelease_version,
)


_SUPPORTED_PROXY_SCHEMES: Tuple[str, ...] = ("http", "https", "socks5", "socks5h")
_SOCKS_PROXY_SCHEMES: Tuple[str, ...] = ("socks5", "socks5h")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ENV_PROXY_KEYS: Tuple[str, ...] = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)
_SYS_PROXY_KEYS: Tuple[str, ...] = ("https", "http", "all", "socks5", "socks5h")
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s]+)@")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_T = TypeVar("_T")


class _HTTPStatusException(RuntimeError):
    """Unified HTTP 4xx/5xx status error across httpx/httpx2 and urllib."""

    def __init__(self, status_code: int, message: str = "") -> None:
        self.status_code = int(status_code)
        super().__init__(message or f"HTTP {self.status_code}")


class _MissingSocksDependencyError(RuntimeError):
    """Raised when a SOCKS5 proxy is configured but httpx/socksio support is unavailable."""


@dataclass
class UpdateInfo:
    version: str
    tag_name: str
    name: str
    html_url: str
    release_notes: str
    published_at: str
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    sha256_url: str = ""
    zipball_url: str = ""
    is_prerelease: bool = False


def is_frozen_app() -> bool:
    return bool(getattr(sys, "frozen", False))


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def _normalize_proxy_url(raw: object) -> str:
    """Strip a proxy string and prepend http:// when scheme is omitted."""
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    if not val:
        return ""
    if "://" not in val:
        val = f"http://{val}"
    return val


def _split_proxy_authority(raw: str) -> Tuple[str, str, str]:
    """Split a raw proxy string into (scheme_prefix, authority, suffix) without urlsplit failures."""
    s = str(raw or "").strip()
    if not s:
        return "", "", ""
    first_delim = len(s)
    for ch in ("/", "?", "#"):
        pos = s.find(ch)
        if pos != -1 and pos < first_delim:
            first_delim = pos
    scheme_idx = s.find("://")
    if scheme_idx != -1 and scheme_idx < first_delim:
        prefix = s[: scheme_idx + 3]
        rest = s[scheme_idx + 3 :]
    else:
        prefix = ""
        rest = s
    cut = len(rest)
    for ch in ("/", "?", "#"):
        pos = rest.find(ch)
        if pos != -1 and pos < cut:
            cut = pos
    return prefix, rest[:cut], rest[cut:]


def _redact_proxy_url(proxy_url: str) -> str:
    """Remove any userinfo@ credentials from a proxy URL (even if scheme-less or malformed)."""
    s = str(proxy_url or "").strip()
    if not s:
        return ""
    scheme_prefix, authority, suffix = _split_proxy_authority(s)
    if "@" in authority:
        host_port = authority.rsplit("@", 1)[1]
        return f"{scheme_prefix}{host_port}{suffix}"
    return _URL_USERINFO_RE.sub(r"\1", s)


def _redact_error_text(text: str, proxy_urls: Sequence[str] = ()) -> str:
    """Ensure proxy credentials never leak in raised or returned error strings."""
    out = str(text or "")
    seen_variants: set[str] = set()
    for raw_p in proxy_urls:
        raw_s = str(raw_p or "").strip()
        if not raw_s:
            continue
        variants = [raw_s]
        norm_s = _normalize_proxy_url(raw_s)
        if norm_s and norm_s != raw_s:
            variants.append(norm_s)
        for p in variants:
            if p in seen_variants:
                continue
            seen_variants.add(p)
            redacted = _redact_proxy_url(p)
            if p != redacted:
                out = out.replace(p, redacted)
            _prefix, authority, _suffix = _split_proxy_authority(p)
            userinfo = authority.rsplit("@", 1)[0] if "@" in authority else ""
            if not userinfo:
                try:
                    parsed = urllib.parse.urlsplit(p)
                    if "@" in parsed.netloc:
                        userinfo = parsed.netloc.rsplit("@", 1)[0]
                except ValueError:
                    userinfo = ""
            if userinfo:
                out = out.replace(userinfo + "@", "")
                pw_candidates: set[str] = set()
                if ":" in userinfo:
                    pw_candidates.add(userinfo.split(":", 1)[1])
                    pw_candidates.add(userinfo.rsplit(":", 1)[1])
                try:
                    parsed_pw = urllib.parse.urlsplit(p).password
                    if parsed_pw:
                        pw_candidates.add(parsed_pw)
                except ValueError:
                    pass
                for pw in list(pw_candidates):
                    unquoted = urllib.parse.unquote(pw)
                    if unquoted:
                        pw_candidates.add(unquoted)
                for pw in sorted(pw_candidates, key=len, reverse=True):
                    if len(pw) >= 3:
                        out = out.replace(pw, "[REDACTED]")
    return _URL_USERINFO_RE.sub(r"\1", out)


def _socks_to_loopback_http(proxy_url: str) -> Optional[str]:
    """Convert loopback socks5/socks5h proxy (e.g. Clash mixed port) to http:// fallback."""
    try:
        parsed = urllib.parse.urlsplit(proxy_url)
        port = parsed.port
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if scheme not in _SOCKS_PROXY_SCHEMES or host not in _LOOPBACK_HOSTS or port is None or port <= 0:
        return None
    return urllib.parse.urlunsplit(("http", parsed.netloc, parsed.path, parsed.query, parsed.fragment))


def _append_proxy_candidate(candidates: List[str], seen: set[str], raw: object) -> bool:
    norm = _normalize_proxy_url(raw)
    if not norm:
        return False
    try:
        parsed = urllib.parse.urlsplit(norm)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    if scheme not in _SUPPORTED_PROXY_SCHEMES or not host:
        return False
    if norm not in seen:
        seen.add(norm)
        candidates.append(norm)
    if scheme in _SOCKS_PROXY_SCHEMES:
        loopback_http = _socks_to_loopback_http(norm)
        if loopback_http and loopback_http not in seen:
            seen.add(loopback_http)
            candidates.append(loopback_http)
    return True


def _extract_mapping_proxies(raw_map: object, candidates: List[str], seen: set[str]) -> None:
    if not isinstance(raw_map, dict):
        return
    lowered = {str(k).lower(): v for k, v in raw_map.items() if isinstance(k, str)}
    for key in _SYS_PROXY_KEYS:
        if key in lowered:
            _append_proxy_candidate(candidates, seen, lowered[key])


def _resolve_proxy_candidates(http_proxy: str = "") -> List[str]:
    """Resolve ordered, deduplicated outbound proxy candidates with loopback socks5->http fallback."""
    candidates: List[str] = []
    seen: set[str] = set()

    explicit = (http_proxy or "").strip()
    if explicit:
        if not _append_proxy_candidate(candidates, seen, explicit):
            raise ValueError(f"不支持或无效的代理配置：{_redact_proxy_url(explicit)}")
        return candidates

    for env_key in _ENV_PROXY_KEYS:
        raw_val = (os.environ.get(env_key) or "").strip()
        if raw_val:
            _append_proxy_candidate(candidates, seen, raw_val)
    if candidates:
        return candidates

    try:
        sys_proxies = urllib.request.getproxies()
    except Exception:
        sys_proxies = {}
    _extract_mapping_proxies(sys_proxies, candidates, seen)

    # If getproxies() short-circuited on non-HTTP/NO_PROXY env keys (non-empty dict yielding no proxy),
    # explicitly probe the Windows registry (or macOS sysconf) fallback.
    if not candidates and isinstance(sys_proxies, dict) and bool(sys_proxies):
        os_getter = getattr(urllib.request, "getproxies_registry", None) or getattr(
            urllib.request, "getproxies_macosx_sysconf", None
        )
        if callable(os_getter):
            try:
                os_proxies = os_getter()
            except Exception:
                os_proxies = {}
            _extract_mapping_proxies(os_proxies, candidates, seen)

    return candidates


def _proxy_attempt_plan(url: str, http_proxy: str = "") -> List[Optional[str]]:
    """Build ordered proxy attempts; loopback targets with empty http_proxy always connect directly."""
    if _is_loopback_url(url) and not (http_proxy or "").strip():
        return [None]
    candidates = _resolve_proxy_candidates(http_proxy)
    return list(candidates) if candidates else [None]


def _is_socks_proxy(proxy_url: Optional[str]) -> bool:
    if not proxy_url:
        return False
    return proxy_url.strip().lower().startswith(("socks5://", "socks5h://"))


def _missing_socks_error(proxy_url: str, *, missing_httpx: bool = False) -> _MissingSocksDependencyError:
    safe_proxy = _redact_proxy_url(proxy_url)
    pkg_hint = "httpx/socksio" if missing_httpx else "socksio"
    return _MissingSocksDependencyError(
        f"检测到 SOCKS5 代理 ({safe_proxy})，但当前 Python 环境缺少 {pkg_hint} 依赖，"
        "无法通过 SOCKS5 代理访问 GitHub。请安装 socksio，或改用 HTTP 代理（如 http://127.0.0.1:7897）。"
    )


def _build_urllib_opener(proxy_url: Optional[str]) -> urllib.request.OpenerDirector:
    """Build a urllib opener; strictly forbids passing socks5:// into ProxyHandler."""
    if proxy_url is None:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    if _is_socks_proxy(proxy_url):
        raise _missing_socks_error(proxy_url, missing_httpx=True)
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )


def _http_get_bytes_once(
    url: str,
    headers: Dict[str, str],
    timeout_s: float,
    proxy_url: Optional[str],
) -> bytes:
    if _is_socks_proxy(proxy_url) and httpx is None:
        raise _missing_socks_error(proxy_url or "", missing_httpx=True)

    if httpx is not None:
        try:
            client_cm = httpx.Client(
                timeout=timeout_s,
                proxy=proxy_url,
                follow_redirects=True,
                trust_env=False,
            )
        except ImportError as exc:
            if _is_socks_proxy(proxy_url) or "socks" in str(exc).lower():
                raise _missing_socks_error(proxy_url or "") from None
            raise
        with client_cm as client:
            resp = client.get(url, headers=headers)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code >= 400:
                raise _HTTPStatusException(status_code, f"HTTP {status_code}")
            return bytes(resp.content)

    opener = _build_urllib_opener(proxy_url)
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise _HTTPStatusException(exc.code, f"HTTP {exc.code}") from None


def _run_with_proxy_fallback(
    url: str,
    http_proxy: str,
    fn: Callable[[Optional[str]], _T],
    *,
    cleanup_on_error: Optional[Callable[[], None]] = None,
) -> _T:
    """Execute an HTTP operation across proxy candidates while preserving HTTP errors & socksio guidance."""
    attempts = _proxy_attempt_plan(url, http_proxy=http_proxy)
    attempted_proxies = [p for p in attempts if p]
    if http_proxy and http_proxy.strip():
        attempted_proxies.append(http_proxy.strip())

    missing_socks_exc: Optional[_MissingSocksDependencyError] = None
    last_exc: Optional[Exception] = None
    for proxy_url in attempts:
        try:
            return fn(proxy_url)
        except _HTTPStatusException:
            if cleanup_on_error is not None:
                cleanup_on_error()
            # Valid HTTP error status from the remote server: do NOT retry other proxy candidates.
            raise
        except _MissingSocksDependencyError as exc:
            if missing_socks_exc is None:
                missing_socks_exc = exc
            last_exc = exc
        except Exception as exc:
            last_exc = exc

    if cleanup_on_error is not None:
        cleanup_on_error()

    if missing_socks_exc is not None:
        socks_msg = _redact_error_text(str(missing_socks_exc), attempted_proxies)
        if last_exc is not None and last_exc is not missing_socks_exc:
            raise RuntimeError(f"{socks_msg}（已自动尝试同端口本地 HTTP 代理回退亦不可用）") from None
        raise RuntimeError(socks_msg) from None

    assert last_exc is not None
    raise RuntimeError(_redact_error_text(str(last_exc), attempted_proxies)) from None


def _http_get_bytes(url: str, timeout_s: float = 15.0, http_proxy: str = "") -> bytes:
    headers = {
        "User-Agent": f"Blueprint2SolidWorksStudio/{APP_VERSION}",
        "Accept": "application/vnd.github+json",
    }
    return _run_with_proxy_fallback(
        url,
        http_proxy,
        lambda proxy_url: _http_get_bytes_once(
            url,
            headers=headers,
            timeout_s=timeout_s,
            proxy_url=proxy_url,
        ),
    )


def _download_file_once(
    url: str,
    dest_path: Path,
    headers: Dict[str, str],
    timeout_s: float,
    proxy_url: Optional[str],
    progress_cb: Optional[Callable[[int, int, str], None]],
    stage_label: str,
) -> Path:
    if _is_socks_proxy(proxy_url) and httpx is None:
        raise _missing_socks_error(proxy_url or "", missing_httpx=True)

    if httpx is not None:
        try:
            client_cm = httpx.Client(
                timeout=timeout_s,
                proxy=proxy_url,
                follow_redirects=True,
                trust_env=False,
            )
        except ImportError as exc:
            if _is_socks_proxy(proxy_url) or "socks" in str(exc).lower():
                raise _missing_socks_error(proxy_url or "") from None
            raise
        with client_cm as client:
            with client.stream("GET", url, headers=headers) as resp:
                status_code = int(getattr(resp, "status_code", 0) or 0)
                if status_code >= 400:
                    raise _HTTPStatusException(status_code, f"HTTP {status_code}")
                raw_len = resp.headers.get("Content-Length") or resp.headers.get("content-length") or "0"
                try:
                    total = int(raw_len)
                except ValueError:
                    total = 0
                done = 0
                with open(dest_path, "wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=128 * 1024):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        done += len(chunk)
                        if progress_cb:
                            progress_cb(done, total, stage_label)
        return dest_path

    opener = _build_urllib_opener(proxy_url)
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            try:
                total = int(resp.headers.get("Content-Length") or 0)
            except ValueError:
                total = 0
            done = 0
            with open(dest_path, "wb") as fh:
                while True:
                    chunk = resp.read(128 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    done += len(chunk)
                    if progress_cb:
                        progress_cb(done, total, stage_label)
    except urllib.error.HTTPError as exc:
        raise _HTTPStatusException(exc.code, f"HTTP {exc.code}") from None
    return dest_path


def _download_file(
    url: str,
    dest_path: Path,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    http_proxy: str = "",
    stage_label: str = "正在下载更新包...",
) -> Path:
    headers = {"User-Agent": f"Blueprint2SolidWorksStudio/{APP_VERSION}"}

    def _cleanup_partial() -> None:
        if dest_path.exists():
            try:
                dest_path.unlink()
            except OSError:
                pass

    return _run_with_proxy_fallback(
        url,
        http_proxy,
        lambda proxy_url: _download_file_once(
            url,
            dest_path=dest_path,
            headers=headers,
            timeout_s=120.0,
            proxy_url=proxy_url,
            progress_cb=progress_cb,
            stage_label=stage_label,
        ),
        cleanup_on_error=_cleanup_partial,
    )


def parse_release_payload(data: dict) -> UpdateInfo:
    tag = str(data.get("tag_name") or "").strip()
    ver = tag.lstrip("vV") or "0.0.0"
    assets = data.get("assets") or []

    asset_name = ""
    asset_url = ""
    asset_size = 0
    sha256_url = ""

    sha256_assets = []
    # Prefer Windows portable zip asset (e.g. Blueprint2SolidWorksStudio-v1.3.0-win64.zip)
    for a in assets:
        nm = str(a.get("name") or "")
        low = nm.lower()
        if low.endswith(".zip") and ("win" in low or "blueprint" in low or not asset_url):
            asset_name = nm
            asset_url = str(a.get("browser_download_url") or "")
            asset_size = int(a.get("size") or 0)
        elif low.endswith(".sha256") or low.endswith(".sha256.txt"):
            sha256_assets.append((low, str(a.get("browser_download_url") or "")))

    if asset_name:
        target_low = asset_name.lower()
        for nm_low, url in sha256_assets:
            if nm_low in (f"{target_low}.sha256", f"{target_low}.sha256.txt"):
                sha256_url = url
                break
    if not sha256_url and len(sha256_assets) == 1:
        sha256_url = sha256_assets[0][1]

    return UpdateInfo(
        version=ver,
        tag_name=tag or f"v{ver}",
        name=str(data.get("name") or tag or f"v{ver}"),
        html_url=str(data.get("html_url") or GITHUB_RELEASES_URL),
        release_notes=str(data.get("body") or "暂无更新说明。").strip(),
        published_at=str(data.get("published_at") or "")[:10],
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=asset_size,
        sha256_url=sha256_url,
        zipball_url=str(data.get("zipball_url") or ""),
        is_prerelease=bool(data.get("prerelease", False)) or is_prerelease_version(ver),
    )


def _select_best_release(payload: object, *, want_pre: bool) -> Optional[UpdateInfo]:
    if isinstance(payload, dict):
        if bool(payload.get("draft", False)):
            return None
        info = parse_release_payload(payload)
        if not want_pre and info.is_prerelease:
            return None
        return info

    if isinstance(payload, list):
        candidates: List[UpdateInfo] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            if bool(item.get("draft", False)):
                continue
            if not str(item.get("tag_name") or "").strip():
                continue
            info = parse_release_payload(item)
            if not want_pre and info.is_prerelease:
                continue
            candidates.append(info)
        if not candidates:
            return None
        best = candidates[0]
        for cand in candidates[1:]:
            if compare_versions(cand.version, best.version) > 0:
                best = cand
        return best

    raise RuntimeError("GitHub Releases API 返回格式无效。")


def check_for_updates(
    current_version: str = APP_VERSION,
    timeout_s: float = 10.0,
    http_proxy: str = "",
    include_prereleases: Optional[bool] = None,
    *,
    api_url_override: str = "",
) -> Tuple[bool, Optional[UpdateInfo], str]:
    """Query GitHub Releases endpoint (stable latest or full list including prereleases).

    Returns (has_update, UpdateInfo_or_None, human_readable_message).
    """
    want_pre = (
        is_prerelease_version(current_version)
        if include_prereleases is None
        else (bool(include_prereleases) or is_prerelease_version(current_version))
    )
    api_url = (
        api_url_override.strip()
        if api_url_override and api_url_override.strip()
        else (GITHUB_RELEASES_API if want_pre else GITHUB_LATEST_RELEASE_API)
    )
    try:
        raw = _http_get_bytes(api_url, timeout_s=timeout_s, http_proxy=http_proxy)
        data = json.loads(raw.decode("utf-8"))
        info = _select_best_release(data, want_pre=want_pre)
        if info is None:
            return False, None, f"当前版本 v{current_version}（GitHub 尚未发布正式 Release）"
        if is_newer_version(info.version, current_version):
            if info.is_prerelease:
                return True, info, f"发现预发布测试版 v{info.version}（当前 v{current_version}）"
            return True, info, f"发现新版本 v{info.version}（当前 v{current_version}）"
        return False, info, f"当前已是最新版本 v{current_version}（云端最新 {info.tag_name}）"
    except (_HTTPStatusException, urllib.error.HTTPError) as e:
        code = e.status_code if isinstance(e, _HTTPStatusException) else e.code
        if code == 404:
            return False, None, f"当前版本 v{current_version}（GitHub 尚未发布正式 Release）"
        if code == 403:
            return False, None, "GitHub API 访问频次受限，请稍后再试或直接访问 Releases 页面。"
        return False, None, f"检查更新失败（HTTP {code}）"
    except Exception as e:
        safe_err = _redact_error_text(str(e), [http_proxy] if http_proxy else ())
        return False, None, f"检查更新失败：{safe_err}"


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _build_ps_common_functions() -> str:
    """Emit shared PowerShell logging and error-dialog helpers (defined before wait block)."""
    return (
        "function Write-UpdateLog([string]$msg) {\r\n"
        "  try {\r\n"
        "    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss.fff')\r\n"
        "    $dir = [System.IO.Path]::GetDirectoryName($logPath)\r\n"
        "    if ($dir -and -not [System.IO.Directory]::Exists($dir)) {\r\n"
        "      [System.IO.Directory]::CreateDirectory($dir) | Out-Null\r\n"
        "    }\r\n"
        "    $enc = New-Object System.Text.UTF8Encoding($false)\r\n"
        "    [System.IO.File]::AppendAllText($logPath, ('[' + $ts + '] ' + $msg + [Environment]::NewLine), $enc)\r\n"
        "  } catch {}\r\n"
        "}\r\n"
        "function Show-UpdateError([string]$msg) {\r\n"
        "  try {\r\n"
        "    Add-Type -AssemblyName System.Windows.Forms\r\n"
        "    [System.Windows.Forms.MessageBox]::Show($msg, '自动更新失败', 'OK', 'Error') | Out-Null\r\n"
        "  } catch {\r\n"
        "    try { (New-Object -ComObject WScript.Shell).Popup($msg, 0, '自动更新失败', 16) | Out-Null } catch {}\r\n"
        "  }\r\n"
        "}\r\n"
    )


def _build_wait_block(wait_pid: int) -> str:
    """Emit safe process-wait lines; skip Wait-Process when pid <= 0 (PID 0 is System Idle Process)."""
    if wait_pid > 0:
        return (
            f"Write-UpdateLog 'Waiting for PID {wait_pid} to exit (timeout 45s)...'\r\n"
            "try {\r\n"
            f"  Wait-Process -Id {wait_pid} -Timeout 45 -ErrorAction SilentlyContinue\r\n"
            "} catch {\r\n"
            "  Write-UpdateLog ('Wait-Process notice: ' + $_.Exception.Message)\r\n"
            "}\r\n"
            "$waitDeadline = [DateTime]::UtcNow.AddSeconds(10)\r\n"
            "$waitChecks = 0\r\n"
            "while ($waitChecks -lt 40 -and [DateTime]::UtcNow -lt $waitDeadline) {\r\n"
            f"  $stillAlive = Get-Process -Id {wait_pid} -ErrorAction SilentlyContinue\r\n"
            "  if (-not $stillAlive) { break }\r\n"
            "  Start-Sleep -Milliseconds 250\r\n"
            "  $waitChecks++\r\n"
            "}\r\n"
            f"if (Get-Process -Id {wait_pid} -ErrorAction SilentlyContinue) {{\r\n"
            f"  Write-UpdateLog 'Warning: PID {wait_pid} still running after wait timeout; proceeding with robocopy retries.'\r\n"
            "} else {\r\n"
            f"  Write-UpdateLog 'PID {wait_pid} exited cleanly.'\r\n"
            "}\r\n"
            "Start-Sleep -Milliseconds 800\r\n"
            "Write-UpdateLog 'Post-exit handle release delay complete.'\r\n"
        )
    return (
        f"Write-UpdateLog 'Skipping PID wait (wait_pid={wait_pid}).'\r\n"
        "Start-Sleep -Milliseconds 600\r\n"
    )


def _safe_extract_zip(zf: zipfile.ZipFile, extract_dir: Path) -> None:
    """Safely extract zip members, rejecting absolute paths, drive prefixes, and Zip Slip traversal."""
    root = extract_dir.resolve()
    for info in zf.infolist():
        raw_name = info.filename.replace("\\", "/")
        if not raw_name or raw_name.startswith("/"):
            raise RuntimeError(f"更新包包含不安全的绝对路径: {info.filename}")
        parts = raw_name.split("/")
        if ":" in parts[0]:
            raise RuntimeError(f"更新包包含不安全的盘符路径: {info.filename}")
        rel_path = PurePosixPath(raw_name)
        if rel_path.is_absolute():
            raise RuntimeError(f"更新包包含不安全的绝对路径: {info.filename}")
        target = (root / Path(*rel_path.parts)).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise RuntimeError(f"更新包包含越界路径 (Zip Slip): {info.filename}") from exc
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info, "r") as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)


def _verify_sha256(file_path: Path, sha256_url: str, http_proxy: str = "") -> None:
    raw = _http_get_bytes(sha256_url, timeout_s=15.0, http_proxy=http_proxy).decode("utf-8", errors="replace").strip()
    tokens = raw.split()
    expected = tokens[0].strip().lower() if tokens else ""
    if not _SHA256_HEX_RE.fullmatch(expected):
        raise RuntimeError("更新包 SHA-256 校验文件内容为空或格式无效，已中止安装。")
    h = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for block in iter(lambda: fh.read(256 * 1024), b""):
            h.update(block)
    actual = h.hexdigest().lower()
    if actual != expected:
        raise RuntimeError(f"更新包 SHA-256 校验不匹配（期望 {expected[:12]}...，实际 {actual[:12]}...），已中止安装。")


def _find_extracted_root(extract_dir: Path) -> Path:
    entries = [p for p in extract_dir.iterdir() if p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return extract_dir


def download_and_prepare_update(
    info: UpdateInfo,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    http_proxy: str = "",
    *,
    wait_pid: Optional[int] = None,
    target_app_dir: Optional[Path] = None,
    launch_exe_override: Optional[str] = None,
    stage_root_override: Optional[Path] = None,
    log_path_override: Optional[Path] = None,
) -> Tuple[str, str]:
    """Download and stage the update cleanly for either frozen .exe mode or source mode.

    Returns (mode, launcher_script_path) where mode is 'frozen_ps1' or 'source_ps1'.
    Caller should launch the returned PowerShell script and immediately quit the GUI.
    """
    stage_root = (
        Path(stage_root_override)
        if stage_root_override is not None
        else (Path(tempfile.gettempdir()) / "bp2sw_auto_update")
    )
    if stage_root.exists():
        shutil.rmtree(stage_root, ignore_errors=True)
    stage_root.mkdir(parents=True, exist_ok=True)
    extract_dir = stage_root / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)

    log_path = (
        Path(log_path_override).resolve()
        if log_path_override is not None
        else (Path(tempfile.gettempdir()) / "bp2sw_auto_update.log")
    )
    common_funcs = _build_ps_common_functions()
    effective_wait_pid = os.getpid() if wait_pid is None else int(wait_pid)
    wait_block = _build_wait_block(effective_wait_pid)

    if is_frozen_app():
        if not info.asset_url:
            raise RuntimeError("该 Release 未附带 Windows 便携版 .zip 程序包，请前往 GitHub 页面手动下载。")
        if not info.sha256_url:
            raise RuntimeError("该 Release 缺少 .sha256 校验文件，已出于安全原因中止自动更新，请前往 GitHub 页面手动下载。")
        safe_tag = re.sub(r"[^0-9A-Za-z._-]", "_", info.tag_name or "latest").strip(".") or "latest"
        raw_asset = Path((info.asset_name or "").replace("\\", "/")).name
        safe_asset = re.sub(r"[^0-9A-Za-z._-]", "_", raw_asset).strip(".") if raw_asset else ""
        if not safe_asset or safe_asset in (".", ".."):
            safe_asset = f"update_{safe_tag}.zip"
        zip_path = stage_root / safe_asset
        if not zip_path.resolve().is_relative_to(stage_root.resolve()):
            raise RuntimeError(f"更新包文件名不安全: {info.asset_name}")
        _download_file(info.asset_url, zip_path, progress_cb=progress_cb, http_proxy=http_proxy)
        if progress_cb:
            progress_cb(100, 100, "正在校验 SHA-256 完整性...")
        _verify_sha256(zip_path, info.sha256_url, http_proxy=http_proxy)

        if progress_cb:
            progress_cb(100, 100, "正在解压新版程序...")
        with zipfile.ZipFile(zip_path, "r") as zf:
            _safe_extract_zip(zf, extract_dir)
        src_dir = _find_extracted_root(extract_dir)
        app_dir = (
            Path(target_app_dir).resolve()
            if target_app_dir is not None
            else Path(sys.executable).resolve().parent
        )
        if launch_exe_override:
            launch_exe = str(launch_exe_override)
        else:
            exe_name = Path(sys.executable).name
            cand_exes = list(src_dir.glob("*.exe"))
            launch_exe = str(app_dir / (cand_exes[0].name if cand_exes else exe_name))

        ps1_path = stage_root / "apply_update.ps1"
        ps1_content = (
            "$ErrorActionPreference = 'Stop'\r\n"
            f"$src = {_ps_quote(str(src_dir))}\r\n"
            f"$dst = {_ps_quote(str(app_dir))}\r\n"
            f"$launchExe = {_ps_quote(launch_exe)}\r\n"
            f"$stageRoot = {_ps_quote(str(stage_root))}\r\n"
            f"$logPath = {_ps_quote(str(log_path))}\r\n"
            f"{common_funcs}"
            'Write-UpdateLog ("=== Auto-update (frozen) started: pid=$PID src=" + $src + " dst=" + $dst + " ===")\r\n'
            f"{wait_block}"
            "try {\r\n"
            "  $srcInternal = Join-Path $src '_internal'\r\n"
            "  $dstInternal = Join-Path $dst '_internal'\r\n"
            "  if (Test-Path -LiteralPath $srcInternal) {\r\n"
            "    & robocopy $srcInternal $dstInternal /MIR /R:12 /W:1 /NFL /NDL /NJH /NJS | Out-Null\r\n"
            "    $rcInternal = $LASTEXITCODE\r\n"
            '    Write-UpdateLog ("robocopy _internal exit=" + $rcInternal)\r\n'
            '    if ($rcInternal -ge 8) { throw "更新 _internal 目录失败 (robocopy exit=$rcInternal)" }\r\n'
            "  }\r\n"
            "  & robocopy $src $dst /E /XD _internal /R:12 /W:1 /NFL /NDL /NJH /NJS | Out-Null\r\n"
            "  $rcMain = $LASTEXITCODE\r\n"
            '  Write-UpdateLog ("robocopy root exit=" + $rcMain)\r\n'
            '  if ($rcMain -ge 8) { throw "更新程序文件失败 (robocopy exit=$rcMain)" }\r\n'
            '  Write-UpdateLog ("Launching updated app: " + $launchExe + " (WorkingDirectory=" + $dst + ")")\r\n'
            "  Start-Process -FilePath $launchExe -WorkingDirectory $dst | Out-Null\r\n"
            '  Write-UpdateLog ("Cleaning stage directory: " + $stageRoot)\r\n'
            "  Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction SilentlyContinue\r\n"
            "  Write-UpdateLog 'Auto-update (frozen) completed successfully.'\r\n"
            "  exit 0\r\n"
            "} catch {\r\n"
            "  $errMsg = $_.Exception.Message\r\n"
            '  Write-UpdateLog ("ERROR: " + $errMsg)\r\n'
            "  Show-UpdateError ($errMsg + [Environment]::NewLine + [Environment]::NewLine + '更新日志：' + $logPath)\r\n"
            "  exit 1\r\n"
            "}\r\n"
        )
        ps1_path.write_text(ps1_content, encoding="utf-8-sig")
        return "frozen_ps1", str(ps1_path)

    # Source / venv mode: pull official GitHub tag zipball and safely update code files (preserving .venv & user config!)
    if not info.zipball_url:
        raise RuntimeError("该 Release 缺少源码包下载地址。")
    safe_tag = re.sub(r"[^0-9A-Za-z._-]", "_", info.tag_name or "latest").strip(".") or "latest"
    zip_path = stage_root / f"source_{safe_tag}.zip"
    if not zip_path.resolve().is_relative_to(stage_root.resolve()):
        raise RuntimeError(f"更新标签名不安全: {info.tag_name}")
    _download_file(
        info.zipball_url,
        zip_path,
        progress_cb=progress_cb,
        http_proxy=http_proxy,
        stage_label="正在拉取最新版本源码...",
    )
    if progress_cb:
        progress_cb(100, 100, "正在解压更新文件...")
    with zipfile.ZipFile(zip_path, "r") as zf:
        _safe_extract_zip(zf, extract_dir)
    src_dir = _find_extracted_root(extract_dir)
    proj_dir = (
        Path(target_app_dir).resolve()
        if target_app_dir is not None
        else Path(__file__).resolve().parent.parent
    )

    # Copy only safe code/asset paths so .venv and user state are never touched
    ps1_path = stage_root / "apply_source_update.ps1"
    py_exe = Path(sys.executable).resolve()
    main_py = proj_dir / "main.py"
    if launch_exe_override:
        launch_block = (
            f"  Write-UpdateLog ('Launching updated app: ' + {_ps_quote(str(launch_exe_override))} + ' (WorkingDirectory=' + $dst + ')')\r\n"
            f"  Start-Process -FilePath {_ps_quote(str(launch_exe_override))} -WorkingDirectory $dst | Out-Null\r\n"
        )
    else:
        launch_block = (
            "  Write-UpdateLog ('Launching updated app: ' + $pyExe + ' ' + $mainPy + ' (WorkingDirectory=' + $dst + ')')\r\n"
            "  Start-Process -FilePath $pyExe -ArgumentList ('\"' + $mainPy + '\"') -WorkingDirectory $dst | Out-Null\r\n"
        )

    ps1_content = (
        "$ErrorActionPreference = 'Stop'\r\n"
        f"$src = {_ps_quote(str(src_dir))}\r\n"
        f"$dst = {_ps_quote(str(proj_dir))}\r\n"
        f"$pyExe = {_ps_quote(str(py_exe))}\r\n"
        f"$mainPy = {_ps_quote(str(main_py))}\r\n"
        f"$stageRoot = {_ps_quote(str(stage_root))}\r\n"
        f"$logPath = {_ps_quote(str(log_path))}\r\n"
        f"{common_funcs}"
        'Write-UpdateLog ("=== Auto-update (source) started: pid=$PID src=" + $src + " dst=" + $dst + " ===")\r\n'
        f"{wait_block}"
        "try {\r\n"
        "  foreach ($sub in @('bp2sw', 'mfg_quote', 'assets', 'tests')) {\r\n"
        "    $sSub = Join-Path $src $sub\r\n"
        "    $dSub = Join-Path $dst $sub\r\n"
        "    if (Test-Path -LiteralPath $sSub) {\r\n"
        "      & robocopy $sSub $dSub /MIR /R:12 /W:1 /NFL /NDL /NJH /NJS | Out-Null\r\n"
        "      $rcSub = $LASTEXITCODE\r\n"
        '      Write-UpdateLog ("robocopy " + $sub + " exit=" + $rcSub)\r\n'
        '      if ($rcSub -ge 8) { throw "同步目录 $sub 失败 (robocopy exit=$rcSub)" }\r\n'
        "    }\r\n"
        "  }\r\n"
        "  $sCfg = Join-Path $src 'config'\r\n"
        "  $dCfg = Join-Path $dst 'config'\r\n"
        "  if (Test-Path -LiteralPath $sCfg) {\r\n"
        "    if (-not (Test-Path -LiteralPath $dCfg)) {\r\n"
        "      New-Item -ItemType Directory -Path $dCfg -Force | Out-Null\r\n"
        "    }\r\n"
        "    Get-ChildItem -LiteralPath $sCfg -Filter '*.json' -File | ForEach-Object {\r\n"
        "      $dstJson = Join-Path $dCfg $_.Name\r\n"
        "      if (-not (Test-Path -LiteralPath $dstJson)) {\r\n"
        "        Copy-Item -LiteralPath $_.FullName -Destination $dstJson\r\n"
        "      }\r\n"
        "    }\r\n"
        "  }\r\n"
        "  foreach ($fn in @('main.py', 'requirements.txt', 'README.md')) {\r\n"
        "    $sFile = Join-Path $src $fn\r\n"
        "    if (Test-Path -LiteralPath $sFile) {\r\n"
        "      Copy-Item -LiteralPath $sFile -Destination (Join-Path $dst $fn) -Force\r\n"
        "    }\r\n"
        "  }\r\n"
        "  Write-UpdateLog 'Synced config defaults and root files.'\r\n"
        f"{launch_block}"
        '  Write-UpdateLog ("Cleaning stage directory: " + $stageRoot)\r\n'
        "  Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction SilentlyContinue\r\n"
        "  Write-UpdateLog 'Auto-update (source) completed successfully.'\r\n"
        "  exit 0\r\n"
        "} catch {\r\n"
        "  $errMsg = $_.Exception.Message\r\n"
        '  Write-UpdateLog ("ERROR: " + $errMsg)\r\n'
        "  Show-UpdateError ($errMsg + [Environment]::NewLine + [Environment]::NewLine + '更新日志：' + $logPath)\r\n"
        "  exit 1\r\n"
        "}\r\n"
    )
    ps1_path.write_text(ps1_content, encoding="utf-8-sig")
    return "source_ps1", str(ps1_path)


def _resolve_powershell_exe() -> str:
    """Resolve absolute path to Windows PowerShell 5.1 executable, falling back to PATH lookup."""
    sys_root = (
        (os.environ.get("SystemRoot") or "").strip()
        or (os.environ.get("WINDIR") or "").strip()
        or r"C:\Windows"
    )
    candidate = os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if os.path.isfile(candidate):
        return candidate
    return "powershell.exe"


def launch_updater_script(script_path: str) -> subprocess.Popen:
    """Spawn the updater script (.ps1 or legacy .bat) right before the application exits.

    On Windows 11, combining CREATE_NO_WINDOW with DETACHED_PROCESS causes powershell.exe
    to exit immediately with code 0 without running the script; CREATE_NEW_PROCESS_GROUP
    combined with CREATE_NO_WINDOW and DEVNULL stdio runs reliably after parent exit.
    """
    if os.name == "nt":
        flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        flags = 0

    if str(script_path).lower().endswith(".ps1"):
        cmd = [
            _resolve_powershell_exe(),
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            script_path,
        ]
    else:
        cmd = ["cmd.exe", "/c", script_path]

    return subprocess.Popen(
        cmd,
        cwd=tempfile.gettempdir(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )
