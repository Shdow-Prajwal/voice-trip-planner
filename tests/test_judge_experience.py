"""Comprehensive judge-readiness, bug-regression, and public MCP stress tests."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from agent.llm_brain import sanitize_schema_for_gemini
from app import config, db, inventory, tools
from app.errors import InvalidInput, NotFound, OverBudget
from app.main import app

ROOT = Path(__file__).resolve().parent.parent
AUTH = {"Authorization": "Bearer dev-token"}


def _rpc(client: TestClient, method: str, params: dict | None = None, headers: dict | None = None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers or {})


def test_json_float_budget_aliases_cities_and_flexible_dates(env, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MCP", True)

    # JSON float budgets, natural aliases, expanded city names, and airport code patterns.
    trip = tools.call_tool(
        "create_trip",
        {
            "traveler_name": "Asha",
            "from_city": "Mumbai (BOM)",
            "to_city": "Puducherry",
            "start_date": "20-12-2026",
            "end_date": "December 23, 2026",
            "budget_rupees": 45000.5,
        },
    )
    assert trip["user_id"] == "Asha"
    assert trip["origin"] == "BOM"
    assert trip["destination"] == "PNY"
    assert trip["start_date"] == "2026-12-20"
    assert trip["end_date"] == "2026-12-23"
    assert trip["budget_paise"] == 4_500_050

    with pytest.raises(InvalidInput):
        tools.call_tool(
            "create_trip",
            {"origin": "Delhi", "destination": "Goa", "budget_rupees": float("nan")},
        )

    # Stateless search parameter aliases & expanded international/domestic hubs.
    f = tools.call_tool(
        "search_flights",
        {"from_city": "Jodhpur", "to_city": "Bali", "date": "2026/12/20"},
    )
    assert f["count"] == 4
    assert f["query"]["origin"] == "Jodhpur"
    assert f["query"]["destination"] == "Bali"
    assert inventory.item_exists("flight", f["ranked"][0]["item_id"]) is True

    h = tools.call_tool(
        "search_hotels",
        {"destination": "New Delhi Airport", "check_in": "20 Dec 2026", "check_out": "23 Dec 2026"},
    )
    assert h["count"] == 3
    assert inventory.item_exists("hotel", h["ranked"][0]["item_id"]) is True

    # Alias traveler_name must not bypass ownership under authenticated HTTP.
    monkeypatch.setattr(config, "PUBLIC_MCP", False)
    with TestClient(app) as client:
        denied = _rpc(
            client,
            "tools/call",
            {
                "name": "create_trip",
                "arguments": {
                    "traveler_name": "bob",
                    "origin": "Delhi",
                    "destination": "Mumbai",
                },
            },
            headers=AUTH,
        ).json()["result"]
        assert denied["isError"] is True
        assert denied["structuredContent"]["code"] == "Unauthorized"


def test_wrong_id_hints_and_all_tool_schemas_gemini_compatible(env):
    trip = tools.call_tool(
        "create_trip",
        {
            "user_id": "anna",
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": "40000",
        },
    )
    tid = trip["trip_id"]
    flights = tools.call_tool("search_flights", {"trip_id": tid})
    qte = flights["ranked"][0]["quote_id"]
    held = tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": qte})
    bkg = held["booking_id"]

    # Passing item_id to hold_flight gives a clear quote_id hint.
    with pytest.raises(NotFound) as exc_item:
        tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": "DG101"})
    assert "qte_" in (exc_item.value.hint or "")

    # Passing booking_id to hold_flight / request_approval(change_flight) gives clear quote_id hint.
    with pytest.raises(NotFound) as exc_bkg:
        tools.call_tool("request_approval", {"trip_id": tid, "action": "change_flight", "target_id": bkg})
    assert "quote_id" in (exc_bkg.value.hint or "")

    # Passing quote_id to request_approval(confirm_flight) gives clear booking_id hint.
    with pytest.raises(NotFound) as exc_qte:
        tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_flight", "target_id": qte})
    assert "booking_id" in (exc_qte.value.hint or "")

    # Every registered MCP tool schema sanitizes cleanly for Gemini REST tool calling.
    listed = tools.list_tools()
    assert len(listed) >= 27
    for spec in listed:
        cleaned = sanitize_schema_for_gemini(spec["inputSchema"])
        assert "additionalProperties" not in json.dumps(cleaned)


def test_recommend_trip_packages_stateless_tight_and_full_bookable(env):
    # 1. Stateless multi-package solver
    stateless = tools.call_tool(
        "recommend_trip_packages",
        {
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": 32000,
            "preferences": {"flight_preference": "morning"},
        },
    )
    assert len(stateless["packages"]) >= 2
    labels = [p["label"] for p in stateless["packages"]]
    assert "Best Balanced" in labels
    for pkg in stateless["packages"]:
        assert pkg["total_paise"] <= 3_200_000

    # 2. Overly tight budget computes minimum needed + shortfall without crashing
    tight = tools.call_tool(
        "recommend_trip_packages",
        {
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": 5000,
        },
    )
    assert tight["feasible_count"] == 0
    assert tight["packages"] == []
    assert tight["shortfall_paise"] > 0
    assert tight["minimum_flight_hotel_paise"] == 2_500_000  # Rs 11,500 SG202 + Rs 13,500 OceanView

    # 3. Quoted trip-scoped package books end-to-end cleanly
    trip = tools.call_tool(
        "create_trip",
        {
            "user_id": "anna",
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": 35000,
            "preferences": {"flight_preference": "cheapest"},
        },
    )
    tid = trip["trip_id"]
    solved = tools.call_tool("recommend_trip_packages", {"trip_id": tid})
    pkg = solved["packages"][0]
    qids = pkg["quote_ids"]

    f_hold = tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": qids["flight_quote_id"]})
    f_apr = tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_flight", "target_id": f_hold["booking_id"]})
    tools.call_tool("confirm_flight", {"trip_id": tid, "booking_id": f_hold["booking_id"], "approval_token": f_apr["approval_token"]})

    h_hold = tools.call_tool("hold_hotel", {"trip_id": tid, "quote_id": qids["hotel_quote_id"]})
    h_apr = tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_hotel", "target_id": h_hold["booking_id"]})
    tools.call_tool("confirm_hotel", {"trip_id": tid, "booking_id": h_hold["booking_id"], "approval_token": h_apr["approval_token"]})

    if "activity_quote_id" in qids:
        a_apr = tools.call_tool("request_approval", {"trip_id": tid, "action": "book_activity", "target_id": qids["activity_quote_id"]})
        tools.call_tool("book_activity", {"trip_id": tid, "quote_id": qids["activity_quote_id"], "approval_token": a_apr["approval_token"]})

    money = tools.call_tool("get_budget", {"trip_id": tid})["money"]
    assert money["committed_paise"] == pkg["total_paise"]
    assert money["reconciles"] is True
    with db.transaction() as conn:
        assert db.verify_ledger(conn, tid)["ok"] is True


def test_update_budget_and_preview_budget_impact(env):
    trip = tools.call_tool(
        "create_trip",
        {
            "user_id": "anna",
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": 20000,
        },
    )
    tid = trip["trip_id"]
    flights = tools.call_tool("search_flights", {"trip_id": tid})
    dg101 = next(i for i in flights["ranked"] if i["item_id"] == "DG101")

    # Dry-run hold: leaves quotes unconsumed and approvals/ledger untouched.
    dry_hold = tools.call_tool(
        "preview_budget_impact",
        {"trip_id": tid, "action": "hold_flight", "target_id": dg101["quote_id"]},
    )
    assert dry_hold["within_budget"] is True
    assert dry_hold["projected_available_paise"] == 800_000
    assert len(tools.call_tool("get_ledger", {"trip_id": tid})["entries"]) == 1

    held = tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": dg101["quote_id"]})
    apr = tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_flight", "target_id": held["booking_id"]})
    tools.call_tool("confirm_flight", {"trip_id": tid, "booking_id": held["booking_id"], "approval_token": apr["approval_token"]})

    hotels = tools.call_tool("search_hotels", {"trip_id": tid})
    sunshine = next(i for i in hotels["ranked"] if i["item_id"] == "Hotel Sunshine")
    dry_hotel = tools.call_tool(
        "preview_budget_impact",
        {"trip_id": tid, "action": "hold_hotel", "target_id": sunshine["quote_id"]},
    )
    assert dry_hotel["within_budget"] is False
    assert dry_hotel["shortfall_paise"] == 700_000

    # Cannot shrink budget below allocated ₹12,000.
    with pytest.raises(OverBudget):
        tools.call_tool("update_budget", {"trip_id": tid, "budget_rupees": 10000})

    # Raise budget by ₹20,000 -> hotel becomes affordable and ledger stays exact.
    raised = tools.call_tool("update_budget", {"trip_id": tid, "delta_rupees": 20000})
    assert raised["new_budget_paise"] == 4_000_000
    assert raised["money"]["remaining_budget_paise"] == 2_800_000
    assert raised["money"]["reconciles"] is True

    dry_hotel2 = tools.call_tool(
        "preview_budget_impact",
        {"trip_id": tid, "action": "hold_hotel", "target_id": sunshine["quote_id"]},
    )
    assert dry_hotel2["within_budget"] is True
    with db.transaction() as conn:
        assert db.verify_ledger(conn, tid)["ok"] is True


def test_disruption_flags_activity_collision_and_hash_chain_seals_certificate(env):
    trip = tools.call_tool(
        "create_trip",
        {
            "user_id": "anna",
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": 40000,
        },
    )
    tid = trip["trip_id"]
    flights = tools.call_tool("search_flights", {"trip_id": tid})
    xt303 = next(i for i in flights["ranked"] if i["item_id"] == "XT303")  # 07:00 -> 09:10
    fh = tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": xt303["quote_id"]})
    fapr = tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_flight", "target_id": fh["booking_id"]})
    tools.call_tool("confirm_flight", {"trip_id": tid, "booking_id": fh["booking_id"], "approval_token": fapr["approval_token"]})

    acts = tools.call_tool("search_activities", {"trip_id": tid, "date": "2026-05-01"})
    tour = next(i for i in acts["ranked"] if i["item_id"] == "Mumbai City Tour")  # 10:00
    aapr = tools.call_tool("request_approval", {"trip_id": tid, "action": "book_activity", "target_id": tour["quote_id"]})
    tools.call_tool("book_activity", {"trip_id": tid, "quote_id": tour["quote_id"], "approval_token": aapr["approval_token"]})

    # 120-minute delay pushes landing 09:10 -> 11:10, missing the 10:00 city tour!
    dis = tools.call_tool(
        "simulate_disruption",
        {"trip_id": tid, "kind": "flight", "delay_minutes": 120, "cancelled": False, "reason": "Fog delay"},
    )
    assert dis["disruption"]["collides_with_itinerary"] is True
    assert "Mumbai City Tour" in dis["disruption"]["colliding_activities"]
    assert "Mumbai City Tour" in dis["spoken"]

    ledger_data = tools.call_tool("get_ledger", {"trip_id": tid})
    entries = ledger_data["entries"]
    assert entries[0]["prev_hash"] == "GENESIS"
    for i in range(1, len(entries)):
        assert entries[i]["prev_hash"] == entries[i - 1]["chain_hash"]
    assert entries[-1]["chain_hash"] == ledger_data["verification"]["chain_head_sha256"]

    cert = tools.call_tool("issue_certificate", {"trip_id": tid})
    assert cert["payload"]["ledger"]["chain_head_sha256"] == entries[-1]["chain_hash"]
    assert tools.call_tool(
        "verify_certificate",
        {"payload": cert["payload"], "signature_b64": cert["signature_b64"]},
    )["valid"] is True


def test_mcp_prompts_resources_html_portal_and_pin_redaction(env, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    with TestClient(app) as client:
        # HTML browser portal on GET / vs JSON for API clients
        html_page = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
        assert html_page.status_code == 200
        assert "PUBLIC OPEN MCP" in html_page.text
        assert "/xray" in html_page.text

        json_index = client.get("/")
        assert json_index.status_code == 200
        assert json_index.json()["public_mcp"] is True
        assert json_index.json()["auth"] == "none (public MCP mode)"

        # Standard MCP prompts & resources discovery
        prompts = _rpc(client, "prompts/list").json()["result"]["prompts"]
        assert any(p["name"] == "plan_screenless_trip" for p in prompts)
        pget = _rpc(client, "prompts/get", {"name": "plan_screenless_trip", "arguments": {"origin": "Delhi", "destination": "Goa", "budget_rupees": "30000"}}).json()["result"]
        assert "Delhi" in pget["messages"][0]["content"]["text"]

        resources = _rpc(client, "resources/list").json()["result"]["resources"]
        uris = {r["uri"] for r in resources}
        assert {"trip://firewall/invariants", "trip://xray/snapshot"} <= uris
        read_inv = _rpc(client, "resources/read", {"uri": "trip://firewall/invariants"}).json()["result"]
        assert "integer paise" in read_inv["contents"][0]["text"]
        assert _rpc(client, "logging/setLevel", {"level": "info"}).json()["result"] == {}

        # Trigger PIN failure and confirm voice_pin is masked in both /xray and rejected_actions.jsonl
        trip = _rpc(client, "tools/call", {"name": "create_trip", "arguments": {"origin": "Delhi", "destination": "Mumbai", "preferences": {"voice_pin": "7391"}}}).json()["result"]["structuredContent"]
        tid = trip["trip_id"]
        fl = _rpc(client, "tools/call", {"name": "search_flights", "arguments": {"trip_id": tid}}).json()["result"]["structuredContent"]
        held = _rpc(client, "tools/call", {"name": "hold_flight", "arguments": {"trip_id": tid, "quote_id": fl["ranked"][0]["quote_id"]}}).json()["result"]["structuredContent"]
        apr = _rpc(client, "tools/call", {"name": "request_approval", "arguments": {"trip_id": tid, "action": "confirm_flight", "target_id": held["booking_id"]}}).json()["result"]["structuredContent"]
        bad_pin = _rpc(client, "tools/call", {"name": "confirm_flight", "arguments": {"trip_id": tid, "booking_id": held["booking_id"], "approval_token": apr["approval_token"], "voice_pin": "9999"}}).json()["result"]
        assert bad_pin["isError"] is True

        # The dashboard is scoped to a viewer, so acquire the viewer cookie first.
        assert client.get("/xray?token=dev-token").status_code == 200
        snap = client.get("/xray/state").json()
        assert len(snap["mcp_feed"]) >= 4
        raw_snap = json.dumps(snap)
        assert "9999" not in raw_snap
        assert "7391" not in raw_snap
        rejected_file = (env / "data" / "rejected_actions.jsonl").read_text(encoding="utf-8")
        assert "9999" not in rejected_file
        assert "****" in rejected_file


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


async def _drive_full_judge_sdk_session(url: str) -> dict:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with streamable_http_client(url) as streams:
        read, write = (streams[0], streams[1]) if isinstance(streams, tuple) else (streams.read, streams.write)
        async with ClientSession(read, write) as session:
            await session.initialize()

            def data(res):
                return getattr(res, "structuredContent", None) or getattr(res, "structured_content", None)

            trip = data(
                await session.call_tool(
                    "create_trip",
                    {
                        "user_id": "JudgeUser",
                        "origin": "Mumbai",
                        "destination": "Goa",
                        "start_date": "2026-12-20",
                        "end_date": "2026-12-23",
                        "budget_rupees": 25000.0,
                    },
                )
            )
            tid = trip["trip_id"]
            pkgs = data(await session.call_tool("recommend_trip_packages", {"trip_id": tid}))
            qids = pkgs["packages"][0]["quote_ids"]

            # Preview impact, hold & confirm flight + hotel, raise budget, change hotel, book & cancel activity
            dry = data(await session.call_tool("preview_budget_impact", {"trip_id": tid, "action": "hold_flight", "target_id": qids["flight_quote_id"]}))
            fh = data(await session.call_tool("hold_flight", {"trip_id": tid, "quote_id": qids["flight_quote_id"]}))
            fapr = data(await session.call_tool("request_approval", {"trip_id": tid, "action": "confirm_flight", "target_id": fh["booking_id"]}))
            fc = data(await session.call_tool("confirm_flight", {"trip_id": tid, "booking_id": fh["booking_id"], "approval_token": fapr["approval_token"]}))

            hh = data(await session.call_tool("hold_hotel", {"trip_id": tid, "quote_id": qids["hotel_quote_id"]}))
            hapr = data(await session.call_tool("request_approval", {"trip_id": tid, "action": "confirm_hotel", "target_id": hh["booking_id"]}))
            hc = data(await session.call_tool("confirm_hotel", {"trip_id": tid, "booking_id": hh["booking_id"], "approval_token": hapr["approval_token"]}))

            raised = data(await session.call_tool("update_budget", {"trip_id": tid, "delta_rupees": 15000}))
            hotels = data(await session.call_tool("search_hotels", {"trip_id": tid}))
            resort = next(h for h in hotels["ranked"] if h["item_id"] != hc["item_id"])
            capr = data(await session.call_tool("request_approval", {"trip_id": tid, "action": "change_hotel", "target_id": resort["quote_id"]}))
            swapped = data(await session.call_tool("change_hotel", {"trip_id": tid, "quote_id": resort["quote_id"], "approval_token": capr["approval_token"]}))

            acts = data(await session.call_tool("search_activities", {"trip_id": tid}))
            act_q = acts["ranked"][0]["quote_id"]
            aapr = data(await session.call_tool("request_approval", {"trip_id": tid, "action": "book_activity", "target_id": act_q}))
            booked_act = data(await session.call_tool("book_activity", {"trip_id": tid, "quote_id": act_q, "approval_token": aapr["approval_token"]}))
            xapr = data(await session.call_tool("request_approval", {"trip_id": tid, "action": "cancel_activity", "target_id": booked_act["booking_id"]}))
            cancelled_act = data(await session.call_tool("cancel_activity", {"trip_id": tid, "booking_id": booked_act["booking_id"], "approval_token": xapr["approval_token"]}))

            ledger_out = data(await session.call_tool("get_ledger", {"trip_id": tid}))
            cert = data(await session.call_tool("issue_certificate", {"trip_id": tid}))
            ver = data(await session.call_tool("verify_certificate", {"payload": cert["payload"], "signature_b64": cert["signature_b64"]}))
            reset = data(await session.call_tool("reset_demo_data", {}))
            return {
                "dry_ok": dry["within_budget"],
                "fc_status": fc["status"],
                "raised_budget": raised["new_budget_paise"],
                "swapped_ok": swapped["money"]["reconciles"],
                "cancelled_status": cancelled_act["status"],
                "ledger_ok": ledger_out["verification"]["ok"],
                "chain_head": ledger_out["verification"]["chain_head_sha256"],
                "cert_valid": ver["valid"],
                "reset_ok": reset["ok"],
            }


def test_live_public_uvicorn_concurrent_stress_and_full_sdk_journey(env):
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    proc_env = {
        **os.environ,
        "TRIP_DB": str(env / "stress.db"),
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

        # 1. Drive full Sub-Theme 01 flow over official mcp SDK
        out = asyncio.run(_drive_full_judge_sdk_session(f"{base}/mcp"))
        assert out["dry_ok"] is True
        assert out["fc_status"] == "confirmed"
        assert out["raised_budget"] == 4_000_000
        assert out["swapped_ok"] is True
        assert out["cancelled_status"] == "cancelled"
        assert out["ledger_ok"] is True
        assert len(out["chain_head"]) == 64
        assert out["cert_valid"] is True
        assert out["reset_ok"] is True

        # 2. Concurrent multi-client burst (create_trip + packages + hold + certificate signing race)
        def _worker(idx: int) -> bool:
            c = httpx.Client(timeout=15.0)
            def post(method, params):
                r = c.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": idx, "method": method, "params": params})
                assert r.status_code == 200
                return r.json()["result"]

            tr = post("tools/call", {"name": "create_trip", "arguments": {"user_id": f"u{idx}", "origin": "Delhi", "destination": "Goa", "budget_rupees": 40000}})
            tid = tr["structuredContent"]["trip_id"]
            pk = post("tools/call", {"name": "recommend_trip_packages", "arguments": {"trip_id": tid}})["structuredContent"]
            fq = pk["packages"][0]["quote_ids"]["flight_quote_id"]
            hd = post("tools/call", {"name": "hold_flight", "arguments": {"trip_id": tid, "quote_id": fq}})["structuredContent"]
            ap = post("tools/call", {"name": "request_approval", "arguments": {"trip_id": tid, "action": "confirm_flight", "target_id": hd["booking_id"]}})["structuredContent"]
            cf = post("tools/call", {"name": "confirm_flight", "arguments": {"trip_id": tid, "booking_id": hd["booking_id"], "approval_token": ap["approval_token"]}})["structuredContent"]
            ct = post("tools/call", {"name": "issue_certificate", "arguments": {"trip_id": tid}})["structuredContent"]
            return cf["status"] == "confirmed" and bool(ct["signature_b64"])

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_worker, range(6)))
        assert all(results)

        health = httpx.get(f"{base}/health", timeout=5.0).json()
        assert health["ledger_ok"] is True
        assert health["public_mcp"] is True
        assert health["auth_required"] is False
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()


def test_randomized_full_surface_sequences_keep_ledger_and_hash_chain_exact(env):
    from hypothesis import HealthCheck, given, settings
    from hypothesis import strategies as st
    from app.errors import ToolError

    ops = [
        "packages",
        "hold_flight",
        "confirm_flight",
        "change_flight",
        "hold_hotel",
        "confirm_hotel",
        "change_hotel",
        "book_activity",
        "cancel_activity",
        "raise_budget",
        "preview_hotel",
        "disruption",
    ]

    def _approve(tid: str, action: str, target_id: str) -> str:
        return tools.call_tool(
            "request_approval", {"trip_id": tid, "action": action, "target_id": target_id}
        )["approval_token"]

    def _first(tid: str, kind: str, statuses: tuple[str, ...]):
        for b in tools.call_tool("get_itinerary", {"trip_id": tid})["bookings"]:
            if b["kind"] == kind and b["status"] in statuses:
                return b
        return None

    @settings(
        max_examples=25,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    @given(seq=st.lists(st.sampled_from(ops), min_size=3, max_size=12))
    def _run(seq: list[str]) -> None:
        tid = tools.call_tool(
            "create_trip",
            {
                "user_id": "fuzz",
                "origin": "Delhi",
                "destination": "Mumbai",
                "start_date": "2026-05-01",
                "end_date": "2026-05-04",
                "budget_rupees": 35000,
            },
        )["trip_id"]
        for step in seq:
            try:
                if step == "packages":
                    tools.call_tool("recommend_trip_packages", {"trip_id": tid})
                elif step == "hold_flight":
                    fl = tools.call_tool("search_flights", {"trip_id": tid})["ranked"][0]
                    tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": fl["quote_id"]})
                elif step == "confirm_flight":
                    b = _first(tid, "flight", ("held",))
                    if b:
                        tools.call_tool("confirm_flight", {"trip_id": tid, "booking_id": b["booking_id"], "approval_token": _approve(tid, "confirm_flight", b["booking_id"])})
                elif step == "change_flight":
                    opts = tools.call_tool("search_flights", {"trip_id": tid})["ranked"]
                    tools.call_tool("change_flight", {"trip_id": tid, "quote_id": opts[-1]["quote_id"], "approval_token": _approve(tid, "change_flight", opts[-1]["quote_id"])})
                elif step == "hold_hotel":
                    ho = tools.call_tool("search_hotels", {"trip_id": tid})["ranked"][0]
                    tools.call_tool("hold_hotel", {"trip_id": tid, "quote_id": ho["quote_id"]})
                elif step == "confirm_hotel":
                    b = _first(tid, "hotel", ("held",))
                    if b:
                        tools.call_tool("confirm_hotel", {"trip_id": tid, "booking_id": b["booking_id"], "approval_token": _approve(tid, "confirm_hotel", b["booking_id"])})
                elif step == "change_hotel":
                    opts = tools.call_tool("search_hotels", {"trip_id": tid})["ranked"]
                    tools.call_tool("change_hotel", {"trip_id": tid, "quote_id": opts[1]["quote_id"], "approval_token": _approve(tid, "change_hotel", opts[1]["quote_id"])})
                elif step == "book_activity":
                    act = tools.call_tool("search_activities", {"trip_id": tid})["ranked"][0]
                    tools.call_tool("book_activity", {"trip_id": tid, "quote_id": act["quote_id"], "approval_token": _approve(tid, "book_activity", act["quote_id"])})
                elif step == "cancel_activity":
                    b = _first(tid, "activity", ("confirmed",))
                    if b:
                        tools.call_tool("cancel_activity", {"trip_id": tid, "booking_id": b["booking_id"], "approval_token": _approve(tid, "cancel_activity", b["booking_id"])})
                elif step == "raise_budget":
                    tools.call_tool("update_budget", {"trip_id": tid, "delta_rupees": 2500})
                elif step == "preview_hotel":
                    ho = tools.call_tool("search_hotels", {"trip_id": tid})["ranked"][0]
                    tools.call_tool("preview_budget_impact", {"trip_id": tid, "action": "hold_hotel", "target_id": ho["quote_id"]})
                elif step == "disruption":
                    tools.call_tool("simulate_disruption", {"trip_id": tid, "kind": "flight", "delay_minutes": 180})
            except ToolError:
                pass

            ledger_out = tools.call_tool("get_ledger", {"trip_id": tid})
            ver = ledger_out["verification"]
            assert ver["ok"], ver["problems"]
            entries = ledger_out["entries"]
            assert entries[0]["prev_hash"] == "GENESIS"
            for idx in range(1, len(entries)):
                assert entries[idx]["prev_hash"] == entries[idx - 1]["chain_hash"]
            assert entries[-1]["chain_hash"] == ver["chain_head_sha256"]

    saved_cap = dict(config.CAPACITY_BY_KIND)
    config.CAPACITY_BY_KIND.update({"flight": 500, "hotel": 500, "activity": 500})
    try:
        _run()
    finally:
        config.CAPACITY_BY_KIND.clear()
        config.CAPACITY_BY_KIND.update(saved_cap)
