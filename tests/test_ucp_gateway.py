"""Unit & integration tests for RingScout Universal Commerce Protocol (UCP) endpoints & Trust Record."""

from __future__ import annotations

from fastapi.testclient import TestClient

from ringscout.request_tracker import classify_endpoint_category, normalize_endpoint_path
from ringscout.server import create_app


def test_ucp_discovery_profiles_and_schema_compliance() -> None:
    app = create_app()
    with TestClient(app) as client:
        # 1. Primary /.well-known/ucp discovery profile
        r = client.get("/.well-known/ucp")
        assert r.status_code == 200
        data = r.json()
        assert "ucp" in data
        ucp = data["ucp"]
        assert ucp["version"] == "2026-08-25"
        assert "2026-04-08" in ucp["supported_versions"]

        # Required business_schema keys: services + payment_handlers + capabilities
        services = ucp["services"]
        for svc in ("dev.ucp.shopping", "dev.ucp.lodging", "dev.ucp.food"):
            assert svc in services
            transports = {entry["transport"] for entry in services[svc]}
            assert transports == {"rest", "mcp", "a2a"}

        caps = ucp["capabilities"]
        assert "dev.ucp.shopping.catalog.lookup" in caps
        assert "dev.ucp.shopping.cart" in caps
        assert "dev.ucp.shopping.checkout" in caps
        assert "dev.ucp.lodging.availability" in caps
        assert "dev.ucp.food.availability" in caps
        assert caps["io.ringscout.offline_voice_oracle"][0]["extends"] == "dev.ucp.shopping.catalog.lookup"

        handlers = ucp["payment_handlers"]
        assert "com.razorpay.upi" in handlers
        assert "dev.ucp.ap2" in handlers
        assert "org.x402.base_usdc" in handlers

        # JWK signing key present & valid EC P-256
        assert len(data["signing_keys"]) == 1
        jwk = data["signing_keys"][0]
        assert jwk["kty"] == "EC"
        assert jwk["crv"] == "P-256"
        assert jwk["alg"] == "ES256"
        assert jwk["use"] == "sig"

        # 2. 2026-04-08 versioned compat profile
        r_compat = client.get("/.well-known/ucp/2026-04-08")
        assert r_compat.status_code == 200
        assert r_compat.json()["ucp"]["version"] == "2026-04-08"

        # 3. OpenAPI 3.1 schema for UCP REST transport
        r_oa = client.get("/ucp/v1/openapi.json")
        assert r_oa.status_code == 200
        oa = r_oa.json()
        assert oa["openapi"] == "3.1.0"
        assert "/ucp/v1/catalog/verify" in oa["paths"]
        assert "/ucp/v1/lodging/availability" in oa["paths"]
        assert "/ucp/v1/food/availability" in oa["paths"]
        assert "/ucp/v1/carts" in oa["paths"]
        assert "/ucp/v1/checkout-sessions" in oa["paths"]

        # 4. Agent Card cross-links UCP & Trust Record
        card = client.get("/.well-known/agent-card.json").json()
        assert card["endpoints"]["ucp_profile"].endswith("/.well-known/ucp")
        assert card["endpoints"]["trust_record"].endswith("/.well-known/trust-record.json")
        assert "google-ucp-2026" in card["protocols"]


def test_ucp_cart_and_checkout_session_lifecycle() -> None:
    app = create_app()
    with TestClient(app) as client:
        # 1. Create UCP cart (dev.ucp.shopping.cart)
        cart_resp = client.post(
            "/ucp/v1/carts",
            json={"items": [{"id": "pro_49", "quantity": 2}]},
        )
        assert cart_resp.status_code == 200
        cart = cart_resp.json()
        assert cart["ucp"]["status"] == "success"
        assert cart["id"].startswith("ucp_cart_")
        assert cart["currency"] == "INR"
        assert cart["totals"][-1]["amount"] == 9800  # 2 x ₹49
        assert "ucp_cart=" in cart["continue_url"]

        # 2. Create UCP Checkout Session from that cart
        chk_resp = client.post(
            "/ucp/v1/checkout-sessions",
            json={"cart_id": cart["id"]},
        )
        assert chk_resp.status_code == 200
        chk = chk_resp.json()
        assert chk["id"].startswith("ucp_chk_")
        assert chk["status"] == "ready_for_complete"
        assert chk["totals"][-1]["amount"] == 9800
        assert "com.razorpay.upi" in chk["payment"]["handlers"]

        # 3. Retrieve checkout session by ID
        get_resp = client.get(f"/ucp/v1/checkout-sessions/{chk['id']}")
        assert get_resp.status_code == 200
        assert get_resp.json()["id"] == chk["id"]

        # 4. Unknown session -> 404
        miss = client.get("/ucp/v1/checkout-sessions/ucp_chk_missing")
        assert miss.status_code == 404


