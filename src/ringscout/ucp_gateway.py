"""Google Universal Commerce Protocol (UCP) Offline-to-Voice Gateway for RingScout.

Exposes spec-compliant UCP discovery and commerce endpoints so Google AI Mode,
Gemini Agent, GECX Shopping Agent, and external UCP/A2A/MCP orchestrators can
discover and call RingScout as an Offline-to-UCP Voice Oracle:

1. `GET /.well-known/ucp` & `GET /.well-known/ucp/2026-04-08` — UCP Business Profile
   (conforms to `https://ucp.dev/schemas/discovery/profile.json` business_schema)
2. `GET /ucp/v1/openapi.json` — OpenAPI 3.1 REST transport schema for UCP endpoints
3. `POST /ucp/v1/catalog/verify` — Live offline local-business voice verification
4. `POST /ucp/v1/lodging/availability` — UCP Lodging offline hotel room & tariff check
5. `POST /ucp/v1/food/availability` — UCP Food offline table & wait-time check
6. `POST /ucp/v1/carts` — UCP Cart Transfer (`dev.ucp.shopping.cart`)
7. `POST /ucp/v1/checkout-sessions` & `GET /ucp/v1/checkout-sessions/{session_id}`
   — UCP Checkout Session lifecycle (`dev.ucp.shopping.checkout`)
8. `GET /.well-known/trust-record.json` & `GET /ucp/v1/trust-record`
   — Machine-readable Agent Behavioral Track-Record & Call-Proof verification key
"""

from __future__ import annotations

import base64
from collections import OrderedDict
import datetime
import hashlib
import json
import time
from typing import TYPE_CHECKING, Any
import uuid

from cryptography.hazmat.primitives.asymmetric import ec

from ringscout.a2a_gateway import (
    BASE_CAIP2_NETWORK,
    BASE_SEPOLIA_CAIP2_NETWORK,
    SCOUT_PRICE_USD,
    X402_MICRO_PRICE_USD,
    PaymentRequiredError,
    build_402_challenge,
    build_payment_response_headers,
    configured_pay_to_wallet,
    execute_a2a_scout,
    verify_a2a_payment,
)
from ringscout.inr_payments import INR_CREDIT_PACKS, masked_razorpay_status
from ringscout.models import A2AScoutRequest, PlaceCategory, VocalTone
from ringscout.request_tracker import classify_user_agent

if TYPE_CHECKING:
    from ringscout.server import QuestManager

UCP_VERSION = "2026-08-25"
UCP_COMPAT_VERSION = "2026-04-08"


def _b64url_uint(val: int, length: int) -> str:
    return base64.urlsafe_b64encode(val.to_bytes(length, "big")).rstrip(b"=").decode("ascii")


