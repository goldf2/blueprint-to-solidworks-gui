"""Tests for Casdoor SSO Cloud Relay Server (sw_relay) and Outbound Windows Node Worker."""

from __future__ import annotations

import ast
import base64
import io
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import patch

from bp2sw.config import AppConfig
from bp2sw.schemas import BlueprintSpec, HoleSpec, PlateSpec
from bp2sw.sw_remote import RemoteSWClient
from sw_relay import DEFAULT_RELAY_URL, RELAY_VERSION
from sw_relay.casdoor_client import (
    RelayUser,
    build_authorize_url,
    exchange_code_for_user,
)
from sw_relay.config import RelayServerConfig, load_config_from_env
from sw_relay.server import RelayHTTPServer, _is_loopback_peer
from sw_server.relay_interface import AbstractRelayTransport
from sw_server.relay_worker import (
    CloudRelayClient,
    HttpRelayTransport,
    OutboundRelayWorker,
    generate_default_node_id,
    load_relay_session,
    save_relay_session_atomic,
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

NEW_AND_MODIFIED_FILES: Tuple[str, ...] = (
    "sw_relay/__init__.py",
    "sw_relay/__main__.py",
    "sw_relay/config.py",
    "sw_relay/casdoor_client.py",
    "sw_relay/store.py",
    "sw_relay/server.py",
    "sw_relay/Dockerfile",
    "sw_relay/docker-compose.yml",
    "sw_relay/.env.example",
    "sw_relay/README.md",
    "sw_server/relay_worker.py",
    "sw_server/server.py",
    "bp2sw/sw_remote.py",
    "tests/test_sw_relay.py",
)


def _make_plate_spec(dno: str = "R-001", name: str = "Bracket") -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number=dno,
        part_name=name,
        category="plate_with_holes",
        material="Q235",
        plate=PlateSpec(
            length_mm=100.0,
            width_mm=60.0,
            thickness_mm=8.0,
            holes=[HoleSpec(x_mm=50.0, y_mm=30.0, diameter_mm=10.0, through_all=True)],
        ),
    )


def _http_call(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    json_body: Optional[Dict[str, Any]] = None,
    raw_body: Optional[bytes] = None,
    content_type: Optional[str] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, str], bytes]:
    headers: Dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = raw_body
    if json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    elif content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), hdrs, resp.read()
    except urllib.error.HTTPError as exc:
        hdrs = {k.lower(): v for k, v in exc.headers.items()}
        return int(exc.code), hdrs, exc.read()


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    json_body: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any]]:
    status, _hdrs, raw = _http_call(
        url, method=method, token=token, json_body=json_body, timeout=timeout
    )
    if not raw:
        return status, {}
    return status, json.loads(raw.decode("utf-8"))


def _db_contains_literal(db_path: Path, needle: str) -> bool:
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        ]
        for tbl in tables:
            rows = conn.execute(f"SELECT * FROM {tbl}").fetchall()
            for row in rows:
                for col in row:
                    if isinstance(col, str) and needle in col:
                        return True
        return False
    finally:
        conn.close()


def _make_artifacts_zip(files: Dict[str, bytes], manifest: Dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc_name, content in files.items():
            zf.writestr(arc_name, content)
        zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))
    return buf.getvalue()


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._now = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += float(seconds)


