"""Regression tests for root causes uncovered during the full-codebase audit."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from agent import host, voice
from agent.api import InProcessApi
from agent.brain import Brain
from app import config, db, tools, xray
from app.errors import Conflict, IdempotencyConflict, InvalidInput
from app.main import app

AUTH = {"Authorization": "Bearer dev-token"}


def _trip(origin="Delhi", destination="Mumbai", budget=40_000, prefs=None) -> str:
    return tools.call_tool(
        "create_trip",
        {
            "user_id": "anna",
            "origin": origin,
            "destination": destination,
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": budget,
            "preferences": prefs or {},
        },
    )["trip_id"]


def test_verify_ledger_catches_cross_trip_offsetting_corruption_and_orphans(env):
    trip_a = _trip(budget=40_000)
    trip_b = _trip(budget=40_000)

    with db.transaction() as conn:
        # Equal & opposite account corruption would net to 0 under a global sum.
        conn.execute(
            "UPDATE accounts SET balance_paise = balance_paise + 50000 WHERE trip_id = ? AND name = 'budget_available'",
            (trip_a,),
        )
        conn.execute(
            "UPDATE accounts SET balance_paise = balance_paise - 50000 WHERE trip_id = ? AND name = 'budget_available'",
            (trip_b,),
        )
        check = db.verify_ledger(conn)

    assert check["ok"] is False
    joined = "\n".join(check["problems"])
    assert trip_a in joined
    assert trip_b in joined

    # Also catch orphan rows belonging to a nonexistent trip.
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO accounts(trip_id, name, balance_paise) VALUES('trip_ghost', 'budget_available', 0)"
        )
        orphan_check = db.verify_ledger(conn)
    assert orphan_check["ok"] is False
    assert any("trip_ghost" in p for p in orphan_check["problems"])


def test_xray_snapshot_is_read_only_once_schema_initialized(env):
    old_stamp = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO idempotency(scope, request_hash, response, created_at) VALUES(?,?,?,?)",
            ("old:scope:key", "abc", "{}", old_stamp),
        )

    # Calling snapshot() must NOT run sweep_idempotency writes against SQLite.
    snap = xray.snapshot()
    assert snap["global_verification"]["ok"] is True
    with db.transaction() as conn:
        still_there = conn.execute(
            "SELECT COUNT(*) AS n FROM idempotency WHERE scope = 'old:scope:key'"
        ).fetchone()["n"]
    assert still_there == 1


def test_update_budget_delta_rupees_idempotent_retry_and_conflict(env):
    tid = _trip(budget=40_000)

    first = tools.call_tool(
        "update_budget",
        {"trip_id": tid, "delta_rupees": 5000, "idempotency_key": "bump-5k"},
    )
    second = tools.call_tool(
        "update_budget",
        {"trip_id": tid, "delta_rupees": 5000, "idempotency_key": "bump-5k"},
    )
    assert first["new_budget_paise"] == 4_500_000
    assert second["new_budget_paise"] == 4_500_000
    assert second.get("replayed") is True

    with pytest.raises(IdempotencyConflict):
        tools.call_tool(
            "update_budget",
            {"trip_id": tid, "delta_rupees": 6000, "idempotency_key": "bump-5k"},
        )


def test_preview_budget_impact_respects_status_capacity_and_expired_holds(env, monkeypatch):
    tid = _trip(budget=40_000)
    flights = tools.call_tool("search_flights", {"trip_id": tid})
    q_dg = next(i for i in flights["ranked"] if i["item_id"] == "DG101")["quote_id"]
    q_sg = next(i for i in flights["ranked"] if i["item_id"] == "SG202")["quote_id"]

    # Held booking previews valid confirm; once confirmed, preview flags confirm_flight infeasible.
    held = tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": q_dg})
    bid = held["booking_id"]
    p_conf_ok = tools.call_tool("preview_budget_impact", {"trip_id": tid, "action": "confirm_flight", "target_id": bid})
    assert p_conf_ok["feasible"] is True
    assert p_conf_ok["within_budget"] is True

    apr = tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_flight", "target_id": bid})
    tools.call_tool("confirm_flight", {"trip_id": tid, "booking_id": bid, "approval_token": apr["approval_token"]})

    p_conf_bad = tools.call_tool("preview_budget_impact", {"trip_id": tid, "action": "confirm_flight", "target_id": bid})
    assert p_conf_bad["feasible"] is False
    assert p_conf_bad["within_budget"] is False

    # Sold-out capacity is flagged as infeasible even when budget is sufficient.
    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 1)
    p_sold_out = tools.call_tool("preview_budget_impact", {"trip_id": tid, "action": "change_flight", "target_id": q_sg})
    # DG101 took capacity on DEL-BOM 2026-05-01? SG202 is distinct item_id, so fill SG202 or hold it on trip 2:
    assert p_sold_out["feasible"] is True
    tid2 = _trip(budget=40_000)
    q_sg2 = next(i for i in tools.call_tool("search_flights", {"trip_id": tid2})["ranked"] if i["item_id"] == "SG202")["quote_id"]
    tools.call_tool("hold_flight", {"trip_id": tid2, "quote_id": q_sg2})
    p_sold_out2 = tools.call_tool("preview_budget_impact", {"trip_id": tid, "action": "change_flight", "target_id": q_sg})
    assert p_sold_out2["feasible"] is False
    assert "capacity" in (p_sold_out2["blocking_reason"] or "").lower()

    # Cancel on already-cancelled booking flags infeasible cleanly.
    capr = tools.call_tool("request_approval", {"trip_id": tid, "action": "cancel_flight", "target_id": bid})
    tools.call_tool("cancel_flight", {"trip_id": tid, "booking_id": bid, "approval_token": capr["approval_token"]})
    p_cancel_bad = tools.call_tool("preview_budget_impact", {"trip_id": tid, "action": "cancel_flight", "target_id": bid})
    assert p_cancel_bad["feasible"] is False
    assert p_cancel_bad["refund_paise"] == 0


def test_brain_preserves_pending_approval_on_wrong_voice_pin_retry(env):
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain.turn("Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.")
    brain.turn("Set my voice PIN to 4821.")
    brain.turn("Book the nine AM flight.")

    wrong = brain.turn("Yes, 9999.")
    assert "incorrect voice pin" in wrong.lower()
    assert brain.pending is not None

    retry = brain.turn("Yes, 4821.")
    assert "booked." in retry.lower()
    assert brain.pending is None
    assert tools.call_tool("get_budget", {"trip_id": brain.trip_id})["money"]["committed_paise"] == 1_200_000


def test_http_error_handling_activity_window_expiration_helper_and_voice_blank_enter(env, monkeypatch):
    # Naive vs tz-aware timestamp comparison helper never raises TypeError.
    assert db.is_expired((datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()) is True
    assert db.is_expired((datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")) is False

    # Activity outside trip window is refused cleanly.
    tid = _trip(budget=40_000)
    out_of_window = tools.call_tool("search_activities", {"trip_id": tid, "date": "2026-08-15"})["ranked"][0]
    apr = tools.call_tool("request_approval", {"trip_id": tid, "action": "book_activity", "target_id": out_of_window["quote_id"]})
    with pytest.raises(Conflict):
        tools.call_tool("book_activity", {"trip_id": tid, "quote_id": out_of_window["quote_id"], "approval_token": apr["approval_token"]})

    # Invalid integer or non-dict arguments map to InvalidInput + get recorded.
    with pytest.raises(InvalidInput):
        tools.call_tool("simulate_disruption", {"trip_id": tid, "delay_minutes": "not-an-int"})
    with pytest.raises(InvalidInput):
        tools.call_tool("simulate_disruption", {"trip_id": tid, "delay_minutes": True})
    with pytest.raises(InvalidInput):
        tools.call_tool("create_trip", "not-a-dict")  # type: ignore[arg-type]

    # Blank Enter returns "" instead of terminating CLI loop; only EOF returns None.
    monkeypatch.setitem(__import__("sys").modules, "speech_recognition", None)
    monkeypatch.setattr("builtins.input", lambda prompt="": "   ")
    assert voice.listen() == ""

    seq = iter(["", "quit"])
    monkeypatch.setattr(host, "listen", lambda mic=False: next(seq, None))
    replies_out = []
    monkeypatch.setattr(host, "speak", lambda text, tts=False: replies_out.append(text))
    host.run(InProcessApi(user="anna"))
    assert "I'm listening." in replies_out
    assert "Goodbye." in replies_out

    with TestClient(app) as client:
        # Malformed JSON / non-dict JSON on REST endpoints returns 400/422 instead of 500.
        assert client.post("/certificate/verify", content="{bad", headers={"Content-Type": "application/json"}).status_code == 400
        assert client.post("/certificate/verify", json=[1, 2]).status_code == 422
        assert client.post("/xray/transcript", content="{bad", headers={**AUTH, "Content-Type": "application/json"}).status_code == 400
        assert client.post("/xray/transcript", json=["bad"], headers=AUTH).status_code == 422

        # Empty JSON-RPC batch returns -32600 invalid request per spec.
        empty_batch = client.post("/mcp", json=[], headers=AUTH)
        assert empty_batch.status_code == 200
        assert empty_batch.json()["error"]["code"] == -32600
