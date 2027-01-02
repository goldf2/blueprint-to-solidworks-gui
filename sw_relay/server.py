"""Stdlib HTTP cloud relay server with Casdoor SSO and node long-polling."""

from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import RELAY_VERSION
from .casdoor_client import RelayUser, build_authorize_url, exchange_code_for_user
from .config import RelayServerConfig
from .store import JOB_ID_RE, NODE_ID_RE, RelayStore
from .updates import (
    MAX_UPDATE_ASSET_BYTES,
    HttpGetFn,
    UpdateFeedCache,
    open_validated_upstream_stream,
)

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES: int = 100 * 1024 * 1024
MAX_ZIP_RESPONSE_BYTES: int = 252 * 1024 * 1024
_STREAM_CHUNK_BYTES: int = 65536
_LOGIN_TTL_SEC: int = 300
_CLEANUP_INTERVAL_SEC: float = 60.0
_INGEST_WAIT_TIMEOUT_SEC: float = 120.0
_LOOPBACK_IPS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

_RE_NODE_HEARTBEAT = re.compile(r"^/relay/v1/nodes/([^/]+)/heartbeat$")
_RE_NODE_OFFLINE = re.compile(r"^/relay/v1/nodes/([^/]+)/offline$")
_RE_NODE_POLL = re.compile(r"^/relay/v1/nodes/([^/]+)/poll$")
_RE_NODE_JOB_PROGRESS = re.compile(r"^/relay/v1/nodes/([^/]+)/jobs/([^/]+)/progress$")
_RE_NODE_JOB_ARTIFACT = re.compile(r"^/relay/v1/nodes/([^/]+)/jobs/([^/]+)/artifacts\.zip$")
_RE_NODE_JOB_COMPLETE = re.compile(r"^/relay/v1/nodes/([^/]+)/jobs/([^/]+)/complete$")
_RE_NODE_JOB_FAIL = re.compile(r"^/relay/v1/nodes/([^/]+)/jobs/([^/]+)/fail$")

_RE_CLIENT_HEALTH = re.compile(r"^/relay/v1/nodes/([^/]+)/api/v1/health$")
_RE_CLIENT_JOBS = re.compile(r"^/relay/v1/nodes/([^/]+)/api/v1/jobs$")
_RE_CLIENT_JOB_ARTIFACT = re.compile(r"^/relay/v1/nodes/([^/]+)/api/v1/jobs/([^/]+)/artifacts\.zip$")
_RE_CLIENT_JOB_CANCEL = re.compile(r"^/relay/v1/nodes/([^/]+)/api/v1/jobs/([^/]+)/cancel$")
_RE_CLIENT_JOB = re.compile(r"^/relay/v1/nodes/([^/]+)/api/v1/jobs/([^/]+)$")
_RE_CLIENT_INGEST_DWG = re.compile(r"^/relay/v1/nodes/([^/]+)/api/v1/ingest/dwg$")


def _is_loopback_peer(peer_ip: str) -> bool:
    return str(peer_ip or "").strip().lower() in _LOOPBACK_IPS


def _render_callback_html(title: str, heading: str, message: str, *, ok: bool) -> bytes:
    accent = "#0f766e" if ok else "#b91c1c"
    bg_tint = "#f0fdfa" if ok else "#fef2f2"
    border = "#99f6e4" if ok else "#fecaca"
    safe_title = html.escape(title, quote=True)
    safe_heading = html.escape(heading, quote=True)
    safe_message = html.escape(message, quote=True)
    doc = (
        "<!DOCTYPE html>"
        "<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        f"<title>{safe_title}</title>"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<style>"
        "body{margin:0;padding:32px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
        "background:#f8fafc;color:#0f172a;display:flex;justify-content:center;align-items:center;min-height:80vh;}"
        f".card{{max-width:460px;width:100%;background:#ffffff;border:1px solid {border};"
        "border-radius:12px;padding:28px;box-shadow:0 4px 16px rgba(15,23,42,0.06);}"
        f".badge{{display:inline-block;padding:4px 10px;border-radius:999px;font-size:12px;"
        f"font-weight:600;color:{accent};background:{bg_tint};margin-bottom:12px;}}"
        "h1{margin:0 0 12px 0;font-size:20px;line-height:1.4;}"
        "p{margin:0;font-size:14px;line-height:1.6;color:#475569;}"
        "</style></head><body><div class=\"card\">"
        f"<div class=\"badge\">{'AUTH OK' if ok else 'AUTH ERROR'}</div>"
        f"<h1>{safe_heading}</h1>"
        f"<p>{safe_message}</p>"
        "</div></body></html>"
    )
    return doc.encode("utf-8")


class _RelayThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        owner: "RelayHTTPServer",
    ) -> None:
        self.owner = owner
        super().__init__(server_address, handler_cls)


