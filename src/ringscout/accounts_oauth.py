"""Unified User Accounts, Passwordless Auth (Google OIDC + Email OTP) & MCP OAuth 2.1 Server.

Delivers a Waypoint-grade consumer & cross-AI experience on top of RingScout's India INR UPI wallet:
1. Optional Passwordless Sign-In:
   - 1-click "Continue with Google" (standard Google OAuth 2.0 OIDC, zero passwords)
   - Verified 6-digit Email OTP (`POST /auth/email/start` + `POST /auth/email/verify`)
   - Signed `HttpOnly`, `SameSite=Lax` session cookie (`rs_session`)
2. Unified Account Wallet (`ringscout_users/{user_id}` in Firestore):
   - Credits purchased via Razorpay UPI follow the user across phone, laptop, ChatGPT, Claude, & Cursor
   - Atomic `claim_api_key_into_user()` transfers existing `rk_live_...` balances with zero double-claiming
   - Atomic `consume_user_credit()` and `refund_user_credit()` (Zero-Connection Guarantee)
3. Official MCP OAuth 2.1 (`RFC 9728`, `RFC 8414`, `RFC 7591`, `PKCE S256`):
   - Dynamic Client Registration (`POST /oauth/register`) for Claude, ChatGPT, Cursor, Gemini
   - Authorization Consent (`GET/POST /oauth/authorize`) with strict redirect_uri & PKCE validation
   - Token Exchange & Refresh Rotation (`POST /oauth/token`) issuing hashed `rs_oat_...` bearer tokens
   - Instant 1-click Revocation (`POST /oauth/revoke` & `/account` Connected AIs panel)
"""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from ringscout.inr_payments import (
    INR_CREDIT_LEDGER,
    INR_CREDIT_PACKS,
    _FirestoreRestAdapter,
    _validate_firestore_doc_id,
    get_effective_razorpay_credentials,
    hash_api_key,
    is_valid_ringscout_api_key,
    mask_api_key,
)
from ringscout.secrets_manager import get_secret

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "rs_session"
OAUTH_STATE_COOKIE_NAME = "rs_oauth_state"
SESSION_TTL_SECONDS = 30 * 86400  # 30 days
ACCESS_TOKEN_TTL_SECONDS = 7 * 86400  # 7 days (refreshable)
REFRESH_TOKEN_TTL_SECONDS = 90 * 86400  # 90 days
AUTH_CODE_TTL_SECONDS = 300  # 5 minutes
EMAIL_OTP_TTL_SECONDS = 600  # 10 minutes
EMAIL_OTP_MAX_ATTEMPTS = 5

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,180}\.[A-Za-z]{2,24}$")
_OAUTH_TOKEN_RE = re.compile(r"^rs_oat_[A-Za-z0-9_-]{24,96}$")
_OAUTH_REFRESH_RE = re.compile(r"^rs_ort_[A-Za-z0-9_-]{24,96}$")
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_PROCESS_AUTH_SECRET = secrets.token_hex(32)


def _auth_hmac_secret() -> bytes:
    raw = (
        os.environ.get("RINGSCOUT_HMAC_SECRET", "").strip()
        or get_secret("RINGSCOUT_HMAC_SECRET")
        or _PROCESS_AUTH_SECRET
    )
    return raw.encode("utf-8")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(raw: str) -> bytes:
    clean = raw.strip()
    padded = clean + "=" * (-len(clean) % 4)
    return base64.urlsafe_b64decode(padded)


def hash_secret_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()


def is_valid_oauth_access_token(raw_token: str | None) -> bool:
    return bool(raw_token and _OAUTH_TOKEN_RE.match(raw_token.strip()))


def normalize_email(raw_email: str) -> str:
    clean = (raw_email or "").strip().lower()
    if not _EMAIL_RE.match(clean):
        raise ValueError("Enter a valid email address.")
    return clean


def derive_user_id(email: str) -> str:
    """Deterministic Firestore-safe user ID from verified lowercase email (`u_<20hex>`)."""
    clean = normalize_email(email)
    return "u_" + hashlib.sha256(f"ringscout-user:{clean}".encode("utf-8")).hexdigest()[:20]


def get_google_oauth_config() -> tuple[str, str]:
    cid = (
        os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        or get_secret("GOOGLE_OAUTH_CLIENT_ID")
    )
    csec = (
        os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
        or get_secret("GOOGLE_OAUTH_CLIENT_SECRET")
    )
    return cid, csec


def is_google_oauth_configured() -> bool:
    cid, csec = get_google_oauth_config()
    return bool(cid and csec)


def get_resend_api_key() -> str:
    return os.environ.get("RESEND_API_KEY", "").strip() or get_secret("RESEND_API_KEY")


def is_dev_email_otp_enabled() -> bool:
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("RINGSCOUT_DEV_EMAIL_OTP", "").strip() == "1"
    )


def _hmac_domain_tag(purpose: str, b64_payload: str) -> str:
    msg = f"{purpose}:{b64_payload}".encode("ascii")
    return _b64url_encode(hmac.new(_auth_hmac_secret(), msg, hashlib.sha256).digest())