class TestRelayConfigAndCasdoor(unittest.TestCase):
    def test_config_defaults_and_clamping(self) -> None:
        cfg = load_config_from_env(
            {
                "RELAY_PORT": "99999",
                "RELAY_TOKEN_TTL_DAYS": "999",
                "RELAY_NODE_OFFLINE_SEC": "1",
                "RELAY_JOB_TTL_SEC": "5",
                "RELAY_POLL_TIMEOUT_SEC": "99",
                "RELAY_ALLOW_DEV_LOGIN": "yes",
                "RELAY_PUBLIC_ORIGIN": "https://sw.oaktechz.com/",
                "CASDOOR_ENDPOINT": "https://casdoor.xiangshu.me/",
                "CASDOOR_CLIENT_ID": "cid-1",
                "CASDOOR_CLIENT_SECRET": "super-secret-value",
            }
        )
        self.assertEqual(cfg.port, 65535)
        self.assertEqual(cfg.token_ttl_days, 365)
        self.assertEqual(cfg.node_offline_sec, 10)
        self.assertEqual(cfg.job_ttl_sec, 60)
        self.assertEqual(cfg.poll_timeout_sec, 25)
        self.assertTrue(cfg.allow_dev_login)
        self.assertEqual(cfg.public_origin, "https://sw.oaktechz.com")
        self.assertEqual(cfg.casdoor_endpoint, "https://casdoor.xiangshu.me")
        self.assertTrue(cfg.casdoor_configured)
        # Client secret must not appear in repr().
        self.assertNotIn("super-secret-value", repr(cfg))

        self.assertEqual(DEFAULT_RELAY_URL, "https://sw.oaktechz.com")
        self.assertEqual(RELAY_VERSION, "1.0.0")

        with self.assertRaises(ValueError):
            load_config_from_env({"RELAY_PUBLIC_ORIGIN": "ftp://invalid.example"})

    def test_build_authorize_url(self) -> None:
        cfg = RelayServerConfig(
            data_dir="/tmp",
            public_origin="https://sw.oaktechz.com",
            casdoor_endpoint="https://casdoor.xiangshu.me",
            casdoor_client_id="1e2b09d2864bbd3b0f07",
            casdoor_client_secret="secret-xyz",
        )
        url = build_authorize_url(cfg, "state-abc-123")
        parsed = urllib.parse.urlsplit(url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "casdoor.xiangshu.me")
        self.assertEqual(parsed.path, "/login/oauth/authorize")
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(qs["client_id"], ["1e2b09d2864bbd3b0f07"])
        self.assertEqual(qs["response_type"], ["code"])
        self.assertEqual(qs["redirect_uri"], ["https://sw.oaktechz.com/auth/casdoor/callback"])
        self.assertEqual(qs["scope"], ["openid profile email"])
        self.assertEqual(qs["state"], ["state-abc-123"])

    def test_exchange_code_fallback_and_org_check(self) -> None:
        cfg = RelayServerConfig(
            data_dir="/tmp",
            casdoor_endpoint="https://casdoor.xiangshu.me",
            casdoor_org="oaktechz-saas",
            casdoor_client_id="cid",
            casdoor_client_secret="very-secret-token",
        )

        # Fallback from /api/userinfo (404) to /api/get-account.
        def _mock_http_ok(url, **kwargs):
            if url.endswith("/api/login/oauth/access_token"):
                return 200, {"access_token": "raw-access-tok-999"}
            if url.endswith("/api/userinfo"):
                return 404, {"_http_error": "not found"}
            if url.endswith("/api/get-account"):
                return 200, {
                    "status": "ok",
                    "data": {
                        "owner": "oaktechz-saas",
                        "name": "alice",
                        "displayName": "Alice Zhang",
                        "email": "alice@example.com",
                        "avatar": "https://example.com/a.png",
                    },
                }
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("sw_relay.casdoor_client._http_json_request", side_effect=_mock_http_ok):
            user = exchange_code_for_user(cfg, "code-1")
        self.assertEqual(user.user_id, "oaktechz-saas/alice")
        self.assertEqual(user.display_name, "Alice Zhang")

        # Wrong organization rejected without leaking secret/token.
        def _mock_http_wrong_org(url, **kwargs):
            if url.endswith("/api/login/oauth/access_token"):
                return 200, {"access_token": "raw-access-tok-secret"}
            return 200, {"owner": "other-org", "name": "mallory"}

        with patch("sw_relay.casdoor_client._http_json_request", side_effect=_mock_http_wrong_org):
            with self.assertRaises(ValueError) as ctx:
                exchange_code_for_user(cfg, "code-2")
        self.assertNotIn("very-secret-token", str(ctx.exception))
        self.assertNotIn("raw-access-tok-secret", str(ctx.exception))

        # Forbidden user rejected.
        def _mock_http_forbidden(url, **kwargs):
            if url.endswith("/api/login/oauth/access_token"):
                return 200, {"access_token": "raw-access-tok-forb"}
            return 200, {"owner": "oaktechz-saas", "name": "banned", "isForbidden": True}

        with patch("sw_relay.casdoor_client._http_json_request", side_effect=_mock_http_forbidden):
            with self.assertRaises(ValueError):
                exchange_code_for_user(cfg, "code-3")