def _make_handler_class() -> type[BaseHTTPRequestHandler]:
    class _RelayRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Suppress raw request logs so tokens/codes/query strings never hit stdout/stderr.
            return

        @property
        def _owner(self) -> "RelayHTTPServer":
            return self.server.owner  # type: ignore[attr-defined]

        def _send_bytes(
            self,
            code: int,
            data: bytes,
            *,
            content_type: str,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _send_no_content(self) -> None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, content_type="application/json; charset=utf-8")

        def _send_error_json(self, code: int, message: str) -> None:
            self._send_json(code, {"error": message})

        def _send_html(self, code: int, html_bytes: bytes) -> None:
            self._send_bytes(
                code,
                html_bytes,
                content_type="text/html; charset=utf-8",
                extra_headers={
                    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                    "Cache-Control": "no-store",
                },
            )

        def _parse_content_length(self, *, max_bytes: int) -> Optional[int]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                self._send_error_json(400, "缺少 Content-Length 请求头")
                return None
            try:
                content_len = int(raw_len.strip())
            except ValueError:
                self._send_error_json(400, "无效的 Content-Length 请求头")
                return None
            if content_len < 0:
                self._send_error_json(400, "Content-Length 不能为负数")
                return None
            if content_len > max_bytes:
                self._send_error_json(413, f"请求体超过上限 ({max_bytes // (1024 * 1024)} MB)")
                return None
            return content_len

        def _read_json_body(self, *, allow_empty: bool = False) -> Optional[Dict[str, Any]]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                if allow_empty:
                    return {}
                self._send_error_json(400, "缺少 Content-Length 请求头")
                return None
            content_len = self._parse_content_length(max_bytes=MAX_REQUEST_BYTES)
            if content_len is None:
                return None
            if content_len == 0:
                if allow_empty:
                    return {}
                self._send_error_json(400, "请求体不能为空")
                return None

            chunks: List[bytes] = []
            remaining = content_len
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1024 * 1024))
                if not chunk:
                    self._send_error_json(400, "请求体读取不完整")
                    return None
                chunks.append(chunk)
                remaining -= len(chunk)
            try:
                data = json.loads(b"".join(chunks).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_error_json(400, "请求体不是有效的 UTF-8 JSON")
                return None
            if not isinstance(data, dict):
                self._send_error_json(400, "请求体必须是 JSON 对象")
                return None
            return data

        def _require_auth(self) -> Optional[Dict[str, Any]]:
            auth_hdr = str(self.headers.get("Authorization") or "")
            parts = auth_hdr.split(" ", 1)
            if len(parts) != 2 or parts[0].lower() != "bearer":
                self._send_error_json(401, "未授权：缺少有效的 Bearer Token")
                return None
            token = parts[1].strip()
            session = self._owner.store.authenticate_token(token)
            if session is None:
                self._send_error_json(401, "未授权：访问令牌无效或已过期")
                return None
            return session

        def _stream_file(self, file_path: Path, *, content_type: str) -> None:
            try:
                file_size = file_path.stat().st_size
                fh = open(file_path, "rb")
            except OSError:
                self._send_error_json(404, "文件不存在")
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(file_size))
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    chunk = fh.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                fh.close()

        def _check_node_owner_for_worker(self, node_id: str, user_id: str) -> bool:
            if not NODE_ID_RE.fullmatch(node_id):
                self._send_error_json(400, "无效的 node_id")
                return False
            owner = self._owner.store.get_node_owner(node_id)
            if owner is None:
                self._send_error_json(404, "未找到指定节点")
                return False
            if owner != user_id:
                self._send_error_json(403, "无权访问其他用户的节点")
                return False
            return True

        def _require_online_node_for_client(self, node_id: str, user_id: str) -> Optional[Dict[str, Any]]:
            if not NODE_ID_RE.fullmatch(node_id):
                self._send_error_json(400, "无效的 node_id")
                return None
            node = self._owner.store.get_node(node_id, user_id=user_id)
            if node is None:
                self._send_error_json(404, "未找到指定节点")
                return None
            if not node["online"]:
                self._send_error_json(503, "远程建模节点当前离线")
                return None
            return node

        # --- HTTP GET ---

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/healthz":
                cfg = self._owner.cfg
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "sw-relay",
                        "version": RELAY_VERSION,
                        "casdoor_configured": cfg.casdoor_configured,
                        "public_origin": cfg.public_origin,
                    },
                )
                return

            if path == "/updates/v1/latest":
                qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
                app_name = str((qs.get("app") or [""])[0]).strip()
                platform_name = str((qs.get("platform") or [""])[0]).strip()
                raw_pre = str((qs.get("include_prerelease") or ["0"])[0]).strip().lower()
                include_pre = raw_pre in ("1", "true", "yes")
                try:
                    payload = self._owner.update_feed.get_latest(
                        app_name,
                        platform_name,
                        include_prerelease=include_pre,
                    )
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                except Exception as exc:
                    self._send_error_json(502, f"Update feed unavailable: {exc}")
                    return
                self._send_json(200, payload)
                return

            if path == "/updates/v1/download":
                qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
                app_name = str((qs.get("app") or [""])[0]).strip()
                platform_name = str((qs.get("platform") or [""])[0]).strip()
                tag_name = str((qs.get("tag") or [""])[0]).strip()
                try:
                    upstream_url, safe_name, _expected_size = self._owner.update_feed.resolve_download_target(
                        app_name,
                        platform_name,
                        tag_name,
                    )
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                except KeyError as exc:
                    self._send_error_json(404, str(exc))
                    return
                except OverflowError as exc:
                    self._send_error_json(413, str(exc))
                    return
                except Exception as exc:
                    self._send_error_json(502, f"Update lookup failed: {exc}")
                    return

                try:
                    upstream_resp, content_length = open_validated_upstream_stream(
                        upstream_url,
                        allow_loopback_upstream=self._owner.update_feed.allow_loopback_upstream,
                        timeout_s=30.0,
                    )
                except ValueError as exc:
                    self._send_error_json(502, f"Blocked upstream redirect or URL: {exc}")
                    return
                except Exception as exc:
                    self._send_error_json(502, f"Upstream download failed: {exc}")
                    return

                try:
                    if content_length is not None and content_length > MAX_UPDATE_ASSET_BYTES:
                        self._send_error_json(413, "Update asset exceeds maximum allowed size")
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header(
                        "Content-Disposition",
                        f'attachment; filename="{safe_name}"',
                    )
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Cache-Control", "public, max-age=300")
                    if content_length is not None:
                        self.send_header("Content-Length", str(content_length))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    streamed = 0
                    while True:
                        chunk = upstream_resp.read(_STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        streamed += len(chunk)
                        if streamed > MAX_UPDATE_ASSET_BYTES:
                            break
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    try:
                        upstream_resp.close()
                    except Exception:
                        pass
                return

            if path == "/auth/casdoor/callback":
                qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
                err_param = str((qs.get("error") or [""])[0]).strip()
                if err_param:
                    err_desc = str((qs.get("error_description") or [err_param])[0]).strip()
                    self._send_html(
                        400,
                        _render_callback_html(
                            "登录失败",
                            "Casdoor 授权未完成",
                            f"授权返回错误：{err_desc}",
                            ok=False,
                        ),
                    )
                    return
                code = str((qs.get("code") or [""])[0]).strip()
                state = str((qs.get("state") or [""])[0]).strip()
                if not code or not state:
                    self._send_html(
                        400,
                        _render_callback_html(
                            "登录失败",
                            "回调参数缺失",
                            "缺少必需的 code 或 state 参数，请返回客户端重新发起登录。",
                            ok=False,
                        ),
                    )
                    return
                login_row = self._owner.store.get_login_session_by_state(state)
                if login_row is None:
                    self._send_html(
                        400,
                        _render_callback_html(
                            "登录失败",
                            "登录状态无效",
                            "未找到对应的登录会话或 state 校验失败，请返回客户端重试。",
                            ok=False,
                        ),
                    )
                    return
                if login_row["status"] != "pending" or float(login_row["expires_at"]) <= self._owner.now():
                    self._send_html(
                        400,
                        _render_callback_html(
                            "登录失败",
                            "登录会话已过期",
                            "该登录请求已使用或超过 5 分钟有效期，请返回客户端重新登录。",
                            ok=False,
                        ),
                    )
                    return
                try:
                    user = self._owner.exchange_casdoor_code(code)
                except Exception as exc:
                    self._send_html(
                        502,
                        _render_callback_html(
                            "登录失败",
                            "身份验证失败",
                            f"无法从 Casdoor 获取有效用户信息：{exc}",
                            ok=False,
                        ),
                    )
                    return
                completed = self._owner.store.complete_login_session(
                    state,
                    user,
                    token_ttl_days=self._owner.cfg.token_ttl_days,
                )
                if completed is None:
                    self._send_html(
                        400,
                        _render_callback_html(
                            "登录失败",
                            "登录会话已完成或过期",
                            "请返回客户端重新发起登录。",
                            ok=False,
                        ),
                    )
                    return
                self._send_html(
                    200,
                    _render_callback_html(
                        "登录成功",
                        "Casdoor 登录已完成",
                        f"已验证身份：{user.display_name} ({user.user_id})。您可以关闭此窗口并返回应用。",
                        ok=True,
                    ),
                )
                return

            session = self._require_auth()
            if session is None:
                return
            user_id = str(session["user_id"])

            if path == "/auth/v1/me":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "user": session["user"],
                        "device": {
                            "session_id": session["session_id"],
                            "device_name": session["device_name"],
                            "platform": session["platform"],
                            "role": session["role"],
                            "created_at": session["created_at"],
                            "expires_at": session["expires_at"],
                            "last_used_at": session["last_used_at"],
                        },
                    },
                )
                return

            if path == "/relay/v1/nodes":
                self._send_json(200, {"ok": True, "nodes": self._owner.store.list_nodes(user_id)})
                return

            m = _RE_CLIENT_HEALTH.fullmatch(path)
            if m:
                node_id = m.group(1)
                node = self._require_online_node_for_client(node_id, user_id)
                if node is None:
                    return
                running = int(node["running_jobs"])
                queued = int(node["queued_jobs"])
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "node_id": node["node_id"],
                        "display_name": node["display_name"],
                        "hostname": node["hostname"] or node["display_name"] or node["node_id"],
                        "app_version": node["app_version"],
                        "protocol_version": node["protocol_version"],
                        "server_mode": "relay",
                        "capabilities": node["capabilities"],
                        "sw_connected": node["sw_connected"],
                        "sw_message": node["sw_message"],
                        "busy": running > 0,
                        "parallel": node["parallel"],
                        "running_jobs": running,
                        "running_count": running,
                        "queued_jobs": queued,
                        "queued_count": queued,
                        "online": True,
                        "last_seen_at": node["last_seen_at"],
                    },
                )
                return

            m = _RE_CLIENT_JOBS.fullmatch(path)
            if m:
                node_id = m.group(1)
                if not NODE_ID_RE.fullmatch(node_id):
                    self._send_error_json(400, "无效的 node_id")
                    return
                if self._owner.store.get_node(node_id, user_id=user_id) is None:
                    self._send_error_json(404, "未找到指定节点")
                    return
                jobs = self._owner.store.list_jobs_for_node(node_id=node_id, user_id=user_id)
                self._send_json(200, {"jobs": jobs})
                return

            m = _RE_CLIENT_JOB_ARTIFACT.fullmatch(path)
            if m:
                node_id, job_id = m.group(1), m.group(2)
                if not NODE_ID_RE.fullmatch(node_id) or not JOB_ID_RE.fullmatch(job_id):
                    self._send_error_json(400, "无效的 node_id 或 job_id")
                    return
                artifact_path = self._owner.store.get_job_artifact_path(
                    node_id=node_id,
                    user_id=user_id,
                    job_id=job_id,
                )
                if artifact_path is None:
                    self._send_error_json(404, "未找到任务产物文件")
                    return
                self._stream_file(artifact_path, content_type="application/zip")
                return

            m = _RE_CLIENT_JOB.fullmatch(path)
            if m:
                node_id, job_id = m.group(1), m.group(2)
                if not NODE_ID_RE.fullmatch(node_id) or not JOB_ID_RE.fullmatch(job_id):
                    self._send_error_json(400, "无效的 node_id 或 job_id")
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                raw_off = qs.get("log_offset", ["0"])[0]
                try:
                    log_offset = max(0, int(raw_off))
                except ValueError:
                    self._send_error_json(400, "log_offset 必须是非负整数")
                    return
                snap = self._owner.store.get_job_snapshot(
                    node_id=node_id,
                    user_id=user_id,
                    job_id=job_id,
                    log_offset=log_offset,
                )
                if snap is None:
                    self._send_error_json(404, "未找到指定建模任务")
                    return
                self._send_json(200, snap)
                return

            self._send_error_json(404, "接口不存在")

        # --- HTTP POST ---

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            # Unauthenticated auth endpoints.
            if path == "/auth/v1/login/start":
                if not self._owner.can_start_casdoor_login():
                    self._send_error_json(
                        503,
                        "中继服务尚未配置 Casdoor 凭据 (CASDOOR_CLIENT_ID / CASDOOR_CLIENT_SECRET)",
                    )
                    return
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                rec = self._owner.store.create_login_session(
                    device_name=str(body.get("device_name") or ""),
                    platform=str(body.get("platform") or ""),
                    role=str(body.get("role") or "client"),
                    ttl_sec=_LOGIN_TTL_SEC,
                )
                auth_url = build_authorize_url(self._owner.cfg, rec["state"])
                self._send_json(
                    200,
                    {
                        "login_id": rec["login_id"],
                        "poll_secret": rec["poll_secret"],
                        "auth_url": auth_url,
                        "expires_in": _LOGIN_TTL_SEC,
                    },
                )
                return

            if path == "/auth/v1/login/poll":
                body = self._read_json_body()
                if body is None:
                    return
                login_id = str(body.get("login_id") or "")
                poll_secret = str(body.get("poll_secret") or "")
                try:
                    res = self._owner.store.poll_login_session(login_id, poll_secret)
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                except PermissionError:
                    self._send_error_json(403, "poll_secret 校验失败")
                    return
                except KeyError:
                    self._send_error_json(404, "未找到登录会话")
                    return
                self._send_json(200, res)
                return

            if path == "/auth/v1/dev-login":
                peer_ip = self.client_address[0] if self.client_address else ""
                if not self._owner.cfg.allow_dev_login or not _is_loopback_peer(peer_ip):
                    self._send_error_json(404, "接口不存在")
                    return
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                name = str(body.get("name") or "dev").strip()[:64] or "dev"
                owner = str(body.get("owner") or self._owner.cfg.casdoor_org or "dev").strip()[:64] or "dev"
                display_name = str(body.get("display_name") or name).strip()[:128] or name
                email = str(body.get("email") or "").strip()[:128]
                user = RelayUser(
                    user_id=f"{owner}/{name}",
                    owner=owner,
                    name=name,
                    display_name=display_name,
                    email=email,
                )
                raw_token, sess = self._owner.store.create_device_session(
                    user,
                    device_name=str(body.get("device_name") or "dev-local"),
                    platform=str(body.get("platform") or "local"),
                    role=str(body.get("role") or "client"),
                    token_ttl_days=self._owner.cfg.token_ttl_days,
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "access_token": raw_token,
                        "user": user.to_dict(),
                        "expires_at": sess["expires_at"],
                    },
                )
                return

            # Authenticated endpoints.
            session = self._require_auth()
            if session is None:
                return
            user_id = str(session["user_id"])
            session_id = str(session["session_id"])

            if path == "/auth/v1/logout":
                affected_node_ids = self._owner.store.revoke_session(session_id)
                for nid in affected_node_ids:
                    self._owner.wake_node(nid)
                self._send_json(200, {"ok": True})
                return

            if path == "/relay/v1/nodes/register":
                body = self._read_json_body()
                if body is None:
                    return
                node_id = str(body.get("node_id") or "").strip()
                try:
                    node = self._owner.store.register_node(
                        node_id=node_id,
                        user_id=user_id,
                        session_id=session_id,
                        hostname=str(body.get("hostname") or ""),
                        display_name=str(body.get("display_name") or ""),
                        platform=str(body.get("platform") or ""),
                        app_version=str(body.get("app_version") or ""),
                        protocol_version=str(body.get("protocol_version") or "1.1"),
                        sw_connected=bool(body.get("sw_connected", False)),
                        sw_message=str(body.get("sw_message") or ""),
                        parallel=int(body.get("parallel") or 1),
                        capabilities=body.get("capabilities") if isinstance(body.get("capabilities"), dict) else {},
                        running_jobs=int(body.get("running_jobs") or 0),
                        queued_jobs=int(body.get("queued_jobs") or 0),
                    )
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                except PermissionError:
                    self._send_error_json(403, "该 node_id 已被其他用户占用")
                    return
                self._send_json(200, {"ok": True, "node": node})
                return

            m = _RE_NODE_HEARTBEAT.fullmatch(path)
            if m:
                node_id = m.group(1)
                if not self._check_node_owner_for_worker(node_id, user_id):
                    return
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                try:
                    node = self._owner.store.heartbeat_node(
                        node_id=node_id,
                        user_id=user_id,
                        session_id=session_id,
                        sw_connected=bool(body["sw_connected"]) if "sw_connected" in body else None,
                        sw_message=str(body["sw_message"]) if "sw_message" in body else None,
                        parallel=int(body["parallel"]) if "parallel" in body else None,
                        capabilities=body["capabilities"] if isinstance(body.get("capabilities"), dict) else None,
                        running_jobs=int(body["running_jobs"]) if "running_jobs" in body else None,
                        queued_jobs=int(body["queued_jobs"]) if "queued_jobs" in body else None,
                        display_name=str(body["display_name"]) if "display_name" in body else None,
                        hostname=str(body["hostname"]) if "hostname" in body else None,
                        app_version=str(body["app_version"]) if "app_version" in body else None,
                        protocol_version=str(body["protocol_version"]) if "protocol_version" in body else None,
                    )
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                except KeyError:
                    self._send_error_json(404, "未找到指定节点")
                    return
                except PermissionError:
                    self._send_error_json(403, "无权访问其他用户的节点")
                    return
                self._send_json(200, {"ok": True, "node": node})
                return

            m = _RE_NODE_OFFLINE.fullmatch(path)
            if m:
                node_id = m.group(1)
                if not self._check_node_owner_for_worker(node_id, user_id):
                    return
                try:
                    node = self._owner.store.mark_node_offline(node_id=node_id, user_id=user_id)
                except KeyError:
                    self._send_error_json(404, "未找到指定节点")
                    return
                except PermissionError:
                    self._send_error_json(403, "无权访问其他用户的节点")
                    return
                self._owner.wake_node(node_id)
                self._send_json(200, {"ok": True, "node": node})
                return

            m = _RE_NODE_POLL.fullmatch(path)
            if m:
                node_id = m.group(1)
                if not self._check_node_owner_for_worker(node_id, user_id):
                    return
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                raw_timeout = body.get("timeout_sec", self._owner.cfg.poll_timeout_sec)
                try:
                    req_timeout = float(raw_timeout)
                except (TypeError, ValueError):
                    req_timeout = float(self._owner.cfg.poll_timeout_sec)
                eff_timeout = max(0.0, min(float(self._owner.cfg.poll_timeout_sec), req_timeout))
                job = self._owner.wait_and_claim_job(
                    node_id,
                    user_id,
                    session_id=session_id,
                    timeout_sec=eff_timeout,
                )
                if job is None:
                    self._send_no_content()
                    return
                self._send_json(200, job)
                return

            m = _RE_NODE_JOB_PROGRESS.fullmatch(path)
            if m:
                node_id, job_id = m.group(1), m.group(2)
                if not self._check_node_owner_for_worker(node_id, user_id):
                    return
                if not JOB_ID_RE.fullmatch(job_id):
                    self._send_error_json(400, "无效的 job_id")
                    return
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                raw_logs = body.get("logs")
                logs = [str(x) for x in raw_logs] if isinstance(raw_logs, list) else []
                status = str(body.get("status") or "").strip() or None
                try:
                    res = self._owner.store.append_job_progress(
                        node_id=node_id,
                        user_id=user_id,
                        job_id=job_id,
                        logs=logs,
                        status=status,
                    )
                except KeyError:
                    self._send_error_json(404, "未找到指定任务")
                    return
                except PermissionError:
                    self._send_error_json(403, "无权更新其他用户的任务")
                    return
                self._send_json(200, res)
                return

            m = _RE_NODE_JOB_COMPLETE.fullmatch(path)
            if m:
                node_id, job_id = m.group(1), m.group(2)
                if not self._check_node_owner_for_worker(node_id, user_id):
                    return
                if not JOB_ID_RE.fullmatch(job_id):
                    self._send_error_json(400, "无效的 job_id")
                    return
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                result_obj = body.get("result")
                if not isinstance(result_obj, dict):
                    result_obj = {}
                raw_logs = body.get("logs")
                logs = [str(x) for x in raw_logs] if isinstance(raw_logs, list) else None
                try:
                    res = self._owner.store.complete_job(
                        node_id=node_id,
                        user_id=user_id,
                        job_id=job_id,
                        result=result_obj,
                        logs=logs,
                    )
                except KeyError:
                    self._send_error_json(404, "未找到指定任务")
                    return
                except PermissionError:
                    self._send_error_json(403, "无权更新其他用户的任务")
                    return
                self._owner.wake_job(job_id)
                self._send_json(200, res)
                return

            m = _RE_NODE_JOB_FAIL.fullmatch(path)
            if m:
                node_id, job_id = m.group(1), m.group(2)
                if not self._check_node_owner_for_worker(node_id, user_id):
                    return
                if not JOB_ID_RE.fullmatch(job_id):
                    self._send_error_json(400, "无效的 job_id")
                    return
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                raw_logs = body.get("logs")
                logs = [str(x) for x in raw_logs] if isinstance(raw_logs, list) else None
                try:
                    res = self._owner.store.fail_job(
                        node_id=node_id,
                        user_id=user_id,
                        job_id=job_id,
                        error=str(body.get("error") or "任务执行失败"),
                        error_type=str(body.get("error_type") or ""),
                        logs=logs,
                    )
                except KeyError:
                    self._send_error_json(404, "未找到指定任务")
                    return
                except PermissionError:
                    self._send_error_json(403, "无权更新其他用户的任务")
                    return
                self._owner.wake_job(job_id)
                self._send_json(200, res)
                return

            # Client proxy routes.
            m = _RE_CLIENT_JOBS.fullmatch(path)
            if m:
                node_id = m.group(1)
                if self._require_online_node_for_client(node_id, user_id) is None:
                    return
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    rec = self._owner.store.create_job(
                        user_id=user_id,
                        node_id=node_id,
                        kind="build",
                        payload=body,
                    )
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                except (KeyError, PermissionError):
                    self._send_error_json(404, "未找到指定节点")
                    return
                self._owner.wake_node(node_id)
                self._send_json(202, {"job_id": rec["job_id"]})
                return

            m = _RE_CLIENT_JOB_CANCEL.fullmatch(path)
            if m:
                node_id, job_id = m.group(1), m.group(2)
                if not NODE_ID_RE.fullmatch(node_id) or not JOB_ID_RE.fullmatch(job_id):
                    self._send_error_json(400, "无效的 node_id 或 job_id")
                    return
                res = self._owner.store.cancel_job(node_id=node_id, user_id=user_id, job_id=job_id)
                if res is None:
                    self._send_error_json(404, "未找到指定建模任务")
                    return
                self._owner.wake_job(job_id)
                self._send_json(200, res)
                return

            m = _RE_CLIENT_INGEST_DWG.fullmatch(path)
            if m:
                node_id = m.group(1)
                if self._require_online_node_for_client(node_id, user_id) is None:
                    return
                body = self._read_json_body()
                if body is None:
                    return
                if not isinstance(body.get("filename"), str) or not isinstance(body.get("content_b64"), str):
                    self._send_error_json(400, "必须提供字符串字段 filename 和 content_b64")
                    return
                try:
                    rec = self._owner.store.create_job(
                        user_id=user_id,
                        node_id=node_id,
                        kind="ingest_dwg",
                        payload=body,
                    )
                except (KeyError, PermissionError):
                    self._send_error_json(404, "未找到指定节点")
                    return
                job_id = str(rec["job_id"])
                self._owner.wake_node(node_id)
                code, resp_payload = self._owner.wait_for_ingest_result(
                    node_id=node_id,
                    user_id=user_id,
                    job_id=job_id,
                    timeout_sec=self._owner.ingest_timeout_sec,
                )
                self._send_json(code, resp_payload)
                return

            self._send_error_json(404, "接口不存在")

        # --- HTTP PUT ---

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            session = self._require_auth()
            if session is None:
                return
            user_id = str(session["user_id"])

            m = _RE_NODE_JOB_ARTIFACT.fullmatch(path)
            if m:
                node_id, job_id = m.group(1), m.group(2)
                if not self._check_node_owner_for_worker(node_id, user_id):
                    return
                if not JOB_ID_RE.fullmatch(job_id):
                    self._send_error_json(400, "无效的 job_id")
                    return
                content_len = self._parse_content_length(max_bytes=MAX_ZIP_RESPONSE_BYTES)
                if content_len is None:
                    return
                try:
                    _path, size = self._owner.store.save_job_artifact_stream(
                        node_id=node_id,
                        user_id=user_id,
                        job_id=job_id,
                        stream=self.rfile,
                        content_length=content_len,
                        max_bytes=MAX_ZIP_RESPONSE_BYTES,
                    )
                except OverflowError as exc:
                    self._send_error_json(413, str(exc))
                    return
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
                    return
                except KeyError:
                    self._send_error_json(404, "未找到指定任务")
                    return
                except PermissionError:
                    self._send_error_json(403, "无权上传其他用户的任务产物")
                    return
                self._send_json(200, {"ok": True, "size_bytes": size})
                return

            self._send_error_json(404, "接口不存在")

        # --- HTTP DELETE ---

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            session = self._require_auth()
            if session is None:
                return
            user_id = str(session["user_id"])

            m = _RE_CLIENT_JOB.fullmatch(path)
            if m:
                node_id, job_id = m.group(1), m.group(2)
                if not NODE_ID_RE.fullmatch(node_id) or not JOB_ID_RE.fullmatch(job_id):
                    self._send_error_json(400, "无效的 node_id 或 job_id")
                    return
                code, payload = self._owner.store.delete_job(
                    node_id=node_id,
                    user_id=user_id,
                    job_id=job_id,
                )
                self._owner.wake_job(job_id)
                self._send_json(code, payload)
                return

            self._send_error_json(404, "接口不存在")

    return _RelayRequestHandler


