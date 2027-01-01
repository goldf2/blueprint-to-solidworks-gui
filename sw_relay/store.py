"""Thread-safe SQLite WAL store and disk artifact manager for sw_relay."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Tuple

from .casdoor_client import RelayUser

NODE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
LOGIN_ID_RE = re.compile(r"^[0-9a-f]{32}$")

_TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})
_ALLOWED_JOB_KINDS = frozenset({"build", "ingest_dwg"})
_MAX_LOG_LINES = 5000
_MAX_LOG_LINE_LEN = 4096


def hash_secret(raw: str) -> str:
    """Return lowercase SHA-256 hex digest of a secret string."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_node_id(node_id: str) -> str:
    cleaned = str(node_id or "").strip()
    if not NODE_ID_RE.fullmatch(cleaned):
        raise ValueError("Invalid node_id: expected 4-64 chars of [A-Za-z0-9._-]")
    return cleaned


def validate_job_id(job_id: str) -> str:
    cleaned = str(job_id or "").strip()
    if not JOB_ID_RE.fullmatch(cleaned):
        raise ValueError("Invalid job_id: expected 32 lowercase hex chars")
    return cleaned


def _ensure_within_base(target: Path, base_dir: Path) -> Path:
    base_resolved = base_dir.resolve()
    if target.is_symlink():
        raise ValueError("Refusing to access symlink target")
    resolved = target.resolve()
    if not resolved.is_relative_to(base_resolved):
        raise ValueError("Resolved path escapes storage directory")
    return resolved


