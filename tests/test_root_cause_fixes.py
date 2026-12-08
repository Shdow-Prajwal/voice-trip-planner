"""Regression tests for root causes uncovered during the full-codebase audit."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from agent import host, voice
from agent.api import AgentToolError, InProcessApi
from agent.brain import Brain, parse_budget, parse_start
from agent.llm_brain import LLMBrain, sanitize_schema_for_gemini
from app import audit_persist, config, db, inventory, money, recommend, tools, xray
from app.errors import Conflict, IdempotencyConflict, InvalidInput, NotFound, OverBudget, Unauthorized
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


def test_ownership_input_validation_and_search_route_guards(env):
    t_alice = tools.call_tool(
        "create_trip",
        {"origin": "DEL", "destination": "GOI", "budget_rupees": "40000"},
        principal="alice",
    )
    tid = t_alice["trip_id"]
    assert t_alice["origin_name"] == "Delhi"
    assert t_alice["destination_name"] == "Goa"

    # Passing an existing trip_id owned by alice must NOT bypass user_id ownership on create_trip.
    with pytest.raises(Unauthorized):
        tools.call_tool(
            "create_trip",
            {"trip_id": tid, "user_id": "bob", "origin": "DEL", "destination": "BOM"},
            principal="alice",
        )

    # Non-scalar trip_id raises InvalidInput instead of sqlite3.InterfaceError.
    for bad_tid in (["not", "scalar"], {"bad": 1}, True):
        with pytest.raises(InvalidInput):
            tools.call_tool("get_trip", {"trip_id": bad_tid}, principal="alice")
        with pytest.raises(InvalidInput):
            tools.call_tool("get_trip", {"trip_id": bad_tid})

    # budget_paise must be an integer (never float, string, or bool).
    for bad_paise in (2500000.0, "2500000", True):
        with pytest.raises(InvalidInput):
            tools.call_tool("create_trip", {"origin": "DEL", "destination": "BOM", "budget_paise": bad_paise})

    # Missing origin / destination report exact field names; non-dict preferences & falsy/unknown args fail.
    with pytest.raises(InvalidInput) as exc_orig:
        tools.call_tool("create_trip", {})
    assert exc_orig.value.details.get("field") == "origin"
    with pytest.raises(InvalidInput) as exc_dest:
        tools.call_tool("create_trip", {"origin": "Delhi"})
    assert exc_dest.value.details.get("field") == "destination"
    with pytest.raises(InvalidInput):
        tools.call_tool("create_trip", {"origin": "DEL", "destination": "BOM", "preferences": "morning"})
    with pytest.raises(InvalidInput):
        tools.call_tool("recommend_trip_packages", {"origin": "DEL", "destination": "BOM", "preferences": ["morning"]})
    with pytest.raises(InvalidInput):
        tools.call_tool("create_trip", [])  # type: ignore[arg-type]
    with pytest.raises(InvalidInput):
        tools.call_tool("create_trip", {"origin": "DEL", "destination": "BOM", "budget_rupee": "40000"})

    # Cross-route search overrides with trip_id are rejected cleanly.
    with pytest.raises(InvalidInput):
        tools.call_tool("search_flights", {"trip_id": tid, "origin": "BOM", "destination": "GOI"})
    with pytest.raises(InvalidInput):
        tools.call_tool("search_flights", {"trip_id": tid, "origin": "DEL", "destination": "BOM"})
    with pytest.raises(InvalidInput):
        tools.call_tool("search_hotels", {"trip_id": tid, "city": "Mumbai"})
    with pytest.raises(InvalidInput):
        tools.call_tool("search_activities", {"trip_id": tid, "city": "Mumbai"})

    # get_trip includes human-readable city names in spoken + voice_seal; omitted budget triggers warning.
    got = tools.call_tool("get_trip", {"trip_id": tid})
    assert "Delhi" in got["spoken"] and "Goa" in got["spoken"]
    assert got["voice_seal"]
    defaulted = tools.call_tool("create_trip", {"origin": "DEL", "destination": "BOM"})
    assert defaulted["budget_defaulted"] is True
    assert "Warning:" in defaulted["spoken"]


def test_approvals_wrong_kind_db_migration_and_tx_rollback(env, monkeypatch, tmp_path):
    tid = _trip(budget=40_000)
    fl = tools.call_tool("search_flights", {"trip_id": tid})["ranked"][0]
    held = tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": fl["quote_id"]})

    # Wrong booking kind fails explicitly on both request_approval and confirm_hotel.
    with pytest.raises(InvalidInput):
        tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_hotel", "target_id": held["booking_id"]})
    with pytest.raises(InvalidInput):
        tools.call_tool(
            "confirm_hotel",
            {"trip_id": tid, "booking_id": held["booking_id"], "approval_token": "apr_dummy"},
        )

    # Normal mid-transaction exception rolls back completely.
    with pytest.raises(RuntimeError, match="boom"):
        with db.transaction() as conn:
            conn.execute(
                "UPDATE trips SET status = 'broken' WHERE id = ?",
                (tid,),
            )
            raise RuntimeError("boom")
    assert tools.call_tool("get_trip", {"trip_id": tid})["status"] == "booked"

    # If SQLite already exited the transaction mid-block, db.transaction() must not mask the error on ROLLBACK.
    with pytest.raises(RuntimeError, match="after-manual-rollback"):
        with db.transaction() as conn:
            conn.execute("ROLLBACK")
            raise RuntimeError("after-manual-rollback")

    # Legacy SQLite file without staged_plans or EchoSeal columns migrates cleanly on init_db().
    legacy_db = tmp_path / "legacy.db"
    conn_leg = sqlite3.connect(str(legacy_db))
    conn_leg.executescript(
        "CREATE TABLE trips (id TEXT PRIMARY KEY, user_id TEXT, origin TEXT, destination TEXT, "
        "start_date TEXT, end_date TEXT, nights INTEGER, budget_paise INTEGER, preferences TEXT, "
        "status TEXT, created_at TEXT);"
        "CREATE TABLE approvals (id TEXT PRIMARY KEY, trip_id TEXT, action TEXT, target_id TEXT, "
        "amount_paise INTEGER, phrase TEXT, expires_at TEXT, consumed_at TEXT, created_at TEXT);"
    )
    conn_leg.close()
    monkeypatch.setattr(config, "DB_PATH", legacy_db)
    db.reset_connection()
    db.init_db()
    conn_migrated = db.get_conn()
    cols = {r["name"] for r in conn_migrated.execute("PRAGMA table_info(approvals)").fetchall()}
    assert {"requires_echo", "echo_spec"} <= cols
    assert (
        conn_migrated.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='staged_plans'"
        ).fetchone()
        is not None
    )


def test_zero_paise_refund_certificate_statements_and_key_regen(env, monkeypatch):
    # 1. Zero-paise refund settles immediately when instant settlement is on, and skips 0-paise ledger posting when deferred.
    monkeypatch.setitem(config.PENALTY_FLAT_PAISE, "activity", 500_000)
    monkeypatch.setattr(config, "SETTLE_REFUNDS_IMMEDIATELY", True)
    t_zero = _trip(origin="DEL", destination="GOI", budget=20_000)
    sc_q = next(a for a in tools.call_tool("search_activities", {"trip_id": t_zero})["ranked"] if a["item_id"] == "Sunset Cruise")["quote_id"]
    ap_book = tools.call_tool("request_approval", {"trip_id": t_zero, "action": "book_activity", "target_id": sc_q})
    bk = tools.call_tool("book_activity", {"trip_id": t_zero, "quote_id": sc_q, "approval_token": ap_book["approval_token"]})
    ap_can = tools.call_tool("request_approval", {"trip_id": t_zero, "action": "cancel_activity", "target_id": bk["booking_id"]})
    cancelled = tools.call_tool("cancel_activity", {"trip_id": t_zero, "booking_id": bk["booking_id"], "approval_token": ap_can["approval_token"]})
    assert cancelled["refund_paise"] == 0
    assert cancelled["refund_status"] == "settled"

    monkeypatch.setattr(config, "SETTLE_REFUNDS_IMMEDIATELY", False)
    sc_q2 = next(a for a in tools.call_tool("search_activities", {"trip_id": t_zero})["ranked"] if a["item_id"] == "Sunset Cruise")["quote_id"]
    ap_book2 = tools.call_tool("request_approval", {"trip_id": t_zero, "action": "book_activity", "target_id": sc_q2})
    bk2 = tools.call_tool("book_activity", {"trip_id": t_zero, "quote_id": sc_q2, "approval_token": ap_book2["approval_token"]})
    ap_can2 = tools.call_tool("request_approval", {"trip_id": t_zero, "action": "cancel_activity", "target_id": bk2["booking_id"]})
    cancelled2 = tools.call_tool("cancel_activity", {"trip_id": t_zero, "booking_id": bk2["booking_id"], "approval_token": ap_can2["approval_token"]})
    assert cancelled2["refund_status"] == "pending"
    before_entries = len(tools.call_tool("get_ledger", {"trip_id": t_zero})["entries"])
    settled2 = tools.call_tool("settle_refund", {"trip_id": t_zero, "refund_id": cancelled2["refund_id"]})
    assert settled2["status"] == "settled"
    assert len(tools.call_tool("get_ledger", {"trip_id": t_zero})["entries"]) == before_entries

    # 2. Certificate statement uses unallocated_paise and keeps status != 'completed' while holds or pending refunds exist.
    monkeypatch.setattr(config, "SETTLE_REFUNDS_IMMEDIATELY", True)
    t_hold = _trip(budget=40_000)
    f_q = tools.call_tool("search_flights", {"trip_id": t_hold})["ranked"][0]["quote_id"]
    tools.call_tool("hold_flight", {"trip_id": t_hold, "quote_id": f_q})
    cert_hold = tools.call_tool("issue_certificate", {"trip_id": t_hold})
    assert "₹0 spent plus ₹40,000 unallocated equals ₹40,000" in cert_hold["statement"]
    assert tools.call_tool("get_trip", {"trip_id": t_hold})["status"] != "completed"

    # Missing public_key.pem is regenerated from private_key.pem, and export_certificate picks the latest cert.
    pub_path = config.KEYS_DIR / "public_key.pem"
    assert pub_path.exists()
    pub_path.unlink()
    cert_hold2 = tools.call_tool("issue_certificate", {"trip_id": t_hold})
    assert pub_path.exists()
    assert tools.call_tool(
        "verify_certificate",
        {"payload": cert_hold2["payload"], "signature_b64": cert_hold2["signature_b64"]},
    )["valid"] is True
    exp_path = tools.call_tool("export_certificate", {"trip_id": t_hold})["path"]
    assert cert_hold2["certificate_id"] in exp_path

    # Pending refund statement also reconciles unallocated_paise without flipping to completed.
    monkeypatch.setitem(config.PENALTY_FLAT_PAISE, "hotel", 50_000)
    monkeypatch.setattr(config, "SETTLE_REFUNDS_IMMEDIATELY", False)
    t_pend = _trip(budget=40_000)
    h_sun = next(h for h in tools.call_tool("search_hotels", {"trip_id": t_pend})["ranked"] if h["item_id"] == "Hotel Sunshine")
    hh = tools.call_tool("hold_hotel", {"trip_id": t_pend, "quote_id": h_sun["quote_id"]})
    ah = tools.call_tool("request_approval", {"trip_id": t_pend, "action": "confirm_hotel", "target_id": hh["booking_id"]})
    tools.call_tool("confirm_hotel", {"trip_id": t_pend, "booking_id": hh["booking_id"], "approval_token": ah["approval_token"]})
    ch = tools.call_tool("request_approval", {"trip_id": t_pend, "action": "cancel_hotel", "target_id": hh["booking_id"]})
    tools.call_tool("cancel_hotel", {"trip_id": t_pend, "booking_id": hh["booking_id"], "approval_token": ch["approval_token"]})
    cert_pend = tools.call_tool("issue_certificate", {"trip_id": t_pend})
    assert "₹500 spent plus ₹39,500 unallocated equals ₹40,000" in cert_pend["statement"]
    assert tools.call_tool("get_trip", {"trip_id": t_pend})["status"] != "completed"


def test_temporal_hotel_window_day2_saga_and_deferred_refund_ceiling(env, monkeypatch):
    # 1. Hotel window validation in assert_bookable & preview_budget_impact.
    t_win = _trip(budget=50_000)
    bad_h = tools.call_tool("search_hotels", {"trip_id": t_win, "checkin": "2028-01-01", "checkout": "2028-01-04"})["ranked"][0]
    dry_bad_h = tools.call_tool("preview_budget_impact", {"trip_id": t_win, "action": "hold_hotel", "target_id": bad_h["quote_id"]})
    assert dry_bad_h["feasible"] is False
    assert "outside your trip window" in (dry_bad_h["blocking_reason"] or "")
    with pytest.raises(Conflict):
        tools.call_tool("hold_hotel", {"trip_id": t_win, "quote_id": bad_h["quote_id"]})

    # Expired hold does not trigger fake "no capacity left" in preview_budget_impact.
    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 1)
    q_exp = next(i for i in tools.call_tool("search_flights", {"trip_id": t_win})["ranked"] if i["item_id"] == "SG202")
    held_exp = tools.call_tool("hold_flight", {"trip_id": t_win, "quote_id": q_exp["quote_id"]})
    past = (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute("UPDATE bookings SET hold_expires_at = ? WHERE id = ?", (past, held_exp["booking_id"]))
    dry_after_exp = tools.call_tool("preview_budget_impact", {"trip_id": t_win, "action": "hold_flight", "target_id": q_exp["quote_id"]})
    assert dry_after_exp["feasible"] is True
    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 6)

    # 2. Day-2 flight disruption searches day 2 and filters replacements against hotel checkout; cancelled="false" parses bool.
    t_d2 = _trip(budget=50_000)
    fl_d2 = tools.call_tool("search_flights", {"trip_id": t_d2, "depart_date": "2026-05-02"})["ranked"]
    dg = next(f for f in fl_d2 if f["item_id"] == "DG101")
    h_dg = tools.call_tool("hold_flight", {"trip_id": t_d2, "quote_id": dg["quote_id"]})
    ap_dg = tools.call_tool("request_approval", {"trip_id": t_d2, "action": "confirm_flight", "target_id": h_dg["booking_id"]})
    tools.call_tool("confirm_flight", {"trip_id": t_d2, "booking_id": h_dg["booking_id"], "approval_token": ap_dg["approval_token"]})
    ht_d2 = tools.call_tool("search_hotels", {"trip_id": t_d2, "checkin": "2026-05-01", "checkout": "2026-05-03"})["ranked"][0]
    tools.call_tool("hold_hotel", {"trip_id": t_d2, "quote_id": ht_d2["quote_id"]})

    dis_ok = tools.call_tool("simulate_disruption", {"trip_id": t_d2, "kind": "flight", "delay_minutes": 10, "cancelled": "false"})
    assert dis_ok["disruption"]["cancelled"] is False
    assert dis_ok["recommended_replacement"]["depart_at"].startswith("2026-05-02")
    with pytest.raises(InvalidInput):
        tools.call_tool("simulate_disruption", {"trip_id": t_d2, "cancelled": "maybe"})

    # 3. Deferred-refund ceiling prevents confirmed swaps from double-spending unsettled refunds.
    monkeypatch.setattr(config, "SETTLE_REFUNDS_IMMEDIATELY", False)
    t_def = _trip(budget=20_000)
    fls = tools.call_tool("search_flights", {"trip_id": t_def})["ranked"]
    dg_def = next(f for f in fls if f["item_id"] == "DG101")
    sg_def = next(f for f in fls if f["item_id"] == "SG202")
    hd = tools.call_tool("hold_flight", {"trip_id": t_def, "quote_id": dg_def["quote_id"]})
    ap = tools.call_tool("request_approval", {"trip_id": t_def, "action": "confirm_flight", "target_id": hd["booking_id"]})
    tools.call_tool("confirm_flight", {"trip_id": t_def, "booking_id": hd["booking_id"], "approval_token": ap["approval_token"]})
    assert tools.call_tool("preview_budget_impact", {"trip_id": t_def, "action": "change_flight", "target_id": sg_def["quote_id"]})["feasible"] is False
    # The refusal now happens when approval is requested, not after the traveler
    # has already repeated the price back to a token that can never execute.
    with pytest.raises(OverBudget):
        tools.call_tool("request_approval", {"trip_id": t_def, "action": "change_flight", "target_id": sg_def["quote_id"]})


def test_mcp_protocol_strictness_hints_pna_origins_and_pin_redaction(env, monkeypatch):
    # 1. config.is_allowed_origin (@, IPv6) and case-insensitive _env_flag.
    monkeypatch.setattr(config, "PUBLIC_MCP", False)
    assert config.is_allowed_origin("http://localhost:80@evil.com") is False
    assert config.is_allowed_origin("http://[::1]:8000") is True
    assert config.is_allowed_origin("http://[::1") is False

    monkeypatch.setenv("TRIP_TEST_FLAG_EDGE", " TRUE ")
    assert config._env_flag("TRIP_TEST_FLAG_EDGE", default=False) is True
    monkeypatch.setenv("TRIP_TEST_FLAG_EDGE", " FALSE ")
    assert config._env_flag("TRIP_TEST_FLAG_EDGE", default=True) is False

    # 2. Nested voice_pin redaction in audit_persist (both unit and real failing create_trip).
    san = audit_persist._sanitize({"origin": "DEL", "preferences": {"voice_pin": "9876", "nested": [{"pin": "1234"}]}})
    assert san["preferences"]["voice_pin"] == "****"
    assert san["preferences"]["nested"][0]["pin"] == "****"
    with pytest.raises(InvalidInput):
        tools.call_tool("create_trip", {"origin": "DEL", "destination": "DEL", "preferences": {"voice_pin": "9876"}})
    rows = audit_persist.read(limit=5)
    assert rows and "9876" not in json.dumps(rows[-1])
    assert rows[-1]["arguments"]["preferences"]["voice_pin"] == "****"

    # 3. HTTP /mcp strict JSON-RPC validation, ToolError.hint in content[0].text, and PNA OPTIONS header.
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    with TestClient(app) as client:
        opt = client.options(
            "/mcp",
            headers={
                "Origin": "https://claude.ai",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        assert opt.status_code == 204
        assert opt.headers.get("access-control-allow-private-network") == "true"

        for bad_params in ([], "", False, 0):
            r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": bad_params}).json()
            assert r["error"]["code"] == -32602
            r2 = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "prompts/get", "params": {"name": "plan_screenless_trip", "arguments": bad_params}},
            ).json()
            assert r2["error"]["code"] == -32602
            r3 = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_trip", "arguments": bad_params}},
            ).json()
            assert r3["result"]["isError"] is True
            assert r3["result"]["structuredContent"]["code"] == "InvalidInput"

        r_bad_method = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1}).json()
        assert r_bad_method["error"]["code"] == -32600
        r_notif = client.post("/mcp", json={"jsonrpc": "2.0", "method": "ping"})
        assert r_notif.status_code == 202

        # ToolError.hint and shortfall appear inside content[0].text for text-only MCP clients.
        tight = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "create_trip", "arguments": {"origin": "Delhi", "destination": "Mumbai", "budget_rupees": "5000"}},
            },
        ).json()["result"]["structuredContent"]["trip_id"]
        fl = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_flights", "arguments": {"trip_id": tight}}},
        ).json()["result"]["structuredContent"]["ranked"][0]["quote_id"]
        err_res = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "hold_flight", "arguments": {"trip_id": tight, "quote_id": fl}}},
        ).json()["result"]
        assert err_res["isError"] is True
        err_text = err_res["content"][0]["text"]
        assert "Hint:" in err_text and "shortfall" in err_text


def test_money_inventory_and_recommend_edge_cases(env):
    for bad in ("Infinity", "-Infinity", "NaN", Decimal("Infinity"), Decimal("NaN")):
        with pytest.raises((money.MoneyError, ValueError)):
            money.rupees_to_paise(bad)
    with pytest.raises(InvalidInput):
        tools.call_tool("create_trip", {"origin": "DEL", "destination": "BOM", "budget_rupees": "Infinity"})
    assert money.rupees_to_paise("35000 INR") == 3_500_000
    assert money.rupees_to_paise("Rs 35000") == 3_500_000
    assert money.rupees_to_paise("rs. 35,000.50") == 3_500_050
    assert money.rupees_to_paise("INR 1,20,000") == 12_000_000

    assert inventory.city_code("Delhi, India") == "DEL"
    assert inventory.city_code("Mumbai, Maharashtra") == "BOM"
    assert inventory.city_code("Goa, India") == "GOI"
    assert inventory.city_code("Bangalore, KA") == "BLR"
    assert inventory.city_code("Panjim") == "GOI"
    assert inventory.city_code("Dabolim") == "GOI"
    assert inventory.parse_date("12/29/2026", "start_date") == date(2026, 12, 29)
    assert inventory.parse_date("05/06/2026", "start_date") == date(2026, 6, 5)
    assert inventory.parse_date("today", "start_date") == date.today()
    assert inventory.parse_date("tomorrow", "start_date") == date.today() + timedelta(days=1)
    assert inventory.parse_date("2020-01-01", "start_date") == date(2020, 1, 1)

    goa_hotels = inventory.search_hotels("Goa", "2026-12-20", "2026-12-23")
    r4 = recommend.rank_hotels(goa_hotels, {"min_hotel_rating": 4})
    assert len(r4["ranked"]) == 1
    assert "500" in r4["spoken"]
    assert len(recommend.rank_hotels(goa_hotels, {"min_hotel_rating": "4"})["ranked"]) == 1
    assert len(recommend.rank_hotels(goa_hotels, {"min_hotel_rating": True})["ranked"]) == 3

    tie_items = [
        {"item_id": "A", "name": "Best Five", "rating": 5, "area": "Beach", "nights": 2, "price_paise": 500_000, "price": "₹5,000", "price_per_night": "₹2,500", "cancellation_fee_paise": 50_000},
        {"item_id": "B", "name": "Runner Three", "rating": 3, "area": "Town", "nights": 2, "price_paise": 500_000, "price": "₹5,000", "price_per_night": "₹2,500", "cancellation_fee_paise": 50_000},
    ]
    r_tie = recommend.rank_hotels(tie_items)
    assert "costs the same" in r_tie["spoken"]
    assert "it rates lower" in r_tie["spoken"]


def test_agent_brain_llm_rollback_schemas_and_voice_wav(env, monkeypatch):
    # 1. Brain budget/date parsing, "Beach Hopping Tour" word-boundary PIN, alphanumeric PIN, AgentToolError guards.
    assert parse_budget("Plan a 3 night trip from Delhi to Mumbai starting 2026-05-01") is None
    assert parse_budget("Plan a trip Delhi to Mumbai budget 40000") == 40000
    assert parse_budget("Plan a trip Delhi to Mumbai for 25k") == 25000
    assert parse_start("February 30", date(2026, 1, 1)) == date(2026, 1, 31)
    assert parse_start("February 29", date(2026, 1, 1)) == date(2028, 2, 29)

    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain.turn("Plan a three night trip from Delhi to Goa starting May 1, budget forty thousand rupees.")
    hop = brain.turn("Book the Beach Hopping Tour")
    assert "shall i go ahead" in hop.lower()
    assert "booked" in brain.turn("Yes.").lower()

    brain2 = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain2.turn("Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.")
    assert "active" in brain2.turn("Set my voice PIN to Ab12.").lower()
    brain2.turn("Book the nine AM flight.")
    assert "booked." in brain2.turn("Yes, Ab12.").lower()

    class _BrokenApi:
        user = "anna"

        def call(self, name: str, **kwargs):
            raise AgentToolError("Boom", f"{name} failed")

    broken = Brain(_BrokenApi(), today=date(2026, 1, 1))
    broken.trip_id = "trip_fake"
    assert "could not read your budget" in broken.turn("What is my budget?").lower()
    assert "could not prepare your receipt" in broken.turn("Sign the receipt.").lower()
    assert "could not check your bookings" in broken.turn("Cancel my flight.").lower()
    assert "could not read your itinerary" in broken.turn("What is my itinerary?").lower()

    # 2. Gemini schema sanitization: empty {}, anyOf+null, and all 33 tools.
    listed = tools.list_tools()
    assert len(listed) == 33
    for spec in listed:
        cleaned = sanitize_schema_for_gemini(spec["inputSchema"])
        assert "additionalProperties" not in json.dumps(cleaned)
    assert sanitize_schema_for_gemini({"type": "object", "properties": {}, "required": [], "additionalProperties": False}) == {
        "type": "object",
        "properties": {},
        "required": [],
    }
    assert sanitize_schema_for_gemini(
        {"anyOf": [{"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": False}, {"type": "null"}]}
    ) == {"type": "object", "properties": {"x": {"type": "string"}}}

    # 3. LLMBrain max_tool_rounds rollback, non-JSON 200 HTML body, reset_demo_data clearing trip_id/pending.
    def _loop_openai(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": None, "type": "function", "function": {"name": "get_trip", "arguments": '{"trip_id": "none"}'}}
                            ],
                        }
                    }
                ]
            },
        )

    ob = LLMBrain(
        InProcessApi(user="anna"),
        provider="openrouter",
        api_key="or-x",
        max_tool_rounds=2,
        http_client=httpx.Client(transport=httpx.MockTransport(_loop_openai)),
    )
    assert "too many steps" in ob.turn("Check my trip").lower()
    assert ob._openai_messages[-1]["content"] == "Check my trip"

    def _non_json_200(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>Bad Proxy</html>")

    ob2 = LLMBrain(
        InProcessApi(user="anna"),
        provider="openrouter",
        api_key="or-x",
        http_client=httpx.Client(transport=httpx.MockTransport(_non_json_200)),
    )
    assert "unreadable" in ob2.turn("Hello").lower()
    assert ob2._openai_messages[-1]["content"] == "Hello"

    def _loop_gemini(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"role": "model", "parts": [{"functionCall": {"name": "get_trip", "args": {"trip_id": "none"}}}]}}]},
        )

    gb = LLMBrain(
        InProcessApi(user="anna"),
        provider="gemini",
        api_key="gem-x",
        max_tool_rounds=2,
        http_client=httpx.Client(transport=httpx.MockTransport(_loop_gemini)),
    )
    assert "too many steps" in gb.turn("Check").lower()
    assert gb._gemini_contents[-1]["parts"][0]["text"] == "Check"

    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    monkeypatch.setattr(config, "ALLOW_DEMO_RESET", True)
    rb = LLMBrain(
        InProcessApi(user="anna"),
        provider="openrouter",
        api_key="or-x",
        http_client=httpx.Client(transport=httpx.MockTransport(_non_json_200)),
    )
    rb.trip_id = "trip_x"
    rb.pending = {"token": "apr_x"}
    res, is_err = rb._invoke_tool("reset_demo_data", {})
    assert not is_err and res["ok"] is True
    assert rb.trip_id is None and rb.pending is None

    # 4. voice._ensure_wav preserves compressed audio magic bytes and wraps raw PCM.
    for sig in (b"ID3\x03\x00\x00", b"OggS\x00\x02", b"fLaC\x00\x00"):
        blob = sig + b"\x00" * 16
        assert voice._ensure_wav(blob, "") == blob
        assert voice._ensure_wav(blob, "audio/mpeg") == blob
    wav = voice._ensure_wav(b"\x00\x01" * 100, "audio/L16;rate=24000")
    assert wav.startswith(b"RIFF")
