"""Tests for Spoken Voice PIN enforcement and Live Disruption Recovery."""

from __future__ import annotations

from datetime import date

import pytest

from agent.api import InProcessApi
from agent.brain import Brain
from app import db, tools
from app.errors import NotApproved


def test_voice_pin_blocks_missing_or_wrong_pin_without_burning_token(env):
    trip_id = tools.call_tool(
        "create_trip",
        {
            "user_id": "anna",
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": "40000",
            "preferences": {"voice_pin": "4821"},
        },
    )["trip_id"]

    # Raw hash must never leak through get_trip.
    trip_info = tools.call_tool("get_trip", {"trip_id": trip_id})
    assert trip_info["voice_pin_enabled"] is True
    assert "voice_pin_hash" not in trip_info["preferences"]

    flights = tools.call_tool("search_flights", {"trip_id": trip_id})
    dg101 = next(f for f in flights["ranked"] if f["item_id"] == "DG101")
    held = tools.call_tool("hold_flight", {"trip_id": trip_id, "quote_id": dg101["quote_id"]})
    apr = tools.call_tool(
        "request_approval",
        {"trip_id": trip_id, "action": "confirm_flight", "target_id": held["booking_id"]},
    )
    assert apr["requires_pin"] is True
    assert "voice PIN" in apr["phrase"]

    # Missing PIN fails and keeps token unconsumed.
    with pytest.raises(NotApproved) as exc_missing:
        tools.call_tool(
            "confirm_flight",
            {"trip_id": trip_id, "booking_id": held["booking_id"], "approval_token": apr["approval_token"]},
        )
    assert exc_missing.value.details.get("requires_pin") is True

    # Wrong PIN fails and keeps token unconsumed.
    with pytest.raises(NotApproved):
        tools.call_tool(
            "confirm_flight",
            {
                "trip_id": trip_id,
                "booking_id": held["booking_id"],
                "approval_token": apr["approval_token"],
                "voice_pin": "9999",
            },
        )

    # Exact spoken PIN succeeds with the same token!
    confirmed = tools.call_tool(
        "confirm_flight",
        {
            "trip_id": trip_id,
            "booking_id": held["booking_id"],
            "approval_token": apr["approval_token"],
            "voice_pin": "4821",
        },
    )
    assert confirmed["status"] == "confirmed"


def test_agent_voice_pin_dialogue_end_to_end(env):
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain.turn("Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.")
    pin_reply = brain.turn("Set my voice PIN to 4821.")
    assert "active" in pin_reply.lower()

    hold_reply = brain.turn("Book the nine AM flight.")
    assert "voice pin" in hold_reply.lower()

    # Saying yes without digits keeps confirmation pending and asks for the PIN.
    need_pin = brain.turn("Yes.")
    assert "pin" in need_pin.lower()
    assert brain.pending is not None

    done = brain.turn("Yes, 4821.")
    assert "booked." in done.lower()
    assert brain.pending is None


def test_live_disruption_evaluates_collision_and_recovers_atomically(env):
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain.turn("Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.")
    brain.turn("Book the nine AM flight.")
    brain.turn("Yes.")

    alert = brain.turn("My flight is delayed, handle the disruption.")
    assert "disruption alert" in alert.lower()
    assert "shall i go ahead" in alert.lower()
    assert brain.pending is not None

    swapped = brain.turn("Yes.")
    assert "swapped the flight" in swapped.lower()

    with db.transaction() as conn:
        assert db.verify_ledger(conn, brain.trip_id)["ok"]