def sign_session_cookie(*, user_id: str, email: str, name: str = "") -> str:
    payload = {
        "p": "session",
        "uid": user_id,
        "email": email,
        "name": name[:80],
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _hmac_domain_tag("session", b64)
    return f"{b64}.{sig}"


def verify_session_cookie(raw_cookie: str | None) -> dict[str, Any] | None:
    if not raw_cookie or "." not in raw_cookie:
        return None
    parts = raw_cookie.strip().split(".", 1)
    if len(parts) != 2:
        return None
    b64, given_sig = parts
    expected_sig = _hmac_domain_tag("session", b64)
    if not hmac.compare_digest(expected_sig, given_sig):
        return None
    try:
        data = json.loads(_b64url_decode(b64).decode("utf-8"))
        if not isinstance(data, dict) or data.get("p") != "session":
            return None
        if int(data.get("exp") or 0) < int(time.time()):
            return None
        uid = str(data.get("uid") or "")
        if not uid.startswith("u_"):
            return None
        return data
    except Exception:
        return None


def sign_ephemeral_state(
    payload: dict[str, Any], *, purpose: str = "ephemeral", ttl_sec: int = 600
) -> str:
    obj = dict(payload)
    obj["p"] = purpose
    obj["exp"] = int(time.time()) + ttl_sec
    b64 = _b64url_encode(json.dumps(obj, separators=(",", ":")).encode("utf-8"))
    sig = _hmac_domain_tag(purpose, b64)
    return f"{b64}.{sig}"


def verify_ephemeral_state(
    token: str | None, *, expected_purpose: str = "ephemeral"
) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    b64, given_sig = token.strip().split(".", 1)
    expected = _hmac_domain_tag(expected_purpose, b64)
    if not hmac.compare_digest(expected, given_sig):
        return None
    try:
        data = json.loads(_b64url_decode(b64).decode("utf-8"))
        if not isinstance(data, dict) or data.get("p") != expected_purpose:
            return None
        if int(data.get("exp") or 0) < int(time.time()):
            return None
        return data
    except Exception:
        return None


def is_safe_oauth_redirect_uri(uri: str) -> bool:
    """Allow HTTPS redirect URIs plus loopback HTTP (`localhost`/`127.0.0.1`) or custom app schemes (`cursor://`, `vscode://`)."""
    raw = (uri or "").strip()
    if not raw or len(raw) > 512 or any(c in raw for c in ("\r", "\n", "\t", " ")):
        return False
    parsed = urlsplit(raw)
    if parsed.fragment:
        return False
    scheme = parsed.scheme.lower()
    if scheme in ("javascript", "data", "vbscript", "file"):
        return False
    if scheme == "https" and bool(parsed.netloc):
        return True
    if scheme == "http" and (parsed.hostname in ("localhost", "127.0.0.1")):
        return True
    if scheme in ("cursor", "vscode", "claude", "chatgpt", "windsurf") and bool(parsed.netloc or parsed.path):
        return True
    return False


def verify_pkce_s256(code_verifier: str, expected_challenge: str) -> bool:
    if not code_verifier or not expected_challenge or not _PKCE_VERIFIER_RE.match(code_verifier):
        return False
    computed = _b64url_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
    return hmac.compare_digest(computed, expected_challenge.strip())


def build_google_authorize_url(*, base_url: str, state: str) -> str:
    cid, _ = get_google_oauth_config()
    if not cid:
        raise RuntimeError("GOOGLE_OAUTH_NOT_CONFIGURED")
    redirect_uri = f"{base_url.rstrip('/')}/auth/google/callback"
    params = {
        "client_id": cid,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    }
    return f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"


async def exchange_google_oidc_code(*, code: str, base_url: str) -> dict[str, Any]:
    """Exchange Google authorization code for verified email + profile via Google OAuth2 + UserInfo."""
    cid, csec = get_google_oauth_config()
    if not cid or not csec:
        raise RuntimeError("GOOGLE_OAUTH_NOT_CONFIGURED")
    redirect_uri = f"{base_url.rstrip('/')}/auth/google/callback"
    async with httpx.AsyncClient(timeout=12.0) as http:
        tok_resp = await http.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": cid,
                "client_secret": csec,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if tok_resp.status_code >= 400:
            raise PermissionError(f"Google token exchange failed (HTTP {tok_resp.status_code})")
        tok_json = tok_resp.json()
        access_tok = str(tok_json.get("access_token") or "")
        if not access_tok:
            raise PermissionError("Missing access_token from Google OAuth")
        ui_resp = await http.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_tok}"},
        )
        if ui_resp.status_code >= 400:
            raise PermissionError(f"Google userinfo fetch failed (HTTP {ui_resp.status_code})")
        info = ui_resp.json()
        if not info.get("email") or info.get("email_verified") is not True:
            raise PermissionError("Google account email is not verified")
        return {
            "email": normalize_email(str(info["email"])),
            "name": str(info.get("name") or "")[:80],
            "picture": str(info.get("picture") or "")[:300],
            "google_sub": str(info.get("sub") or "")[:80],
        }


