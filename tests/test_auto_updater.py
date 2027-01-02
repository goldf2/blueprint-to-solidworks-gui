"""Tests for Phase A dual-source auto-updater: sw_relay, bp2sw.studio_updater, studio_bridge."""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from bp2sw.studio_bridge import StudioBridgeServer, StudioConfig
from bp2sw.studio_updater import (
    StudioUpdateInfo,
    VALID_UPDATE_SOURCES,
    check_studio_updates,
    download_and_verify_update,
    prepare_and_launch_macos_app_update,
    prepare_and_launch_windows_installer_update,
    validate_zip_no_traversal,
)
from sw_relay.config import RelayServerConfig, load_config_from_env
from sw_relay.server import RelayHTTPServer
from sw_relay.updates import (
    UpdateFeedCache,
    compare_semver,
    open_validated_upstream_stream,
    parse_sha256_text,
    validate_upstream_url,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "\U0000FE0F"
    "]"
)

PHASE_A_FILES: Tuple[str, ...] = (
    "sw_relay/updates.py",
    "sw_relay/config.py",
    "sw_relay/server.py",
    "sw_relay/.env.example",
    "sw_relay/README.md",
    "bp2sw/studio_updater.py",
    "bp2sw/studio_bridge.py",
    "packaging/studio_bridge.spec",
    "tests/test_auto_updater.py",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _http_call(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    json_body: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, str], bytes]:
    headers: Dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body: Optional[bytes] = None
    if json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), hdrs, resp.read()
    except urllib.error.HTTPError as exc:
        hdrs = {k.lower(): v for k, v in exc.headers.items()}
        return int(exc.code), hdrs, exc.read()


class _FakeAssetHTTPServer:
    """Minimal loopback HTTP server serving test releases, assets, sha256 files, and redirects."""

    def __init__(self, routes: Dict[str, Tuple[int, Dict[str, str], bytes]], *, slow_paths: Optional[Dict[str, float]] = None) -> None:
        self.routes = dict(routes)
        self.slow_paths = dict(slow_paths or {})
        self.requests: List[str] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                outer.requests.append(self.path)
                entry = outer.routes.get(path)
                if entry is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                code, hdrs, data = entry
                delay = outer.slow_paths.get(path, 0.0)
                self.send_response(code)
                for hk, hv in hdrs.items():
                    self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                if delay > 0.0 and data:
                    chunk_sz = 1024
                    for off in range(0, len(data), chunk_sz):
                        try:
                            self.wfile.write(data[off : off + chunk_sz])
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            return
                        time.sleep(delay)
                elif data:
                    self.wfile.write(data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)

    def __enter__(self) -> "_FakeAssetHTTPServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def _make_dummy_app_zip(zip_path: Path, app_name: str, marker_text: str) -> Path:
    """Create a zip containing a minimal macOS .app bundle with valid Info.plist."""
    with tempfile.TemporaryDirectory(prefix="dummy_app_src_") as tmp:
        app_dir = Path(tmp) / app_name
        contents_dir = app_dir / "Contents"
        macos_dir = contents_dir / "MacOS"
        macos_dir.mkdir(parents=True, exist_ok=True)
        plist_data = {
            "CFBundleName": app_name.removesuffix(".app"),
            "CFBundleIdentifier": "com.oaktechz.swstudio.test",
            "CFBundleShortVersionString": "9.9.9",
            "CFBundleVersion": "9.9.9",
            "CFBundlePackageType": "APPL",
            "CFBundleExecutable": "SWStudio",
        }
        with open(contents_dir / "Info.plist", "wb") as fh:
            plistlib.dump(plist_data, fh)
        exe = macos_dir / "SWStudio"
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(str(exe), 0o755)
        (contents_dir / "marker.txt").write_text(marker_text, encoding="utf-8")
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(app_dir.rglob("*")):
                arcname = item.relative_to(tmp).as_posix()
                if item.is_dir():
                    zinfo = zipfile.ZipInfo(arcname.rstrip("/") + "/")
                    zinfo.external_attr = (0o040755 << 16) | 0x10
                    zf.writestr(zinfo, b"")
                else:
                    zinfo = zipfile.ZipInfo(arcname)
                    zinfo.compress_type = zipfile.ZIP_DEFLATED
                    mode = os.stat(item).st_mode
                    zinfo.external_attr = mode << 16
                    zf.writestr(zinfo, item.read_bytes())
    return zip_path