class TestRelayServerAndWorkerE2E(unittest.TestCase):
    def _start_server(
        self,
        tmp_dir: str,
        *,
        allow_dev_login: bool = False,
        casdoor_client_id: str = "cid-test",
        casdoor_client_secret: str = "csecret-test",
        casdoor_exchange_fn: Optional[Callable[[RelayServerConfig, str], RelayUser]] = None,
        node_offline_sec: int = 45,
        job_ttl_sec: int = 1800,
        poll_timeout_sec: int = 5,
        ingest_timeout_sec: float = 10.0,
        clock: Callable[[], float] = time.time,
    ) -> Tuple[RelayHTTPServer, str]:
        cfg = RelayServerConfig(
            host="127.0.0.1",
            port=0,
            public_origin="http://127.0.0.1",
            data_dir=tmp_dir,
            casdoor_endpoint="https://casdoor.xiangshu.me",
            casdoor_org="oaktechz-saas",
            casdoor_app="sw-studio",
            casdoor_client_id=casdoor_client_id,
            casdoor_client_secret=casdoor_client_secret,
            node_offline_sec=node_offline_sec,
            job_ttl_sec=job_ttl_sec,
            poll_timeout_sec=poll_timeout_sec,
            allow_dev_login=allow_dev_login,
        )
        srv = RelayHTTPServer(
            cfg,
            casdoor_exchange_fn=casdoor_exchange_fn,
            ingest_timeout_sec=ingest_timeout_sec,
            clock=clock,
        )
        _host, port = srv.start_in_background()
        return srv, f"http://127.0.0.1:{port}"

    def _login_user_via_mock_casdoor(self, base_url: str, code: str) -> Tuple[str, Dict[str, Any]]:
        st, start_data = _http_json(
            f"{base_url}/auth/v1/login/start",
            method="POST",
            json_body={"device_name": f"dev-{code}", "platform": "darwin", "role": "client"},
        )
        self.assertEqual(st, 200)
        parsed = urllib.parse.urlsplit(start_data["auth_url"])
        state = urllib.parse.parse_qs(parsed.query)["state"][0]
        cb_st, cb_hdrs, cb_body = _http_call(
            f"{base_url}/auth/casdoor/callback?code={urllib.parse.quote(code)}&state={urllib.parse.quote(state)}"
        )
        self.assertEqual(cb_st, 200)
        self.assertIn("default-src 'none'", cb_hdrs.get("content-security-policy", ""))
        self.assertIsNone(EMOJI_RE.search(cb_body.decode("utf-8")))
        poll_st, poll_data = _http_json(
            f"{base_url}/auth/v1/login/poll",
            method="POST",
            json_body={
                "login_id": start_data["login_id"],
                "poll_secret": start_data["poll_secret"],
            },
        )
        self.assertEqual(poll_st, 200)
        self.assertEqual(poll_data["status"], "completed")
        return str(poll_data["access_token"]), dict(poll_data["user"])

    def test_healthz_and_unconfigured_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, base = self._start_server(tmp, casdoor_client_id="", casdoor_client_secret="")
            try:
                st, data = _http_json(f"{base}/healthz")
                self.assertEqual(st, 200)
                self.assertTrue(data["ok"])
                self.assertEqual(data["service"], "sw-relay")
                self.assertFalse(data["casdoor_configured"])

                st2, err2 = _http_json(f"{base}/auth/v1/login/start", method="POST", json_body={})
                self.assertEqual(st2, 503)
                self.assertIn("Casdoor", err2["error"])
            finally:
                srv.stop()

    def test_casdoor_login_flow_csrf_one_time_delivery_and_expiry(self) -> None:
        clock = _FakeClock()

        def _exchange(_cfg: RelayServerConfig, code: str) -> RelayUser:
            return RelayUser(
                user_id="oaktechz-saas/alice",
                owner="oaktechz-saas",
                name="alice",
                display_name="Alice <Test>",
                email="alice@example.com",
            )

        with tempfile.TemporaryDirectory() as tmp:
            srv, base = self._start_server(tmp, casdoor_exchange_fn=_exchange, clock=clock)
            try:
                # Start login session.
                st, start = _http_json(
                    f"{base}/auth/v1/login/start",
                    method="POST",
                    json_body={"device_name": "macbook", "platform": "darwin", "role": "client"},
                )
                self.assertEqual(st, 200)
                login_id = start["login_id"]
                poll_secret = start["poll_secret"]
                state = urllib.parse.parse_qs(urllib.parse.urlsplit(start["auth_url"]).query)["state"][0]

                # Pending before callback.
                pst, pdata = _http_json(
                    f"{base}/auth/v1/login/poll",
                    method="POST",
                    json_body={"login_id": login_id, "poll_secret": poll_secret},
                )
                self.assertEqual(pst, 200)
                self.assertEqual(pdata["status"], "pending")

                # Wrong poll_secret rejected.
                wst, _ = _http_json(
                    f"{base}/auth/v1/login/poll",
                    method="POST",
                    json_body={"login_id": login_id, "poll_secret": "wrong-secret"},
                )
                self.assertEqual(wst, 403)

                # Invalid CSRF state rejected.
                bad_st, bad_hdrs, bad_html = _http_call(
                    f"{base}/auth/casdoor/callback?code=c1&state=invalid-state"
                )
                self.assertEqual(bad_st, 400)
                self.assertIn("default-src 'none'", bad_hdrs.get("content-security-policy", ""))
                self.assertIsNone(EMOJI_RE.search(bad_html.decode("utf-8")))

                # Valid callback escapes display_name in HTML.
                ok_st, ok_hdrs, ok_html = _http_call(
                    f"{base}/auth/casdoor/callback?code=c1&state={urllib.parse.quote(state)}"
                )
                self.assertEqual(ok_st, 200)
                html_text = ok_html.decode("utf-8")
                self.assertNotIn("<Test>", html_text)
                self.assertIn("&lt;Test&gt;", html_text)
                self.assertIn("default-src 'none'", ok_hdrs.get("content-security-policy", ""))

                # First poll delivers token once.
                pst1, pdata1 = _http_json(
                    f"{base}/auth/v1/login/poll",
                    method="POST",
                    json_body={"login_id": login_id, "poll_secret": poll_secret},
                )
                self.assertEqual(pst1, 200)
                self.assertEqual(pdata1["status"], "completed")
                raw_token = pdata1["access_token"]
                self.assertTrue(raw_token.startswith("swr_"))

                # Second poll returns consumed with no token.
                pst2, pdata2 = _http_json(
                    f"{base}/auth/v1/login/poll",
                    method="POST",
                    json_body={"login_id": login_id, "poll_secret": poll_secret},
                )
                self.assertEqual(pst2, 200)
                self.assertEqual(pdata2["status"], "consumed")
                self.assertNotIn("access_token", pdata2)

                # Raw token must NOT exist anywhere in SQLite after consumption.
                self.assertFalse(_db_contains_literal(srv.store.db_path, raw_token))

                # Expired login session rejected.
                st_exp, start_exp = _http_json(f"{base}/auth/v1/login/start", method="POST", json_body={})
                self.assertEqual(st_exp, 200)
                clock.advance(301)
                epst, epdata = _http_json(
                    f"{base}/auth/v1/login/poll",
                    method="POST",
                    json_body={
                        "login_id": start_exp["login_id"],
                        "poll_secret": start_exp["poll_secret"],
                    },
                )
                self.assertEqual(epst, 200)
                self.assertEqual(epdata["status"], "expired")
            finally:
                srv.stop()

    def test_dev_login_guards_and_token_hash_only(self) -> None:
        self.assertTrue(_is_loopback_peer("127.0.0.1"))
        self.assertTrue(_is_loopback_peer("::1"))
        self.assertTrue(_is_loopback_peer("::ffff:127.0.0.1"))
        self.assertFalse(_is_loopback_peer("192.168.1.10"))

        with tempfile.TemporaryDirectory() as tmp:
            srv_off, base_off = self._start_server(tmp, allow_dev_login=False)
            try:
                st, _ = _http_json(f"{base_off}/auth/v1/dev-login", method="POST", json_body={})
                self.assertEqual(st, 404)
            finally:
                srv_off.stop()

        with tempfile.TemporaryDirectory() as tmp:
            srv_on, base_on = self._start_server(tmp, allow_dev_login=True)
            try:
                st, data = _http_json(
                    f"{base_on}/auth/v1/dev-login",
                    method="POST",
                    json_body={"name": "devuser"},
                )
                self.assertEqual(st, 200)
                tok = data["access_token"]
                self.assertFalse(_db_contains_literal(srv_on.store.db_path, tok))

                # Non-loopback peer blocked with 404 even when allow_dev_login=True.
                with patch("sw_relay.server._is_loopback_peer", return_value=False):
                    st_remote, _ = _http_json(f"{base_on}/auth/v1/dev-login", method="POST", json_body={})
                self.assertEqual(st_remote, 404)
            finally:
                srv_on.stop()

    def test_cross_user_isolation(self) -> None:
        def _exchange(_cfg: RelayServerConfig, code: str) -> RelayUser:
            return RelayUser(
                user_id=f"oaktechz-saas/{code}",
                owner="oaktechz-saas",
                name=code,
                display_name=code.title(),
            )

        with tempfile.TemporaryDirectory() as tmp:
            srv, base = self._start_server(tmp, casdoor_exchange_fn=_exchange)
            try:
                tok_a, _user_a = self._login_user_via_mock_casdoor(base, "alice")
                tok_b, _user_b = self._login_user_via_mock_casdoor(base, "bob")

                node_id = "win-node-alice-01"
                rst, _ = _http_json(
                    f"{base}/relay/v1/nodes/register",
                    method="POST",
                    token=tok_a,
                    json_body={"node_id": node_id, "display_name": "Alice PC"},
                )
                self.assertEqual(rst, 200)

                # User B cannot hijack User A's node_id.
                hijack_st, _ = _http_json(
                    f"{base}/relay/v1/nodes/register",
                    method="POST",
                    token=tok_b,
                    json_body={"node_id": node_id, "display_name": "Evil PC"},
                )
                self.assertEqual(hijack_st, 403)

                # User B does not see User A's node.
                lst_st, lst_data = _http_json(f"{base}/relay/v1/nodes", token=tok_b)
                self.assertEqual(lst_st, 200)
                self.assertEqual(lst_data["nodes"], [])

                # User A submits a job.
                jst, jdata = _http_json(
                    f"{base}/relay/v1/nodes/{node_id}/api/v1/jobs",
                    method="POST",
                    token=tok_a,
                    json_body={"spec": _make_plate_spec().model_dump(mode="json")},
                )
                self.assertEqual(jst, 202)
                job_id = jdata["job_id"]

                # User B gets 403/404 on every node/job endpoint for User A's node.
                checks = [
                    ("GET", f"/relay/v1/nodes/{node_id}/api/v1/health", None),
                    ("GET", f"/relay/v1/nodes/{node_id}/api/v1/jobs", None),
                    ("POST", f"/relay/v1/nodes/{node_id}/api/v1/jobs", {"spec": _make_plate_spec().model_dump(mode="json")}),
                    ("GET", f"/relay/v1/nodes/{node_id}/api/v1/jobs/{job_id}", None),
                    ("GET", f"/relay/v1/nodes/{node_id}/api/v1/jobs/{job_id}/artifacts.zip", None),
                    ("POST", f"/relay/v1/nodes/{node_id}/api/v1/jobs/{job_id}/cancel", {}),
                    ("DELETE", f"/relay/v1/nodes/{node_id}/api/v1/jobs/{job_id}", None),
                    ("POST", f"/relay/v1/nodes/{node_id}/api/v1/ingest/dwg", {"filename": "a.dwg", "content_b64": base64.b64encode(b"dwg").decode()}),
                    ("POST", f"/relay/v1/nodes/{node_id}/heartbeat", {}),
                    ("POST", f"/relay/v1/nodes/{node_id}/poll", {"timeout_sec": 0.1}),
                ]
                for method, path, body in checks:
                    cst, _ = _http_json(f"{base}{path}", method=method, token=tok_b, json_body=body)
                    self.assertIn(cst, (403, 404), f"Expected 403/404 for {method} {path}, got {cst}")
            finally:
                srv.stop()

    def test_e2e_build_ingest_cancel_offline_logout_and_cleanup(self) -> None:
        clock = _FakeClock()

        def _exchange(_cfg: RelayServerConfig, code: str) -> RelayUser:
            return RelayUser(
                user_id="oaktechz-saas/alice",
                owner="oaktechz-saas",
                name="alice",
                display_name="Alice",
            )

        cancel_seen = threading.Event()
        job_started = threading.Event()

        def _mock_runner(
            kind: str,
            payload: Dict[str, Any],
            log_cb: Callable[[str], None],
            cancel_event: threading.Event,
        ) -> Tuple[Dict[str, Any], Optional[bytes]]:
            if kind == "ingest_dwg":
                raw_dwg = base64.b64decode(payload["content_b64"])
                self.assertEqual(raw_dwg, b"AC1032-FAKE-DWG")
                return {
                    "ok": True,
                    "dxf_name": "sample.dxf",
                    "dxf_b64": base64.b64encode(b"0\nSECTION\n2\nEOF\n").decode("ascii"),
                    "render_png_b64": base64.b64encode(b"\x89PNG-DWG").decode("ascii"),
                    "has_splines": True,
                    "spline_count": 3,
                    "vector_summary": "12 lines",
                    "title_block_attrs": {"drawing_number": "D-99"},
                }, None

            spec_dict = payload.get("spec") or {}
            if spec_dict.get("drawing_number") == "CANCEL-ME":
                job_started.set()
                for idx in range(30):
                    log_cb(f"working step {idx}")
                    if cancel_event.is_set():
                        cancel_seen.set()
                        raise RuntimeError("cancelled by user")
                    time.sleep(0.05)
                return {"calculated_mass_kg": 0.0}, None

            log_cb("step 1: sketch")
            time.sleep(0.05)
            log_cb("step 2: extrude")
            zip_bytes = _make_artifacts_zip(
                {
                    "R-001_Bracket.SLDPRT": b"SLDPRT-CONTENT",
                    "R-001_Bracket.STEP": b"ISO-10303-21;",
                    "R-001_Bracket_preview.stl": b"solid x\nendsolid x\n",
                },
                {
                    "part": "R-001_Bracket.SLDPRT",
                    "step": "R-001_Bracket.STEP",
                    "stl_preview": "R-001_Bracket_preview.stl",
                },
            )
            return {
                "calculated_mass_kg": 1.25,
                "features": ["Boss-Extrude1", "Cut-Extrude1"],
                "log_lines": ["done"],
                "failed_boss_count": 0,
                "failed_cut_count": 0,
                "failed_feature_details": [],
                "unconsumed_sketch_count": 0,
                "drawing_only": False,
            }, zip_bytes

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "client_out"
            cache_dir = Path(tmp) / "dwg_cache"
            dwg_file = Path(tmp) / "sample.dwg"
            dwg_file.write_bytes(b"AC1032-FAKE-DWG")

            srv, base = self._start_server(
                tmp,
                casdoor_exchange_fn=_exchange,
                node_offline_sec=45,
                job_ttl_sec=60,
                poll_timeout_sec=2,
                clock=clock,
            )
            node_id = "win-node-e2e-01"
            worker: Optional[OutboundRelayWorker] = None
            try:
                tok_node, _ = self._login_user_via_mock_casdoor(base, "alice")
                tok_client, _ = self._login_user_via_mock_casdoor(base, "alice")

                worker = OutboundRelayWorker(
                    relay_url=base,
                    access_token=tok_node,
                    node_id=node_id,
                    display_name="Workshop-PC",
                    heartbeat_interval_sec=1.0,
                    poll_timeout_sec=1.5,
                    local_sw_runner=_mock_runner,
                )
                worker.start()

                # Wait until node registers online.
                relay_cli = CloudRelayClient(base, tok_client)
                me = relay_cli.get_me()
                self.assertTrue(me["ok"])
                self.assertEqual(me["user"]["user_id"], "oaktechz-saas/alice")

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    nodes = relay_cli.list_nodes()
                    if nodes and nodes[0]["online"]:
                        break
                    time.sleep(0.05)
                ok_probe, _msg_probe, tel = relay_cli.probe_node_health(node_id)
                self.assertTrue(ok_probe)
                self.assertEqual(tel["server_mode"], "relay")

                # Drop-in RemoteSWClient pointed at relay proxy prefix.
                client_cfg = AppConfig(
                    sw_remote_url=f"{base}/relay/v1/nodes/{node_id}",
                    sw_remote_token=tok_client,
                    output_dir=str(out_dir),
                    export_sldprt=True,
                    export_step=True,
                    export_stl_preview=True,
                )
                rclient = RemoteSWClient(client_cfg, poll_interval=0.05)
                hc_ok, _hc_msg = rclient.check_health()
                self.assertTrue(hc_ok)

                # 1) Build job + incremental logs + artifacts.zip extraction.
                collected_logs: List[str] = []
                build_out = rclient.build_part_and_drawing(
                    client_cfg,
                    _make_plate_spec(),
                    log_cb=collected_logs.append,
                )
                self.assertAlmostEqual(build_out.calculated_mass_kg, 1.25)
                self.assertTrue(Path(build_out.part_path).is_file())
                self.assertEqual(Path(build_out.part_path).read_bytes(), b"SLDPRT-CONTENT")
                self.assertTrue(Path(build_out.step_path).is_file())
                self.assertTrue(Path(build_out.stl_preview_path).is_file())
                joined_logs = "\n".join(collected_logs)
                self.assertIn("step 1: sketch", joined_logs)
                self.assertIn("step 2: extrude", joined_logs)

                # 2) ingest_dwg round-trip and auto-cleanup.
                ingest_res = rclient.ingest_dwg(dwg_file, cache_dir, timeout=10.0)
                self.assertEqual(ingest_res.source_kind, "dwg")
                self.assertTrue(Path(ingest_res.dxf_path).is_file())
                self.assertTrue(Path(ingest_res.render_png_path).is_file())
                self.assertEqual(ingest_res.spline_count, 3)
                self.assertEqual(ingest_res.title_block_attrs.get("drawing_number"), "D-99")
                self.assertEqual(rclient.list_jobs(), [])

                # 3) Cancel mid-job.
                cancel_ev = threading.Event()
                err_holder: List[Exception] = []

                def _run_cancel_job() -> None:
                    try:
                        rclient.build_part_and_drawing(
                            client_cfg,
                            _make_plate_spec("CANCEL-ME", "Long"),
                            cancel_event=cancel_ev,
                        )
                    except Exception as exc:
                        err_holder.append(exc)

                t_cancel = threading.Thread(target=_run_cancel_job)
                t_cancel.start()
                self.assertTrue(job_started.wait(timeout=5.0))
                cancel_ev.set()
                t_cancel.join(timeout=5.0)
                self.assertFalse(t_cancel.is_alive())
                self.assertTrue(err_holder)
                self.assertTrue(cancel_seen.wait(timeout=5.0))

                # 4) TTL cleanup removes expired jobs and disk directories.
                jst, jdata = _http_json(
                    f"{base}/relay/v1/nodes/{node_id}/api/v1/jobs",
                    method="POST",
                    token=tok_client,
                    json_body={"spec": _make_plate_spec("TTL-01", "Old").model_dump(mode="json")},
                )
                self.assertEqual(jst, 202)
                ttl_jid = jdata["job_id"]
                ttl_dir = srv.store.jobs_dir / ttl_jid
                self.assertTrue(ttl_dir.is_dir())
                _http_json(
                    f"{base}/relay/v1/nodes/{node_id}/api/v1/jobs/{ttl_jid}/cancel",
                    method="POST",
                    token=tok_client,
                    json_body={},
                )
                clock.advance(120)
                cleaned = srv.store.cleanup_expired()
                self.assertGreaterEqual(cleaned["jobs"], 1)
                self.assertFalse(ttl_dir.exists())

                # 5) Stop worker -> node offline -> HTTP 503.
                worker.stop()
                worker = None
                off_st, _ = _http_json(f"{base}/relay/v1/nodes/{node_id}/api/v1/health", token=tok_client)
                self.assertEqual(off_st, 503)

                # 6) Logout revokes token -> 401 afterwards.
                lo_st, _ = _http_json(f"{base}/auth/v1/logout", method="POST", token=tok_node, json_body={})
                self.assertEqual(lo_st, 200)
                me_after, _ = _http_json(f"{base}/auth/v1/me", token=tok_node)
                self.assertEqual(me_after, 401)
            finally:
                if worker is not None:
                    worker.stop()
                srv.stop()

    def test_active_poll_does_not_resurrect_offline_or_logged_out_node(self) -> None:
        def _exchange(_cfg: RelayServerConfig, code: str) -> RelayUser:
            return RelayUser(
                user_id="oaktechz-saas/alice",
                owner="oaktechz-saas",
                name="alice",
                display_name="Alice",
            )

        with tempfile.TemporaryDirectory() as tmp:
            srv, base = self._start_server(
                tmp,
                casdoor_exchange_fn=_exchange,
                poll_timeout_sec=10,
            )
            try:
                tok_node, _ = self._login_user_via_mock_casdoor(base, "alice")
                tok_client, _ = self._login_user_via_mock_casdoor(base, "alice")
                node_id = "win-node-race-01"

                # Scenario 1: active /poll + /offline
                rst, _ = _http_json(
                    f"{base}/relay/v1/nodes/register",
                    method="POST",
                    token=tok_node,
                    json_body={"node_id": node_id, "display_name": "Race PC"},
                )
                self.assertEqual(rst, 200)

                poll_result_1: Dict[str, Any] = {}

                def _poll_once(token: str, out: Dict[str, Any]) -> None:
                    t0 = time.monotonic()
                    st, _hdrs, _body = _http_call(
                        f"{base}/relay/v1/nodes/{node_id}/poll",
                        method="POST",
                        token=token,
                        json_body={"timeout_sec": 10.0},
                        timeout=12.0,
                    )
                    out["status"] = st
                    out["elapsed"] = time.monotonic() - t0

                th1 = threading.Thread(target=_poll_once, args=(tok_node, poll_result_1))
                th1.start()
                time.sleep(0.25)

                off_st, _ = _http_json(
                    f"{base}/relay/v1/nodes/{node_id}/offline",
                    method="POST",
                    token=tok_node,
                    json_body={},
                )
                self.assertEqual(off_st, 200)
                th1.join(timeout=4.0)
                self.assertFalse(th1.is_alive())
                self.assertEqual(poll_result_1.get("status"), 204)
                self.assertLess(poll_result_1.get("elapsed", 99.0), 3.0)

                hc_st_1, _ = _http_json(
                    f"{base}/relay/v1/nodes/{node_id}/api/v1/health",
                    token=tok_client,
                )
                self.assertEqual(hc_st_1, 503)

                # Direct store check: touch_online_node_seen must not flip offline node online.
                sess_info = srv.store.authenticate_token(tok_node)
                assert sess_info is not None
                self.assertFalse(
                    srv.store.touch_online_node_seen(
                        node_id=node_id,
                        user_id="oaktechz-saas/alice",
                        session_id=str(sess_info["session_id"]),
                    )
                )
                node_after = srv.store.get_node(node_id, user_id="oaktechz-saas/alice")
                assert node_after is not None
                self.assertFalse(node_after["online_flag"])

                # Scenario 2: active /poll + /logout
                rst2, _ = _http_json(
                    f"{base}/relay/v1/nodes/register",
                    method="POST",
                    token=tok_node,
                    json_body={"node_id": node_id, "display_name": "Race PC"},
                )
                self.assertEqual(rst2, 200)

                poll_result_2: Dict[str, Any] = {}
                th2 = threading.Thread(target=_poll_once, args=(tok_node, poll_result_2))
                th2.start()
                time.sleep(0.25)

                lo_st, _ = _http_json(
                    f"{base}/auth/v1/logout",
                    method="POST",
                    token=tok_node,
                    json_body={},
                )
                self.assertEqual(lo_st, 200)
                th2.join(timeout=4.0)
                self.assertFalse(th2.is_alive())
                self.assertIn(poll_result_2.get("status"), (204, 401))
                self.assertLess(poll_result_2.get("elapsed", 99.0), 3.0)

                hc_st_2, _ = _http_json(
                    f"{base}/relay/v1/nodes/{node_id}/api/v1/health",
                    token=tok_client,
                )
                self.assertEqual(hc_st_2, 503)

                # Direct store check: revoked session must be rejected by touch_online_node_seen.
                self.assertFalse(
                    srv.store.touch_online_node_seen(
                        node_id=node_id,
                        user_id="oaktechz-saas/alice",
                        session_id=str(sess_info["session_id"]),
                    )
                )
            finally:
                srv.stop()

    def test_worker_stops_on_401(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, base = self._start_server(tmp)
            worker = OutboundRelayWorker(
                relay_url=base,
                access_token="swr_invalid_token_12345",
                node_id="win-node-unauth-01",
                heartbeat_interval_sec=0.5,
                poll_timeout_sec=1.0,
            )
            try:
                worker.start()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    snap = worker.status_snapshot()
                    if "401" in snap["last_error"]:
                        break
                    time.sleep(0.05)
                snap = worker.status_snapshot()
                self.assertIn("401", snap["last_error"])
                self.assertFalse(snap["connected"])
            finally:
                worker.stop()
                srv.stop()

    def test_transport_abc_and_session_cache_permissions(self) -> None:
        transport = HttpRelayTransport("https://sw.oaktechz.com", "tok_abc", generate_default_node_id("My Host!"))
        self.assertIsInstance(transport, AbstractRelayTransport)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "relay_session.json"
            save_relay_session_atomic({"relay_url": "https://sw.oaktechz.com", "access_token": "tok"}, cfg_path)
            loaded = load_relay_session(cfg_path)
            self.assertEqual(loaded["relay_url"], "https://sw.oaktechz.com")
            if os.name != "nt":
                mode = stat.S_IMODE(cfg_path.stat().st_mode)
                self.assertEqual(mode, 0o600)


class TestHygieneAndStdlibOnly(unittest.TestCase):
    def test_sw_relay_is_stdlib_only(self) -> None:
        stdlib_names = set(sys.stdlib_module_names)
        for py_file in (REPO_ROOT / "sw_relay").glob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(top, stdlib_names, f"Non-stdlib import {top!r} in {py_file}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        continue
                    assert node.module is not None
                    top = node.module.split(".", 1)[0]
                    self.assertIn(top, stdlib_names, f"Non-stdlib import {top!r} in {py_file}")

    def test_zero_emoji_and_pure_lf(self) -> None:
        for rel in NEW_AND_MODIFIED_FILES:
            fp = REPO_ROOT / rel
            self.assertTrue(fp.is_file(), f"Missing file: {rel}")
            raw = fp.read_bytes()
            self.assertNotIn(b"\r", raw, f"CRLF detected in {rel}")
            text = raw.decode("utf-8")
            match = EMOJI_RE.search(text)
            self.assertIsNone(match, f"Emoji detected in {rel}: {match.group(0) if match else ''!r}")


if __name__ == "__main__":
    unittest.main()
