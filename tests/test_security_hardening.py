"""Regressions for the edge-security audit findings.

Each test attacks the root cause rather than one literal payload: forgeable
browser headers, anonymous session inheritance, unauthenticated judge state,
unbounded request bodies, spoken-PIN brute force, and public demo wipes.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import certificate, config, tools
from app.errors import NotApproved
from app.main import app

AUTH = {"Authorization": "Bearer dev-token"}
BOB = {"Authorization": "Bearer bob-token"}


def _rpc(client: TestClient, name: str, arguments: dict, headers: dict | None = None):
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers=headers or AUTH,
    ).json()["result"]


def _pin_trip() -> tuple[str, str]:
    trip_id = tools.call_tool(
        "create_trip",
        {
            "user_id": "traveler",
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": "40000",
            "preferences": {"voice_pin": "4821"},
        },
    )["trip_id"]
    flights = tools.call_tool("search_flights", {"trip_id": trip_id})
    dg101 = next(f for f in flights["ranked"] if f["item_id"] == "DG101")
    held = tools.call_tool("hold_flight", {"trip_id": trip_id, "quote_id": dg101["quote_id"]})
    return trip_id, held["booking_id"]


def test_forged_browser_headers_cannot_waive_voice_auth(env):
    with TestClient(app) as client:
        forged = {
            "Origin": "http://127.0.0.1:8000",
            "Host": "127.0.0.1:8000",
            "Sec-Fetch-Site": "same-origin",
        }
        assert client.post("/voice/session", headers=forged).status_code == 401
        assert client.post("/voice/turn", json={"session_id": "vs_x", "text": "hi"}, headers=forged).status_code == 401


def test_ui_cookie_is_signed_and_cannot_be_forged(env):
    with TestClient(app) as client:
        assert client.get("/voice?token=dev-token").status_code == 200
        assert client.post("/voice/session").status_code == 200
        client.cookies.clear()
        client.cookies.set(config.UI_COOKIE_NAME, "eyJwIjoidHJhdmVsZXIifQ.deadbeef")
        assert client.post("/voice/session").status_code == 401


def test_voice_session_is_bound_to_its_principal(env, monkeypatch):
    monkeypatch.setitem(config.API_TOKENS, "bob-token", "bob")
    with TestClient(app) as client:
        created = client.post("/voice/session", headers=AUTH)
        assert created.status_code == 200
        sid = created.json()["session_id"]
        stolen = client.post("/voice/turn", json={"session_id": sid, "text": "hello"}, headers=BOB)
        assert stolen.status_code == 404
        own = client.post("/voice/turn", json={"session_id": sid, "text": "hello"}, headers=AUTH)
        assert own.status_code == 200
        assert client.delete(f"/voice/session/{sid}", headers=BOB).status_code == 404


def test_xray_state_requires_authentication_but_page_token_mints_access(env):
    with TestClient(app) as client:
        assert client.get("/xray/state").status_code == 401
        assert client.get("/xray/stream?once=1").status_code == 401
        assert client.get("/xray?token=dev-token").status_code == 200
        assert client.get("/xray/state").status_code == 200


def test_oversized_request_body_is_rejected_before_processing(env):
    with TestClient(app) as client:
        body = b"{" + b" " * (config.MAX_BODY_BYTES + 1) + b"}"
        response = client.post("/mcp", content=body, headers=AUTH)
        assert response.status_code == 413
        assert response.json()["limit_bytes"] == config.MAX_BODY_BYTES

        # A chunked body has no Content-Length; the receive wrapper must still cap it.
        def chunks():
            yield b"{"
            yield b" " * (config.MAX_BODY_BYTES + 1)
            yield b"}"

        streamed = client.post("/mcp", content=chunks(), headers=AUTH)
        assert streamed.status_code == 413


def test_repeated_wrong_voice_pins_lock_the_trip(env):
    trip_id, booking_id = _pin_trip()
    apr = tools.call_tool(
        "request_approval",
        {"trip_id": trip_id, "action": "confirm_flight", "target_id": booking_id},
    )
    for _ in range(config.APPROVAL_MAX_FAILURES):
        with pytest.raises(NotApproved):
            tools.call_tool(
                "confirm_flight",
                {
                    "trip_id": trip_id,
                    "booking_id": booking_id,
                    "approval_token": apr["approval_token"],
                    "voice_pin": "9999",
                },
            )
    with pytest.raises(NotApproved) as locked:
        tools.call_tool(
            "confirm_flight",
            {
                "trip_id": trip_id,
                "booking_id": booking_id,
                "approval_token": apr["approval_token"],
                "voice_pin": "4821",
            },
        )
    assert locked.value.details.get("retry_after_seconds")


def test_certificate_private_key_is_encrypted_when_a_passphrase_is_set(env, monkeypatch):
    monkeypatch.setattr(config, "KEY_PASSPHRASE", "correct horse battery staple")
    trip_id = tools.call_tool(
        "create_trip",
        {
            "user_id": "traveler",
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": "40000",
        },
    )["trip_id"]
    cert = tools.call_tool("issue_certificate", {"trip_id": trip_id})
    private_pem = (env / "keys" / "private_key.pem").read_bytes()
    assert b"ENCRYPTED" in private_pem
    assert certificate.verify(
        cert["payload"], cert["signature_b64"], cert["public_key_pem"]
    )["valid"] is True


def test_public_mode_cannot_wipe_data_without_explicit_opt_in(env, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    monkeypatch.setattr(config, "ALLOW_DEMO_RESET", False)
    with TestClient(app) as client:
        result = _rpc(client, "reset_demo_data", {}, headers={})
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "Unauthorized"
