"""Edge security: bearer tokens, trip ownership, and Origin allow-listing."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import config
from app.main import app

TRAVELER = {"Authorization": "Bearer dev-token"}


def _rpc(client: TestClient, method: str, params: dict, headers: dict) -> dict:
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=headers,
    ).json()


def _create_trip(client: TestClient, headers: dict, user_id: str = "traveler") -> dict:
    return _rpc(
        client,
        "tools/call",
        {
            "name": "create_trip",
            "arguments": {
                "user_id": user_id,
                "origin": "Delhi",
                "destination": "Mumbai",
                "start_date": "2026-05-01",
                "end_date": "2026-05-04",
                "budget_rupees": "40000",
            },
        },
        headers,
    )


def test_a_traveler_cannot_read_another_travelers_trip(env, monkeypatch):
    monkeypatch.setitem(config.API_TOKENS, "bob-token", "bob")
    with TestClient(app) as client:
        created = _create_trip(client, TRAVELER)["result"]["structuredContent"]
        trip_id = created["trip_id"]

        stolen = _rpc(
            client,
            "tools/call",
            {"name": "get_trip", "arguments": {"trip_id": trip_id}},
            {"Authorization": "Bearer bob-token"},
        )
        assert stolen["result"]["isError"] is True
        assert stolen["result"]["structuredContent"]["code"] == "Unauthorized"

        own = _rpc(
            client,
            "tools/call",
            {"name": "get_trip", "arguments": {"trip_id": trip_id}},
            TRAVELER,
        )
        assert own["result"]["isError"] is False


def test_a_traveler_cannot_create_a_trip_for_someone_else(env):
    with TestClient(app) as client:
        response = _create_trip(client, TRAVELER, user_id="bob")
        assert response["result"]["isError"] is True
        assert response["result"]["structuredContent"]["code"] == "Unauthorized"


def test_browser_origins_are_checked(env):
    with TestClient(app) as client:
        blocked = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={**TRAVELER, "Origin": "https://evil.example"},
        )
        assert blocked.status_code == 403

        allowed = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={**TRAVELER, "Origin": "http://localhost:8000"},
        )
        assert allowed.status_code == 200


def test_money_endpoint_is_owner_scoped(env, monkeypatch):
    monkeypatch.setitem(config.API_TOKENS, "bob-token", "bob")
    with TestClient(app) as client:
        trip_id = _create_trip(client, TRAVELER)["result"]["structuredContent"]["trip_id"]
        assert client.get(f"/money/{trip_id}", headers=TRAVELER).status_code == 200
        assert (
            client.get(f"/money/{trip_id}", headers={"Authorization": "Bearer bob-token"}).status_code
            == 403
        )


def test_health_stays_public(env):
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
