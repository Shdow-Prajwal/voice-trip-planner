"""Tests for the Judge Audit X-Ray Dashboard (`/xray`, `/xray/state`, `/xray/stream`)."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app import config
from app.main import app

AUTH = {"Authorization": "Bearer dev-token"}


def _rpc(client: TestClient, name: str, arguments: dict) -> dict:
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers=AUTH,
    ).json()["result"]


def test_xray_page_and_live_state_reflect_ledger_and_rejections(env):
    with TestClient(app) as client:
        page = client.get("/xray?token=dev-token")
        assert page.status_code == 200
        assert "Judge Audit X-Ray" in page.text
        assert "Tamper" in page.text

        empty_state = client.get("/xray/state").json()
        assert empty_state["active"] is None
        assert empty_state["global_verification"]["ok"] is True

        created = _rpc(
            client,
            "create_trip",
            {
                "user_id": "traveler",
                "origin": "Delhi",
                "destination": "Mumbai",
                "start_date": "2026-05-01",
                "end_date": "2026-05-04",
                "budget_rupees": "20000",
            },
        )["structuredContent"]
        trip_id = created["trip_id"]

        flights = _rpc(client, "search_flights", {"trip_id": trip_id})["structuredContent"]
        dg101 = next(f for f in flights["ranked"] if f["item_id"] == "DG101")
        held = _rpc(client, "hold_flight", {"trip_id": trip_id, "quote_id": dg101["quote_id"]})["structuredContent"]

        # Trigger a blocked unapproved confirm -> must show up in rejected_actions.
        blocked = _rpc(
            client,
            "confirm_flight",
            {"trip_id": trip_id, "booking_id": held["booking_id"]},
        )
        assert blocked["isError"] is True

        # Issue approval + confirm + issue certificate.
        apr = _rpc(
            client,
            "request_approval",
            {"trip_id": trip_id, "action": "confirm_flight", "target_id": held["booking_id"]},
        )["structuredContent"]
        _rpc(
            client,
            "confirm_flight",
            {
                "trip_id": trip_id,
                "booking_id": held["booking_id"],
                "approval_token": apr["approval_token"],
            },
        )
        _rpc(client, "issue_certificate", {"trip_id": trip_id})

        snap = client.get("/xray/state").json()
        assert snap["selected_trip_id"] == trip_id
        assert snap["active"]["money"]["committed_paise"] == 1_200_000
        assert snap["active"]["money"]["reconciles"] is True
        assert snap["active"]["verification"]["ok"] is True
        assert len(snap["active"]["journal"]) == 3  # OPENING, HOLD, COMMIT
        assert snap["active"]["approvals"][0]["consumed_at"] is not None
        assert snap["active"]["certificate"] is not None
        assert snap["rejected_actions"][0]["code"] == "NotApproved"

        sse = client.get("/xray/stream?once=1")
        assert sse.status_code == 200
        assert "event: state" in sse.text
        data_line = next(line for line in sse.text.splitlines() if line.startswith("data: "))
        streamed = json.loads(data_line[6:])
        assert streamed["selected_trip_id"] == trip_id


def test_xray_respects_origin_and_disable_flag(env, monkeypatch):
    with TestClient(app) as client:
        denied = client.get("/xray/state", headers={"Origin": "https://evil.example"})
        assert denied.status_code == 403

        monkeypatch.setattr(config, "XRAY_ENABLED", False)
        assert client.get("/xray").status_code == 404
        assert client.get("/xray/state").status_code == 404


def test_xray_transcript_endpoint_requires_auth_and_streams(env):
    with TestClient(app) as client:
        unauth = client.post("/xray/transcript", json={"speaker": "Traveler", "text": "Hi"})
        assert unauth.status_code == 401

        ok = client.post(
            "/xray/transcript",
            json={"speaker": "Traveler", "text": "Plan Jaipur to Udaipur"},
            headers=AUTH,
        )
        assert ok.status_code == 200
        snap = client.get("/xray/state", headers=AUTH).json()
        assert snap["transcript"][-1]["speaker"] == "Traveler"
        assert snap["transcript"][-1]["text"] == "Plan Jaipur to Udaipur"


def test_xray_transcript_keeps_the_whole_conversation(env):
    with TestClient(app) as client:
        for index in range(40):
            ok = client.post(
                "/xray/transcript",
                json={"speaker": "Traveler", "text": f"turn {index}"},
                headers=AUTH,
            )
            assert ok.status_code == 200
        snap = client.get("/xray/state", headers=AUTH).json()
        texts = [row["text"] for row in snap["transcript"]]
        # A long session must not lose its beginning: the old panel was capped at
        # the last 20 turns of a 50-row audit window.
        assert "turn 0" in texts
        assert texts[-1] == "turn 39"
