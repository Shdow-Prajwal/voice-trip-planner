"""Tests verifying SEED Hackathon public MCP rules & external AI ergonomics.

Covers:
- `TRIP_PUBLIC_MCP=1`: zero auth, zero token, CORS preflight, GET/POST/DELETE /mcp
- External browser origins (`claude.ai`, MCP Inspector) allowed in public mode
- Stateless discovery searches (`search_flights`/`hotels`/`activities` without `trip_id`)
- Flexible `create_trip` defaults (omitted `end_date`/`budget`/`user_id` or custom `"Asha"`)
- `reset_demo_data` works only with `TRIP_ALLOW_DEMO_RESET=1`, never by default
- Full Sub-Theme 01 workflow driven by the official `mcp` SDK over HTTP with no token
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app import config
from app.main import app

ROOT = Path(__file__).resolve().parent.parent


def _rpc(client: TestClient, method: str, params: dict | None = None, headers: dict | None = None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers or {})


def test_public_mcp_mode_has_no_auth_no_origin_block_and_cors(env, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["auth_required"] is False
        assert health["public_mcp"] is True

        # Browser MCP Inspector CORS preflight
        pre = client.options(
            "/mcp",
            headers={
                "Origin": "https://inspector.modelcontextprotocol.io",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type, mcp-protocol-version",
            },
        )
        assert pre.status_code == 204
        assert pre.headers["access-control-allow-origin"] == "*"
        assert "Mcp-Session-Id" in pre.headers["access-control-expose-headers"]

        # Initialize without any Bearer token from an external origin
        init = _rpc(
            client,
            "initialize",
            {"protocolVersion": "2025-11-25"},
            headers={"Origin": "https://claude.ai"},
        )
        assert init.status_code == 200
        assert init.headers["access-control-allow-origin"] == "*"
        assert init.headers.get("mcp-session-id")

        # GET and DELETE /mcp for Streamable HTTP clients
        get_info = client.get("/mcp")
        assert get_info.status_code == 200
        assert "supportedVersions" in get_info.json()

        get_sse = client.get("/mcp?once=1", headers={"Accept": "text/event-stream"})
        assert get_sse.status_code == 200
        assert ": connected" in get_sse.text

        assert client.delete("/mcp").status_code == 200


def test_stateless_search_flexible_create_trip_and_reset_demo_data(env, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    monkeypatch.setattr(config, "ALLOW_DEMO_RESET", True)
    with TestClient(app) as client:
        # 1. Stateless discovery searches without trip_id
        flights = _rpc(
            client,
            "tools/call",
            {
                "name": "search_flights",
                "arguments": {"origin": "Mumbai", "destination": "Goa", "depart_date": "2026-12-20"},
            },
        ).json()["result"]
        assert flights["isError"] is False
        assert flights["structuredContent"]["trip_id"] is None
        assert flights["structuredContent"]["count"] >= 2

        hotels = _rpc(
            client,
            "tools/call",
            {"name": "search_hotels", "arguments": {"city": "Goa"}},
        ).json()["result"]
        assert hotels["isError"] is False
        assert hotels["structuredContent"]["count"] >= 3

        acts = _rpc(
            client,
            "tools/call",
            {"name": "search_activities", "arguments": {"city": "Goa"}},
        ).json()["result"]
        assert acts["isError"] is False
        assert acts["structuredContent"]["count"] >= 3

        # 2. create_trip for "Asha" without end_date or budget (zero permission error)
        created = _rpc(
            client,
            "tools/call",
            {
                "name": "create_trip",
                "arguments": {
                    "user_id": "Asha",
                    "origin": "Mumbai",
                    "destination": "Goa",
                    "start_date": "2026-12-20",
                },
            },
        ).json()["result"]
        assert created["isError"] is False
        trip_id = created["structuredContent"]["trip_id"]
        assert created["structuredContent"]["budget_defaulted"] is True

        # /money is never anonymous: it names the caller so the answer can be
        # scoped to that caller's own trip instead of exposing everyone's.
        assert client.get(f"/money/{trip_id}").status_code == 401
        own = client.get(f"/money/{trip_id}", headers={"x-principal": "Asha"})
        assert own.status_code == 200
        stranger = client.get(f"/money/{trip_id}", headers={"x-principal": "Bob"})
        assert stranger.status_code == 403

        # 3. reset_demo_data clears state cleanly in public mode
        reset = _rpc(
            client,
            "tools/call",
            {"name": "reset_demo_data", "arguments": {}},
        ).json()["result"]
        assert reset["isError"] is False
        assert reset["structuredContent"]["ok"] is True

        missing = _rpc(
            client,
            "tools/call",
            {"name": "get_trip", "arguments": {"trip_id": trip_id}},
        ).json()["result"]
        assert missing["isError"] is True
        assert missing["structuredContent"]["code"] == "NotFound"


def test_reset_demo_data_is_blocked_when_auth_is_enabled(env):
    with TestClient(app) as client:
        denied = _rpc(
            client,
            "tools/call",
            {"name": "reset_demo_data", "arguments": {}},
            headers={"Authorization": "Bearer dev-token"},
        ).json()["result"]
        assert denied["isError"] is True
        assert denied["structuredContent"]["code"] == "Unauthorized"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait(base: str, timeout: float = 40.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(f"{base}/health", timeout=1.0).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"{base} never became healthy")


async def _run_full_seed_workflow(url: str) -> dict:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with streamable_http_client(url) as streams:
        read, write = (streams[0], streams[1]) if isinstance(streams, tuple) else (streams.read, streams.write)
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            tool_names = {t.name for t in listed.tools}

            def data(res):
                return getattr(res, "structuredContent", None) or getattr(res, "structured_content", None)

            # Stateless search first
            pre = data(await session.call_tool("search_flights", {"origin": "Mumbai", "destination": "Goa"}))
            # Create trip for Asha
            trip = data(
                await session.call_tool(
                    "create_trip",
                    {
                        "user_id": "Asha",
                        "origin": "Mumbai",
                        "destination": "Goa",
                        "start_date": "2026-12-20",
                        "end_date": "2026-12-23",
                        "budget_rupees": "30000",
                    },
                )
            )
            tid = trip["trip_id"]
            flights = data(await session.call_tool("search_flights", {"trip_id": tid}))
            cheapest = min(flights["ranked"], key=lambda i: i["price_paise"])
            held = data(await session.call_tool("hold_flight", {"trip_id": tid, "quote_id": cheapest["quote_id"]}))
            apr = data(
                await session.call_tool(
                    "request_approval",
                    {"trip_id": tid, "action": "confirm_flight", "target_id": held["booking_id"]},
                )
            )
            confirmed = data(
                await session.call_tool(
                    "confirm_flight",
                    {"trip_id": tid, "booking_id": held["booking_id"], "approval_token": apr["approval_token"]},
                )
            )
            ledger_res = data(await session.call_tool("get_ledger", {"trip_id": tid}))
            reset_res = data(await session.call_tool("reset_demo_data", {}))
            return {
                "has_reset": "reset_demo_data" in tool_names,
                "pre_count": pre["count"],
                "next_step_hint": held.get("next_step", ""),
                "confirmed_status": confirmed["status"],
                "ledger_ok": ledger_res["verification"]["ok"],
                "reset_ok": reset_res["ok"],
            }


def test_official_mcp_sdk_public_mode_full_workflow(env):
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    proc_env = {
        **os.environ,
        "TRIP_DB": str(env / "pub.db"),
        "TRIP_DATA_DIR": str(env / "data"),
        "TRIP_KEYS_DIR": str(env / "keys"),
        "TRIP_PUBLIC_MCP": "1",
        "TRIP_ALLOW_DEMO_RESET": "1",
        "PYTHONPATH": str(ROOT),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT),
        env=proc_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait(base)
        out = asyncio.run(_run_full_seed_workflow(f"{base}/mcp"))
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()

    assert out["has_reset"] is True
    assert out["pre_count"] >= 2
    assert "request_approval" in out["next_step_hint"]
    assert out["confirmed_status"] == "confirmed"
    assert out["ledger_ok"] is True
    assert out["reset_ok"] is True


async def _run_2026_07_28_discover(url: str) -> dict:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with streamable_http_client(url) as streams:
        read, write = (streams[0], streams[1]) if isinstance(streams, tuple) else (streams.read, streams.write)
        async with ClientSession(read, write) as session:
            disc = await session.discover()
            ping_res = await session.send_ping()
            tools_res = await session.list_tools()
            prompts_res = await session.list_prompts()
            prompt_get = await session.get_prompt(
                "plan_screenless_trip",
                {"origin": "Delhi", "destination": "Goa", "budget_rupees": "30000"},
            )
            res_list = await session.list_resources()
            res_tpl = await session.list_resource_templates()
            read_res = await session.read_resource("trip://firewall/invariants")

            created = await session.call_tool(
                "create_trip",
                {
                    "user_id": "Judge",
                    "origin": "Delhi, India",
                    "destination": "Panjim",
                    "start_date": "12/29/2026",
                    "end_date": "01/02/2027",
                    "budget_rupees": "20000 INR",
                },
            )
            tid = (created.structured_content or {})["trip_id"]
            fl = await session.call_tool("search_flights", {"trip_id": tid})

            tight = await session.call_tool(
                "create_trip",
                {"user_id": "Judge", "origin": "Delhi", "destination": "Mumbai", "budget_rupees": "5000"},
            )
            tight_id = (tight.structured_content or {})["trip_id"]
            fl_tight = await session.call_tool("search_flights", {"trip_id": tight_id})
            q_tight = (fl_tight.structured_content or {})["ranked"][0]["quote_id"]
            err_res = await session.call_tool("hold_flight", {"trip_id": tight_id, "quote_id": q_tight})
            return {
                "supported_versions": list(disc.supported_versions),
                "ping_ok": ping_res is not None,
                "tool_count": len(tools_res.tools),
                "prompt_count": len(prompts_res.prompts),
                "prompt_messages": len(prompt_get.messages),
                "resource_count": len(res_list.resources),
                "resource_templates": list(res_tpl.resource_templates),
                "invariants_read": bool(read_res.contents),
                "created_err": created.is_error,
                "fl_err": fl.is_error,
                "overbudget_err": err_res.is_error,
                "overbudget_text": err_res.content[0].text,
            }


def test_mcp_2026_07_28_discover_and_pna_over_http(env):
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    proc_env = {
        **os.environ,
        "TRIP_DB": str(env / "discover.db"),
        "TRIP_DATA_DIR": str(env / "data"),
        "TRIP_KEYS_DIR": str(env / "keys"),
        "TRIP_PUBLIC_MCP": "1",
        "PYTHONPATH": str(ROOT),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT),
        env=proc_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait(base)
        out = asyncio.run(_run_2026_07_28_discover(f"{base}/mcp"))
        opt = httpx.options(
            f"{base}/mcp",
            headers={
                "Origin": "https://claude.ai",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        assert opt.status_code == 204
        assert opt.headers.get("access-control-allow-private-network") == "true"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    assert "2026-07-28" in out["supported_versions"]
    assert out["ping_ok"] is True
    assert out["tool_count"] == 33
    assert out["prompt_count"] >= 2 and out["prompt_messages"] >= 1
    assert out["resource_count"] >= 2 and out["resource_templates"] == []
    assert out["invariants_read"] is True
    assert out["created_err"] is False and out["fl_err"] is False
    assert out["overbudget_err"] is True
    assert "Hint:" in out["overbudget_text"] and "shortfall" in out["overbudget_text"]
