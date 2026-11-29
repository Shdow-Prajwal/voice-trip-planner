"""Tests for the expanded 30-city network and dynamic deterministic inventory."""

from __future__ import annotations

from datetime import date

import pytest

from agent.api import InProcessApi
from agent.brain import Brain
from app import db, tools
from app.errors import NoResults


def test_dynamic_route_jaipur_to_udaipur_books_and_reconciles(env):
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    reply = brain.turn(
        "Plan a three night trip from Jaipur to Udaipur starting May 1, budget thirty thousand rupees."
    )
    assert brain.trip_id is not None
    assert "udaipur" in reply.lower() or "option 1" in reply.lower()

    hold_reply = brain.turn("Book option 1.")
    assert "shall i go ahead" in hold_reply.lower()
    confirm_reply = brain.turn("Yes.")
    assert "booked." in confirm_reply.lower()

    hotels = tools.call_tool("search_hotels", {"trip_id": brain.trip_id})
    activities = tools.call_tool("search_activities", {"trip_id": brain.trip_id})
    assert len(hotels["ranked"]) == 3
    assert len(activities["ranked"]) == 3

    with db.transaction() as conn:
        assert db.verify_ledger(conn, brain.trip_id)["ok"]


def test_international_route_delhi_to_dubai_is_deterministic(env):
    trip = tools.call_tool(
        "create_trip",
        {
            "user_id": "anna",
            "origin": "Delhi",
            "destination": "Dubai",
            "start_date": "2026-06-10",
            "end_date": "2026-06-14",
            "budget_rupees": "120000",
        },
    )
    f1 = tools.call_tool("search_flights", {"trip_id": trip["trip_id"]})
    f2 = tools.call_tool("search_flights", {"trip_id": trip["trip_id"]})
    assert [(i["item_id"], i["price_paise"]) for i in f1["ranked"]] == [
        (i["item_id"], i["price_paise"]) for i in f2["ranked"]
    ]
    assert len(f1["ranked"]) == 4


def test_del_to_blr_remains_explicit_unsupported_route(env):
    trip = tools.call_tool(
        "create_trip",
        {
            "user_id": "anna",
            "origin": "Delhi",
            "destination": "Bengaluru",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": "40000",
        },
    )
    with pytest.raises(NoResults):
        tools.call_tool("search_flights", {"trip_id": trip["trip_id"]})