class AccountOAuthStore:
    """Unified Firestore + in-memory store for User Wallets, Email OTPs, and MCP OAuth 2.1 tokens."""

    def __init__(self, project_id: str | None = None) -> None:
        self._lock = asyncio.Lock()
        self._users: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._email_otps: dict[str, dict[str, Any]] = {}
        self._oauth_clients: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._auth_codes: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # token_hash -> token record
        self._access_tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # refresh_hash -> refresh record
        self._refresh_tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._firestore = _FirestoreRestAdapter(
            project_id or os.environ.get("GCP_PROJECT_ID", "manav-chub").strip() or "manav-chub"
        )

    def reset_for_tests(self) -> None:
        self._users.clear()
        self._email_otps.clear()
        self._oauth_clients.clear()
        self._auth_codes.clear()
        self._access_tokens.clear()
        self._refresh_tokens.clear()

    # --- User Account & Unified Wallet Management ---

    async def get_or_create_user(
        self,
        *,
        email: str,
        name: str = "",
        picture: str = "",
        auth_provider: str = "google",
    ) -> dict[str, Any]:
        clean_email = normalize_email(email)
        uid = derive_user_id(clean_email)
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        async with self._lock:
            existing = await self._read_user_authoritative(uid)
            if existing is not None:
                profile_patch: dict[str, Any] = {"last_login_at": now_iso}
                changed = False
                if name and not existing.get("name"):
                    existing["name"] = name[:80]
                    profile_patch["name"] = existing["name"]
                    changed = True
                if picture and existing.get("picture") != picture[:300]:
                    existing["picture"] = picture[:300]
                    profile_patch["picture"] = existing["picture"]
                    changed = True
                existing["last_login_at"] = now_iso
                self._users[uid] = existing
                if changed and self._firestore.is_enabled():
                    token = await asyncio.to_thread(self._firestore._get_token)
                    user_doc = f"{self._firestore.doc_root}/ringscout_users/{uid}"
                    async with httpx.AsyncClient(timeout=5.0) as http:
                        resp = await http.post(
                            f"{self._firestore.base_url}:commit",
                            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                            json={
                                "writes": [
                                    {
                                        "update": {
                                            "name": user_doc,
                                            "fields": self._firestore._encode_fields(profile_patch),
                                        },
                                        "updateMask": {"fieldPaths": list(profile_patch.keys())},
                                    }
                                ]
                            },
                        )
                        if resp.status_code >= 400:
                            logger.warning("Firestore profile updateMask failed (%s): HTTP %s", uid, resp.status_code)
                return dict(existing)

            rec = {
                "user_id": uid,
                "email": clean_email,
                "name": (name or clean_email.split("@")[0])[:80],
                "picture": picture[:300],
                "auth_provider": auth_provider,
                "credits_remaining": 0,
                "credits_purchased": 0,
                "credits_used": 0,
                "total_paid_inr": 0,
                "created_at": now_iso,
                "last_login_at": now_iso,
                "updated_at": now_iso,
            }
            if self._firestore.is_enabled():
                token = await asyncio.to_thread(self._firestore._get_token)
                user_doc = f"{self._firestore.doc_root}/ringscout_users/{uid}"
                async with httpx.AsyncClient(timeout=5.0) as http:
                    resp = await http.post(
                        f"{self._firestore.base_url}:commit",
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        json={
                            "writes": [
                                {
                                    "update": {
                                        "name": user_doc,
                                        "fields": self._firestore._encode_fields(rec),
                                    },
                                    "currentDocument": {"exists": False},
                                }
                            ]
                        },
                    )
                    if resp.status_code in (409, 412) or (
                        resp.status_code == 400 and "ALREADY_EXISTS" in resp.text
                    ):
                        reread = await self._read_user_authoritative(uid)
                        if reread is not None:
                            return dict(reread)
                    elif resp.status_code >= 400:
                        raise RuntimeError(f"Firestore create_user failed: HTTP {resp.status_code}")
            self._users[uid] = rec
            return dict(rec)

    async def _read_user_authoritative(self, user_id: str) -> dict[str, Any] | None:
        if not user_id or not user_id.startswith("u_"):
            return None
        if self._firestore.is_enabled():
            remote, _ = await self._firestore.get_doc_with_meta("ringscout_users", user_id)
            if remote is not None:
                self._users[user_id] = remote
            return remote
        return self._users.get(user_id)

    async def get_user(self, user_id: str) -> dict[str, Any] | None:
        return await self._read_user_authoritative(user_id)

    async def credit_user_payment(
        self,
        *,
        user_id: str,
        payment_id: str,
        order_id: str,
        credits: int,
        amount_inr: int,
        pack_id: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically credit a verified Razorpay INR payment directly into a signed-in user's wallet."""
        _validate_firestore_doc_id(user_id)
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        user_key_hash = f"user_{user_id}"

        # Reuse INR_CREDIT_LEDGER's dual payment_id/order_id replay tracking + Firestore event markers
        if self._firestore.is_enabled():
            token = await asyncio.to_thread(self._firestore._get_token)
            event_doc = f"{self._firestore.doc_root}/ringscout_razorpay_events/{_validate_firestore_doc_id(payment_id)}"
            user_doc = f"{self._firestore.doc_root}/ringscout_users/{user_id}"
            writes: list[dict[str, Any]] = [
                {
                    "update": {
                        "name": event_doc,
                        "fields": self._firestore._encode_fields(
                            {
                                "payment_id": payment_id,
                                "order_id": order_id,
                                "user_id": user_id,
                                "key_hash": user_key_hash,
                                "pack_id": pack_id,
                                "amount_inr": int(amount_inr),
                                "credits": int(credits),
                                "credited_at": now_iso,
                            }
                        ),
                    },
                    "currentDocument": {"exists": False},
                },
            ]
            if order_id:
                ord_doc = f"{self._firestore.doc_root}/ringscout_razorpay_orders/{_validate_firestore_doc_id(order_id)}"
                writes.append(
                    {
                        "update": {
                            "name": ord_doc,
                            "fields": self._firestore._encode_fields(
                                {
                                    "order_id": order_id,
                                    "payment_id": payment_id,
                                    "user_id": user_id,
                                    "credited_at": now_iso,
                                }
                            ),
                        },
                        "currentDocument": {"exists": False},
                    }
                )
            writes.append(
                {
                    "update": {
                        "name": user_doc,
                        "fields": self._firestore._encode_fields(
                            {"user_id": user_id, "updated_at": now_iso}
                        ),
                    },
                    "updateMask": {"fieldPaths": ["user_id", "updated_at"]},
                    "updateTransforms": [
                        {"fieldPath": "credits_remaining", "increment": {"integerValue": str(int(credits))}},
                        {"fieldPath": "credits_purchased", "increment": {"integerValue": str(int(credits))}},
                        {"fieldPath": "credits_used", "increment": {"integerValue": "0"}},
                        {"fieldPath": "total_paid_inr", "increment": {"integerValue": str(int(amount_inr))}},
                    ],
                }
            )
            async with httpx.AsyncClient(timeout=6.0) as http:
                resp = await http.post(
                    f"{self._firestore.base_url}:commit",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    json={"writes": writes},
                )
                if resp.status_code in (409, 412) or (
                    resp.status_code == 400 and "ALREADY_EXISTS" in resp.text
                ):
                    u = await self._read_user_authoritative(user_id)
                    return False, dict(u or {"credits_remaining": 0, "total_paid_inr": 0})
                if resp.status_code >= 400:
                    raise RuntimeError(f"Firestore credit_user_payment failed: HTTP {resp.status_code}")
            u = await self._read_user_authoritative(user_id)
            return True, dict(u or {"credits_remaining": credits, "total_paid_inr": amount_inr})

        # In-memory atomic path
        async with self._lock:
            if payment_id in INR_CREDIT_LEDGER._processed_payments or (
                order_id and order_id in INR_CREDIT_LEDGER._processed_orders
            ):
                u = self._users.get(user_id) or {"credits_remaining": 0, "total_paid_inr": 0}
                return False, dict(u)
            u = self._users.get(user_id)
            if u is None:
                u = {
                    "user_id": user_id,
                    "email": "",
                    "name": "",
                    "credits_remaining": 0,
                    "credits_purchased": 0,
                    "credits_used": 0,
                    "total_paid_inr": 0,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
            u["credits_remaining"] = int(u.get("credits_remaining", 0)) + int(credits)
            u["credits_purchased"] = int(u.get("credits_purchased", 0)) + int(credits)
            u["total_paid_inr"] = int(u.get("total_paid_inr", 0)) + int(amount_inr)
            u["updated_at"] = now_iso
            self._users[user_id] = u
            INR_CREDIT_LEDGER._processed_payments[payment_id] = now_iso
            if order_id:
                INR_CREDIT_LEDGER._processed_orders[order_id] = payment_id
            INR_CREDIT_LEDGER._record_local_event(
                {
                    "payment_id": payment_id,
                    "order_id": order_id,
                    "user_id": user_id,
                    "pack_id": pack_id,
                    "amount_inr": int(amount_inr),
                    "credits": int(credits),
                    "credited_at": now_iso,
                }
            )
            return True, dict(u)

    async def consume_user_credit(
        self, *, user_id: str, cost_credits: int = 1
    ) -> tuple[bool, dict[str, Any] | None, str]:
        if not user_id or not user_id.startswith("u_"):
            return False, None, "Unknown user account"
        _validate_firestore_doc_id(user_id)

        if self._firestore.is_enabled():
            token = await asyncio.to_thread(self._firestore._get_token)
            user_doc = f"{self._firestore.doc_root}/ringscout_users/{user_id}"
            for _attempt in range(3):
                acc, update_time = await self._firestore.get_doc_with_meta("ringscout_users", user_id)
                if acc is None or not update_time:
                    return False, None, "Account has no paid credits yet. Top up ₹19 via UPI to continue."
                rem = int(acc.get("credits_remaining", 0))
                if rem < cost_credits:
                    return (
                        False,
                        dict(acc),
                        f"Your RingScout wallet has {rem} calls left. Top up ₹19 (10 calls) via UPI.",
                    )
                now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                updated = dict(acc)
                updated["credits_remaining"] = rem - cost_credits
                updated["credits_used"] = int(acc.get("credits_used", 0)) + cost_credits
                updated["updated_at"] = now_iso
                async with httpx.AsyncClient(timeout=5.0) as http:
                    resp = await http.post(
                        f"{self._firestore.base_url}:commit",
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        json={
                            "writes": [
                                {
                                    "update": {
                                        "name": user_doc,
                                        "fields": self._firestore._encode_fields(updated),
                                    },
                                    "currentDocument": {"updateTime": update_time},
                                }
                            ]
                        },
                    )
                    if resp.status_code in (409, 412) or (
                        resp.status_code == 400 and "FAILED_PRECONDITION" in resp.text
                    ):
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError(f"Firestore consume_user_credit failed: HTTP {resp.status_code}")
                    self._users[user_id] = updated
                    return True, updated, "ok"
            raise RuntimeError("Firestore wallet contention (please retry)")

        async with self._lock:
            acc = self._users.get(user_id)
            if not acc:
                return False, None, "Account has no paid credits yet. Top up ₹19 via UPI to continue."
            rem = int(acc.get("credits_remaining", 0))
            if rem < cost_credits:
                return (
                    False,
                    dict(acc),
                    f"Your RingScout wallet has {rem} calls left. Top up ₹19 (10 calls) via UPI.",
                )
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            acc["credits_remaining"] = rem - cost_credits
            acc["credits_used"] = int(acc.get("credits_used", 0)) + cost_credits
            acc["updated_at"] = now_iso
            self._users[user_id] = acc
            return True, dict(acc), "ok"

    async def refund_user_credit(
        self, *, user_id: str, amount_credits: int = 1
    ) -> tuple[bool, dict[str, Any] | None]:
        if not user_id or not user_id.startswith("u_") or amount_credits <= 0:
            return False, None
        _validate_firestore_doc_id(user_id)

        if self._firestore.is_enabled():
            token = await asyncio.to_thread(self._firestore._get_token)
            user_doc = f"{self._firestore.doc_root}/ringscout_users/{user_id}"
            for _attempt in range(3):
                acc, update_time = await self._firestore.get_doc_with_meta("ringscout_users", user_id)
                if acc is None or not update_time:
                    return False, None
                now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                updated = dict(acc)
                updated["credits_remaining"] = int(acc.get("credits_remaining", 0)) + int(amount_credits)
                updated["credits_used"] = max(0, int(acc.get("credits_used", 0)) - int(amount_credits))
                updated["updated_at"] = now_iso
                async with httpx.AsyncClient(timeout=5.0) as http:
                    resp = await http.post(
                        f"{self._firestore.base_url}:commit",
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        json={
                            "writes": [
                                {
                                    "update": {
                                        "name": user_doc,
                                        "fields": self._firestore._encode_fields(updated),
                                    },
                                    "currentDocument": {"updateTime": update_time},
                                }
                            ]
                        },
                    )
                    if resp.status_code in (409, 412) or (
                        resp.status_code == 400 and "FAILED_PRECONDITION" in resp.text
                    ):
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError(f"Firestore refund_user_credit failed: HTTP {resp.status_code}")
                    self._users[user_id] = updated
                    return True, updated
            return False, None

        async with self._lock:
            acc = self._users.get(user_id)
            if not acc:
                return False, None
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            acc["credits_remaining"] = int(acc.get("credits_remaining", 0)) + int(amount_credits)
            acc["credits_used"] = max(0, int(acc.get("credits_used", 0)) - int(amount_credits))
            acc["updated_at"] = now_iso
            self._users[user_id] = acc
            return True, dict(acc)

    async def claim_api_key_into_user(
        self, *, user_id: str, api_key: str
    ) -> tuple[bool, int, str]:
        """Atomically transfer remaining credits from an existing `rk_...` key into a signed-in user's wallet."""
        if not is_valid_ringscout_api_key(api_key):
            return False, 0, "Invalid API key format (expected rk_live_... or rk_test_...)."
        rzp_kid, _, _ = get_effective_razorpay_credentials()
        if api_key.strip().startswith("rk_test_") and rzp_kid.startswith("rzp_live_"):
            return (
                False,
                0,
                "Test-mode rk_test_ API keys cannot be claimed into a live RingScout account wallet.",
            )
        _validate_firestore_doc_id(user_id)
        khash = hash_api_key(api_key)
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        if self._firestore.is_enabled():
            token = await asyncio.to_thread(self._firestore._get_token)
            key_doc = f"{self._firestore.doc_root}/ringscout_credit_keys/{khash}"
            user_doc = f"{self._firestore.doc_root}/ringscout_users/{user_id}"
            for _attempt in range(3):
                key_acc, key_ut = await self._firestore.get_doc_with_meta("ringscout_credit_keys", khash)
                if key_acc is None or not key_ut:
                    return False, 0, "No active prepaid balance found on that API key."
                rem = int(key_acc.get("credits_remaining", 0))
                if rem <= 0:
                    return False, 0, "This API key has 0 remaining credits (or was already claimed)."
                paid_inr = int(key_acc.get("total_paid_inr", 0))
                zeroed_key = dict(key_acc)
                zeroed_key["credits_remaining"] = 0
                zeroed_key["claimed_by_user_id"] = user_id
                zeroed_key["updated_at"] = now_iso

                writes = [
                    {
                        "update": {
                            "name": key_doc,
                            "fields": self._firestore._encode_fields(zeroed_key),
                        },
                        "currentDocument": {"updateTime": key_ut},
                    },
                    {
                        "update": {
                            "name": user_doc,
                            "fields": self._firestore._encode_fields(
                                {"user_id": user_id, "updated_at": now_iso}
                            ),
                        },
                        "updateMask": {"fieldPaths": ["user_id", "updated_at"]},
                        "updateTransforms": [
                            {"fieldPath": "credits_remaining", "increment": {"integerValue": str(rem)}},
                            {"fieldPath": "credits_purchased", "increment": {"integerValue": str(rem)}},
                            {"fieldPath": "total_paid_inr", "increment": {"integerValue": str(paid_inr)}},
                        ],
                    },
                ]
                async with httpx.AsyncClient(timeout=6.0) as http:
                    resp = await http.post(
                        f"{self._firestore.base_url}:commit",
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        json={"writes": writes},
                    )
                    if resp.status_code in (409, 412) or (
                        resp.status_code == 400 and "FAILED_PRECONDITION" in resp.text
                    ):
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError(f"Firestore claim_api_key failed: HTTP {resp.status_code}")
                    INR_CREDIT_LEDGER._accounts[khash] = zeroed_key
                    await self._read_user_authoritative(user_id)
                    return True, rem, f"Transferred {rem} live calls into your RingScout account!"
            return False, 0, "Could not transfer credits right now (please retry)."

        async with self._lock:
            key_acc = INR_CREDIT_LEDGER._accounts.get(khash)
            if not key_acc:
                return False, 0, "No active prepaid balance found on that API key."
            rem = int(key_acc.get("credits_remaining", 0))
            if rem <= 0:
                return False, 0, "This API key has 0 remaining credits (or was already claimed)."
            paid_inr = int(key_acc.get("total_paid_inr", 0))
            key_acc["credits_remaining"] = 0
            key_acc["claimed_by_user_id"] = user_id
            key_acc["updated_at"] = now_iso
            u = self._users.get(user_id)
            if u is None:
                return False, 0, "Account not found."
            u["credits_remaining"] = int(u.get("credits_remaining", 0)) + rem
            u["credits_purchased"] = int(u.get("credits_purchased", 0)) + rem
            u["total_paid_inr"] = int(u.get("total_paid_inr", 0)) + paid_inr
            u["updated_at"] = now_iso
            return True, rem, f"Transferred {rem} live calls into your RingScout account!"

    # --- Email 6-Digit OTP Auth (Firestore-persisted across Cloud Run instances) ---

    async def start_email_otp(self, email: str) -> dict[str, Any]:
        clean = normalize_email(email)
        email_hash = hashlib.sha256(f"otp:{clean}".encode("utf-8")).hexdigest()
        now = time.time()

        existing = self._email_otps.get(clean)
        if self._firestore.is_enabled():
            remote_existing, _ = await self._firestore.get_doc_with_meta("ringscout_email_otps", email_hash)
            if remote_existing is not None:
                existing = remote_existing
        if existing and (now - float(existing.get("sent_at", 0))) < 20.0 and not is_dev_email_otp_enabled():
            raise ValueError("Please wait 20 seconds before requesting another sign-in code.")

        code = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_hex(8)
        code_hash = hashlib.sha256(f"{salt}:{code}".encode("utf-8")).hexdigest()
        otp_rec = {
            "email_hash": email_hash,
            "salt": salt,
            "code_hash": code_hash,
            "expires_at": int(now + EMAIL_OTP_TTL_SECONDS),
            "sent_at": int(now),
            "attempts": 0,
            "used": False,
        }

        delivered_via = "dev_mode"
        resend_key = get_resend_api_key()
        if resend_key:
            from_addr = os.environ.get("RINGSCOUT_EMAIL_FROM", "RingScout <onboarding@resend.dev>").strip()
            async with httpx.AsyncClient(timeout=10.0) as http:
                r = await http.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json={
                        "from": from_addr,
                        "to": [clean],
                        "subject": f"Your RingScout sign-in code: {code}",
                        "html": (
                            f"<p>Your RingScout 6-digit sign-in code is <strong>{code}</strong>.</p>"
                            "<p>This code expires in 10 minutes. If you didn't request this, ignore this email.</p>"
                        ),
                    },
                )
                if r.status_code >= 400:
                    raise RuntimeError(f"Email delivery failed (HTTP {r.status_code})")
            delivered_via = "resend_email"
        elif not is_dev_email_otp_enabled():
            raise RuntimeError(
                "EMAIL_OTP_NOT_CONFIGURED: Configure Google Sign-In (GOOGLE_OAUTH_CLIENT_ID) or RESEND_API_KEY in Secret Manager."
            )

        # Persist OTP ONLY after delivery succeeded (no cooldown lockouts on transient Resend failure)
        self._email_otps[clean] = otp_rec
        while len(self._email_otps) > 2048:
            self._email_otps.pop(next(iter(self._email_otps)), None)
        if self._firestore.is_enabled():
            await self._firestore.put_doc("ringscout_email_otps", email_hash, otp_rec)

        out: dict[str, Any] = {
            "ok": True,
            "email": clean,
            "delivered_via": delivered_via,
            "expires_in_seconds": EMAIL_OTP_TTL_SECONDS,
        }
        if is_dev_email_otp_enabled():
            out["dev_otp"] = code
        return out

    async def verify_email_otp(self, *, email: str, code: str) -> dict[str, Any]:
        clean = normalize_email(email)
        email_hash = hashlib.sha256(f"otp:{clean}".encode("utf-8")).hexdigest()
        given = re.sub(r"\s+", "", code or "")

        if self._firestore.is_enabled():
            token = await asyncio.to_thread(self._firestore._get_token)
            otp_doc = f"{self._firestore.doc_root}/ringscout_email_otps/{email_hash}"
            rec, ut = await self._firestore.get_doc_with_meta("ringscout_email_otps", email_hash)
            if not rec or not ut or rec.get("used"):
                raise PermissionError("No active verification code for this email. Request a new code.")
            if time.time() > float(rec.get("expires_at", 0)):
                raise PermissionError("Verification code expired. Request a new code.")
            if int(rec.get("attempts", 0)) >= EMAIL_OTP_MAX_ATTEMPTS:
                raise PermissionError("Too many incorrect attempts. Request a new code.")

            expected = hashlib.sha256(f"{rec['salt']}:{given}".encode("utf-8")).hexdigest()
            if not hmac.compare_digest(expected, str(rec["code_hash"])):
                failed_rec = dict(rec)
                failed_rec["attempts"] = int(rec.get("attempts", 0)) + 1
                async with httpx.AsyncClient(timeout=5.0) as http:
                    await http.post(
                        f"{self._firestore.base_url}:commit",
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        json={
                            "writes": [
                                {
                                    "update": {
                                        "name": otp_doc,
                                        "fields": self._firestore._encode_fields(failed_rec),
                                    },
                                    "currentDocument": {"updateTime": ut},
                                }
                            ]
                        },
                    )
                raise PermissionError("Incorrect 6-digit code.")

            used_rec = dict(rec)
            used_rec["used"] = True
            async with httpx.AsyncClient(timeout=5.0) as http:
                resp = await http.post(
                    f"{self._firestore.base_url}:commit",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    json={
                        "writes": [
                            {
                                "update": {
                                    "name": otp_doc,
                                    "fields": self._firestore._encode_fields(used_rec),
                                },
                                "currentDocument": {"updateTime": ut},
                            }
                        ]
                    },
                )
                if resp.status_code in (409, 412) or (
                    resp.status_code == 400 and "FAILED_PRECONDITION" in resp.text
                ):
                    raise PermissionError("Verification code has already been used.")
                if resp.status_code >= 400:
                    raise RuntimeError(f"Firestore verify_email_otp failed: HTTP {resp.status_code}")
            self._email_otps.pop(clean, None)
            return await self.get_or_create_user(email=clean, auth_provider="email_otp")

        rec = self._email_otps.get(clean)
        if not rec or rec.get("used"):
            raise PermissionError("No active verification code for this email. Request a new code.")
        if time.time() > float(rec.get("expires_at", 0)):
            self._email_otps.pop(clean, None)
            raise PermissionError("Verification code expired. Request a new code.")
        if int(rec.get("attempts", 0)) >= EMAIL_OTP_MAX_ATTEMPTS:
            self._email_otps.pop(clean, None)
            raise PermissionError("Too many incorrect attempts. Request a new code.")

        expected = hashlib.sha256(f"{rec['salt']}:{given}".encode("utf-8")).hexdigest()
        if not hmac.compare_digest(expected, str(rec["code_hash"])):
            rec["attempts"] = int(rec.get("attempts", 0)) + 1
            raise PermissionError("Incorrect 6-digit code.")

        self._email_otps.pop(clean, None)
        return await self.get_or_create_user(email=clean, auth_provider="email_otp")

    # --- MCP OAuth 2.1 Server (RFC 7591 + PKCE S256 + Refresh Rotation) ---

    async def register_oauth_client(
        self, *, client_name: str, redirect_uris: list[str]
    ) -> dict[str, Any]:
        if not redirect_uris or not isinstance(redirect_uris, list):
            raise ValueError("redirect_uris must be a non-empty list.")
        clean_uris: list[str] = []
        for u in redirect_uris[:10]:
            s = str(u or "").strip()
            if not is_safe_oauth_redirect_uri(s):
                raise ValueError(f"Unsafe or unsupported redirect_uri: {s!r}")
            if s not in clean_uris:
                clean_uris.append(s)

        client_id = f"rs_cli_{secrets.token_hex(12)}"
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec = {
            "client_id": client_id,
            "client_name": (client_name or "AI Assistant").strip()[:80],
            "redirect_uris": json.dumps(clean_uris),
            "token_endpoint_auth_method": "none",
            "grant_types": "authorization_code,refresh_token",
            "created_at": now_iso,
        }
        self._oauth_clients[client_id] = rec
        while len(self._oauth_clients) > 2048:
            self._oauth_clients.popitem(last=False)
        if self._firestore.is_enabled():
            await self._firestore.put_doc("ringscout_oauth_clients", client_id, rec)
        return {
            "client_id": client_id,
            "client_name": rec["client_name"],
            "redirect_uris": clean_uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }

    async def get_oauth_client(self, client_id: str) -> dict[str, Any] | None:
        clean = (client_id or "").strip()
        if not clean:
            return None
        rec = self._oauth_clients.get(clean)
        if rec is None and self._firestore.is_enabled():
            try:
                rec, _ = await self._firestore.get_doc_with_meta("ringscout_oauth_clients", clean)
                if rec is not None:
                    self._oauth_clients[clean] = rec
            except Exception:
                return None
        if rec is None:
            return None
        uris = rec.get("redirect_uris")
        if isinstance(uris, str):
            try:
                uris = json.loads(uris)
            except Exception:
                uris = []
        return {
            "client_id": str(rec.get("client_id") or clean),
            "client_name": str(rec.get("client_name") or "AI Assistant"),
            "redirect_uris": uris if isinstance(uris, list) else [],
        }

    async def create_authorization_code(
        self,
        *,
        user_id: str,
        client_id: str,
        client_name: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str = "S256",
        scope: str = "scout:call wallet:read wallet:topup",
    ) -> str:
        if code_challenge_method.upper() != "S256" or not code_challenge:
            raise ValueError("PKCE code_challenge with code_challenge_method='S256' is required.")
        code = f"rs_ac_{secrets.token_urlsafe(24)}"
        code_hash = hash_secret_token(code)
        rec = {
            "code_hash": code_hash,
            "user_id": user_id,
            "client_id": client_id,
            "client_name": client_name[:80],
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge.strip(),
            "scope": scope[:160],
            "expires_at": int(time.time()) + AUTH_CODE_TTL_SECONDS,
            "used": False,
        }
        self._auth_codes[code_hash] = rec
        while len(self._auth_codes) > 2048:
            self._auth_codes.popitem(last=False)
        if self._firestore.is_enabled():
            await self._firestore.put_doc("ringscout_oauth_codes", code_hash, rec)
        return code

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> dict[str, Any]:
        code_hash = hash_secret_token(code)
        async with self._lock:
            ut: str | None = None
            if self._firestore.is_enabled():
                rec, ut = await self._firestore.get_doc_with_meta("ringscout_oauth_codes", code_hash)
            else:
                rec = self._auth_codes.get(code_hash)
            if not rec:
                raise PermissionError("Invalid or unknown authorization code.")
            if rec.get("used"):
                raise PermissionError("Authorization code has already been used.")
            if int(rec.get("expires_at") or 0) < int(time.time()):
                raise PermissionError("Authorization code has expired.")
            if str(rec.get("client_id") or "") != client_id.strip():
                raise PermissionError("OAuth client_id mismatch.")
            if str(rec.get("redirect_uri") or "") != redirect_uri.strip():
                raise PermissionError("OAuth redirect_uri mismatch.")
            if not verify_pkce_s256(code_verifier, str(rec.get("code_challenge") or "")):
                raise PermissionError("PKCE code_verifier does not match code_challenge.")

            used_rec = dict(rec)
            used_rec["used"] = True
            if self._firestore.is_enabled():
                if not ut:
                    raise PermissionError("Authorization code metadata missing.")
                token = await asyncio.to_thread(self._firestore._get_token)
                code_doc = f"{self._firestore.doc_root}/ringscout_oauth_codes/{code_hash}"
                async with httpx.AsyncClient(timeout=5.0) as http:
                    resp = await http.post(
                        f"{self._firestore.base_url}:commit",
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        json={
                            "writes": [
                                {
                                    "update": {
                                        "name": code_doc,
                                        "fields": self._firestore._encode_fields(used_rec),
                                    },
                                    "currentDocument": {"updateTime": ut},
                                }
                            ]
                        },
                    )
                    if resp.status_code in (409, 412) or (
                        resp.status_code == 400 and "FAILED_PRECONDITION" in resp.text
                    ):
                        raise PermissionError("Authorization code has already been used.")
                    if resp.status_code >= 400:
                        raise RuntimeError(f"Firestore auth code commit failed: HTTP {resp.status_code}")
            self._auth_codes[code_hash] = used_rec

            return await self._mint_token_pair_locked(
                user_id=str(rec["user_id"]),
                client_id=str(rec["client_id"]),
                client_name=str(rec.get("client_name") or "AI Assistant"),
                scope=str(rec.get("scope") or "scout:call wallet:read wallet:topup"),
            )

    async def exchange_refresh_token(
        self, *, refresh_token: str, client_id: str
    ) -> dict[str, Any]:
        if not _OAUTH_REFRESH_RE.match((refresh_token or "").strip()):
            raise PermissionError("Invalid refresh_token format.")
        rhash = hash_secret_token(refresh_token)
        async with self._lock:
            ut: str | None = None
            if self._firestore.is_enabled():
                rec, ut = await self._firestore.get_doc_with_meta("ringscout_oauth_refresh", rhash)
            else:
                rec = self._refresh_tokens.get(rhash)
            if not rec or rec.get("revoked"):
                raise PermissionError("Refresh token is invalid or revoked.")
            if int(rec.get("expires_at") or 0) < int(time.time()):
                raise PermissionError("Refresh token has expired.")
            if str(rec.get("client_id") or "") != client_id.strip():
                raise PermissionError("OAuth client_id mismatch.")

            # Rotate atomically: lock on updateTime so concurrent cross-instance refresh cannot replay
            revoked_rec = dict(rec)
            revoked_rec["revoked"] = True
            if self._firestore.is_enabled():
                if not ut:
                    raise PermissionError("Refresh token metadata missing.")
                token = await asyncio.to_thread(self._firestore._get_token)
                ref_doc = f"{self._firestore.doc_root}/ringscout_oauth_refresh/{rhash}"
                async with httpx.AsyncClient(timeout=5.0) as http:
                    resp = await http.post(
                        f"{self._firestore.base_url}:commit",
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        json={
                            "writes": [
                                {
                                    "update": {
                                        "name": ref_doc,
                                        "fields": self._firestore._encode_fields(revoked_rec),
                                    },
                                    "currentDocument": {"updateTime": ut},
                                }
                            ]
                        },
                    )
                    if resp.status_code in (409, 412) or (
                        resp.status_code == 400 and "FAILED_PRECONDITION" in resp.text
                    ):
                        raise PermissionError("Refresh token has already been rotated or revoked.")
                    if resp.status_code >= 400:
                        raise RuntimeError(f"Firestore refresh rotation failed: HTTP {resp.status_code}")
            self._refresh_tokens[rhash] = revoked_rec
            old_ahash = str(rec.get("access_token_hash") or "")
            if old_ahash:
                await self._revoke_access_hash_locked(old_ahash)

            return await self._mint_token_pair_locked(
                user_id=str(rec["user_id"]),
                client_id=str(rec["client_id"]),
                client_name=str(rec.get("client_name") or "AI Assistant"),
                scope=str(rec.get("scope") or "scout:call wallet:read wallet:topup"),
            )

    async def _mint_token_pair_locked(
        self, *, user_id: str, client_id: str, client_name: str, scope: str
    ) -> dict[str, Any]:
        now = int(time.time())
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        access_token = f"rs_oat_{secrets.token_urlsafe(28)}"
        refresh_token = f"rs_ort_{secrets.token_urlsafe(28)}"
        ahash = hash_secret_token(access_token)
        rhash = hash_secret_token(refresh_token)
        connection_id = f"conn_{secrets.token_hex(8)}"

        acc_rec = {
            "token_hash": ahash,
            "connection_id": connection_id,
            "user_id": user_id,
            "client_id": client_id,
            "client_name": client_name[:80],
            "scope": scope[:160],
            "refresh_token_hash": rhash,
            "revoked": False,
            "created_at": now_iso,
            "expires_at": now + ACCESS_TOKEN_TTL_SECONDS,
        }
        ref_rec = {
            "refresh_hash": rhash,
            "connection_id": connection_id,
            "user_id": user_id,
            "client_id": client_id,
            "client_name": client_name[:80],
            "scope": scope[:160],
            "access_token_hash": ahash,
            "revoked": False,
            "created_at": now_iso,
            "expires_at": now + REFRESH_TOKEN_TTL_SECONDS,
        }
        self._access_tokens[ahash] = acc_rec
        self._refresh_tokens[rhash] = ref_rec
        if self._firestore.is_enabled():
            await self._firestore.put_doc("ringscout_oauth_tokens", ahash, acc_rec)
            await self._firestore.put_doc("ringscout_oauth_refresh", rhash, ref_rec)

        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SECONDS,
            "refresh_token": refresh_token,
            "scope": scope,
        }

    async def verify_access_token(self, raw_token: str | None) -> dict[str, Any] | None:
        if not is_valid_oauth_access_token(raw_token):
            return None
        ahash = hash_secret_token(raw_token or "")
        rec = self._access_tokens.get(ahash)
        if self._firestore.is_enabled():
            remote, _ = await self._firestore.get_doc_with_meta("ringscout_oauth_tokens", ahash)
            rec = remote
            if remote is not None:
                self._access_tokens[ahash] = remote
        if not rec or rec.get("revoked"):
            return None
        if int(rec.get("expires_at") or 0) < int(time.time()):
            return None
        return dict(rec)

    async def _revoke_access_hash_locked(self, ahash: str) -> bool:
        rec = self._access_tokens.get(ahash)
        if rec is None and self._firestore.is_enabled():
            rec, _ = await self._firestore.get_doc_with_meta("ringscout_oauth_tokens", ahash)
        if not rec:
            return False
        rec["revoked"] = True
        self._access_tokens[ahash] = rec
        if self._firestore.is_enabled():
            await self._firestore.put_doc("ringscout_oauth_tokens", ahash, rec)
        rhash = str(rec.get("refresh_token_hash") or "")
        if rhash:
            r_rec = self._refresh_tokens.get(rhash)
            if r_rec is None and self._firestore.is_enabled():
                r_rec, _ = await self._firestore.get_doc_with_meta("ringscout_oauth_refresh", rhash)
            if r_rec:
                r_rec["revoked"] = True
                self._refresh_tokens[rhash] = r_rec
                if self._firestore.is_enabled():
                    await self._firestore.put_doc("ringscout_oauth_refresh", rhash, r_rec)
        return True

    async def revoke_token_raw(self, raw_token: str) -> bool:
        tok = (raw_token or "").strip()
        if not tok:
            return False
        thash = hash_secret_token(tok)
        async with self._lock:
            if tok.startswith("rs_oat_"):
                return await self._revoke_access_hash_locked(thash)
            if tok.startswith("rs_ort_"):
                r_rec = self._refresh_tokens.get(thash)
                if r_rec is None and self._firestore.is_enabled():
                    r_rec, _ = await self._firestore.get_doc_with_meta("ringscout_oauth_refresh", thash)
                if not r_rec:
                    return False
                r_rec["revoked"] = True
                self._refresh_tokens[thash] = r_rec
                if self._firestore.is_enabled():
                    await self._firestore.put_doc("ringscout_oauth_refresh", thash, r_rec)
                if r_rec.get("access_token_hash"):
                    await self._revoke_access_hash_locked(str(r_rec["access_token_hash"]))
                return True
        return False

    async def list_user_connections(self, user_id: str) -> list[dict[str, Any]]:
        now = int(time.time())
        docs = (
            await self._firestore.list_collection_docs("ringscout_oauth_tokens", page_size=200)
            if self._firestore.is_enabled()
            else list(self._access_tokens.values())
        )
        out: list[dict[str, Any]] = []
        for d in docs:
            if str(d.get("user_id") or "") != user_id:
                continue
            if d.get("revoked") or int(d.get("expires_at") or 0) < now:
                continue
            out.append(
                {
                    "connection_id": str(d.get("connection_id") or ""),
                    "client_id": str(d.get("client_id") or ""),
                    "client_name": str(d.get("client_name") or "AI Assistant"),
                    "scope": str(d.get("scope") or ""),
                    "created_at": str(d.get("created_at") or ""),
                }
            )
        out.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return out

    async def revoke_user_connection(self, *, user_id: str, connection_id: str) -> bool:
        docs = (
            await self._firestore.list_collection_docs("ringscout_oauth_tokens", page_size=200)
            if self._firestore.is_enabled()
            else list(self._access_tokens.values())
        )
        async with self._lock:
            revoked_any = False
            for d in docs:
                if str(d.get("user_id") or "") == user_id and str(d.get("connection_id") or "") == connection_id:
                    ahash = str(d.get("token_hash") or "")
                    if ahash and await self._revoke_access_hash_locked(ahash):
                        revoked_any = True
            return revoked_any

    async def list_all_users_for_admin(self) -> list[dict[str, Any]]:
        if self._firestore.is_enabled():
            return await self._firestore.list_collection_docs("ringscout_users", page_size=200)
        return list(self._users.values())

    async def count_active_oauth_connections(self) -> int:
        now = int(time.time())
        docs = (
            await self._firestore.list_collection_docs("ringscout_oauth_tokens", page_size=200)
            if self._firestore.is_enabled()
            else list(self._access_tokens.values())
        )
        return sum(
            1
            for d in docs
            if not d.get("revoked") and int(d.get("expires_at") or 0) >= now
        )


ACCOUNT_OAUTH_STORE = AccountOAuthStore()
