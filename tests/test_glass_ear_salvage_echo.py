"""Tests for GlassEar (VoiceSeal, TrapRadar, verify_spoken_claim), Joint Disruption Salvage, and Opt-In EchoSeal."""

from __future__ import annotations

import io
import json
import sys
import types
import wave
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from agent import voice
from agent.api import InProcessApi
from agent.llm_brain import LLMBrain
from app import config, db, faults, recommend, tools, trust_voice, xray_ui
from app.errors import InvalidState, NotApproved, NotAvailable
from app.main import app


def _trip(
    *,
    origin: str = "DEL",
    destination: str = "GOI",
    start_date: str = "2026-05-01",
    end_date: str = "2026-05-04",
    budget: str = "40000",
    preferences: dict | None = None,
) -> dict:
    args: dict = {
        "origin": origin,
        "destination": destination,
        "start_date": start_date,
        "end_date": end_date,
        "budget_rupees": budget,
    }
    if preferences is not None:
        args["preferences"] = preferences
    return tools.call_tool("create_trip", args)


def _book_flight(trip_id: str, item_id: str, depart_date: str | None = None) -> dict:
    search_args: dict = {"trip_id": trip_id}
    if depart_date:
        search_args["depart_date"] = depart_date
    fl = next(f for f in tools.call_tool("search_flights", search_args)["ranked"] if f["item_id"] == item_id)
    held = tools.call_tool("hold_flight", {"trip_id": trip_id, "quote_id": fl["quote_id"]})
    apr = tools.call_tool("request_approval", {"trip_id": trip_id, "action": "confirm_flight", "target_id": held["booking_id"]})
    return tools.call_tool(
        "confirm_flight",
        {"trip_id": trip_id, "booking_id": held["booking_id"], "approval_token": apr["approval_token"]},
    )


def _book_hotel(trip_id: str, item_id: str) -> dict:
    ht = next(h for h in tools.call_tool("search_hotels", {"trip_id": trip_id})["ranked"] if h["item_id"] == item_id)
    held = tools.call_tool("hold_hotel", {"trip_id": trip_id, "quote_id": ht["quote_id"]})
    apr = tools.call_tool("request_approval", {"trip_id": trip_id, "action": "confirm_hotel", "target_id": held["booking_id"]})
    return tools.call_tool(
        "confirm_hotel",
        {"trip_id": trip_id, "booking_id": held["booking_id"], "approval_token": apr["approval_token"]},
    )


def _book_activity(trip_id: str, item_id: str, day: str) -> dict:
    act = next(a for a in tools.call_tool("search_activities", {"trip_id": trip_id, "date": day})["ranked"] if a["item_id"] == item_id)
    apr = tools.call_tool("request_approval", {"trip_id": trip_id, "action": "book_activity", "target_id": act["quote_id"]})
    return tools.call_tool(
        "book_activity",
        {"trip_id": trip_id, "quote_id": act["quote_id"], "approval_token": apr["approval_token"]},
    )