class RelayHTTPServer:
    """Thread-safe HTTP relay server coordinating users, Windows nodes, and jobs."""

    def __init__(
        self,
        cfg: RelayServerConfig,
        *,
        casdoor_exchange_fn: Optional[Callable[[RelayServerConfig, str], RelayUser]] = None,
        ingest_timeout_sec: float = _INGEST_WAIT_TIMEOUT_SEC,
        clock: Callable[[], float] = time.time,
        update_feed_cache: Optional[UpdateFeedCache] = None,
        update_http_get_fn: Optional[HttpGetFn] = None,
        github_api_url: Optional[str] = None,
        allow_loopback_upstream: bool = False,
    ) -> None:
        self.cfg = cfg
        self.store = RelayStore(
            cfg.data_dir,
            node_offline_sec=cfg.node_offline_sec,
            job_ttl_sec=cfg.job_ttl_sec,
            clock=clock,
        )
        self.update_feed: UpdateFeedCache = update_feed_cache or UpdateFeedCache(
            github_repo=cfg.github_repo,
            github_token=cfg.github_token,
            public_origin=cfg.public_origin,
            cache_ttl_sec=cfg.update_cache_ttl_sec,
            http_get_fn=update_http_get_fn,
            github_api_url=github_api_url,
            allow_loopback_upstream=allow_loopback_upstream,
            clock=clock,
        )
        self._casdoor_exchange_fn = casdoor_exchange_fn
        self.ingest_timeout_sec = max(1.0, float(ingest_timeout_sec))
        self._clock = clock

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._node_conds: Dict[str, threading.Condition] = {}
        self._job_conds: Dict[str, threading.Condition] = {}
        self._httpd: Optional[_RelayThreadingHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None
        self._cleanup_thread: Optional[threading.Thread] = None
        self.bound_port: int = 0

    def now(self) -> float:
        return float(self._clock())

    def can_start_casdoor_login(self) -> bool:
        return self.cfg.casdoor_configured or self._casdoor_exchange_fn is not None

    def exchange_casdoor_code(self, code: str) -> RelayUser:
        if self._casdoor_exchange_fn is not None:
            return self._casdoor_exchange_fn(self.cfg, code)
        return exchange_code_for_user(self.cfg, code)

    def _get_node_cond(self, node_id: str) -> threading.Condition:
        with self._lock:
            cond = self._node_conds.get(node_id)
            if cond is None:
                cond = threading.Condition()
                self._node_conds[node_id] = cond
            return cond

    def _get_job_cond(self, job_id: str) -> threading.Condition:
        with self._lock:
            cond = self._job_conds.get(job_id)
            if cond is None:
                cond = threading.Condition()
                self._job_conds[job_id] = cond
            return cond

    def wake_node(self, node_id: str) -> None:
        with self._lock:
            cond = self._node_conds.get(node_id)
        if cond is not None:
            with cond:
                cond.notify_all()

    def wake_job(self, job_id: str) -> None:
        with self._lock:
            cond = self._job_conds.get(job_id)
        if cond is not None:
            with cond:
                cond.notify_all()

    def wait_and_claim_job(
        self,
        node_id: str,
        user_id: str,
        *,
        session_id: str,
        timeout_sec: float,
    ) -> Optional[Dict[str, Any]]:
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        cond = self._get_node_cond(node_id)
        last_touch: Optional[float] = None
        touch_interval = 5.0
        while not self._stop_event.is_set():
            now_mono = time.monotonic()
            need_touch = (last_touch is None) or ((now_mono - last_touch) >= touch_interval)
            try:
                still_online = self.store.touch_online_node_seen(
                    node_id=node_id,
                    user_id=user_id,
                    session_id=session_id,
                    update_last_seen=need_touch,
                )
                if not still_online:
                    return None
                if need_touch:
                    last_touch = now_mono
                claimed = self.store.claim_next_job(
                    node_id=node_id,
                    user_id=user_id,
                    require_session_id=session_id,
                )
            except (KeyError, PermissionError):
                return None
            if claimed is not None:
                return claimed
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            with cond:
                if self._stop_event.is_set():
                    return None
                cond.wait(timeout=min(remaining, 1.0))
        return None

    def wait_for_ingest_result(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
        timeout_sec: float,
    ) -> Tuple[int, Dict[str, Any]]:
        deadline = time.monotonic() + max(0.5, float(timeout_sec))
        cond = self._get_job_cond(job_id)
        try:
            while not self._stop_event.is_set():
                snap = self.store.get_job_snapshot(node_id=node_id, user_id=user_id, job_id=job_id)
                if snap is None:
                    return 502, {"error": "DWG 转码任务已丢失"}
                status = str(snap["status"])
                if status == "completed":
                    result_obj = snap.get("result")
                    if isinstance(result_obj, dict):
                        return 200, result_obj
                    return 200, {"ok": True}
                if status == "failed":
                    return 502, {
                        "error": str(snap.get("error") or "DWG 转码失败"),
                        "error_type": str(snap.get("error_type") or ""),
                    }
                if status == "cancelled":
                    return 502, {"error": "DWG 转码任务已取消"}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 504, {"error": "远程节点 DWG 转码超时"}
                with cond:
                    if self._stop_event.is_set():
                        break
                    cond.wait(timeout=min(remaining, 0.5))
            return 504, {"error": "中继服务正在停止，DWG 转码已中断"}
        finally:
            try:
                self.store.cancel_job(node_id=node_id, user_id=user_id, job_id=job_id)
                self.store.delete_job(node_id=node_id, user_id=user_id, job_id=job_id)
            except Exception:
                pass
            with self._lock:
                self._job_conds.pop(job_id, None)

    def _cleanup_loop(self) -> None:
        while not self._stop_event.wait(_CLEANUP_INTERVAL_SEC):
            try:
                self.store.cleanup_expired()
            except Exception as exc:
                logger.warning("Relay cleanup error: %s", exc)

    def start_in_background(self) -> Tuple[str, int]:
        with self._lock:
            if self._httpd is not None:
                return self.cfg.host, self.bound_port
            self._stop_event.clear()

        handler_cls = _make_handler_class()
        httpd = _RelayThreadingHTTPServer((self.cfg.host, self.cfg.port), handler_cls, self)
        bound_port = int(httpd.server_address[1])

        http_th = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="SWRelay-HTTP",
            daemon=True,
        )
        cleanup_th = threading.Thread(
            target=self._cleanup_loop,
            name="SWRelay-Cleanup",
            daemon=True,
        )
        with self._lock:
            self._httpd = httpd
            self.bound_port = bound_port
            self._http_thread = http_th
            self._cleanup_thread = cleanup_th

        cleanup_th.start()
        http_th.start()
        return self.cfg.host, bound_port

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        with self._lock:
            httpd = self._httpd
            http_th = self._http_thread
            cleanup_th = self._cleanup_thread
            node_conds = list(self._node_conds.values())
            job_conds = list(self._job_conds.values())
            self._httpd = None
            self._http_thread = None
            self._cleanup_thread = None
            self._node_conds.clear()
            self._job_conds.clear()

        for cond in node_conds:
            with cond:
                cond.notify_all()
        for cond in job_conds:
            with cond:
                cond.notify_all()

        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception as exc:
                logger.debug("Relay httpd shutdown warning: %s", exc)
            try:
                httpd.server_close()
            except Exception as exc:
                logger.debug("Relay httpd close warning: %s", exc)

        deadline = time.monotonic() + max(0.5, float(timeout))
        if http_th is not None and http_th.is_alive():
            http_th.join(timeout=max(0.1, deadline - time.monotonic()))
        if cleanup_th is not None and cleanup_th.is_alive():
            cleanup_th.join(timeout=max(0.1, deadline - time.monotonic()))
        self.store.close()