class TestRelayUpdatesStdlib(unittest.TestCase):
    def test_sw_relay_stdlib_only(self) -> None:
        stdlib = set(sys.stdlib_module_names)
        for py_file in sorted((REPO_ROOT / "sw_relay").glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(top, stdlib, f"Non-stdlib import {alias.name} in {py_file.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        continue
                    mod = (node.module or "").split(".", 1)[0]
                    self.assertIn(mod, stdlib, f"Non-stdlib import from {node.module} in {py_file.name}")

    def test_config_github_fields_and_repr_redaction(self) -> None:
        cfg = load_config_from_env(
            {
                "RELAY_GITHUB_REPO": "octo/example-repo",
                "RELAY_GITHUB_TOKEN": "ghp_super_secret_token_123",
                "RELAY_UPDATE_CACHE_TTL_SEC": "99999",
            }
        )
        self.assertEqual(cfg.github_repo, "octo/example-repo")
        self.assertEqual(cfg.update_cache_ttl_sec, 3600)
        self.assertNotIn("ghp_super_secret_token_123", repr(cfg))

        cfg_low = load_config_from_env({"RELAY_UPDATE_CACHE_TTL_SEC": "5"})
        self.assertEqual(cfg_low.update_cache_ttl_sec, 30)

        with self.assertRaises(ValueError):
            RelayServerConfig(github_repo="invalid-repo-no-slash")

    def test_semver_comparison(self) -> None:
        self.assertEqual(compare_semver("1.3.3-beta.1", "1.3.3-rc.1"), -1)
        self.assertEqual(compare_semver("1.3.3-rc.1", "1.3.3-rc.2"), -1)
        self.assertEqual(compare_semver("1.3.3-rc.2", "1.3.3"), -1)
        self.assertEqual(compare_semver("1.3.3", "1.3.4-rc.1"), -1)
        self.assertEqual(compare_semver("1.3.3+build.9", "1.3.3"), 0)

    def test_parse_sha256_strict_lowercase_hex(self) -> None:
        good = "a" * 64
        self.assertEqual(parse_sha256_text(f"{good}  SWStudio-1.0.0-macos-arm64.zip\n"), good)
        multi = f"{'b' * 64}  other.zip\n{good} *target.zip\n"
        self.assertEqual(parse_sha256_text(multi, expected_asset_name="target.zip"), good)
        for bad in ("", "A" * 64, "a" * 63, "z" * 64, "not-a-hash"):
            with self.assertRaises(ValueError):
                parse_sha256_text(bad)

    def test_ssrf_url_validation_and_redirect_blocking(self) -> None:
        self.assertTrue(
            validate_upstream_url("https://github.com/org/repo/releases/download/v1/a.zip")
        )
        self.assertTrue(
            validate_upstream_url("https://objects.githubusercontent.com/abc")
        )
        self.assertTrue(
            validate_upstream_url("https://release-assets.githubusercontent.com/abc")
        )
        for bad in (
            "http://github.com/org/repo/a.zip",
            "https://evil.example.com/a.zip",
            "https://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1:8000/secret",
            "https://user:pass@github.com/a.zip",
            "file:///etc/passwd",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                validate_upstream_url(bad, allow_loopback=False)

        with _FakeAssetHTTPServer(
            {
                "/bad-redir": (302, {"Location": "https://evil.example.com/payload.zip"}, b""),
            }
        ) as srv:
            with self.assertRaises(ValueError):
                open_validated_upstream_stream(
                    f"{srv.base_url}/bad-redir",
                    allow_loopback_upstream=True,
                )

    def test_cache_ttl_stale_fallback_prerelease_and_platforms(self) -> None:
        mac_bytes = b"MAC_ZIP_PAYLOAD"
        win_exe_bytes = b"WIN_EXE_PAYLOAD"
        win_msi_bytes = b"WIN_MSI_PAYLOAD"
        srv_bytes = b"SRV_ZIP_PAYLOAD"
        q_mac_bytes = b"QUOTE_MAC_PAYLOAD"
        q_win_bytes = b"QUOTE_WIN_PAYLOAD"

        releases = [
            {
                "tag_name": "sw-studio-v2.0.0-rc.1",
                "name": "SW Studio 2.0.0-rc.1",
                "prerelease": True,
                "draft": False,
                "published_at": "2027-01-01T00:00:00Z",
                "body": "RC notes",
                "html_url": "https://github.com/goldf2/blueprint-to-solidworks-gui/releases/tag/sw-studio-v2.0.0-rc.1",
                "assets": [
                    {
                        "name": "SWStudio-2.0.0-rc.1-macos-arm64.zip",
                        "size": len(mac_bytes),
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/rc1/SWStudio-2.0.0-rc.1-macos-arm64.zip",
                    },
                    {
                        "name": "SWStudio-2.0.0-rc.1-macos-arm64.zip.sha256",
                        "size": 80,
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/rc1/SWStudio-2.0.0-rc.1-macos-arm64.zip.sha256",
                    },
                ],
            },
            {
                "tag_name": "sw-studio-v1.5.0",
                "name": "SW Studio 1.5.0",
                "prerelease": False,
                "draft": False,
                "published_at": "2026-12-20T00:00:00Z",
                "body": "Stable notes",
                "html_url": "https://github.com/goldf2/blueprint-to-solidworks-gui/releases/tag/sw-studio-v1.5.0",
                "assets": [
                    {
                        "name": "SWStudio-1.5.0-macos-arm64.zip",
                        "size": len(mac_bytes),
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/1.5.0/SWStudio-1.5.0-macos-arm64.zip",
                    },
                    {
                        "name": "SWStudio-1.5.0-macos-arm64.zip.sha256",
                        "size": 80,
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/1.5.0/SWStudio-1.5.0-macos-arm64.zip.sha256",
                    },
                    {
                        "name": "SWStudio-1.5.0-win64.msi",
                        "size": len(win_msi_bytes),
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/1.5.0/SWStudio-1.5.0-win64.msi",
                    },
                    {
                        "name": "SWStudio-1.5.0-win64-setup.exe",
                        "size": len(win_exe_bytes),
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/1.5.0/SWStudio-1.5.0-win64-setup.exe",
                    },
                    {
                        "name": "SWStudio-1.5.0-win64-setup.exe.sha256",
                        "size": 80,
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/1.5.0/SWStudio-1.5.0-win64-setup.exe.sha256",
                    },
                    {
                        "name": "SWModelingServer-1.5.0-win64.zip",
                        "size": len(srv_bytes),
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/1.5.0/SWModelingServer-1.5.0-win64.zip",
                    },
                    {
                        "name": "SWModelingServer-1.5.0-win64.zip.sha256",
                        "size": 80,
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/1.5.0/SWModelingServer-1.5.0-win64.zip.sha256",
                    },
                ],
            },
            {
                "tag_name": "quote-studio-v0.9.0",
                "name": "Quote Studio 0.9.0",
                "prerelease": False,
                "draft": False,
                "published_at": "2026-12-10T00:00:00Z",
                "body": "Quote notes",
                "html_url": "https://github.com/goldf2/blueprint-to-solidworks-gui/releases/tag/quote-studio-v0.9.0",
                "assets": [
                    {
                        "name": "MfgQuoteStudio-0.9.0-macos-arm64.zip",
                        "size": len(q_mac_bytes),
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/q0.9.0/MfgQuoteStudio-0.9.0-macos-arm64.zip",
                    },
                    {
                        "name": "MfgQuoteStudio-0.9.0-macos-arm64.zip.sha256",
                        "size": 80,
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/q0.9.0/MfgQuoteStudio-0.9.0-macos-arm64.zip.sha256",
                    },
                    {
                        "name": "MfgQuoteStudio-0.9.0-win64.zip",
                        "size": len(q_win_bytes),
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/q0.9.0/MfgQuoteStudio-0.9.0-win64.zip",
                    },
                    {
                        "name": "MfgQuoteStudio-0.9.0-win64.zip.sha256",
                        "size": 80,
                        "browser_download_url": "https://github.com/goldf2/r/releases/download/q0.9.0/MfgQuoteStudio-0.9.0-win64.zip.sha256",
                    },
                ],
            },
        ]

        now_box = [1000.0]
        api_calls = [0]
        fail_api = [False]
        secret_tok = "ghp_never_log_this_token"
        seen_auth: List[str] = []

        def fake_get(url: str, headers: Dict[str, str], _timeout: float) -> bytes:
            if "api.github.com" in url:
                api_calls[0] += 1
                seen_auth.append(headers.get("Authorization", ""))
                if fail_api[0]:
                    raise RuntimeError("transient github 503")
                return json.dumps(releases).encode("utf-8")
            if url.endswith("SWStudio-2.0.0-rc.1-macos-arm64.zip.sha256"):
                return f"{_sha256_bytes(mac_bytes)}  SWStudio-2.0.0-rc.1-macos-arm64.zip\n".encode("utf-8")
            if url.endswith("SWStudio-1.5.0-macos-arm64.zip.sha256"):
                return _sha256_bytes(mac_bytes).encode("utf-8")
            if url.endswith("SWStudio-1.5.0-win64-setup.exe.sha256"):
                return _sha256_bytes(win_exe_bytes).encode("utf-8")
            if url.endswith("SWModelingServer-1.5.0-win64.zip.sha256"):
                return _sha256_bytes(srv_bytes).encode("utf-8")
            if url.endswith("MfgQuoteStudio-0.9.0-macos-arm64.zip.sha256"):
                return _sha256_bytes(q_mac_bytes).encode("utf-8")
            if url.endswith("MfgQuoteStudio-0.9.0-win64.zip.sha256"):
                return _sha256_bytes(q_win_bytes).encode("utf-8")
            raise AssertionError(f"Unexpected URL: {url}")

        cache = UpdateFeedCache(
            github_token=secret_tok,
            cache_ttl_sec=60,
            http_get_fn=fake_get,
            clock=lambda: now_box[0],
        )

        stable = cache.get_latest("sw-studio", "macos-arm64", include_prerelease=False)
        self.assertTrue(stable["available"])
        self.assertEqual(stable["version"], "1.5.0")
        self.assertEqual(stable["sha256"], _sha256_bytes(mac_bytes))
        self.assertEqual(api_calls[0], 1)
        self.assertEqual(seen_auth[0], f"Bearer {secret_tok}")

        pre = cache.get_latest("sw-studio", "macos-arm64", include_prerelease=True)
        self.assertEqual(pre["version"], "2.0.0-rc.1")
        self.assertEqual(api_calls[0], 1)  # TTL cache hit

        win_pick = cache.get_latest("sw-studio", "win64")
        self.assertEqual(win_pick["asset_name"], "SWStudio-1.5.0-win64-setup.exe")

        srv_pick = cache.get_latest("sw-studio", "sw-server-win64")
        self.assertEqual(srv_pick["asset_name"], "SWModelingServer-1.5.0-win64.zip")

        q_mac = cache.get_latest("quote-studio", "macos-arm64")
        self.assertEqual(q_mac["version"], "0.9.0")
        q_win = cache.get_latest("quote-studio", "win64")
        self.assertEqual(q_win["version"], "0.9.0")

        # Expire TTL and fail upstream -> stale fallback, token never logged.
        now_box[0] += 120.0
        fail_api[0] = True
        with self.assertLogs("sw_relay.updates", level=logging.WARNING) as log_cm:
            stale = cache.get_latest("sw-studio", "macos-arm64")
        self.assertEqual(stale["version"], "1.5.0")
        self.assertEqual(api_calls[0], 2)
        joined_logs = "\n".join(log_cm.output)
        self.assertNotIn(secret_tok, joined_logs)

    def test_relay_http_endpoints_latest_and_download_proxy(self) -> None:
        asset_bytes = b"ZIP_BINARY_DATA_" * 4096
        asset_sha = _sha256_bytes(asset_bytes)

        with _FakeAssetHTTPServer(
            {
                "/asset/SWStudio-2.1.0-macos-arm64.zip": (
                    200,
                    {"Content-Type": "application/octet-stream"},
                    asset_bytes,
                ),
                "/asset/redir-evil": (
                    302,
                    {"Location": "https://evil.example.org/malware.zip"},
                    b"",
                ),
            }
        ) as asset_srv:
            releases = [
                {
                    "tag_name": "sw-studio-v2.1.0",
                    "name": "SW Studio 2.1.0",
                    "prerelease": False,
                    "draft": False,
                    "published_at": "2027-01-01T00:00:00Z",
                    "body": "Release notes",
                    "html_url": f"{asset_srv.base_url}/rel/2.1.0",
                    "assets": [
                        {
                            "name": "SWStudio-2.1.0-macos-arm64.zip",
                            "size": len(asset_bytes),
                            "browser_download_url": f"{asset_srv.base_url}/asset/SWStudio-2.1.0-macos-arm64.zip",
                        },
                        {
                            "name": "SWStudio-2.1.0-macos-arm64.zip.sha256",
                            "size": 70,
                            "browser_download_url": f"{asset_srv.base_url}/asset/sha",
                        },
                    ],
                },
                {
                    "tag_name": "sw-studio-v2.0.0",
                    "name": "Evil redirect test",
                    "prerelease": False,
                    "draft": False,
                    "published_at": "2026-12-01T00:00:00Z",
                    "body": "",
                    "html_url": f"{asset_srv.base_url}/rel/2.0.0",
                    "assets": [
                        {
                            "name": "SWStudio-2.0.0-macos-arm64.zip",
                            "size": 100,
                            "browser_download_url": f"{asset_srv.base_url}/asset/redir-evil",
                        },
                    ],
                },
            ]

            def fake_get(url: str, _headers: Dict[str, str], _timeout: float) -> bytes:
                if url.endswith("/asset/sha"):
                    return f"{asset_sha}  SWStudio-2.1.0-macos-arm64.zip\n".encode("utf-8")
                return json.dumps(releases).encode("utf-8")

            with tempfile.TemporaryDirectory(prefix="sw_relay_upd_") as data_dir:
                cfg = RelayServerConfig(
                    host="127.0.0.1",
                    port=0,
                    public_origin="http://127.0.0.1:0",
                    data_dir=data_dir,
                )
                relay = RelayHTTPServer(
                    cfg,
                    update_http_get_fn=fake_get,
                    allow_loopback_upstream=True,
                )
                _host, port = relay.start_in_background()
                base = f"http://127.0.0.1:{port}"
                relay.update_feed.public_origin = base
                try:
                    # Public read-only (no Bearer token required)
                    code, _hdrs, raw = _http_call(
                        f"{base}/updates/v1/latest?app=sw-studio&platform=macos-arm64&include_prerelease=0"
                    )
                    self.assertEqual(code, 200)
                    data = json.loads(raw.decode("utf-8"))
                    self.assertTrue(data["ok"])
                    self.assertTrue(data["available"])
                    self.assertEqual(data["version"], "2.1.0")
                    self.assertEqual(data["sha256"], asset_sha)
                    self.assertTrue(data["download_url"].startswith(f"{base}/updates/v1/download?"))

                    # Download proxy streams exact bytes with safe headers
                    dl_code, dl_hdrs, dl_body = _http_call(data["download_url"])
                    self.assertEqual(dl_code, 200)
                    self.assertEqual(dl_hdrs.get("content-type"), "application/octet-stream")
                    self.assertEqual(dl_hdrs.get("x-content-type-options"), "nosniff")
                    self.assertIn(
                        'filename="SWStudio-2.1.0-macos-arm64.zip"',
                        dl_hdrs.get("content-disposition", ""),
                    )
                    self.assertEqual(dl_body, asset_bytes)

                    # Evil redirect blocked with 502
                    evil_code, _eh, _eb = _http_call(
                        f"{base}/updates/v1/download?app=sw-studio&platform=macos-arm64&tag=sw-studio-v2.0.0"
                    )
                    self.assertEqual(evil_code, 502)

                    # Unknown tag returns 404
                    miss_code, _mh, _mb = _http_call(
                        f"{base}/updates/v1/download?app=sw-studio&platform=macos-arm64&tag=sw-studio-v9.9.9"
                    )
                    self.assertEqual(miss_code, 404)

                    # Invalid app returns 400
                    bad_code, _bh, _bb = _http_call(
                        f"{base}/updates/v1/latest?app=bad&platform=macos-arm64"
                    )
                    self.assertEqual(bad_code, 400)
                finally:
                    relay.stop()


class TestStudioUpdater(unittest.TestCase):
    def test_dual_source_check_fallback_modes(self) -> None:
        asset_bytes = b"GH_ASSET"
        sha_hex = _sha256_bytes(asset_bytes)

        with _FakeAssetHTTPServer({}) as srv:
            releases = [
                {
                    "tag_name": "sw-studio-v9.0.0",
                    "name": "SW Studio 9.0.0",
                    "prerelease": False,
                    "draft": False,
                    "published_at": "2027-01-01T00:00:00Z",
                    "body": "Big update",
                    "html_url": f"{srv.base_url}/rel/9.0.0",
                    "assets": [
                        {
                            "name": "SWStudio-9.0.0-macos-arm64.zip",
                            "size": len(asset_bytes),
                            "browser_download_url": f"{srv.base_url}/dl/9.0.0.zip",
                        },
                        {
                            "name": "SWStudio-9.0.0-macos-arm64.zip.sha256",
                            "size": 70,
                            "browser_download_url": f"{srv.base_url}/dl/9.0.0.zip.sha256",
                        },
                    ],
                }
            ]
            srv.routes["/releases"] = (200, {"Content-Type": "application/json"}, json.dumps(releases).encode("utf-8"))
            srv.routes["/dl/9.0.0.zip.sha256"] = (200, {"Content-Type": "text/plain"}, sha_hex.encode("utf-8"))
            srv.routes["/dl/9.0.0.zip"] = (200, {"Content-Type": "application/octet-stream"}, asset_bytes)

            dead_relay = "http://127.0.0.1:1"
            # auto: falls back from dead relay to GitHub
            res_auto = check_studio_updates(
                "1.3.3-rc.4",
                source="auto",
                relay_url=dead_relay,
                platform="macos-arm64",
                timeout_s=2.0,
                github_api_override=f"{srv.base_url}/releases",
            )
            self.assertTrue(res_auto["ok"])
            self.assertTrue(res_auto["has_update"])
            self.assertEqual(res_auto["source_used"], "github")
            self.assertTrue(res_auto["fallback_used"])
            self.assertEqual(res_auto["latest"]["version"], "9.0.0")

            # relay: fails without fallback
            res_relay = check_studio_updates(
                "1.3.3-rc.4",
                source="relay",
                relay_url=dead_relay,
                platform="macos-arm64",
                timeout_s=2.0,
                github_api_override=f"{srv.base_url}/releases",
            )
            self.assertFalse(res_relay["ok"])
            self.assertEqual(res_relay["source_used"], "relay")
            self.assertFalse(res_relay["fallback_used"])

            # github: skips relay directly
            res_gh = check_studio_updates(
                "9.0.0",
                source="github",
                relay_url=dead_relay,
                platform="macos-arm64",
                timeout_s=2.0,
                github_api_override=f"{srv.base_url}/releases",
            )
            self.assertTrue(res_gh["ok"])
            self.assertFalse(res_gh["has_update"])
            self.assertEqual(res_gh["source_used"], "github")
            self.assertFalse(res_gh["fallback_used"])

    def test_download_fallback_and_fail_closed_sha256(self) -> None:
        payload = b"VERIFIED_PACKAGE_CONTENT" * 100
        good_sha = _sha256_bytes(payload)

        with _FakeAssetHTTPServer(
            {
                "/bad-relay": (502, {}, b"err"),
                "/good-gh": (200, {"Content-Type": "application/octet-stream"}, payload),
            }
        ) as srv, tempfile.TemporaryDirectory(prefix="upd_dl_test_") as tmp:
            dest = Path(tmp)
            info = StudioUpdateInfo(
                version="2.0.0",
                tag_name="sw-studio-v2.0.0",
                asset_name="SWStudio-2.0.0-macos-arm64.zip",
                asset_size=len(payload),
                sha256=good_sha,
                download_url=f"{srv.base_url}/bad-relay",
                github_download_url=f"{srv.base_url}/good-gh",
            )
            stages: List[str] = []
            out = download_and_verify_update(
                info,
                dest,
                source="auto",
                progress_cb=lambda _d, _t, st: stages.append(st),
            )
            self.assertEqual(out.read_bytes(), payload)
            self.assertIn("downloading", stages)
            self.assertIn("verifying", stages)

            # Fail-closed on SHA-256 mismatch
            bad_info = StudioUpdateInfo(
                version="2.0.0",
                tag_name="sw-studio-v2.0.0",
                asset_name="SWStudio-bad.zip",
                asset_size=len(payload),
                sha256="0" * 64,
                download_url=f"{srv.base_url}/good-gh",
                github_download_url=f"{srv.base_url}/good-gh",
            )
            with self.assertRaises(RuntimeError):
                download_and_verify_update(bad_info, dest, source="auto")
            self.assertFalse((dest / "SWStudio-bad.zip").exists())

            # Fail-closed on missing SHA-256
            missing_sha_info = StudioUpdateInfo(
                version="2.0.0",
                tag_name="sw-studio-v2.0.0",
                asset_name="SWStudio-nosha.zip",
                asset_size=len(payload),
                sha256="",
                sha256_url="",
                download_url=f"{srv.base_url}/good-gh",
                github_download_url=f"{srv.base_url}/good-gh",
            )
            with self.assertRaises(RuntimeError):
                download_and_verify_update(missing_sha_info, dest, source="auto")
            self.assertFalse((dest / "SWStudio-nosha.zip").exists())

            # Cancellation
            ev = threading.Event()
            ev.set()
            with self.assertRaises(RuntimeError):
                download_and_verify_update(info, dest, source="auto", cancel_event=ev)

    def test_validate_zip_no_traversal_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zip_sec_") as tmp:
            tdir = Path(tmp)
            # Clean zip
            good = tdir / "good.zip"
            with zipfile.ZipFile(good, "w") as zf:
                zf.writestr("App.app/Contents/Info.plist", b"ok")
            validate_zip_no_traversal(good)

            # Parent traversal
            slip = tdir / "slip.zip"
            with zipfile.ZipFile(slip, "w") as zf:
                zf.writestr("../escape.txt", b"bad")
            with self.assertRaises(ValueError):
                validate_zip_no_traversal(slip)

            # Absolute POSIX path
            abs_zip = tdir / "abs.zip"
            with zipfile.ZipFile(abs_zip, "w") as zf:
                zf.writestr("/etc/passwd", b"bad")
            with self.assertRaises(ValueError):
                validate_zip_no_traversal(abs_zip)

            # Windows drive prefix
            win_zip = tdir / "win.zip"
            with zipfile.ZipFile(win_zip, "w") as zf:
                zf.writestr("C:\\Windows\\evil.exe", b"bad")
            with self.assertRaises(ValueError):
                validate_zip_no_traversal(win_zip)

            # Escaping symlink
            sym_zip = tdir / "sym.zip"
            with zipfile.ZipFile(sym_zip, "w") as zf:
                zi = zipfile.ZipInfo("App.app/bad_link")
                zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, b"../../outside")
            with self.assertRaises(ValueError):
                validate_zip_no_traversal(sym_zip)

    @unittest.skipUnless(sys.platform == "darwin", "macOS ditto/plutil required")
    def test_macos_apply_script_swap_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="macos_upd_test_") as tmp:
            root = Path(tmp)
            target_app = root / "SW Studio.app"
            (target_app / "Contents").mkdir(parents=True)
            (target_app / "Contents" / "marker.txt").write_text("OLD", encoding="utf-8")

            zip_path = _make_dummy_app_zip(root / "update.zip", "SW Studio.app", "NEW")
            stage_dir = root / "stage"
            script = prepare_and_launch_macos_app_update(
                zip_path,
                target_app_bundle=target_app,
                host_pid=999999,
                bridge_pid=None,
                stage_dir=stage_dir,
                launch=False,
            )
            script_bytes = script.read_bytes()
            self.assertNotIn(b"\r", script_bytes)
            self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o700)

            env = os.environ.copy()
            env["SW_STUDIO_UPDATER_SKIP_RELAUNCH"] = "1"
            proc = subprocess.run(["/bin/sh", str(script)], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual((target_app / "Contents" / "marker.txt").read_text(encoding="utf-8"), "NEW")
            self.assertFalse(stage_dir.exists())

            # Rollback verification: fail the second mv (NEW_APP -> TARGET_APP) using a wrapper mv.
            (target_app / "Contents" / "marker.txt").write_text("ORIG_FOR_ROLLBACK", encoding="utf-8")
            stage_rb = root / "stage_rb"
            script_rb = prepare_and_launch_macos_app_update(
                zip_path,
                target_app_bundle=target_app,
                host_pid=999999,
                stage_dir=stage_rb,
                launch=False,
            )
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            mv_wrapper = fake_bin / "mv"
            count_file = root / "mv_count"
            mv_wrapper.write_text(
                "#!/bin/sh\n"
                f"CF='{count_file}'\n"
                'N=$(cat "$CF" 2>/dev/null || echo 0)\n'
                'N=$((N + 1))\n'
                'echo "$N" > "$CF"\n'
                'if [ "$N" -eq 2 ]; then exit 1; fi\n'
                'exec /bin/mv "$@"\n',
                encoding="utf-8",
            )
            os.chmod(str(mv_wrapper), 0o755)
            env_rb = os.environ.copy()
            env_rb["SW_STUDIO_UPDATER_SKIP_RELAUNCH"] = "1"
            env_rb["PATH"] = f"{fake_bin}:{env_rb.get('PATH', '')}"
            proc_rb = subprocess.run(["/bin/sh", str(script_rb)], env=env_rb, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(proc_rb.returncode, 0)
            self.assertEqual(
                (target_app / "Contents" / "marker.txt").read_text(encoding="utf-8"),
                "ORIG_FOR_ROLLBACK",
            )

    def test_windows_ps1_generation_crlf_bom_and_quoting(self) -> None:
        with tempfile.TemporaryDirectory(prefix="win_ps1_") as tmp:
            stage = Path(tmp) / "stage"
            inst = Path(tmp) / "SW O'Brien Setup.exe"
            script = prepare_and_launch_windows_installer_update(
                inst,
                host_pid=4242,
                bridge_pid=4343,
                relaunch_exe="C:\\Program Files\\SW O'Brien\\SWStudio.exe",
                stage_dir=stage,
                launch=False,
            )
            raw = script.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            body = raw[3:].decode("utf-8")
            self.assertIn("\r\n", body)
            self.assertNotIn("\n", body.replace("\r\n", ""))
            self.assertIn("SW O''Brien Setup.exe", body)
            self.assertIn("SW O''Brien\\SWStudio.exe", body)
            self.assertIn("& $Installer /S", body)
            self.assertIn("$LASTEXITCODE", body)
            self.assertIn("sw_studio_auto_update.log", body)
            self.assertIn("MessageBox", body)


class TestStudioBridgeUpdatesE2E(unittest.TestCase):
    def test_config_update_fields_validation(self) -> None:
        cfg = StudioConfig().apply_updates(
            {
                "update_source": "relay",
                "auto_check_updates": False,
                "include_prereleases": True,
                "ignored_update_version": "2.0.0",
            }
        )
        self.assertEqual(cfg.update_source, "relay")
        self.assertFalse(cfg.auto_check_updates)
        self.assertTrue(cfg.include_prereleases)
        self.assertEqual(cfg.ignored_update_version, "2.0.0")
        with self.assertRaises(ValueError):
            StudioConfig().apply_updates({"update_source": "invalid_src"})
        self.assertEqual(VALID_UPDATE_SOURCES, ("auto", "relay", "github"))

    def test_bridge_update_routes_e2e_check_download_409_cancel_apply(self) -> None:
        asset_bytes = b"BRIDGE_ZIP_DATA_" * 4096
        asset_sha = _sha256_bytes(asset_bytes)

        with _FakeAssetHTTPServer(
            {
                "/asset/fast.zip": (200, {"Content-Type": "application/octet-stream"}, asset_bytes),
                "/asset/slow.zip": (200, {"Content-Type": "application/octet-stream"}, b"S" * 16384),
            },
            slow_paths={"/asset/slow.zip": 0.15},
        ) as asset_srv, tempfile.TemporaryDirectory(prefix="bridge_upd_e2e_") as tmp:
            root = Path(tmp)
            releases = [
                {
                    "tag_name": "sw-studio-v9.5.0",
                    "name": "SW Studio 9.5.0",
                    "prerelease": False,
                    "draft": False,
                    "published_at": "2027-01-01T00:00:00Z",
                    "body": "E2E release",
                    "html_url": f"{asset_srv.base_url}/rel/9.5.0",
                    "assets": [
                        {
                            "name": "SWStudio-9.5.0-macos-arm64.zip",
                            "size": len(asset_bytes),
                            "browser_download_url": f"{asset_srv.base_url}/asset/fast.zip",
                        },
                        {
                            "name": "SWStudio-9.5.0-macos-arm64.zip.sha256",
                            "size": 70,
                            "browser_download_url": f"{asset_srv.base_url}/asset/sha",
                        },
                    ],
                }
            ]

            def fake_get(url: str, _headers: Dict[str, str], _timeout: float) -> bytes:
                if url.endswith("/asset/sha"):
                    return asset_sha.encode("utf-8")
                return json.dumps(releases).encode("utf-8")

            relay_cfg = RelayServerConfig(
                host="127.0.0.1",
                port=0,
                public_origin="http://127.0.0.1:0",
                data_dir=str(root / "relay_data"),
            )
            relay = RelayHTTPServer(
                relay_cfg,
                update_http_get_fn=fake_get,
                allow_loopback_upstream=True,
            )
            _rhost, rport = relay.start_in_background()
            relay_url = f"http://127.0.0.1:{rport}"
            relay.update_feed.public_origin = relay_url

            bridge = StudioBridgeServer(config_path=root / "studio_config.json")
            bridge.update_config(
                {
                    "update_source": "relay",
                    "cloud_relay_url": relay_url,
                    "ignored_update_version": "9.5.0",
                }
            )
            _bhost, bport, token = bridge.start_in_background()
            bbase = f"http://127.0.0.1:{bport}"

            try:
                # 1. Check respects ignored_update_version
                with mock.patch("bp2sw.studio_updater.detect_studio_platform", return_value="macos-arm64"):
                    c1, _h, raw1 = _http_call(
                        f"{bbase}/local/updates/check",
                        method="POST",
                        token=token,
                        json_body={},
                    )
                    self.assertEqual(c1, 200)
                    d1 = json.loads(raw1.decode("utf-8"))
                    self.assertTrue(d1["ok"])
                    self.assertTrue(d1["has_update"])
                    self.assertTrue(d1["ignored"])
                    self.assertEqual(d1["source_used"], "relay")

                    c2, _h, raw2 = _http_call(
                        f"{bbase}/local/updates/check",
                        method="POST",
                        token=token,
                        json_body={"ignore_skipped": True},
                    )
                    self.assertEqual(c2, 200)
                    self.assertFalse(json.loads(raw2.decode("utf-8"))["ignored"])

                # 2. Download & poll until ready
                dl_c, _h, _dl_r = _http_call(
                    f"{bbase}/local/updates/download",
                    method="POST",
                    token=token,
                    json_body={},
                )
                self.assertEqual(dl_c, 202)
                deadline = time.monotonic() + 10.0
                status_data: Dict[str, Any] = {}
                while time.monotonic() < deadline:
                    sc, _h, sraw = _http_call(f"{bbase}/local/updates/status", token=token)
                    self.assertEqual(sc, 200)
                    status_data = json.loads(sraw.decode("utf-8"))
                    if status_data["status"] == "ready":
                        break
                    time.sleep(0.05)
                self.assertEqual(status_data.get("status"), "ready")
                self.assertTrue(Path(status_data["staged_file"]).is_file())

                # 3. Apply in dev/unbundled mode returns manual mode
                app_c, _h, app_r = _http_call(
                    f"{bbase}/local/updates/apply",
                    method="POST",
                    token=token,
                    json_body={},
                )
                self.assertEqual(app_c, 200)
                app_d = json.loads(app_r.decode("utf-8"))
                self.assertTrue(app_d["ok"])
                self.assertFalse(app_d["should_quit"])
                self.assertEqual(app_d["mode"], "manual")

                # 4. Duplicate concurrent download returns 409 & cancel works
                with bridge._lock:
                    bridge._latest_update = StudioUpdateInfo(
                        version="9.5.1",
                        tag_name="sw-studio-v9.5.1",
                        asset_name="SWStudio-9.5.1-macos-arm64.zip",
                        asset_size=16384,
                        sha256=_sha256_bytes(b"S" * 16384),
                        download_url=f"{asset_srv.base_url}/asset/slow.zip",
                        github_download_url=f"{asset_srv.base_url}/asset/slow.zip",
                    )
                sc1, _h, _ = _http_call(
                    f"{bbase}/local/updates/download",
                    method="POST",
                    token=token,
                    json_body={"source": "relay"},
                )
                self.assertEqual(sc1, 202)
                sc_dup, _h, _ = _http_call(
                    f"{bbase}/local/updates/download",
                    method="POST",
                    token=token,
                    json_body={"source": "relay"},
                )
                self.assertEqual(sc_dup, 409)
                can_c, _h, can_r = _http_call(
                    f"{bbase}/local/updates/cancel",
                    method="POST",
                    token=token,
                    json_body={},
                )
                self.assertEqual(can_c, 200)
                self.assertEqual(json.loads(can_r.decode("utf-8"))["status"], "cancelled")

                # Wait briefly for worker thread to exit after cancel
                if bridge._update_thread is not None:
                    bridge._update_thread.join(timeout=5.0)
            finally:
                bridge.stop()
                relay.stop()

    @unittest.skipUnless(sys.platform == "darwin", "macOS app bundle path test")
    def test_bridge_apply_macos_bundle_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bridge_app_apply_") as tmp:
            root = Path(tmp)
            dummy_app = root / "SW Studio.app"
            dummy_app.mkdir()
            staged = root / "SWStudio-9.9.9-macos-arm64.zip"
            staged.write_bytes(b"zip")

            bridge = StudioBridgeServer(config_path=root / "cfg.json")
            with bridge._lock:
                bridge._update_status["status"] = "ready"
                bridge._update_status["staged_file"] = str(staged)
                bridge._update_stage_dir = root

            with mock.patch("bp2sw.studio_bridge.prepare_and_launch_macos_app_update") as mocked_launch:
                res = bridge.apply_staged_update({"host_pid": 1234, "app_bundle_path": str(dummy_app)})
            self.assertTrue(res["ok"])
            self.assertTrue(res["should_quit"])
            self.assertEqual(res["mode"], "macos_app")
            mocked_launch.assert_called_once()

    def test_cancel_does_not_revert_to_downloading_or_ready(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bridge_cancel_race_") as tmp:
            bridge = StudioBridgeServer(config_path=Path(tmp) / "cfg.json")
            with bridge._lock:
                bridge._latest_update = StudioUpdateInfo(
                    version="9.6.0",
                    tag_name="sw-studio-v9.6.0",
                    asset_name="SWStudio-9.6.0-macos-arm64.zip",
                    asset_size=1024,
                    sha256="a" * 64,
                    download_url="http://127.0.0.1:1/unused.zip",
                )

            entered = threading.Event()
            release = threading.Event()

            def fake_dl(
                info: StudioUpdateInfo,
                stage_dir: Path,
                *,
                source: str = "auto",
                progress_cb: Any = None,
                cancel_event: Any = None,
                http_proxy: str = "",
            ) -> Path:
                entered.set()
                release.wait(timeout=5.0)
                if progress_cb is not None:
                    progress_cb(512, 1024, "downloading")
                    progress_cb(1024, 1024, "verifying")
                out = stage_dir / info.asset_name
                out.write_bytes(b"late-bytes")
                return out

            with mock.patch("bp2sw.studio_bridge.download_and_verify_update", side_effect=fake_dl):
                bridge.start_update_download({"source": "relay"})
                self.assertTrue(entered.wait(timeout=5.0))
                can_res = bridge.cancel_update_download()
                self.assertEqual(can_res["status"], "cancelled")
                release.set()
                if bridge._update_thread is not None:
                    bridge._update_thread.join(timeout=5.0)

            st = bridge.get_update_status()
            self.assertEqual(st["status"], "cancelled")
            self.assertEqual(st["stage"], "")
            self.assertEqual(st["staged_file"], "")
            self.assertEqual(st["progress_pct"], 0.0)
            if bridge._update_stage_dir is not None and bridge._update_stage_dir.exists():
                import shutil

                shutil.rmtree(bridge._update_stage_dir, ignore_errors=True)

    def test_rapid_cancel_and_restart_isolates_retiring_worker_and_stage_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bridge_restart_race_") as tmp:
            bridge = StudioBridgeServer(config_path=Path(tmp) / "cfg.json")
            with bridge._lock:
                bridge._latest_update = StudioUpdateInfo(
                    version="9.7.0",
                    tag_name="sw-studio-v9.7.0",
                    asset_name="SWStudio-9.7.0-macos-arm64.zip",
                    asset_size=1024,
                    sha256="b" * 64,
                    download_url="http://127.0.0.1:1/unused.zip",
                )

            call_idx = [0]
            first_entered = threading.Event()
            first_release = threading.Event()
            second_entered = threading.Event()
            second_release = threading.Event()
            stage_dirs: List[Path] = []

            def fake_dl(
                info: StudioUpdateInfo,
                stage_dir: Path,
                *,
                source: str = "auto",
                progress_cb: Any = None,
                cancel_event: Any = None,
                http_proxy: str = "",
            ) -> Path:
                call_idx[0] += 1
                my_id = call_idx[0]
                stage_dirs.append(stage_dir)
                if my_id == 1:
                    first_entered.set()
                    first_release.wait(timeout=5.0)
                    # Retiring worker emits stale progress and raises late error
                    if progress_cb is not None:
                        progress_cb(999, 1024, "verifying")
                    raise RuntimeError("stale worker failure")
                second_entered.set()
                if progress_cb is not None:
                    progress_cb(256, 1024, "downloading")
                second_release.wait(timeout=5.0)
                out = stage_dir / info.asset_name
                out.write_bytes(b"second-ok")
                return out

            with mock.patch("bp2sw.studio_bridge.download_and_verify_update", side_effect=fake_dl):
                bridge.start_update_download({"source": "relay"})
                self.assertTrue(first_entered.wait(timeout=5.0))
                first_thread = bridge._update_thread
                bridge.cancel_update_download()

                # Start second download before first worker exits
                bridge.start_update_download({"source": "relay"})
                self.assertTrue(second_entered.wait(timeout=5.0))
                second_thread = bridge._update_thread

                # Let retiring first worker finish and attempt stale updates
                first_release.set()
                self.assertIsNotNone(first_thread)
                assert first_thread is not None
                first_thread.join(timeout=5.0)

                # First worker must not corrupt second download status or stage dir
                mid_st = bridge.get_update_status()
                self.assertEqual(mid_st["status"], "downloading")
                self.assertEqual(mid_st["downloaded_bytes"], 256)
                self.assertFalse(stage_dirs[0].exists())
                self.assertTrue(stage_dirs[1].exists())

                # Let second download complete normally
                second_release.set()
                self.assertIsNotNone(second_thread)
                assert second_thread is not None
                second_thread.join(timeout=5.0)

            final_st = bridge.get_update_status()
            self.assertEqual(final_st["status"], "ready")
            self.assertTrue(Path(final_st["staged_file"]).is_file())
            self.assertEqual(Path(final_st["staged_file"]).read_bytes(), b"second-ok")
            if bridge._update_stage_dir is not None and bridge._update_stage_dir.exists():
                import shutil

                shutil.rmtree(bridge._update_stage_dir, ignore_errors=True)

    @unittest.skipUnless(sys.platform == "darwin", "macOS app bundle apply concurrency test")
    def test_duplicate_apply_returns_409_and_failure_restores_ready(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bridge_apply_409_") as tmp:
            root = Path(tmp)
            dummy_app = root / "SW Studio.app"
            dummy_app.mkdir()
            staged = root / "SWStudio-9.9.9-macos-arm64.zip"
            staged.write_bytes(b"zip")

            bridge = StudioBridgeServer(config_path=root / "cfg.json")
            with bridge._lock:
                bridge._update_status["status"] = "ready"
                bridge._update_status["stage"] = "ready"
                bridge._update_status["staged_file"] = str(staged)
                bridge._update_stage_dir = root
            _bhost, bport, token = bridge.start_in_background()
            bbase = f"http://127.0.0.1:{bport}"

            try:
                # 1. Failed launch restores status to "ready"
                with mock.patch(
                    "bp2sw.studio_bridge.prepare_and_launch_macos_app_update",
                    side_effect=RuntimeError("launch boom"),
                ):
                    fc, _fh, _fb = _http_call(
                        f"{bbase}/local/updates/apply",
                        method="POST",
                        token=token,
                        json_body={"host_pid": 1234, "app_bundle_path": str(dummy_app)},
                    )
                self.assertEqual(fc, 500)
                self.assertEqual(bridge.get_update_status()["status"], "ready")

                # 2. Concurrent apply gets HTTP 409
                launch_entered = threading.Event()
                launch_release = threading.Event()
                first_result: List[Tuple[int, bytes]] = []

                def slow_launch(*args: Any, **kwargs: Any) -> Path:
                    launch_entered.set()
                    launch_release.wait(timeout=5.0)
                    return root / "apply.sh"

                with mock.patch(
                    "bp2sw.studio_bridge.prepare_and_launch_macos_app_update",
                    side_effect=slow_launch,
                ):
                    t1 = threading.Thread(
                        target=lambda: first_result.append(
                            (
                                _http_call(
                                    f"{bbase}/local/updates/apply",
                                    method="POST",
                                    token=token,
                                    json_body={"host_pid": 1234, "app_bundle_path": str(dummy_app)},
                                )[0],
                                b"",
                            )
                        ),
                        daemon=True,
                    )
                    t1.start()
                    self.assertTrue(launch_entered.wait(timeout=5.0))
                    dup_code, _dh, _db = _http_call(
                        f"{bbase}/local/updates/apply",
                        method="POST",
                        token=token,
                        json_body={"host_pid": 1234, "app_bundle_path": str(dummy_app)},
                    )
                    self.assertEqual(dup_code, 409)
                    launch_release.set()
                    t1.join(timeout=5.0)

                self.assertEqual(first_result[0][0], 200)
                self.assertEqual(bridge.get_update_status()["status"], "applying")
            finally:
                bridge.stop()


class TestHygieneAndPackaging(unittest.TestCase):
    def test_no_emoji_and_pure_lf(self) -> None:
        for rel in PHASE_A_FILES:
            path = REPO_ROOT / rel
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CRLF found in {rel}")
            text = raw.decode("utf-8")
            m = EMOJI_RE.search(text)
            self.assertIsNone(m, f"Emoji found in {rel}: {m.group(0)!r}" if m else "")

    def test_packaging_spec_constraints(self) -> None:
        spec_text = (REPO_ROOT / "packaging" / "studio_bridge.spec").read_text(encoding="utf-8")
        self.assertIn('"bp2sw.studio_updater"', spec_text)
        self.assertIn("console=True", spec_text)
        self.assertIn('exe_kwargs["icon"]', spec_text)
        self.assertIn('"mfg_quote"', spec_text)


if __name__ == "__main__":
    unittest.main()