def _atomic_write_bytes(dest: Path, data: bytes, base_dir: Path) -> Path:
    dest_resolved = _ensure_within_base(dest, base_dir)
    dest_resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_resolved.parent / (
        f".{dest_resolved.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    )
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if dest.is_symlink():
            raise ValueError("Refusing to replace symlink target")
        os.replace(tmp, dest_resolved)
        return dest_resolved
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _atomic_write_stream(
    dest: Path,
    stream: BinaryIO,
    *,
    content_length: int,
    max_bytes: int,
    base_dir: Path,
) -> Tuple[Path, int]:
    if content_length < 0:
        raise ValueError("Content-Length cannot be negative")
    if content_length > max_bytes:
        raise OverflowError(f"Payload exceeds maximum allowed size ({max_bytes} bytes)")

    dest_resolved = _ensure_within_base(dest, base_dir)
    dest_resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_resolved.parent / (
        f".{dest_resolved.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    )
    written = 0
    remaining = content_length
    try:
        with open(tmp, "wb") as fh:
            while remaining > 0:
                chunk = stream.read(min(remaining, 65536))
                if not chunk:
                    raise ValueError("Incomplete request body stream")
                written += len(chunk)
                if written > max_bytes:
                    raise OverflowError(f"Payload exceeds maximum allowed size ({max_bytes} bytes)")
                fh.write(chunk)
                remaining -= len(chunk)
            fh.flush()
            os.fsync(fh.fileno())
        if dest.is_symlink():
            raise ValueError("Refusing to replace symlink target")
        os.replace(tmp, dest_resolved)
        return dest_resolved, written
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


class RelayStore:
    """Persistent SQLite WAL metadata store + disk artifact store for sw_relay."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        node_offline_sec: int = 45,
        job_ttl_sec: int = 1800,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.jobs_dir = self.data_dir / "jobs"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "relay.db"
        self.node_offline_sec = max(10, int(node_offline_sec))
        self.job_ttl_sec = max(60, int(job_ttl_sec))
        self._clock = clock
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS login_sessions (
                login_id TEXT PRIMARY KEY,
                poll_secret_hash TEXT NOT NULL,
                state TEXT NOT NULL UNIQUE,
                device_name TEXT NOT NULL DEFAULT '',
                platform TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'client',
                status TEXT NOT NULL,
                user_json TEXT NOT NULL DEFAULT '',
                pending_token TEXT NOT NULL DEFAULT '',
                session_expires_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS device_sessions (
                session_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL UNIQUE,
                user_id TEXT NOT NULL,
                user_json TEXT NOT NULL,
                device_name TEXT NOT NULL DEFAULT '',
                platform TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'client',
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                last_used_at REAL NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS nodes (
                node_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                hostname TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                platform TEXT NOT NULL DEFAULT '',
                app_version TEXT NOT NULL DEFAULT '',
                protocol_version TEXT NOT NULL DEFAULT '1.1',
                sw_connected INTEGER NOT NULL DEFAULT 0,
                sw_message TEXT NOT NULL DEFAULT '',
                parallel INTEGER NOT NULL DEFAULT 1,
                capabilities_json TEXT NOT NULL DEFAULT '{}',
                running_jobs INTEGER NOT NULL DEFAULT 0,
                queued_jobs INTEGER NOT NULL DEFAULT 0,
                last_seen_at REAL NOT NULL,
                online_flag INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_path TEXT NOT NULL DEFAULT '',
                logs_json TEXT NOT NULL DEFAULT '[]',
                result_json TEXT NOT NULL DEFAULT '',
                artifact_path TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                error_type TEXT NOT NULL DEFAULT '',
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                finished_at REAL
            );

            CREATE INDEX IF NOT EXISTS idx_nodes_user ON nodes(user_id);
            CREATE INDEX IF NOT EXISTS idx_jobs_node_status ON jobs(node_id, status, created_at);
            CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id);
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _safe_remove_job_dir(self, job_id: str) -> None:
        if not JOB_ID_RE.fullmatch(job_id):
            return
        job_dir = self.jobs_dir / job_id
        if not job_dir.exists() and not job_dir.is_symlink():
            return
        if job_dir.is_symlink():
            try:
                job_dir.unlink()
            except OSError:
                pass
            return
        resolved = job_dir.resolve()
        if resolved.is_relative_to(self.jobs_dir.resolve()) and resolved != self.jobs_dir.resolve():
            shutil.rmtree(resolved, ignore_errors=True)

    def _node_row_to_dict(self, row: sqlite3.Row, *, now: Optional[float] = None) -> Dict[str, Any]:
        ts = self._clock() if now is None else now
        last_seen = float(row["last_seen_at"] or 0.0)
        online = bool(row["online_flag"]) and ((ts - last_seen) <= self.node_offline_sec)
        try:
            capabilities = json.loads(row["capabilities_json"] or "{}")
            if not isinstance(capabilities, dict):
                capabilities = {}
        except ValueError:
            capabilities = {}
        return {
            "node_id": str(row["node_id"]),
            "user_id": str(row["user_id"]),
            "hostname": str(row["hostname"]),
            "display_name": str(row["display_name"]),
            "platform": str(row["platform"]),
            "app_version": str(row["app_version"]),
            "protocol_version": str(row["protocol_version"]),
            "sw_connected": bool(row["sw_connected"]),
            "sw_message": str(row["sw_message"]),
            "parallel": int(row["parallel"] or 1),
            "capabilities": capabilities,
            "running_jobs": int(row["running_jobs"] or 0),
            "queued_jobs": int(row["queued_jobs"] or 0),
            "last_seen_at": last_seen,
            "online_flag": bool(row["online_flag"]),
            "online": online,
            "updated_at": float(row["updated_at"] or 0.0),
        }

    # --- Auth & Login Sessions ---

    def create_login_session(
        self,
        *,
        device_name: str = "",
        platform: str = "",
        role: str = "client",
        ttl_sec: int = 300,
    ) -> Dict[str, Any]:
        now = self._clock()
        login_id = uuid.uuid4().hex
        poll_secret = secrets.token_urlsafe(32)
        state = secrets.token_urlsafe(24)
        expires_at = now + max(30, int(ttl_sec))
        clean_role = str(role or "client").strip()[:32]
        if clean_role not in ("client", "node", "admin"):
            clean_role = "client"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO login_sessions (
                    login_id, poll_secret_hash, state, device_name, platform, role,
                    status, user_json, pending_token, session_expires_at, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', '', '', 0, ?, ?)
                """,
                (
                    login_id,
                    hash_secret(poll_secret),
                    state,
                    str(device_name or "").strip()[:128],
                    str(platform or "").strip()[:64],
                    clean_role,
                    now,
                    expires_at,
                ),
            )
            self._conn.commit()
        return {
            "login_id": login_id,
            "poll_secret": poll_secret,
            "state": state,
            "expires_in": max(30, int(ttl_sec)),
            "expires_at": expires_at,
        }

    def get_login_session_by_state(self, state: str) -> Optional[Dict[str, Any]]:
        clean_state = str(state or "").strip()
        if not clean_state:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM login_sessions WHERE state = ?",
                (clean_state,),
            ).fetchone()
            return dict(row) if row is not None else None

    def create_device_session(
        self,
        user: RelayUser,
        *,
        device_name: str = "",
        platform: str = "",
        role: str = "client",
        token_ttl_days: int = 30,
    ) -> Tuple[str, Dict[str, Any]]:
        now = self._clock()
        raw_token = f"swr_{secrets.token_urlsafe(32)}"
        token_hash = hash_secret(raw_token)
        session_id = uuid.uuid4().hex
        expires_at = now + max(1, int(token_ttl_days)) * 86400.0
        user_json = json.dumps(user.to_dict(), ensure_ascii=False)
        clean_role = str(role or "client").strip()[:32]
        if clean_role not in ("client", "node", "admin"):
            clean_role = "client"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO device_sessions (
                    session_id, token_hash, user_id, user_json, device_name, platform, role,
                    created_at, expires_at, last_used_at, revoked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    session_id,
                    token_hash,
                    user.user_id,
                    user_json,
                    str(device_name or "").strip()[:128],
                    str(platform or "").strip()[:64],
                    clean_role,
                    now,
                    expires_at,
                    now,
                ),
            )
            self._conn.commit()
        return raw_token, {
            "session_id": session_id,
            "user_id": user.user_id,
            "user": user.to_dict(),
            "device_name": str(device_name or "").strip()[:128],
            "platform": str(platform or "").strip()[:64],
            "role": clean_role,
            "created_at": now,
            "expires_at": expires_at,
            "last_used_at": now,
        }

    def complete_login_session(
        self,
        state: str,
        user: RelayUser,
        *,
        token_ttl_days: int = 30,
    ) -> Optional[Dict[str, Any]]:
        """Atomically complete a pending login session and create a device session."""
        clean_state = str(state or "").strip()
        if not clean_state:
            return None
        now = self._clock()
        raw_token = f"swr_{secrets.token_urlsafe(32)}"
        token_hash = hash_secret(raw_token)
        session_id = uuid.uuid4().hex
        session_expires_at = now + max(1, int(token_ttl_days)) * 86400.0
        user_json = json.dumps(user.to_dict(), ensure_ascii=False)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM login_sessions WHERE state = ?",
                (clean_state,),
            ).fetchone()
            if row is None:
                return None
            if row["status"] != "pending":
                return None
            if float(row["expires_at"]) <= now:
                self._conn.execute(
                    "UPDATE login_sessions SET status = 'expired', pending_token = '' WHERE login_id = ?",
                    (row["login_id"],),
                )
                self._conn.commit()
                return None
            self._conn.execute(
                """
                INSERT INTO device_sessions (
                    session_id, token_hash, user_id, user_json, device_name, platform, role,
                    created_at, expires_at, last_used_at, revoked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    session_id,
                    token_hash,
                    user.user_id,
                    user_json,
                    row["device_name"],
                    row["platform"],
                    row["role"],
                    now,
                    session_expires_at,
                    now,
                ),
            )
            cur = self._conn.execute(
                """
                UPDATE login_sessions
                SET status = 'completed', user_json = ?, pending_token = ?, session_expires_at = ?
                WHERE login_id = ? AND status = 'pending'
                """,
                (user_json, raw_token, session_expires_at, row["login_id"]),
            )
            if cur.rowcount != 1:
                self._conn.rollback()
                return None
            self._conn.commit()
            return {
                "login_id": str(row["login_id"]),
                "user": user.to_dict(),
                "device_name": str(row["device_name"]),
                "role": str(row["role"]),
                "expires_at": session_expires_at,
            }

    def poll_login_session(self, login_id: str, poll_secret: str) -> Dict[str, Any]:
        """Verify poll_secret in constant time and deliver token once (completed -> consumed)."""
        clean_id = str(login_id or "").strip()
        if not LOGIN_ID_RE.fullmatch(clean_id):
            raise ValueError("Invalid login_id")
        clean_secret = str(poll_secret or "")
        if not clean_secret:
            raise PermissionError("Missing poll_secret")
        now = self._clock()
        candidate_hash = hash_secret(clean_secret)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM login_sessions WHERE login_id = ?",
                (clean_id,),
            ).fetchone()
            if row is None:
                raise KeyError("Login session not found")
            if not hmac.compare_digest(candidate_hash, str(row["poll_secret_hash"])):
                raise PermissionError("Invalid poll_secret")

            status = str(row["status"])
            if status in ("pending", "completed") and float(row["expires_at"]) <= now:
                self._conn.execute(
                    "UPDATE login_sessions SET status = 'expired', pending_token = '' WHERE login_id = ?",
                    (clean_id,),
                )
                self._conn.commit()
                return {"status": "expired"}

            if status == "completed":
                raw_token = str(row["pending_token"] or "")
                user_json = str(row["user_json"] or "{}")
                session_expires_at = float(row["session_expires_at"] or 0.0)
                cur = self._conn.execute(
                    """
                    UPDATE login_sessions
                    SET status = 'consumed', pending_token = ''
                    WHERE login_id = ? AND status = 'completed'
                    """,
                    (clean_id,),
                )
                self._conn.commit()
                if cur.rowcount != 1 or not raw_token:
                    return {"status": "consumed"}
                user_dict = json.loads(user_json) if user_json else {}
                return {
                    "status": "completed",
                    "access_token": raw_token,
                    "user": user_dict,
                    "expires_at": session_expires_at,
                }
            return {"status": status}

    def authenticate_token(self, raw_token: str) -> Optional[Dict[str, Any]]:
        clean = str(raw_token or "").strip()
        if not clean:
            return None
        now = self._clock()
        token_hash = hash_secret(clean)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM device_sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            if int(row["revoked"] or 0) != 0:
                return None
            if float(row["expires_at"] or 0.0) <= now:
                return None
            self._conn.execute(
                "UPDATE device_sessions SET last_used_at = ? WHERE session_id = ?",
                (now, row["session_id"]),
            )
            self._conn.commit()
            user_dict = json.loads(str(row["user_json"] or "{}"))
            return {
                "session_id": str(row["session_id"]),
                "user_id": str(row["user_id"]),
                "user": user_dict,
                "device_name": str(row["device_name"]),
                "platform": str(row["platform"]),
                "role": str(row["role"]),
                "created_at": float(row["created_at"]),
                "expires_at": float(row["expires_at"]),
                "last_used_at": now,
            }

    def revoke_session(self, session_id: str) -> List[str]:
        now = self._clock()
        with self._lock:
            rows = self._conn.execute(
                "SELECT node_id FROM nodes WHERE session_id = ?",
                (session_id,),
            ).fetchall()
            affected_node_ids = [str(r["node_id"]) for r in rows]
            self._conn.execute(
                "UPDATE device_sessions SET revoked = 1 WHERE session_id = ?",
                (session_id,),
            )
            self._conn.execute(
                "UPDATE nodes SET online_flag = 0, updated_at = ? WHERE session_id = ?",
                (now, session_id),
            )
            self._conn.commit()
            return affected_node_ids

    def _is_session_active_locked(self, session_id: str, user_id: str, now: float) -> bool:
        row = self._conn.execute(
            "SELECT user_id, revoked, expires_at FROM device_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return False
        if str(row["user_id"]) != user_id:
            return False
        if int(row["revoked"] or 0) != 0:
            return False
        return float(row["expires_at"] or 0.0) > now

    # --- Nodes ---

    def get_node_owner(self, node_id: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id FROM nodes WHERE node_id = ?",
                (node_id,),
            ).fetchone()
            return str(row["user_id"]) if row is not None else None

    def register_node(
        self,
        *,
        node_id: str,
        user_id: str,
        session_id: str,
        hostname: str = "",
        display_name: str = "",
        platform: str = "",
        app_version: str = "",
        protocol_version: str = "1.1",
        sw_connected: bool = False,
        sw_message: str = "",
        parallel: int = 1,
        capabilities: Optional[Dict[str, Any]] = None,
        running_jobs: int = 0,
        queued_jobs: int = 0,
    ) -> Dict[str, Any]:
        clean_id = validate_node_id(node_id)
        now = self._clock()
        caps_json = json.dumps(capabilities if isinstance(capabilities, dict) else {}, ensure_ascii=False)
        eff_display = str(display_name or hostname or clean_id).strip()[:128]
        with self._lock:
            if not self._is_session_active_locked(session_id, user_id, now):
                raise PermissionError("Session is revoked or expired")
            existing = self._conn.execute(
                "SELECT user_id FROM nodes WHERE node_id = ?",
                (clean_id,),
            ).fetchone()
            if existing is not None and str(existing["user_id"]) != user_id:
                raise PermissionError("Node ID is already owned by another user")
            self._conn.execute(
                """
                INSERT INTO nodes (
                    node_id, user_id, session_id, hostname, display_name, platform,
                    app_version, protocol_version, sw_connected, sw_message, parallel,
                    capabilities_json, running_jobs, queued_jobs, last_seen_at,
                    online_flag, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    session_id = excluded.session_id,
                    hostname = excluded.hostname,
                    display_name = excluded.display_name,
                    platform = excluded.platform,
                    app_version = excluded.app_version,
                    protocol_version = excluded.protocol_version,
                    sw_connected = excluded.sw_connected,
                    sw_message = excluded.sw_message,
                    parallel = excluded.parallel,
                    capabilities_json = excluded.capabilities_json,
                    running_jobs = excluded.running_jobs,
                    queued_jobs = excluded.queued_jobs,
                    last_seen_at = excluded.last_seen_at,
                    online_flag = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_id,
                    user_id,
                    session_id,
                    str(hostname or "").strip()[:128],
                    eff_display,
                    str(platform or "").strip()[:64],
                    str(app_version or "").strip()[:64],
                    str(protocol_version or "1.1").strip()[:32],
                    1 if sw_connected else 0,
                    str(sw_message or "").strip()[:512],
                    max(1, min(16, int(parallel or 1))),
                    caps_json,
                    max(0, int(running_jobs or 0)),
                    max(0, int(queued_jobs or 0)),
                    now,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM nodes WHERE node_id = ?", (clean_id,)).fetchone()
            assert row is not None
            return self._node_row_to_dict(row, now=now)

    def heartbeat_node(
        self,
        *,
        node_id: str,
        user_id: str,
        session_id: Optional[str] = None,
        sw_connected: Optional[bool] = None,
        sw_message: Optional[str] = None,
        parallel: Optional[int] = None,
        capabilities: Optional[Dict[str, Any]] = None,
        running_jobs: Optional[int] = None,
        queued_jobs: Optional[int] = None,
        display_name: Optional[str] = None,
        hostname: Optional[str] = None,
        app_version: Optional[str] = None,
        protocol_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_id = validate_node_id(node_id)
        now = self._clock()
        with self._lock:
            if session_id is not None and not self._is_session_active_locked(session_id, user_id, now):
                raise PermissionError("Session is revoked or expired")
            row = self._conn.execute("SELECT * FROM nodes WHERE node_id = ?", (clean_id,)).fetchone()
            if row is None:
                raise KeyError("Node not found")
            if str(row["user_id"]) != user_id:
                raise PermissionError("Node is owned by another user")
            updates: Dict[str, Any] = {
                "last_seen_at": now,
                "online_flag": 1,
                "updated_at": now,
            }
            if session_id is not None:
                updates["session_id"] = session_id
            if sw_connected is not None:
                updates["sw_connected"] = 1 if sw_connected else 0
            if sw_message is not None:
                updates["sw_message"] = str(sw_message)[:512]
            if parallel is not None:
                updates["parallel"] = max(1, min(16, int(parallel)))
            if isinstance(capabilities, dict):
                updates["capabilities_json"] = json.dumps(capabilities, ensure_ascii=False)
            if running_jobs is not None:
                updates["running_jobs"] = max(0, int(running_jobs))
            if queued_jobs is not None:
                updates["queued_jobs"] = max(0, int(queued_jobs))
            if display_name is not None and str(display_name).strip():
                updates["display_name"] = str(display_name).strip()[:128]
            if hostname is not None and str(hostname).strip():
                updates["hostname"] = str(hostname).strip()[:128]
            if app_version is not None:
                updates["app_version"] = str(app_version).strip()[:64]
            if protocol_version is not None:
                updates["protocol_version"] = str(protocol_version).strip()[:32]

            cols = ", ".join(f"{k} = ?" for k in updates)
            vals = list(updates.values()) + [clean_id]
            self._conn.execute(f"UPDATE nodes SET {cols} WHERE node_id = ?", vals)
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM nodes WHERE node_id = ?", (clean_id,)).fetchone()
            assert updated is not None
            return self._node_row_to_dict(updated, now=now)

    def touch_online_node_seen(
        self,
        *,
        node_id: str,
        user_id: str,
        session_id: str,
        update_last_seen: bool = True,
        now: Optional[float] = None,
    ) -> bool:
        """Verify node is online and session is active; optionally refresh last_seen_at without flipping online_flag."""
        ts = self._clock() if now is None else float(now)
        with self._lock:
            if not self._is_session_active_locked(session_id, user_id, ts):
                return False
            row = self._conn.execute(
                "SELECT user_id, online_flag FROM nodes WHERE node_id = ?",
                (node_id,),
            ).fetchone()
            if row is None or str(row["user_id"]) != user_id or not bool(row["online_flag"]):
                return False
            if not update_last_seen:
                return True
            cur = self._conn.execute(
                """
                UPDATE nodes
                SET last_seen_at = ?, updated_at = ?
                WHERE node_id = ? AND user_id = ? AND online_flag = 1
                """,
                (ts, ts, node_id, user_id),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def mark_node_offline(self, *, node_id: str, user_id: str) -> Dict[str, Any]:
        clean_id = validate_node_id(node_id)
        now = self._clock()
        with self._lock:
            row = self._conn.execute("SELECT * FROM nodes WHERE node_id = ?", (clean_id,)).fetchone()
            if row is None:
                raise KeyError("Node not found")
            if str(row["user_id"]) != user_id:
                raise PermissionError("Node is owned by another user")
            self._conn.execute(
                "UPDATE nodes SET online_flag = 0, updated_at = ? WHERE node_id = ?",
                (now, clean_id),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM nodes WHERE node_id = ?", (clean_id,)).fetchone()
            assert updated is not None
            return self._node_row_to_dict(updated, now=now)

    def get_node(self, node_id: str, *, user_id: str) -> Optional[Dict[str, Any]]:
        if not NODE_ID_RE.fullmatch(str(node_id or "")):
            return None
        now = self._clock()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM nodes WHERE node_id = ? AND user_id = ?",
                (node_id, user_id),
            ).fetchone()
            if row is None:
                return None
            return self._node_row_to_dict(row, now=now)

    def list_nodes(self, user_id: str) -> List[Dict[str, Any]]:
        now = self._clock()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM nodes WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            items = [self._node_row_to_dict(row, now=now) for row in rows]
        items.sort(key=lambda item: (not item["online"], -float(item["last_seen_at"])))
        return items

    # --- Jobs ---

    def _require_owned_node_locked(self, node_id: str, user_id: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
        if row is None:
            raise KeyError("Node not found")
        if str(row["user_id"]) != user_id:
            raise PermissionError("Node is owned by another user")
        return row

    def create_job(
        self,
        *,
        user_id: str,
        node_id: str,
        kind: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        if kind not in _ALLOWED_JOB_KINDS:
            raise ValueError(f"Unsupported job kind: {kind!r}")
        now = self._clock()
        job_id = uuid.uuid4().hex
        payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        payload_dest = self.jobs_dir / job_id / "payload.json"
        with self._lock:
            self._require_owned_node_locked(node_id, user_id)
            written_path = _atomic_write_bytes(payload_dest, payload_bytes, self.jobs_dir)
            try:
                self._conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, user_id, node_id, kind, status, payload_path,
                        logs_json, result_json, artifact_path, error, error_type,
                        cancel_requested, created_at, updated_at, finished_at
                    ) VALUES (?, ?, ?, ?, 'queued', ?, '[]', '', '', '', '', 0, ?, ?, NULL)
                    """,
                    (job_id, user_id, node_id, kind, str(written_path), now, now),
                )
                self._conn.commit()
            except Exception:
                self._safe_remove_job_dir(job_id)
                raise
        return {"job_id": job_id, "node_id": node_id, "kind": kind, "status": "queued"}

    def claim_next_job(
        self,
        *,
        node_id: str,
        user_id: str,
        require_session_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        now = self._clock()
        with self._lock:
            node_row = self._require_owned_node_locked(node_id, user_id)
            if require_session_id is not None:
                if not bool(node_row["online_flag"]):
                    return None
                if not self._is_session_active_locked(require_session_id, user_id, now):
                    return None
            row = self._conn.execute(
                """
                SELECT * FROM jobs
                WHERE node_id = ? AND user_id = ? AND status = 'queued'
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (node_id, user_id),
            ).fetchone()
            if row is None:
                return None
            job_id = str(row["job_id"])
            cur = self._conn.execute(
                """
                UPDATE jobs
                SET status = 'running', updated_at = ?
                WHERE job_id = ? AND status = 'queued'
                """,
                (now, job_id),
            )
            self._conn.commit()
            if cur.rowcount != 1:
                return None
            payload_path_str = str(row["payload_path"] or "")
            kind = str(row["kind"])

        try:
            payload_path = _ensure_within_base(Path(payload_path_str), self.jobs_dir)
            payload_raw = payload_path.read_bytes()
            payload = json.loads(payload_raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Job payload is not a JSON object")
        except Exception as exc:
            self.fail_job(
                node_id=node_id,
                user_id=user_id,
                job_id=job_id,
                error=f"Failed to load job payload: {exc}",
                error_type="PayloadLoadError",
            )
            return None
        return {"job_id": job_id, "kind": kind, "payload": payload}

    def _require_owned_job_locked(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
    ) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM jobs WHERE job_id = ? AND node_id = ?",
            (job_id, node_id),
        ).fetchone()
        if row is None:
            raise KeyError("Job not found")
        if str(row["user_id"]) != user_id:
            raise PermissionError("Job is owned by another user")
        return row

    def _merge_logs(self, existing_json: str, new_logs: Optional[List[str]]) -> str:
        try:
            logs = json.loads(existing_json or "[]")
            if not isinstance(logs, list):
                logs = []
        except ValueError:
            logs = []
        if new_logs:
            for item in new_logs:
                if len(logs) >= _MAX_LOG_LINES:
                    break
                logs.append(str(item)[:_MAX_LOG_LINE_LEN])
        return json.dumps(logs, ensure_ascii=False)

    def append_job_progress(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
        logs: Optional[List[str]] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = self._clock()
        with self._lock:
            row = self._require_owned_job_locked(node_id=node_id, user_id=user_id, job_id=job_id)
            merged_logs = self._merge_logs(str(row["logs_json"] or "[]"), logs)
            cur_status = str(row["status"])
            new_status = cur_status
            if status in ("running",) and cur_status not in _TERMINAL_JOB_STATUSES:
                new_status = status
            self._conn.execute(
                "UPDATE jobs SET logs_json = ?, status = ?, updated_at = ? WHERE job_id = ?",
                (merged_logs, new_status, now, job_id),
            )
            self._conn.commit()
            return {
                "ok": True,
                "cancel_requested": bool(row["cancel_requested"]),
                "status": new_status,
            }

    def save_job_artifact_stream(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
        stream: BinaryIO,
        content_length: int,
        max_bytes: int,
    ) -> Tuple[Path, int]:
        with self._lock:
            self._require_owned_job_locked(node_id=node_id, user_id=user_id, job_id=job_id)
        dest = self.jobs_dir / job_id / "artifacts.zip"
        written_path, size = _atomic_write_stream(
            dest,
            stream,
            content_length=content_length,
            max_bytes=max_bytes,
            base_dir=self.jobs_dir,
        )
        now = self._clock()
        with self._lock:
            self._require_owned_job_locked(node_id=node_id, user_id=user_id, job_id=job_id)
            self._conn.execute(
                "UPDATE jobs SET artifact_path = ?, updated_at = ? WHERE job_id = ?",
                (str(written_path), now, job_id),
            )
            self._conn.commit()
        return written_path, size

    def complete_job(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
        result: Dict[str, Any],
        logs: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        now = self._clock()
        res_json = json.dumps(result if isinstance(result, dict) else {}, ensure_ascii=False)
        with self._lock:
            row = self._require_owned_job_locked(node_id=node_id, user_id=user_id, job_id=job_id)
            merged_logs = self._merge_logs(str(row["logs_json"] or "[]"), logs)
            cur_status = str(row["status"])
            if cur_status == "cancelled":
                finished_at = row["finished_at"] if row["finished_at"] is not None else now
                self._conn.execute(
                    "UPDATE jobs SET logs_json = ?, updated_at = ?, finished_at = ? WHERE job_id = ?",
                    (merged_logs, now, finished_at, job_id),
                )
                self._conn.commit()
                return {"ok": True, "status": "cancelled"}
            self._conn.execute(
                """
                UPDATE jobs
                SET status = 'completed', result_json = ?, logs_json = ?, updated_at = ?, finished_at = ?
                WHERE job_id = ?
                """,
                (res_json, merged_logs, now, now, job_id),
            )
            self._conn.commit()
            return {"ok": True, "status": "completed"}

    def fail_job(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
        error: str,
        error_type: str = "",
        logs: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        now = self._clock()
        with self._lock:
            row = self._require_owned_job_locked(node_id=node_id, user_id=user_id, job_id=job_id)
            merged_logs = self._merge_logs(str(row["logs_json"] or "[]"), logs)
            cur_status = str(row["status"])
            if cur_status == "cancelled":
                finished_at = row["finished_at"] if row["finished_at"] is not None else now
                self._conn.execute(
                    "UPDATE jobs SET logs_json = ?, updated_at = ?, finished_at = ? WHERE job_id = ?",
                    (merged_logs, now, finished_at, job_id),
                )
                self._conn.commit()
                return {"ok": True, "status": "cancelled"}
            self._conn.execute(
                """
                UPDATE jobs
                SET status = 'failed', error = ?, error_type = ?, logs_json = ?, updated_at = ?, finished_at = ?
                WHERE job_id = ?
                """,
                (str(error or "")[:8192], str(error_type or "")[:128], merged_logs, now, now, job_id),
            )
            self._conn.commit()
            return {"ok": True, "status": "failed"}

    def list_jobs_for_node(self, *, node_id: str, user_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT job_id, kind, status, logs_json, error, error_type, created_at, updated_at, finished_at
                FROM jobs
                WHERE node_id = ? AND user_id = ?
                ORDER BY created_at DESC
                """,
                (node_id, user_id),
            ).fetchall()
        items: List[Dict[str, Any]] = []
        for row in rows:
            try:
                logs = json.loads(str(row["logs_json"] or "[]"))
                log_count = len(logs) if isinstance(logs, list) else 0
            except ValueError:
                log_count = 0
            items.append(
                {
                    "job_id": str(row["job_id"]),
                    "kind": str(row["kind"]),
                    "status": str(row["status"]),
                    "error": str(row["error"]),
                    "error_type": str(row["error_type"]),
                    "log_count": log_count,
                    "created_at": float(row["created_at"]),
                    "updated_at": float(row["updated_at"]),
                    "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
                }
            )
        return items

    def get_job_snapshot(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
        log_offset: int = 0,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ? AND node_id = ? AND user_id = ?",
                (job_id, node_id, user_id),
            ).fetchone()
            if row is None:
                return None
            try:
                logs = json.loads(str(row["logs_json"] or "[]"))
                if not isinstance(logs, list):
                    logs = []
            except ValueError:
                logs = []
            res_raw = str(row["result_json"] or "")
            result: Optional[Dict[str, Any]] = None
            if res_raw:
                try:
                    parsed = json.loads(res_raw)
                    if isinstance(parsed, dict):
                        result = parsed
                except ValueError:
                    result = None
            total = len(logs)
            safe_off = min(max(0, int(log_offset)), total)
            return {
                "job_id": str(row["job_id"]),
                "status": str(row["status"]),
                "logs": [str(line) for line in logs[safe_off:]],
                "next_log_offset": total,
                "result": result,
                "error": str(row["error"]),
                "error_type": str(row["error_type"]),
            }

    def get_job_artifact_path(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
    ) -> Optional[Path]:
        with self._lock:
            row = self._conn.execute(
                "SELECT artifact_path FROM jobs WHERE job_id = ? AND node_id = ? AND user_id = ?",
                (job_id, node_id, user_id),
            ).fetchone()
            if row is None:
                return None
            raw_path = str(row["artifact_path"] or "").strip()
            if not raw_path:
                return None
        try:
            candidate = Path(raw_path)
            resolved = _ensure_within_base(candidate, self.jobs_dir)
            if not resolved.is_file():
                return None
            return resolved
        except ValueError:
            return None

    def cancel_job(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
    ) -> Optional[Dict[str, Any]]:
        now = self._clock()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE job_id = ? AND node_id = ? AND user_id = ?",
                (job_id, node_id, user_id),
            ).fetchone()
            if row is None:
                return None
            cur_status = str(row["status"])
            if cur_status == "queued":
                merged_logs = self._merge_logs(str(row["logs_json"] or "[]"), ["Task cancelled while queued"])
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'cancelled', cancel_requested = 1, logs_json = ?,
                        error = '建模任务已被用户取消。', error_type = 'Cancelled',
                        updated_at = ?, finished_at = ?
                    WHERE job_id = ?
                    """,
                    (merged_logs, now, now, job_id),
                )
                self._conn.commit()
                return {"job_id": job_id, "status": "cancelled", "cancel_requested": True}
            if cur_status == "running":
                self._conn.execute(
                    "UPDATE jobs SET cancel_requested = 1, updated_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
                self._conn.commit()
                return {"job_id": job_id, "status": cur_status, "cancel_requested": True}
            return {"job_id": job_id, "status": cur_status, "cancel_requested": bool(row["cancel_requested"])}

    def delete_job(
        self,
        *,
        node_id: str,
        user_id: str,
        job_id: str,
    ) -> Tuple[int, Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM jobs WHERE job_id = ? AND node_id = ? AND user_id = ?",
                (job_id, node_id, user_id),
            ).fetchone()
            if row is None:
                return 404, {"error": "Job not found"}
            self._conn.execute(
                "DELETE FROM jobs WHERE job_id = ? AND node_id = ? AND user_id = ?",
                (job_id, node_id, user_id),
            )
            self._conn.commit()
        self._safe_remove_job_dir(job_id)
        return 200, {"deleted": True}

    def cleanup_expired(self, *, now: Optional[float] = None) -> Dict[str, int]:
        ts = self._clock() if now is None else now
        job_cutoff = ts - self.job_ttl_sec
        session_cutoff = ts - 86400.0
        removed_job_ids: List[str] = []
        with self._lock:
            # Clear pending tokens on any expired login sessions first, then delete expired rows.
            self._conn.execute(
                "UPDATE login_sessions SET pending_token = '' WHERE expires_at <= ? OR status IN ('consumed', 'expired')",
                (ts,),
            )
            cur_logins = self._conn.execute(
                "DELETE FROM login_sessions WHERE expires_at <= ?",
                (ts,),
            )
            login_count = max(0, int(cur_logins.rowcount or 0))

            expired_jobs = self._conn.execute(
                """
                SELECT job_id FROM jobs
                WHERE (status IN ('completed', 'failed', 'cancelled') AND COALESCE(finished_at, updated_at) <= ?)
                   OR (status IN ('queued', 'running') AND created_at <= ?)
                """,
                (job_cutoff, job_cutoff - self.job_ttl_sec),
            ).fetchall()
            removed_job_ids = [str(r["job_id"]) for r in expired_jobs]
            if removed_job_ids:
                placeholders = ",".join("?" for _ in removed_job_ids)
                self._conn.execute(
                    f"DELETE FROM jobs WHERE job_id IN ({placeholders})",
                    removed_job_ids,
                )

            cur_sessions = self._conn.execute(
                "DELETE FROM device_sessions WHERE (expires_at <= ?) OR (revoked = 1 AND last_used_at <= ?)",
                (session_cutoff, session_cutoff),
            )
            session_count = max(0, int(cur_sessions.rowcount or 0))
            self._conn.commit()

        for jid in removed_job_ids:
            self._safe_remove_job_dir(jid)
        return {
            "login_sessions": login_count,
            "jobs": len(removed_job_ids),
            "device_sessions": session_count,
        }