def test_glass_ear_voice_seal_canonical_equation_and_xray_sync(env, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    created = _trip(origin="DEL", destination="BOM", budget="40000")
    tid = created["trip_id"]
    assert created["spoken_equation"] == "Budget ₹40,000 equals ₹40,000 left."

    fl = next(f for f in tools.call_tool("search_flights", {"trip_id": tid})["ranked"] if f["item_id"] == "DG101")
    held = tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": fl["quote_id"]})
    assert held["spoken_equation"] == "Budget ₹40,000 minus held ₹12,000 equals ₹28,000 left."

    apr = tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_flight", "target_id": held["booking_id"]})
    conf = tools.call_tool("confirm_flight", {"trip_id": tid, "booking_id": held["booking_id"], "approval_token": apr["approval_token"]})
    assert conf["spoken_equation"] == "Budget ₹40,000 minus booked ₹12,000 equals ₹28,000 left."

    got = tools.call_tool("get_trip", {"trip_id": tid})
    led = tools.call_tool("get_ledger", {"trip_id": tid})
    cert = tools.call_tool("issue_certificate", {"trip_id": tid})
    assert got["voice_seal"] == conf["voice_seal"] == led["voice_seal"] == cert["voice_seal"]
    assert got["voice_seal"] == cert["payload"]["ledger"]["voice_seal"]
    assert apr["voice_seal"] != conf["voice_seal"]  # hash chain advanced on confirm

    with TestClient(app) as client:
        snap = client.get(f"/xray/state?trip_id={tid}&token=dev-token").json()
    assert snap["active"]["voice_seal"] == led["voice_seal"]
    assert snap["active"]["spoken_equation"] == led["spoken_equation"]
    assert "VoiceSeal" in xray_ui.XRAY_HTML and "TrapRadar" in xray_ui.XRAY_HTML


def test_glass_ear_trap_radar_six_traps_and_risk_first_prefix(env, monkeypatch):
    # 1. TIGHT_BUFFER (<90m) is warning-only: booking succeeds and risk is front-loaded.
    t_tb = _trip(origin="DEL", destination="BOM", budget="40000")
    tid_tb = t_tb["trip_id"]
    _book_flight(tid_tb, "XT303")  # lands 09:10
    mct = next(a for a in tools.call_tool("search_activities", {"trip_id": tid_tb, "date": "2026-05-01"})["ranked"] if a["item_id"] == "Mumbai City Tour")
    ap_mct = tools.call_tool("request_approval", {"trip_id": tid_tb, "action": "book_activity", "target_id": mct["quote_id"]})
    assert ap_mct["phrase"].startswith("Warning:") and "50m buffer" in ap_mct["phrase"]
    assert any(t["code"] == "TIGHT_BUFFER" and t["severity"] == "warn" for t in ap_mct["trap_flags"])
    booked_mct = tools.call_tool("book_activity", {"trip_id": tid_tb, "quote_id": mct["quote_id"], "approval_token": ap_mct["approval_token"]})
    assert booked_mct["status"] == "confirmed"
    assert booked_mct["spoken"].startswith("Warning:") and "50m buffer" in booked_mct["spoken"]

    # 2. ITINERARY_COLLISION: flight arriving after booked activity (17:20 > 10:00) or after hotel checkout.
    sg202 = next(f for f in tools.call_tool("search_flights", {"trip_id": tid_tb})["ranked"] if f["item_id"] == "SG202")
    with db.transaction() as conn:
        col_traps = trust_voice.scan_traps(conn, tid_tb, action="change_flight", target_id=sg202["quote_id"])
    assert any(t["code"] == "ITINERARY_COLLISION" and t["severity"] == "high" for t in col_traps)

    t_hc = _trip(origin="DEL", destination="BOM", budget="40000")
    tid_hc = t_hc["trip_id"]
    ht_early = next(h for h in tools.call_tool("search_hotels", {"trip_id": tid_hc, "checkin": "2026-05-01", "checkout": "2026-05-02"})["ranked"])
    tools.call_tool("hold_hotel", {"trip_id": tid_hc, "quote_id": ht_early["quote_id"]})
    fl_d3 = next(f for f in tools.call_tool("search_flights", {"trip_id": tid_hc, "depart_date": "2026-05-03"})["ranked"])
    with db.transaction() as conn:
        hc_traps = trust_voice.scan_traps(conn, tid_hc, action="hold_flight", target_id=fl_d3["quote_id"])
    assert any(t["code"] == "ITINERARY_COLLISION" and "checkout" in t["clause"] for t in hc_traps)

    # 3. PENALTY_TRAP on hotel hold/confirm + 4. EXPIRY_CLIFF (<90s left) + 5. PREFERENCE_DRIFT.
    t_pref = _trip(
        origin="DEL",
        destination="BOM",
        budget="40000",
        preferences={"min_hotel_rating": 4, "flight_preference": "morning"},
    )
    tid_p = t_pref["trip_id"]
    tools.call_tool("search_hotels", {"trip_id": tid_p})
    with db.transaction() as conn:
        q_3star = conn.execute(
            "SELECT id FROM quotes WHERE trip_id = ? AND item_id = 'Hotel OceanView' ORDER BY rowid DESC LIMIT 1",
            (tid_p,),
        ).fetchone()["id"]
    held_h = tools.call_tool("hold_hotel", {"trip_id": tid_p, "quote_id": q_3star})
    assert held_h["spoken"].startswith("Warning:")
    assert any(t["code"] == "PENALTY_TRAP" for t in held_h["trap_flags"])
    assert any(t["code"] == "PREFERENCE_DRIFT" and "3-star" in t["clause"] for t in held_h["trap_flags"])

    ap_h = tools.call_tool("request_approval", {"trip_id": tid_p, "action": "confirm_hotel", "target_id": held_h["booking_id"]})
    assert ap_h["phrase"].startswith("Warning:") and "500" in ap_h["phrase"]

    # Afternoon flight triggers PREFERENCE_DRIFT against flight_preference='morning'; short hold triggers EXPIRY_CLIFF.
    sg_p = next(f for f in tools.call_tool("search_flights", {"trip_id": tid_p})["ranked"] if f["item_id"] == "SG202")
    held_f = tools.call_tool("hold_flight", {"trip_id": tid_p, "quote_id": sg_p["quote_id"]})
    soon = db.expires_after(45)
    with db.transaction() as conn:
        conn.execute("UPDATE bookings SET hold_expires_at = ? WHERE id = ?", (soon, held_f["booking_id"]))
        drift_expiry_traps = trust_voice.scan_traps(conn, tid_p)
    codes = {t["code"] for t in drift_expiry_traps}
    assert {"PENALTY_TRAP", "PREFERENCE_DRIFT", "EXPIRY_CLIFF"} <= codes

    # 6. REFUND_LOCKUP under SETTLE_REFUNDS_IMMEDIATELY=False + SILENT_DEFAULT when budget omitted.
    monkeypatch.setattr(config, "SETTLE_REFUNDS_IMMEDIATELY", False)
    t_lock = tools.call_tool("create_trip", {"origin": "DEL", "destination": "GOI"})
    assert t_lock["budget_defaulted"] is True
    assert any(t["code"] == "SILENT_DEFAULT" for t in t_lock["trap_flags"])
    tid_l = t_lock["trip_id"]
    b_fl = _book_flight(tid_l, "SG606")
    ap_can = tools.call_tool("request_approval", {"trip_id": tid_l, "action": "cancel_flight", "target_id": b_fl["booking_id"]})
    assert any(t["code"] == "REFUND_LOCKUP" for t in ap_can["trap_flags"])
    can_res = tools.call_tool("cancel_flight", {"trip_id": tid_l, "booking_id": b_fl["booking_id"], "approval_token": ap_can["approval_token"]})
    assert can_res["refund_status"] == "pending"
    assert any(t["code"] == "REFUND_LOCKUP" for t in can_res["trap_flags"])


def test_glass_ear_verify_spoken_claim_exact_and_drift(env, monkeypatch):
    t_ge = _trip(origin="DEL", destination="GOI", budget="40000")
    tid = t_ge["trip_id"]
    conf_h = _book_hotel(tid, "Palm Bay Inn")  # ₹13,500 (3 nights * 4,500)
    fl_vk = next(f for f in tools.call_tool("search_flights", {"trip_id": tid})["ranked"] if f["item_id"] == "VK303")
    tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": fl_vk["quote_id"]})  # ₹13,000 held
    budget_info = tools.call_tool("get_budget", {"trip_id": tid})

    ok = tools.call_tool(
        "verify_spoken_claim",
        {
            "trip_id": tid,
            "claimed_spent_rupees": str(conf_h["price_paise"] // 100),
            "claimed_remaining_rupees": str(budget_info["money"]["remaining_budget_paise"] // 100),
            "claimed_destination": "Goa",
            "claimed_seal": budget_info["voice_seal"],
        },
    )
    assert ok["verified"] is True
    assert ok["discrepancies"] == []

    # Claiming unallocated (ignoring ₹13k hold), wrong destination, wrong seal, and false fee-free are all caught.
    bad = tools.call_tool(
        "verify_spoken_claim",
        {
            "trip_id": tid,
            "claimed_spent_rupees": "10000",
            "claimed_remaining_rupees": str(budget_info["money"]["unallocated_paise"] // 100),
            "claimed_destination": "Guwahati",
            "claimed_seal": "Wrong-99",
            "claimed_fee_free": True,
        },
    )
    assert bad["verified"] is False
    assert len(bad["discrepancies"]) == 5
    joined = " ".join(bad["discrepancies"])
    assert "escrow" in joined
    assert "Guwahati" in joined and "Goa, West Coast (G-O-I)" in joined
    assert "Wrong-99" in joined

    # Also catches claiming unsettled pending refund as spendable remaining.
    monkeypatch.setattr(config, "SETTLE_REFUNDS_IMMEDIATELY", False)
    t_pend = _trip(origin="DEL", destination="BOM", budget="40000")
    tid_p = t_pend["trip_id"]
    bf = _book_flight(tid_p, "DG101")
    ap_c = tools.call_tool("request_approval", {"trip_id": tid_p, "action": "cancel_flight", "target_id": bf["booking_id"]})
    tools.call_tool("cancel_flight", {"trip_id": tid_p, "booking_id": bf["booking_id"], "approval_token": ap_c["approval_token"]})
    pend_claim = tools.call_tool("verify_spoken_claim", {"trip_id": tid_p, "claimed_remaining_rupees": "40000"})
    assert pend_claim["verified"] is False
    assert "pending refunds" in pend_claim["discrepancies"][0]


def test_joint_disruption_salvage_tiers_1_to_3_fault_rollback_and_deferred_liquidity(env, monkeypatch):
    # Tier 1 (drop_colliding_activity) + simulated mid-salvage fault rollback + same-token retry.
    t_t1 = _trip(origin="DEL", destination="GOI", budget="15000")["trip_id"]
    _book_flight(t_t1, "SG606")  # ₹10,500
    _book_activity(t_t1, "Dudhsagar Falls Day Trip", "2026-05-02")  # ₹3,500 -> ₹1,000 free

    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 1)
    t_blk = _trip(origin="DEL", destination="GOI", budget="40000")["trip_id"]
    ki_q = next(f for f in tools.call_tool("search_flights", {"trip_id": t_blk})["ranked"] if f["item_id"] == "KI202")["quote_id"]
    tools.call_tool("hold_flight", {"trip_id": t_blk, "quote_id": ki_q})

    dis_none = tools.call_tool("simulate_disruption", {"trip_id": t_t1, "kind": "flight", "cancelled": True})
    assert dis_none["recommended_replacement"] is None
    assert dis_none["salvage_hint"] is not None

    salv1 = tools.call_tool("solve_disruption_salvage", {"trip_id": t_t1, "kind": "flight", "cancelled": True})
    assert salv1["feasible"] is True
    plan1 = salv1["recommended_plan"]
    assert plan1["tier"] == 2  # SG606 + Dudhsagar freed for AI101/VK303
    assert "Dudhsagar Falls Day Trip" in plan1["sacrificed_items"]

    # Tier 1 (drop_colliding_activity): XT303 cancelled on 2026-05-20; AI404/SG202/UK505 sold out,
    # leaving only DG101 (arrives 11:15 > 10:00 Mumbai City Tour), so dropping the colliding tour fixes it.
    t_t1_strict = _trip(
        origin="DEL", destination="BOM", start_date="2026-05-20", end_date="2026-05-23", budget="30000"
    )["trip_id"]
    _book_flight(t_t1_strict, "XT303")
    _book_activity(t_t1_strict, "Mumbai City Tour", "2026-05-20")
    for code in ("AI404", "SG202", "UK505"):
        t_blk_bom = _trip(
            origin="DEL", destination="BOM", start_date="2026-05-20", end_date="2026-05-23", budget="50000"
        )["trip_id"]
        q = next(f for f in tools.call_tool("search_flights", {"trip_id": t_blk_bom})["ranked"] if f["item_id"] == code)["quote_id"]
        tools.call_tool("hold_flight", {"trip_id": t_blk_bom, "quote_id": q})
    salv_tier1 = tools.call_tool("solve_disruption_salvage", {"trip_id": t_t1_strict, "kind": "flight", "cancelled": True})
    assert salv_tier1["feasible"] is True
    assert salv_tier1["recommended_plan"]["tier"] == 1
    assert salv_tier1["recommended_plan"]["tier_label"] == "drop_colliding_activity"

    # Fault mid-execute_salvage_plan rolls back completely, preserving both bookings and the approval token!
    ap1 = tools.call_tool("request_approval", {"trip_id": t_t1, "action": "execute_salvage", "target_id": plan1["plan_id"]})
    faults.inject("hold", "NotAvailable", times=1)
    with pytest.raises(NotAvailable):
        tools.call_tool("execute_salvage_plan", {"trip_id": t_t1, "plan_id": plan1["plan_id"], "approval_token": ap1["approval_token"]})
    assert len(tools.call_tool("get_itinerary", {"trip_id": t_t1})["active_booking_ids"]) == 2

    exec1 = tools.call_tool("execute_salvage_plan", {"trip_id": t_t1, "plan_id": plan1["plan_id"], "approval_token": ap1["approval_token"]})
    assert exec1["money"]["reconciles"] is True
    assert any(b["item_id"] in ("AI101", "VK303") for b in exec1["new_bookings"])
    with db.transaction() as conn:
        assert db.verify_ledger(conn, t_t1)["ok"] is True
    # Re-executing consumed plan fails cleanly.
    with pytest.raises(InvalidState):
        tools.call_tool("execute_salvage_plan", {"trip_id": t_t1, "plan_id": plan1["plan_id"], "approval_token": ap1["approval_token"]})

    # Tier 2 (drop_activity_for_budget): non-colliding day-2 Sunset Cruise (₹1,200) dropped to afford AI101 (₹12,500), keeping Beach Hopping Tour (₹2,500).
    t_t2 = _trip(origin="DEL", destination="GOI", budget="15500")["trip_id"]
    _book_flight(t_t2, "SG606")  # ₹10,500
    _book_activity(t_t2, "Beach Hopping Tour", "2026-05-02")  # ₹2,500
    _book_activity(t_t2, "Sunset Cruise", "2026-05-02")  # ₹1,200 -> ₹1,300 free; KI202 already sold out above!
    salv2 = tools.call_tool("solve_disruption_salvage", {"trip_id": t_t2, "kind": "flight", "cancelled": True})
    assert salv2["feasible"] is True
    p2 = salv2["recommended_plan"]
    assert p2["tier"] == 2 and p2["tier_label"] == "drop_activity_for_budget"
    assert p2["sacrificed_items"] == ["Sunset Cruise"]
    ap2 = tools.call_tool("request_approval", {"trip_id": t_t2, "action": "execute_salvage", "target_id": p2["plan_id"]})
    ex2 = tools.call_tool("execute_salvage_plan", {"trip_id": t_t2, "plan_id": p2["plan_id"], "approval_token": ap2["approval_token"]})
    assert ex2["money"]["reconciles"] is True
    assert any(b["title"] == "Beach Hopping Tour" and b["status"] == "confirmed" for b in ex2["itinerary"]["bookings"])

    # Tier 3 (downgrade_hotel): SeaView Resort (5-star, ₹27,000) -> Palm Bay Inn (3-star, ₹13,500) frees funds for AI101; preserve_stars=True refuses downgrade.
    t_t3 = _trip(origin="DEL", destination="GOI", start_date="2026-05-10", end_date="2026-05-13", budget="39000")["trip_id"]
    _book_flight(t_t3, "SG606")  # ₹10,500
    _book_hotel(t_t3, "SeaView Resort")  # ₹27,000 -> ₹1,500 free
    t_blk3 = _trip(origin="DEL", destination="GOI", start_date="2026-05-10", end_date="2026-05-13", budget="40000")["trip_id"]
    ki3 = next(f for f in tools.call_tool("search_flights", {"trip_id": t_blk3})["ranked"] if f["item_id"] == "KI202")["quote_id"]
    tools.call_tool("hold_flight", {"trip_id": t_blk3, "quote_id": ki3})

    salv3_keep_stars = tools.call_tool("solve_disruption_salvage", {"trip_id": t_t3, "kind": "flight", "cancelled": True, "preserve_stars": True})
    assert salv3_keep_stars["feasible"] is False

    salv3 = tools.call_tool("solve_disruption_salvage", {"trip_id": t_t3, "kind": "flight", "cancelled": True})
    assert salv3["feasible"] is True
    p3 = salv3["recommended_plan"]
    assert p3["tier"] == 3 and p3["tier_label"] == "downgrade_hotel"
    ap3 = tools.call_tool("request_approval", {"trip_id": t_t3, "action": "execute_salvage", "target_id": p3["plan_id"]})
    ex3 = tools.call_tool("execute_salvage_plan", {"trip_id": t_t3, "plan_id": p3["plan_id"], "approval_token": ap3["approval_token"]})
    assert ex3["money"]["reconciles"] is True
    with db.transaction() as conn:
        assert db.verify_ledger(conn, t_t3)["ok"] is True

    # Deferred-refund liquidity refusal under SETTLE_REFUNDS_IMMEDIATELY=False.
    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 6)
    monkeypatch.setattr(config, "SETTLE_REFUNDS_IMMEDIATELY", False)
    t_def = _trip(origin="DEL", destination="BOM", budget="20000")["trip_id"]
    _book_flight(t_def, "DG101")
    salv_def = tools.call_tool("solve_disruption_salvage", {"trip_id": t_def, "kind": "flight", "cancelled": True})
    assert salv_def["feasible"] is False
    assert "Pending refunds cannot fund immediate rebooking until settled." in salv_def["spoken"]


def test_echo_seal_opt_in_triggers_rejections_and_valid_readbacks(env, monkeypatch):
    # 1. Default trips stay completely unaffected (requires_echo=False, no spoken_echo needed).
    t_default = _trip(origin="DEL", destination="GOI", budget="40000")["trip_id"]
    fl_def = next(f for f in tools.call_tool("search_flights", {"trip_id": t_default})["ranked"] if f["item_id"] == "SG606")
    h_def = tools.call_tool("hold_flight", {"trip_id": t_default, "quote_id": fl_def["quote_id"]})
    ap_def = tools.call_tool("request_approval", {"trip_id": t_default, "action": "confirm_flight", "target_id": h_def["booking_id"]})
    assert ap_def["requires_echo"] is False
    conf_def = tools.call_tool("confirm_flight", {"trip_id": t_default, "booking_id": h_def["booking_id"], "approval_token": ap_def["approval_token"]})
    assert conf_def["status"] == "confirmed"

    # 2. Opt-in via preferences.echo_seal=True on Goa VK303 (₹13,000): rejects missing, twin, homophone, and parrot without consuming token.
    t_echo = _trip(
        origin="DEL",
        destination="GOI",
        start_date="2026-06-10",
        end_date="2026-06-13",
        budget="50000",
        preferences={"echo_seal": True},
    )["trip_id"]
    vk = next(f for f in tools.call_tool("search_flights", {"trip_id": t_echo})["ranked"] if f["item_id"] == "VK303")
    hv = tools.call_tool("hold_flight", {"trip_id": t_echo, "quote_id": vk["quote_id"]})
    ap_e = tools.call_tool("request_approval", {"trip_id": t_echo, "action": "confirm_flight", "target_id": hv["booking_id"]})
    assert ap_e["requires_echo"] is True
    assert "thirteen thousand, not thirty thousand" in ap_e["phrase"]
    assert "Goa, West Coast (G-O-I)" in ap_e["phrase"]

    bad_echoes = [
        (None, "EchoRequired"),
        ("30,000 rupees to Goa", "AcousticMismatch"),
        ("13,000 rupees to Guwahati", "AcousticMismatch"),
        (ap_e["phrase"], "ParrotEcho"),
    ]
    for echo_val, expected_code in bad_echoes:
        call_args = {
            "trip_id": t_echo,
            "booking_id": hv["booking_id"],
            "approval_token": ap_e["approval_token"],
            "idempotency_key": "echo-k1",
        }
        if echo_val is not None:
            call_args["spoken_echo"] = echo_val
        with pytest.raises(NotApproved) as exc_info:
            tools.call_tool("confirm_flight", call_args)
        assert exc_info.value.details.get("code") == expected_code
        with db.transaction() as conn:
            row = conn.execute("SELECT consumed_at FROM approvals WHERE id = ?", (ap_e["approval_token"],)).fetchone()
            assert row["consumed_at"] is None

    conf_e = tools.call_tool(
        "confirm_flight",
        {
            "trip_id": t_echo,
            "booking_id": hv["booking_id"],
            "approval_token": ap_e["approval_token"],
            "spoken_echo": "one-three thousand G-O-I",
            "idempotency_key": "echo-k1",
        },
    )
    assert conf_e["status"] == "confirmed"

    # 3. Opt-in via request_approval(require_echo=True): ₹15,000 Hotel Sunshine Mumbai (50,000 twin rejected, "15 thousand Mumbai" passes) + 6E Jaipur.
    t_req = _trip(origin="DEL", destination="BOM", start_date="2026-07-01", end_date="2026-07-04", budget="40000")["trip_id"]
    sun = next(h for h in tools.call_tool("search_hotels", {"trip_id": t_req})["ranked"] if h["item_id"] == "Hotel Sunshine")  # 3 * ₹5,000 = ₹15,000
    hsun = tools.call_tool("hold_hotel", {"trip_id": t_req, "quote_id": sun["quote_id"]})
    ap_sun = tools.call_tool("request_approval", {"trip_id": t_req, "action": "confirm_hotel", "target_id": hsun["booking_id"], "require_echo": True})
    assert ap_sun["requires_echo"] is True
    assert "fifteen thousand, not fifty thousand" in ap_sun["phrase"]
    with pytest.raises(NotApproved) as exc_twin_15:
        tools.call_tool(
            "confirm_hotel",
            {"trip_id": t_req, "booking_id": hsun["booking_id"], "approval_token": ap_sun["approval_token"], "spoken_echo": "50,000 rupees Mumbai"},
        )
    assert exc_twin_15.value.details.get("code") == "AcousticMismatch"
    conf_sun = tools.call_tool(
        "confirm_hotel",
        {"trip_id": t_req, "booking_id": hsun["booking_id"], "approval_token": ap_sun["approval_token"], "spoken_echo": "15 thousand Mumbai"},
    )
    assert conf_sun["status"] == "confirmed"

    t_6e = _trip(origin="DEL", destination="JAI", start_date="2026-07-10", end_date="2026-07-13", budget="30000")["trip_id"]
    indigo = next(f for f in tools.call_tool("search_flights", {"trip_id": t_6e})["ranked"] if f["item_id"].startswith("6E"))
    h_6e = tools.call_tool("hold_flight", {"trip_id": t_6e, "quote_id": indigo["quote_id"]})
    ap_6e = tools.call_tool("request_approval", {"trip_id": t_6e, "action": "confirm_flight", "target_id": h_6e["booking_id"], "require_echo": True})
    assert "6-Echo-" in ap_6e["phrase"] and "Jaipur (J-A-I)" in ap_6e["phrase"]
    conf_6e = tools.call_tool(
        "confirm_flight",
        {
            "trip_id": t_6e,
            "booking_id": h_6e["booking_id"],
            "approval_token": ap_6e["approval_token"],
            "spoken_echo": f"{indigo['price_paise'] // 100} rupees 6-Echo-{indigo['item_id'][2:]}",
        },
    )
    assert conf_6e["status"] == "confirmed"

    # 4. Opt-in via TRIP_ECHO_SEAL=1 env var.
    monkeypatch.setenv("TRIP_ECHO_SEAL", "1")
    t_env = _trip(origin="DEL", destination="GOI", start_date="2026-08-01", end_date="2026-08-04", budget="30000")["trip_id"]
    fl_env = next(f for f in tools.call_tool("search_flights", {"trip_id": t_env})["ranked"] if f["item_id"] == "SG606")
    h_env = tools.call_tool("hold_flight", {"trip_id": t_env, "quote_id": fl_env["quote_id"]})
    ap_env = tools.call_tool("request_approval", {"trip_id": t_env, "action": "confirm_flight", "target_id": h_env["booking_id"]})
    assert ap_env["requires_echo"] is True
    with pytest.raises(NotApproved) as exc_env_miss:
        tools.call_tool("confirm_flight", {"trip_id": t_env, "booking_id": h_env["booking_id"], "approval_token": ap_env["approval_token"]})
    assert exc_env_miss.value.details.get("code") == "EchoRequired"

    # 5. Direct ₹15,000-to-Goa EchoSeal verifier checks ("15 thousand to Goa" / "one-five thousand G-O-I" vs 50k / Guwahati / parrot).
    spec = trust_voice.build_echo_spec(
        amount_paise=1_500_000,
        penalty_paise=0,
        accepted_amounts_paise=[1_500_000],
        entity_tokens=["goa", "goi"],
        forbidden_near_tokens=["guwahati", "gau"],
        phrase_norm=trust_voice._normalize_echo_text("Flight to Goa, West Coast (G-O-I). It costs ₹15,000 (one-five thousand). Shall I go ahead?"),
        disambiguations=["₹15,000 (one-five thousand)", "Goa, West Coast (G-O-I)"],
        prompt="Repeat the amount and destination.",
        example_reply="15 thousand to Goa",
    )
    for bad_say, code in (
        ("", "EchoRequired"),
        ("50,000 to Goa", "AcousticMismatch"),
        ("15,000 to Guwahati", "AcousticMismatch"),
        ("Flight to Goa, West Coast (G-O-I). It costs ₹15,000 (one-five thousand). Shall I go ahead?", "ParrotEcho"),
    ):
        with pytest.raises(NotApproved) as exc_direct:
            trust_voice.verify_spoken_echo(bad_say, echo_spec=spec, action="confirm_flight", requires_echo=True)
        assert exc_direct.value.details.get("code") == code
    trust_voice.verify_spoken_echo("15 thousand to Goa", echo_spec=spec, action="confirm_flight", requires_echo=True)
    trust_voice.verify_spoken_echo("one-five thousand G-O-I", echo_spec=spec, action="confirm_flight", requires_echo=True)


def test_procl_orthogonal_confirmation_locking(env):
    trip = _trip(
        origin="DEL",
        destination="GOI",
        start_date="2026-06-15",
        end_date="2026-06-18",
        budget="50000",
        preferences={"procl_lock": True},
    )
    tid = trip["trip_id"]
    vk = next(f for f in tools.call_tool("search_flights", {"trip_id": tid})["ranked"] if f["item_id"] == "VK303")
    hv = tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": vk["quote_id"]})
    apr = tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_flight", "target_id": hv["booking_id"]})

    assert apr["requires_procl"] is True
    procl = apr["procl_lock"]
    assert procl["hazard_score"] > 0.45
    assert "destination" in procl["risky_fields"]
    assert "West Coast" in procl["challenge_words"]
    assert procl["prompt"] in apr["phrase"]

    # Missing spoken_echo raises ProclRequired; twin number or wrong homophone still fails.
    with pytest.raises(NotApproved) as exc_miss:
        tools.call_tool("confirm_flight", {"trip_id": tid, "booking_id": hv["booking_id"], "approval_token": apr["approval_token"]})
    assert exc_miss.value.details.get("code") == "ProclRequired"

    with pytest.raises(NotApproved) as exc_twin:
        tools.call_tool(
            "confirm_flight",
            {
                "trip_id": tid,
                "booking_id": hv["booking_id"],
                "approval_token": apr["approval_token"],
                "spoken_echo": f"30000 {procl['challenge_words']}",
            },
        )
    assert exc_twin.value.details.get("code") == "AcousticMismatch"

    # Speaking the 2-word orthogonal semantic lock confirms without reciting digits in public!
    confirmed = tools.call_tool(
        "confirm_flight",
        {
            "trip_id": tid,
            "booking_id": hv["booking_id"],
            "approval_token": apr["approval_token"],
            "spoken_echo": procl["challenge_words"],
        },
    )
    assert confirmed["status"] == "confirmed"


def test_hdss_schedule_and_causal_closure_stress_replay(env):
    tid = _trip(origin="DEL", destination="BOM", start_date="2026-05-01", end_date="2026-05-04", budget="50000")["trip_id"]
    # Book an early morning tour that is fragile under +2h flight delay.
    acts = tools.call_tool("search_activities", {"trip_id": tid, "date": "2026-05-01"})["ranked"]
    tour = next(a for a in acts if a["item_id"] == "Mumbai City Tour")
    ap_tour = tools.call_tool("request_approval", {"trip_id": tid, "action": "book_activity", "target_id": tour["quote_id"]})
    tools.call_tool("book_activity", {"trip_id": tid, "quote_id": tour["quote_id"], "approval_token": ap_tour["approval_token"]})

    flights = tools.call_tool("search_flights", {"trip_id": tid})
    assert len(flights["hdss_schedule"]) == len(flights["ranked"])
    priorities = [r["hdss_priority"] for r in flights["hdss_schedule"]]
    assert priorities == sorted(priorities, reverse=True)
    assert 60 <= flights["recommended_hold_ttl_seconds"] <= 300
    # DG101 lands at 11:15 (collides with 10:00 tour) or check XT303 (09:15 -> +2h delay 11:15 > 10:00).
    xt303 = next(f for f in flights["ranked"] if f["item_id"] == "XT303")
    dry = tools.call_tool("preview_budget_impact", {"trip_id": tid, "action": "hold_flight", "target_id": xt303["quote_id"]})
    assert dry["stress_replay"]["worst_case_loss_paise"] > 0
    assert dry["stress_replay"]["cliff_first"] is True
    assert "+2h" in dry["stress_replay"]["stress_summary"]

    # Late-night/pre-dawn flight triggers causal closure transfer cost.
    closure = trust_voice.causal_closure_cost({"kind": "flight", "price_paise": 500_000, "depart_at": "2026-05-01T05:15:00", "arrive_at": "2026-05-01T07:30:00"})
    assert closure["induced_cost_paise"] == 150_000
    assert closure["true_cost_paise"] == 650_000

    # Scarcity unit check for recommend.rank_flights HDSS ordering.
    scarce = recommend.rank_flights(
        [
            {"item_id": "PLENTY", "number": "PLENTY", "depart_at": "2026-05-01T09:00:00", "duration_minutes": 120, "duration_label": "2h", "price_paise": 1_000_000, "price": "₹10,000", "capacity_remaining": 10},
            {"item_id": "LAST1", "number": "LAST1", "depart_at": "2026-05-01T11:00:00", "duration_minutes": 120, "duration_label": "2h", "price_paise": 1_050_000, "price": "₹10,500", "capacity_remaining": 1},
        ]
    )
    assert scarce["hdss_schedule"][0]["item_id"] == "LAST1"


def test_mmds_mental_model_diff_and_voice_branches(env, monkeypatch):
    monkeypatch.setattr(config, "ALLOW_DEMO_RESET", True)
    tid = _trip(origin="DEL", destination="BOM", start_date="2026-05-01", end_date="2026-05-04", budget="40000")["trip_id"]
    m1 = tools.call_tool("sync_mental_model", {"trip_id": tid})
    assert m1["version"] == 1
    assert "40,000 spendable left" in m1["conservation_beat"]

    fl = next(f for f in tools.call_tool("search_flights", {"trip_id": tid})["ranked"] if f["item_id"] == "DG101")
    h1 = tools.call_tool("hold_flight", {"trip_id": tid, "quote_id": fl["quote_id"]})
    a1 = tools.call_tool("request_approval", {"trip_id": tid, "action": "confirm_flight", "target_id": h1["booking_id"]})
    tools.call_tool("confirm_flight", {"trip_id": tid, "booking_id": h1["booking_id"], "approval_token": a1["approval_token"]})

    m2 = tools.call_tool("sync_mental_model", {"trip_id": tid, "save_branch": "Alpha"})
    assert m2["version"] == 2
    assert "Alpha" in m2["branches"]
    assert any("28,000" in d for d in m2["delta_from_heard"])

    ap_can = tools.call_tool("request_approval", {"trip_id": tid, "action": "cancel_flight", "target_id": h1["booking_id"]})
    tools.call_tool("cancel_flight", {"trip_id": tid, "booking_id": h1["booking_id"], "approval_token": ap_can["approval_token"]})
    m3 = tools.call_tool("sync_mental_model", {"trip_id": tid, "switch_branch": "Alpha"})
    assert any("Alpha" in d for d in m3["delta_from_heard"])
    assert any("removed" in d for d in m3["delta_from_heard"])

    tools.call_tool("reset_demo_data", {})
    with db.transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM mental_models").fetchone()[0] == 0


def test_server_direct_approval_readback_and_vad_barge_in(env, monkeypatch):
    # 1. Server-direct readback overrides LLM paraphrasing/hallucinated price when pending approval exists.
    trip_id = _trip(origin="DEL", destination="BOM", budget="40000")["trip_id"]
    fl = next(f for f in tools.call_tool("search_flights", {"trip_id": trip_id})["ranked"] if f["item_id"] == "DG101")
    state = {"round": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["round"] += 1
        if state["round"] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {"id": "c1", "type": "function", "function": {"name": "hold_flight", "arguments": json.dumps({"trip_id": trip_id, "quote_id": fl["quote_id"]})}}
                                ],
                            }
                        }
                    ]
                },
            )
        if state["round"] == 2:
            msgs = json.loads(request.content.decode("utf-8"))["messages"]
            bkg_id = json.loads(msgs[-1]["content"])["booking_id"]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {"id": "c2", "type": "function", "function": {"name": "request_approval", "arguments": json.dumps({"trip_id": trip_id, "action": "confirm_flight", "target_id": bkg_id})}}
                                ],
                            }
                        }
                    ]
                },
            )
        # LLM attempts to paraphrase / misstate the price ("about ten thousand rupees?").
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "Should I book it for about ten thousand rupees?"}}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    brain = LLMBrain(InProcessApi(user="traveler"), today=date(2026, 1, 1), provider="openrouter", api_key="or-fake", http_client=client)
    brain.trip_id = trip_id
    spoken_reply = brain.turn("Hold and confirm the morning flight.")
    assert "₹12,000" in spoken_reply
    assert "ten thousand" not in spoken_reply
    assert "Shall I go ahead?" in spoken_reply

    # Follow-up turn asking for hotels while flight approval stays pending must NOT repeat the flight approval phrase.
    hotel_reply = brain.turn("Keep that on hold and show me hotels first.")
    assert "ten thousand" in hotel_reply
    assert "Shall I go ahead?" not in hotel_reply

    # 2. VAD energy barge-in interrupts playback and runs the micro-hold cleanup callback.
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"\x00\x00" * 12000)  # 0.5s WAV
    wav = buf.getvalue()

    sound_calls: list[int] = []
    fake_winsound = types.SimpleNamespace(
        SND_MEMORY=1,
        SND_ASYNC=2,
        SND_PURGE=4,
        PlaySound=lambda data, flags: sound_calls.append(flags),
    )
    monkeypatch.setitem(sys.modules, "winsound", fake_winsound)
    reclaimed: list[bool] = []
    interrupted = voice._play_wav_windows(
        wav,
        on_interrupt=lambda: reclaimed.append(True),
        energy_probe=lambda: 0.25,
        vad_threshold=0.08,
    )
    assert interrupted is True
    assert reclaimed == [True]
    assert fake_winsound.SND_PURGE in sound_calls
