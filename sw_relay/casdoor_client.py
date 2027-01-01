"""Stdlib Casdoor OAuth2/OIDC client for user authentication."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from .config import RelayServerConfig

_CALLBACK_PATH = "/auth/casdoor/callback"
_MAX_CASDOOR_RESPONSE_BYTES = 2 * 1024 * 1024


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent credential/token leakage via unexpected HTTP redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Casdoor returned unexpected redirect (HTTP {code})",
            headers,
            fp,
        )


@dataclass(frozen=True)
class RelayUser:
    """Normalized authenticated user identity from Casdoor."""

    user_id: str
    owner: str
    name: str
    display_name: str
    email: str = ""
    avatar: str = ""

    def to_dict(self) -> Dict[str, str]:
        return {
            "user_id": self.user_id,
            "owner": self.owner,
            "name": self.name,
            "display_name": self.display_name,
            "email": self.email,
            "avatar": self.avatar,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RelayUser":
        owner = str(data.get("owner") or "").strip()
        name = str(data.get("name") or "").strip()
        user_id = str(data.get("user_id") or "").strip()
        if not user_id and owner and name:
            user_id = f"{owner}/{name}"
        display_name = str(data.get("display_name") or name or user_id).strip()
        return cls(
            user_id=user_id,
            owner=owner,
            name=name,
            display_name=display_name,
            email=str(data.get("email") or "").strip(),
            avatar=str(data.get("avatar") or "").strip(),
        )


def build_redirect_uri(cfg: RelayServerConfig) -> str:
    """Return the exact OAuth callback URI registered in Casdoor."""
    return f"{cfg.public_origin}{_CALLBACK_PATH}"


def build_authorize_url(cfg: RelayServerConfig, state: str) -> str:
    """Construct the Casdoor OAuth2 authorization URL."""
    clean_state = str(state or "").strip()
    if not clean_state:
        raise ValueError("OAuth state cannot be empty")
    query = urllib.parse.urlencode(
        {
            "client_id": cfg.casdoor_client_id,
            "response_type": "code",
            "redirect_uri": build_redirect_uri(cfg),
            "scope": "openid profile email",
            "state": clean_state,
        }
    )
    return f"{cfg.casdoor_endpoint}/login/oauth/authorize?{query}"


def _http_json_request(
    url: str,
    *,
    method: str = "GET",
    body: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 15.0,
) -> Tuple[int, Dict[str, Any]]:
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=max(1.0, float(timeout))) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read(_MAX_CASDOOR_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        raw = b""
        try:
            raw = exc.read(4096)
        except Exception:
            raw = b""
        err_detail = ""
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                err_detail = str(parsed.get("msg") or parsed.get("error_description") or parsed.get("error") or "")
        except ValueError:
            err_detail = ""
        # Never echo request headers, client secrets, or raw access tokens.
        return status, {"_http_error": err_detail or f"HTTP {status}"}
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Casdoor request failed: {exc.reason}") from None

    if len(raw) > _MAX_CASDOOR_RESPONSE_BYTES:
        raise RuntimeError("Casdoor response exceeded size limit")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("Casdoor returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Casdoor returned unexpected non-object JSON")
    return status, data


def _extract_profile(payload: Dict[str, Any]) -> Dict[str, Any]:
    nested = payload.get("data")
    if isinstance(nested, dict):
        return nested
    return payload


def _normalize_user(profile: Dict[str, Any], cfg: RelayServerConfig) -> RelayUser:
    if profile.get("isForbidden"):
        raise ValueError("Casdoor user account is forbidden")

    owner = str(profile.get("owner") or "").strip()
    name = str(profile.get("name") or profile.get("preferred_username") or "").strip()
    if (not owner or not name) and isinstance(profile.get("sub"), str):
        sub = profile["sub"].strip()
        if "/" in sub:
            sub_owner, sub_name = sub.split("/", 1)
            owner = owner or sub_owner.strip()
            name = name or sub_name.strip()
    if (not owner or not name) and isinstance(profile.get("id"), str):
        raw_id = profile["id"].strip()
        if "/" in raw_id:
            id_owner, id_name = raw_id.split("/", 1)
            owner = owner or id_owner.strip()
            name = name or id_name.strip()

    if not name:
        raise ValueError("Casdoor user profile is missing name")
    if cfg.casdoor_org and owner and owner != cfg.casdoor_org:
        raise ValueError("Casdoor user does not belong to the authorized organization")
    if cfg.casdoor_org and not owner:
        raise ValueError("Casdoor user profile is missing organization owner")

    effective_owner = owner or cfg.casdoor_org or "default"
    display_name = str(
        profile.get("displayName")
        or profile.get("display_name")
        or profile.get("nickname")
        or name
    ).strip()
    email = str(profile.get("email") or "").strip()
    avatar = str(profile.get("avatar") or profile.get("picture") or "").strip()
    return RelayUser(
        user_id=f"{effective_owner}/{name}",
        owner=effective_owner,
        name=name,
        display_name=display_name or name,
        email=email,
        avatar=avatar,
    )


def exchange_code_for_user(
    cfg: RelayServerConfig,
    code: str,
    *,
    timeout: float = 15.0,
) -> RelayUser:
    """Exchange an OAuth2 authorization code for a validated RelayUser."""
    if not cfg.casdoor_configured:
        raise RuntimeError("Casdoor OAuth is not configured on this relay server")
    clean_code = str(code or "").strip()
    if not clean_code:
        raise ValueError("Missing OAuth authorization code")

    form_body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "client_id": cfg.casdoor_client_id,
            "client_secret": cfg.casdoor_client_secret,
            "code": clean_code,
            "redirect_uri": build_redirect_uri(cfg),
        }
    ).encode("utf-8")
    token_status, token_data = _http_json_request(
        f"{cfg.casdoor_endpoint}/api/login/oauth/access_token",
        method="POST",
        body=form_body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout,
    )
    if token_status != 200 or "_http_error" in token_data:
        err = str(token_data.get("_http_error") or f"HTTP {token_status}")
        raise RuntimeError(f"Casdoor token exchange failed: {err}")

    access_token = str(token_data.get("access_token") or "").strip()
    if not access_token:
        err = str(token_data.get("error_description") or token_data.get("error") or "missing access_token")
        raise RuntimeError(f"Casdoor token exchange failed: {err}")

    auth_headers = {"Authorization": f"Bearer {access_token}"}
    info_status, info_data = _http_json_request(
        f"{cfg.casdoor_endpoint}/api/userinfo",
        method="GET",
        headers=auth_headers,
        timeout=timeout,
    )

    profile: Dict[str, Any] = {}
    if info_status == 200 and "_http_error" not in info_data:
        profile = _extract_profile(info_data)

    need_fallback = info_status == 404 or not profile or not str(profile.get("owner") or "").strip()
    if need_fallback:
        acc_status, acc_data = _http_json_request(
            f"{cfg.casdoor_endpoint}/api/get-account",
            method="GET",
            headers=auth_headers,
            timeout=timeout,
        )
        if acc_status == 200 and "_http_error" not in acc_data:
            acc_profile = _extract_profile(acc_data)
            if acc_profile:
                # Merge so fallback fills owner/isForbidden/displayName cleanly.
                merged = dict(profile)
                merged.update({k: v for k, v in acc_profile.items() if v is not None and v != ""})
                if "isForbidden" in acc_profile:
                    merged["isForbidden"] = acc_profile["isForbidden"]
                profile = merged
        elif info_status != 200:
            err = str(info_data.get("_http_error") or acc_data.get("_http_error") or f"HTTP {acc_status}")
            raise RuntimeError(f"Casdoor user info fetch failed: {err}")

    if not profile:
        raise RuntimeError("Casdoor returned an empty user profile")
    return _normalize_user(profile, cfg)