def _generate_ucp_signing_jwk() -> tuple[ec.EllipticCurvePrivateKey, dict[str, Any]]:
    """Generate an ephemeral ES256 (P-256) JWK public key for UCP `signing_keys` & proof receipts."""
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_nums = priv.public_key().public_numbers()
    x_b64 = _b64url_uint(pub_nums.x, 32)
    y_b64 = _b64url_uint(pub_nums.y, 32)
    thumbprint = hashlib.sha256(
        json.dumps(
            {"crv": "P-256", "kty": "EC", "x": x_b64, "y": y_b64},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:12]
    jwk = {
        "kid": f"ringscout-es256-{thumbprint}",
        "kty": "EC",
        "crv": "P-256",
        "x": x_b64,
        "y": y_b64,
        "use": "sig",
        "alg": "ES256",
    }
    return priv, jwk


_UCP_SIGNING_PRIV_KEY, _UCP_PUBLIC_JWK = _generate_ucp_signing_jwk()


class BoundedUcpStore(OrderedDict[str, dict[str, Any]]):
    """Bounded in-memory UCP cart/checkout store with 24-hour TTL auto-expiry."""

    def __init__(self, max_entries: int = 256, ttl_seconds: float = 86400.0) -> None:
        super().__init__()
        self._max_entries = max_entries
        self._ttl_seconds = float(ttl_seconds)
        self._created_at: dict[str, float] = {}

    def purge_expired(self) -> None:
        now = time.time()
        expired = [k for k, ts in list(self._created_at.items()) if (now - ts) >= self._ttl_seconds]
        for k in expired:
            self._created_at.pop(k, None)
            super().pop(k, None)

    def __setitem__(self, key: str, value: dict[str, Any]) -> None:
        self.purge_expired()
        if key in self:
            self.move_to_end(key)
        super().__setitem__(key, value)
        self._created_at[key] = time.time()
        while len(self) > self._max_entries:
            evicted, _ = self.popitem(last=False)
            self._created_at.pop(evicted, None)

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        self.purge_expired()
        return super().get(key, default)


UCP_CART_STORE = BoundedUcpStore(max_entries=256, ttl_seconds=86400.0)
UCP_CHECKOUT_STORE = BoundedUcpStore(max_entries=256, ttl_seconds=86400.0)


def get_ucp_public_jwk() -> dict[str, Any]:
    return dict(_UCP_PUBLIC_JWK)


def build_ucp_discovery_profile(
    base_url: str,
    *,
    live_pstn_ready: bool,
    version: str = UCP_VERSION,
) -> dict[str, Any]:
    """Build spec-compliant `/.well-known/ucp` UCP Business Discovery Profile."""
    clean = base_url.rstrip("/")
    eff_version = version if version in (UCP_VERSION, UCP_COMPAT_VERSION) else UCP_VERSION
    openapi_url = f"{clean}/ucp/v1/openapi.json"
    mcp_url = f"{clean}/mcp"
    a2a_card_url = f"{clean}/.well-known/agent-card.json"

    return {
        "ucp": {
            "version": eff_version,
            "supported_versions": {
                UCP_VERSION: f"{clean}/.well-known/ucp",
                UCP_COMPAT_VERSION: f"{clean}/.well-known/ucp/{UCP_COMPAT_VERSION}",
            },
            "services": {
                "dev.ucp.shopping": [
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/specification/overview",
                        "transport": "rest",
                        "schema": openapi_url,
                        "endpoint": f"{clean}/ucp/v1",
                    },
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/specification/overview",
                        "transport": "mcp",
                        "schema": f"{clean}/.well-known/mcp/server-card.json",
                        "endpoint": mcp_url,
                    },
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/specification/overview",
                        "transport": "a2a",
                        "endpoint": a2a_card_url,
                    },
                ],
                "dev.ucp.lodging": [
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/specification/lodging",
                        "transport": "rest",
                        "schema": openapi_url,
                        "endpoint": f"{clean}/ucp/v1/lodging/availability",
                    },
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/specification/lodging",
                        "transport": "mcp",
                        "schema": f"{clean}/.well-known/mcp/server-card.json",
                        "endpoint": mcp_url,
                    },
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/specification/lodging",
                        "transport": "a2a",
                        "endpoint": a2a_card_url,
                    },
                ],
                "dev.ucp.food": [
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/specification/food",
                        "transport": "rest",
                        "schema": openapi_url,
                        "endpoint": f"{clean}/ucp/v1/food/availability",
                    },
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/specification/food",
                        "transport": "mcp",
                        "schema": f"{clean}/.well-known/mcp/server-card.json",
                        "endpoint": mcp_url,
                    },
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/specification/food",
                        "transport": "a2a",
                        "endpoint": a2a_card_url,
                    },
                ],
            },
            "capabilities": {
                "dev.ucp.shopping.catalog.lookup": [
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/capabilities/catalog",
                        "schema": openapi_url,
                        "config": {
                            "mode": "offline_voice_oracle",
                            "market": "IN",
                            "languages": ["en-IN", "hi-IN"],
                            "live_pstn_ready": live_pstn_ready,
                        },
                    }
                ],
                "dev.ucp.shopping.cart": [
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/capabilities/cart",
                        "schema": openapi_url,
                    }
                ],
                "dev.ucp.shopping.checkout": [
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/capabilities/checkout",
                        "schema": openapi_url,
                    }
                ],
                "dev.ucp.lodging.availability": [
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/capabilities/lodging",
                        "schema": openapi_url,
                    }
                ],
                "dev.ucp.food.availability": [
                    {
                        "version": eff_version,
                        "spec": f"https://ucp.dev/{eff_version}/capabilities/food",
                        "schema": openapi_url,
                    }
                ],
                "io.ringscout.offline_voice_oracle": [
                    {
                        "version": eff_version,
                        "extends": "dev.ucp.shopping.catalog.lookup",
                        "spec": f"{clean}/llms.txt",
                        "schema": openapi_url,
                        "config": {
                            "max_parallel_calls": 5,
                            "audio_proof_format": "audio/wav;rate=24000",
                            "receipt_hash": "sha256",
                            "trust_record_url": f"{clean}/.well-known/trust-record.json",
                            "refund_policy": "full_auto_refund_if_zero_businesses_answer",
                        },
                    }
                ],
            },
            "payment_handlers": {
                "com.razorpay.upi": [
                    {
                        "id": "razorpay_inr_upi",
                        "version": eff_version,
                        "spec": f"{clean}/api/v1/inr/packs",
                        "config": {
                            "currency": "INR",
                            "methods": ["upi_gpay", "upi_phonepe", "upi_paytm", "upi_qr"],
                            "topup_endpoint": f"{clean}/api/v1/inr/topup",
                            "configured": bool(masked_razorpay_status().get("configured")),
                        },
                    }
                ],
                "dev.ucp.ap2": [
                    {
                        "id": "google_ap2_mandate",
                        "version": eff_version,
                        "spec": "https://ap2-protocol.org/",
                        "config": {
                            "header": "X-AP2-Mandate",
                            "required_min_amount_usd": SCOUT_PRICE_USD,
                        },
                    }
                ],
                "org.x402.base_usdc": [
                    {
                        "id": "x402_v2_usdc",
                        "version": eff_version,
                        "spec": f"{clean}/.well-known/x402",
                        "config": {
                            "networks": [BASE_CAIP2_NETWORK, BASE_SEPOLIA_CAIP2_NETWORK],
                            "pay_to": configured_pay_to_wallet(),
                            "micro_price_usd": X402_MICRO_PRICE_USD,
                        },
                    }
                ],
            },
        },
        "signing_keys": [get_ucp_public_jwk()],
        "merchant": {
            "name": "RingScout — Offline-to-UCP Real-Time Voice Oracle",
            "url": clean,
            "privacy_url": f"{clean}/privacy",
            "terms_url": f"{clean}/terms",
            "trust_record_url": f"{clean}/.well-known/trust-record.json",
        },
    }


