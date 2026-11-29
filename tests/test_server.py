"""Transport test: does the MCP surface behave over real HTTP?

Covers `initialize`, `server/discover`, `tools/list`, a successful `tools/call`,
a tool-level failure returned as `isError` (not a transport error), an unknown
method, and the bearer-token gate.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app

AUTH = {"Authorization": "Bearer dev-token"}


def _rpc(client: TestClient, method: str, params: dict | None = None, request_id: int = 1):
    body = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=AUTH).json()


def test_health_and_index(env):
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["status"] == "ok"
        assert health["currency"] == "INR"
        assert health["provider"] == "simulator"
        assert health["tools"] >= 20
        assert health["ledger_ok"] is True
        assert health["approval_required"] is True
        assert "2026-07-28" in health["protocol_versions"]
        assert client.get("/").json()["mcp_endpoint"] == "/mcp"


def test_initialize_negotiates_legacy_version(env):
    with TestClient(app) as client:
        init = _rpc(client, "initialize", {"protocolVersion": "2024-11-05"})
        assert init["result"]["protocolVersion"] == "2024-11-05"
        assert init["result"]["serverInfo"]["name"] == "voice-trip-planner"
        assert init["result"]["capabilities"]["tools"]["listChanged"] is False

        latest = _rpc(client, "initialize", {"protocolVersion": "2025-11-25"}, request_id=2)
        assert latest["result"]["protocolVersion"] == "2025-11-25"

        unknown = _rpc(client, "initialize", {"protocolVersion": "1999-01-01"}, request_id=3)
        assert unknown["result"]["protocolVersion"] == "2025-11-25"


def test_server_discover(env):
    with TestClient(app) as client:
        found = _rpc(client, "server/discover")
        result = found["result"]
        assert "2026-07-28" in result["supportedVersions"]
        assert result["capabilities"]["tools"] == {"listChanged": False}
        assert result["serverInfo"]["name"] == "voice-trip-planner"


def test_tools_list_has_approval_and_export_tools(env):
    with TestClient(app) as client:
        listed = _rpc(client, "tools/list", request_id=2)
        tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
        for required in (
            "create_trip",
            "search_flights",
            "hold_flight",
            "confirm_flight",
            "change_hotel",
            "request_approval",
            "settle_refund",
            "get_ledger",
            "issue_certificate",
            "export_certificate",
        ):
            assert required in tools
        assert "send_certificate" not in tools
        assert "approval_token" in tools["confirm_flight"]["inputSchema"]["properties"]
        assert "approval_token" in tools["confirm_flight"]["inputSchema"]["required"]


def test_tools_call_success_and_tool_error(env):
    with TestClient(app) as client:
        created = _rpc(
            client,
            "tools/call",
            {
                "name": "create_trip",
                "arguments": {
                    "user_id": "traveler",
                    "origin": "Delhi",
                    "destination": "Mumbai",
                    "start_date": "2026-05-01",
                    "end_date": "2026-05-04",
                    "budget_rupees": "40000",
                },
            },
        )
        assert created["result"]["isError"] is False
        trip_id = created["result"]["structuredContent"]["trip_id"]
        assert created["result"]["structuredContent"]["money"]["remaining_budget_paise"] == 4_000_000

        failed = _rpc(
            client,
            "tools/call",
            {"name": "hold_flight", "arguments": {"trip_id": trip_id, "quote_id": "qte_does_not_exist"}},
            request_id=4,
        )
        assert failed["result"]["isError"] is True
        assert failed["result"]["structuredContent"]["code"] == "NotFound"
        assert "text" in failed["result"]["content"][0]


def test_unknown_method_is_a_protocol_error(env):
    with TestClient(app) as client:
        response = _rpc(client, "does/not/exist", request_id=7)
        assert response["error"]["code"] == -32601
        assert response["id"] == 7


def test_missing_token_is_rejected(env):
    with TestClient(app) as client:
        response = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == -32001

        bad = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": "Bearer nope"},
        )
        assert bad.status_code == 401