def test_ucp_offline_voice_verify_proof_receipt_and_bot_guard(monkeypatch) -> None:
    import ringscout.a2a_gateway as a2a_gw
    from ringscout.models import (
        CallOutcome,
        CallStatus,
        DiscoverResponse,
        IndianShopTarget,
        InrQuote,
        PlaceCategory,
    )

    async def _fake_discover(req):  # type: ignore[no-untyped-def]
        return DiscoverResponse(
            query=req.query or "restaurants",
            place_category=PlaceCategory.RESTAURANT,
            city=req.city,
            locality=req.locality,
            source="test_stub",
            shops=[
                IndianShopTarget(
                    shop_id="shop_1",
                    name="CinCin - Bandra West",
                    phone_e164="+918828870034",
                    phone_display="+91 88288 70034",
                    address="Bandra West, Mumbai",
                    locality_badge="Bandra West",
                    open_status="Open now",
                    rating=4.6,
                    maps_uri="https://maps.google.com/?cid=1",
                )
            ],
        )

    async def _fake_run_quest(self, quest, stop_event, publish):  # type: ignore[no-untyped-def]
        for call in quest.calls.values():
            call.status = CallStatus.COMPLETED
            call.outcome = CallOutcome.CONNECTED_QUOTE
            call.duration_sec = 42.5
            call.quote = InrQuote(
                in_stock=True,
                availability_label="Table Available",
                eta_or_slot="Tonight at 8:30 PM",
            )
        quest.status = "completed"

    monkeypatch.setattr(a2a_gw, "discover_indian_shops", _fake_discover)
    from ringscout.carriers import HinglishSwarmAdapter
    monkeypatch.setattr(HinglishSwarmAdapter, "run_quest", _fake_run_quest)

    app = create_app()
    with TestClient(app) as client:
        # 1. Automated scanner calling UCP lodging availability without payment gets 402!
        bot_resp = client.post(
            "/ucp/v1/lodging/availability",
            headers={"User-Agent": "agent-index/0.1 (+http://116.203.34.237/)"},
            json={
                "item_question": "Room available tonight and direct tariff in INR?",
                "city": "Mumbai",
                "locality": "Bandra West",
            },
        )
        assert bot_resp.status_code == 402
        assert bot_resp.json()["ucp"]["status"] == "error"

        # 2. Missing item_question returns UCP 422 error
        bad_resp = client.post("/ucp/v1/catalog/verify", json={"city": "Mumbai"})
        assert bad_resp.status_code == 422
        assert bad_resp.json()["ucp"]["status"] == "error"

        # 3. Legitimate UCP Food availability check (sandbox swarm in pytest) succeeds with SHA-256 Call-Proof Receipt!
        ok_resp = client.post(
            "/ucp/v1/food/availability",
            headers={"User-Agent": "Google-UCP-Agent/1.0"},
            json={
                "item_question": "Table for 4 tonight at 8:30 PM?",
                "city": "Mumbai",
                "locality": "Bandra West",
                "max_shops": 2,
                "execution_mode": "swarm",
            },
        )
        assert ok_resp.status_code == 200
        payload = ok_resp.json()
        assert payload["ucp"]["status"] == "success"
        assert payload["vertical"] == "food"
        receipt = payload["call_proof_receipt"]
        assert receipt["hash_algorithm"] == "sha256"
        assert len(receipt["call_proof_sha256"]) == 64
        assert receipt["zero_pii"] is True
        assert receipt["signing_kid"].startswith("ringscout-es256-")

        # 4. Public /.well-known/trust-record.json reflects audited baseline + live instance
        tr_resp = client.get("/.well-known/trust-record.json")
        assert tr_resp.status_code == 200
        tr = tr_resp.json()
        assert tr["agent_id"] == "io.github.manavaga/ringscout"
        assert tr["audited_all_time_carrier_baseline"]["outbound_calls_dialed"] == 117
        assert tr["verification_guarantees"]["tamper_proof_sha256_call_receipts"] is True

        # 5. Request tracker categorizes UCP endpoints cleanly
        assert classify_endpoint_category("/.well-known/ucp") == "ucp_commerce"
        assert classify_endpoint_category("/ucp/v1/food/availability") == "ucp_commerce"
        assert normalize_endpoint_path("/ucp/v1/checkout-sessions/ucp_chk_123456") == "/ucp/v1/checkout-sessions/{session_id}"