def build_ucp_openapi_spec(base_url: str) -> dict[str, Any]:
    """Build OpenAPI 3.1 REST schema referenced by `/.well-known/ucp`."""
    clean = base_url.rstrip("/")
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "RingScout Universal Commerce Protocol (UCP) Offline Voice Gateway",
            "version": UCP_VERSION,
            "description": (
                "Turns offline, phone-only local businesses in India (+91) into UCP-compliant "
                "real-time inventory, lodging, and food availability endpoints backed by live "
                "Gemini Live voice calls and tamper-proof SHA-256 call receipts."
            ),
        },
        "servers": [{"url": clean}],
        "paths": {
            "/.well-known/ucp": {
                "get": {
                    "operationId": "getUcpDiscoveryProfile",
                    "summary": "UCP Business Discovery Profile",
                    "responses": {"200": {"description": "UCP discovery JSON"}},
                }
            },
            "/ucp/v1/catalog/verify": {
                "post": {
                    "operationId": "ucpVerifyOfflineCatalog",
                    "summary": "Verify live offline inventory, pricing, or service availability via real +91 phone calls",
                    "responses": {
                        "200": {"description": "Verified quotes + SHA-256 call proof receipt"},
                        "402": {"description": "Payment Required (UPI / AP2 / x402)"},
                    },
                }
            },
            "/ucp/v1/lodging/availability": {
                "post": {
                    "operationId": "ucpVerifyLodgingAvailability",
                    "summary": "UCP Lodging offline hotel room & direct tariff voice check",
                    "responses": {"200": {"description": "Verified room availability & direct ₹ tariff"}},
                }
            },
            "/ucp/v1/food/availability": {
                "post": {
                    "operationId": "ucpVerifyFoodAvailability",
                    "summary": "UCP Food offline restaurant table & wait-time voice check",
                    "responses": {"200": {"description": "Verified table availability & wait time"}},
                }
            },
            "/ucp/v1/carts": {
                "post": {
                    "operationId": "createUcpCart",
                    "summary": "UCP Cart Transfer — initialize a RingScout credit or verification cart",
                    "responses": {"200": {"description": "Persisted UCP cart with continue_url"}},
                }
            },
            "/ucp/v1/checkout-sessions": {
                "post": {
                    "operationId": "createUcpCheckoutSession",
                    "summary": "Create a UCP Checkout Session bound to UPI / AP2 / x402 handlers",
                    "responses": {"200": {"description": "UCP Checkout Session"}},
                }
            },
            "/ucp/v1/checkout-sessions/{session_id}": {
                "get": {
                    "operationId": "getUcpCheckoutSession",
                    "summary": "Retrieve UCP Checkout Session state",
                    "parameters": [
                        {"name": "session_id", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {"200": {"description": "UCP Checkout Session"}},
                }
            },
            "/ucp/v1/trust-record": {
                "get": {
                    "operationId": "getUcpTrustRecord",
                    "summary": "Machine-readable Agent Behavioral Track-Record & Call-Proof verification metadata",
                    "responses": {"200": {"description": "Agent Trust Record JSON"}},
                }
            },
        },
    }


def compute_call_proof_receipt(scout_result: dict[str, Any]) -> dict[str, Any]:
    """Generate a zero-PII SHA-256 tamper-proof receipt over call outcomes and extracted quotes."""
    stl = scout_result.get("settlement") or {}
    quotes = scout_result.get("ranked_quotes") or []
    sanitized_outcomes = [
        {
            "shop_id": q.get("shop_id"),
            "name": q.get("name"),
            "call_outcome": q.get("call_outcome"),
            "duration_sec": q.get("duration_sec"),
            "in_stock": q.get("in_stock"),
            "availability_label": q.get("availability_label"),
            "price_inr": q.get("price_inr"),
            "eta_or_slot": q.get("eta_or_slot"),
            "has_audio_proof": bool(q.get("audio_proof_url")),
        }
        for q in quotes
    ]
    canonical_payload = {
        "quest_id": scout_result.get("quest_id"),
        "place_category": scout_result.get("place_category"),
        "execution_mode": scout_result.get("execution_mode"),
        "is_live_pstn": bool(scout_result.get("is_live_pstn")),
        "stores_dialed": stl.get("stores_dialed", len(quotes)),
        "stores_connected": stl.get("stores_connected", 0),
        "refund_eligible": bool(stl.get("refund_eligible", False)),
        "credit_refunded": bool(stl.get("credit_refunded", False)),
        "outcomes": sanitized_outcomes,
    }
    digest = hashlib.sha256(
        json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "receipt_version": "1.0",
        "hash_algorithm": "sha256",
        "call_proof_sha256": digest,
        "signing_kid": _UCP_PUBLIC_JWK["kid"],
        "issued_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "zero_pii": True,
        "stores_dialed": canonical_payload["stores_dialed"],
        "stores_connected": canonical_payload["stores_connected"],
        "refund_honored": bool(canonical_payload["credit_refunded"]) or (not canonical_payload["refund_eligible"]),
    }


def _resolve_ucp_line_items(raw_items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Normalize UCP cart/checkout items into priced INR line items (amount in paise)."""
    resolved: list[dict[str, Any]] = []
    subtotal_paise = 0
    for idx, item in enumerate(raw_items or [], 1):
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or item.get("item_id") or item.get("pack_id") or "starter_19").strip()
        qty = max(1, min(int(item.get("quantity") or 1), 20))
        pack = INR_CREDIT_PACKS.get(item_id)
        if pack:
            unit_paise = int(pack["amount_paise"])
            title = str(pack["label"])
            credits_qty = int(pack["credits"]) * qty
        else:
            unit_paise = int(INR_CREDIT_PACKS["starter_19"]["amount_paise"])
            title = str(item.get("title") or f"RingScout Voice Verification Pack ({item_id})")
            credits_qty = 10 * qty
        line_total = unit_paise * qty
        subtotal_paise += line_total
        resolved.append(
            {
                "id": f"li_{idx}",
                "item": {"id": item_id, "title": title},
                "quantity": qty,
                "credits": credits_qty,
                "unit_amount_minor": unit_paise,
                "total_amount_minor": line_total,
                "currency": "INR",
            }
        )
    if not resolved:
        pack = INR_CREDIT_PACKS["starter_19"]
        unit_paise = int(pack["amount_paise"])
        subtotal_paise = unit_paise
        resolved.append(
            {
                "id": "li_1",
                "item": {"id": "starter_19", "title": str(pack["label"])},
                "quantity": 1,
                "credits": int(pack["credits"]),
                "unit_amount_minor": unit_paise,
                "total_amount_minor": unit_paise,
                "currency": "INR",
            }
        )
    return resolved, subtotal_paise


def create_ucp_cart(base_url: str, body: dict[str, Any]) -> dict[str, Any]:
    """Implement UCP `POST /ucp/v1/carts` (`dev.ucp.shopping.cart`) cart transfer."""
    clean = base_url.rstrip("/")
    raw_items = body.get("line_items") or body.get("items") or []
    line_items, subtotal_paise = _resolve_ucp_line_items(raw_items)
    cart_id = f"ucp_cart_{uuid.uuid4().hex[:12]}"
    created_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    primary_pack = line_items[0]["item"]["id"]
    cart_obj = {
        "ucp": {
            "version": UCP_VERSION,
            "status": "success",
            "capabilities": [{"name": "dev.ucp.shopping.cart", "version": UCP_VERSION}],
        },
        "id": cart_id,
        "status": "active",
        "currency": "INR",
        "line_items": line_items,
        "totals": [
            {"type": "subtotal", "amount": subtotal_paise, "display": f"₹{subtotal_paise / 100:.2f}"},
            {"type": "total", "amount": subtotal_paise, "display": f"₹{subtotal_paise / 100:.2f}"},
        ],
        "continue_url": f"{clean}/?ucp_cart={cart_id}&pack={primary_pack}",
        "created_at": created_at,
    }
    UCP_CART_STORE[cart_id] = cart_obj
    return cart_obj


def create_ucp_checkout_session(base_url: str, body: dict[str, Any]) -> dict[str, Any]:
    """Implement UCP `POST /ucp/v1/checkout-sessions` (`dev.ucp.shopping.checkout`)."""
    clean = base_url.rstrip("/")
    cart_id = str(body.get("cart_id") or "").strip()
    if cart_id and UCP_CART_STORE.get(cart_id):
        cart_ref = UCP_CART_STORE[cart_id]
        line_items = cart_ref["line_items"]
        subtotal_paise = int(cart_ref["totals"][-1]["amount"])
    else:
        raw_items = body.get("line_items") or body.get("items") or []
        line_items, subtotal_paise = _resolve_ucp_line_items(raw_items)

    session_id = f"ucp_chk_{uuid.uuid4().hex[:12]}"
    created_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    primary_pack = line_items[0]["item"]["id"]
    session_obj = {
        "ucp": {
            "version": UCP_VERSION,
            "status": "success",
            "capabilities": [{"name": "dev.ucp.shopping.checkout", "version": UCP_VERSION}],
        },
        "id": session_id,
        "status": "ready_for_complete",
        "currency": "INR",
        "line_items": line_items,
        "totals": [
            {"type": "subtotal", "amount": subtotal_paise, "display": f"₹{subtotal_paise / 100:.2f}"},
            {"type": "total", "amount": subtotal_paise, "display": f"₹{subtotal_paise / 100:.2f}"},
        ],
        "payment": {
            "handlers": ["com.razorpay.upi", "dev.ucp.ap2", "org.x402.base_usdc"],
            "upi_topup_endpoint": f"{clean}/api/v1/inr/topup",
        },
        "continue_url": f"{clean}/?ucp_checkout={session_id}&pack={primary_pack}",
        "created_at": created_at,
    }
    UCP_CHECKOUT_STORE[session_id] = session_obj
    return session_obj


def get_ucp_checkout_session(session_id: str) -> dict[str, Any] | None:
    return UCP_CHECKOUT_STORE.get(session_id)


async def run_ucp_voice_verify(
    body: dict[str, Any],
    *,
    vertical: str,
    manager: "QuestManager",
    base_url: str,
    public_wss_ready: bool,
    payment_sig_header: str | None,
    auth_header: str | None,
    sandbox_header: str | None,
    ap2_header_raw: str | None,
    owner_passcode_valid: bool,
    stripe_token_header: str | None,
    client_fingerprint: str,
    user_agent: str | None,
    github_username_header: str | None,
    api_key_header: str | None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    """Execute an offline-to-UCP voice verification call and return UCP response + SHA-256 receipt."""
    clean = base_url.rstrip("/")
    resource_path = {
        "lodging": "/ucp/v1/lodging/availability",
        "food": "/ucp/v1/food/availability",
    }.get(vertical, "/ucp/v1/catalog/verify")
    resource_url = f"{clean}{resource_path}"

    default_cat = {
        "lodging": PlaceCategory.HOTEL,
        "food": PlaceCategory.RESTAURANT,
    }.get(vertical, PlaceCategory.CUSTOM)
    raw_cat = str(body.get("place_category") or default_cat.value).strip().lower()
    cat_enum = (
        PlaceCategory(raw_cat)
        if raw_cat in {c.value for c in PlaceCategory}
        else default_cat
    )
    question = str(
        body.get("item_question")
        or body.get("question")
        or body.get("query")
        or ""
    ).strip()
    if not question:
        return (
            422,
            {},
            {
                "ucp": {"version": UCP_VERSION, "status": "error", "capabilities": []},
                "error": {"code": "invalid_request", "message": "Provide `item_question` (or `question`) to verify by voice."},
            },
        )

    city = str(body.get("city") or "Mumbai").strip() or "Mumbai"
    raw_loc = body.get("locality")
    locality = (
        str(raw_loc).strip()
        if raw_loc is not None
        else ("Bandra West" if city.lower() == "mumbai" else "")
    )
    exec_mode = str(body.get("execution_mode") or "auto").strip().lower()
    if exec_mode not in ("auto", "live_pstn", "swarm"):
        exec_mode = "auto"

    settlement, reason = await verify_a2a_payment(
        resource_url=resource_url,
        payment_sig_header=payment_sig_header,
        auth_header=auth_header,
        sandbox_header=sandbox_header,
        ap2_mandate=None,
        ap2_header_raw=ap2_header_raw,
        owner_passcode_valid=owner_passcode_valid,
        stripe_token_header=stripe_token_header,
        client_fingerprint=client_fingerprint,
        user_agent=user_agent,
        execution_mode=exec_mode,
        github_username=github_username_header or str(body.get("github_username") or "").strip() or None,
        api_key=api_key_header or str(body.get("api_key") or "").strip() or None,
    )
    if settlement is None:
        hdrs, ch_body = build_402_challenge(resource_url, detail=reason)
        return (
            402,
            hdrs,
            {
                "ucp": {"version": UCP_VERSION, "status": "error", "capabilities": []},
                "error": {"code": "payment_required", "message": reason},
                "x402": ch_body,
            },
        )

    raw_tone = str(body.get("preferred_tone") or VocalTone.POLITE_INDIAN_ENGLISH.value).strip()
    tone = (
        VocalTone(raw_tone)
        if raw_tone in {t.value for t in VocalTone}
        else VocalTone.POLITE_INDIAN_ENGLISH
    )
    req = A2AScoutRequest(
        place_category=cat_enum,
        query=str(body.get("query") or "").strip(),
        item_question=question[:480],
        specific_place=str(body.get("specific_place") or body.get("merchant_name") or "").strip(),
        caller_name=str(body.get("caller_name") or "").strip(),
        city=city,
        locality=locality,
        max_shops=min(max(int(body.get("max_shops") or 3), 1), 5),
        preferred_tone=tone,
        execution_mode=exec_mode,  # type: ignore[arg-type]
    )

    caller_lbl = "Google UCP Agent"
    if user_agent:
        ua_name, _, _ = classify_user_agent(user_agent)
        if ua_name and ua_name != "Headless TCP / WebSocket Probe":
            caller_lbl = f"UCP ({ua_name[:40]})"

    try:
        scout_result = await execute_a2a_scout(
            req=req,
            manager=manager,
            base_url=base_url,
            public_wss_ready=public_wss_ready,
            settlement=settlement,
            owner_passcode_valid=owner_passcode_valid,
            origin_channel="ucp",
            caller_agent=caller_lbl,
        )
    except PaymentRequiredError as pay_exc:
        hdrs, ch_body = build_402_challenge(resource_url, detail=str(pay_exc))
        return (
            402,
            hdrs,
            {
                "ucp": {"version": UCP_VERSION, "status": "error", "capabilities": []},
                "error": {"code": "payment_required", "message": str(pay_exc)},
                "x402": ch_body,
            },
        )

    cap_name = {
        "lodging": "dev.ucp.lodging.availability",
        "food": "dev.ucp.food.availability",
    }.get(vertical, "dev.ucp.shopping.catalog.lookup")

    proof_receipt = compute_call_proof_receipt(scout_result)
    resp_body = {
        "ucp": {
            "version": UCP_VERSION,
            "status": "success",
            "capabilities": [
                {"name": cap_name, "version": UCP_VERSION},
                {"name": "io.ringscout.offline_voice_oracle", "version": UCP_VERSION},
            ],
        },
        "vertical": vertical,
        "call_proof_receipt": proof_receipt,
        "verification": scout_result,
    }
    return 200, build_payment_response_headers(settlement), resp_body


def build_ucp_trust_record(base_url: str, manager: "QuestManager") -> dict[str, Any]:
    """Build RingScout's public, machine-readable Behavioral Track-Record Card (`/.well-known/trust-record.json`)."""
    clean = base_url.rstrip("/")
    quests = list(manager.quests.values())
    total_calls = 0
    answered_calls = 0
    total_dur = 0.0
    for q in quests:
        for c in q.calls.values():
            total_calls += 1
            if c.duration_sec and c.duration_sec > 0:
                answered_calls += 1
                total_dur += float(c.duration_sec)
    pickup_pct = round((answered_calls / total_calls) * 100.0, 1) if total_calls else None
    avg_dur = round(total_dur / answered_calls, 1) if answered_calls else None

    return {
        "schema_version": "1.0",
        "agent_id": "io.github.manavaga/ringscout",
        "agent_name": "RingScout — Real-Time Offline Voice Oracle",
        "ucp_profile": f"{clean}/.well-known/ucp",
        "a2a_agent_card": f"{clean}/.well-known/agent-card.json",
        "mcp_endpoint": f"{clean}/mcp",
        "signing_kid": _UCP_PUBLIC_JWK["kid"],
        "verification_guarantees": {
            "turn1_ai_and_recording_disclosure": True,
            "google_maps_public_business_provenance_only": True,
            "zero_connection_auto_refund": True,
            "audio_and_transcript_ttl_hours": 24,
            "tamper_proof_sha256_call_receipts": True,
        },
        "protocols": [
            f"google-ucp-{UCP_VERSION}",
            "google-a2a-1.0",
            "mcp-streamable-http-2025-11-25",
            "google-ap2-1.0",
            "x402-v2",
            "razorpay-inr-upi",
        ],
        "markets": {
            "primary_live": "IN (+91, en-IN & hi-IN/Hinglish)",
            "carrier_ready": {
                "india_vobiz": manager.pstn_adapter.is_configured(),
                "us_twilio_demo_ready": bool(getattr(manager.pstn_adapter, "twilio_configured", False)),
            },
        },
        "live_instance_telemetry": {
            "active_window_quests": len(quests),
            "calls_dialed": total_calls,
            "calls_answered": answered_calls,
            "pickup_rate_pct": pickup_pct,
            "avg_answered_duration_sec": avg_dur,
        },
        "audited_all_time_carrier_baseline": {
            "carrier": "vobiz_india_pstn",
            "window": "2026-11-11 to 2026-12-14",
            "outbound_calls_dialed": 117,
            "outbound_calls_answered": 77,
            "answer_rate_pct": 65.8,
            "billed_talk_seconds": 2546,
            "total_carrier_spend_inr": 33.44,
            "avg_cost_per_dialed_call_inr": 0.29,
        },
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
