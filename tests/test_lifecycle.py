"""Booking lifecycle: budget refusal, idempotency, expiry, illegal transitions."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app import db, tools
from app.errors import AlreadyFinal, HoldExpired, InvalidState, OverBudget, QuoteExpired


def _call(name: str, **args):
    return tools.call_tool(name, args)


def _trip(budget_rupees=40_000) -> str:
    trip = _call(
        "create_trip",
        user_id="anna",
        origin="Delhi",
        destination="Mumbai",
        start_date="2026-05-01",
        end_date="2026-05-04",
        budget_rupees=budget_rupees,
    )
    return trip["trip_id"]


def _quote(item_id: str, kind: str = "flight") -> tuple[str, dict]:
    results = _call("search_flights", trip_id=TRIP_ID)
    item = next(i for i in results["ranked"] if i["item_id"] == item_id)
    return item["quote_id"], item


def _approve(trip_id: str, action: str, target_id: str) -> str:
    return _call(
        "request_approval", trip_id=trip_id, action=action, target_id=target_id
    )["approval_token"]


TRIP_ID = ""


def _fresh_trip(budget_rupees=40_000) -> str:
    global TRIP_ID
    TRIP_ID = _trip(budget_rupees)
    return TRIP_ID


def test_over_budget_is_refused_with_shortfall(env):
    trip_id = _fresh_trip(5_000)
    quote_id, item = _quote("DG101")
    with pytest.raises(OverBudget) as excinfo:
        _call("hold_flight", trip_id=trip_id, quote_id=quote_id)
    payload = excinfo.value.to_payload()
    assert payload["code"] == "OverBudget"
    # Rs 12,000 flight against a Rs 5,000 budget: Rs 7,000 short.
    assert payload["details"]["shortfall_paise"] == 700_000
    assert "7,000" in payload["message"]


def test_duplicate_hold_with_same_key_charges_once(env):
    trip_id = _fresh_trip()
    quote_id, _ = _quote("DG101")
    first = _call("hold_flight", trip_id=trip_id, quote_id=quote_id, idempotency_key="retry-1")
    second = _call("hold_flight", trip_id=trip_id, quote_id=quote_id, idempotency_key="retry-1")
    assert second["booking_id"] == first["booking_id"]
    assert second.get("replayed") is True

    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM entries WHERE trip_id = ? AND kind = 'HOLD'", (trip_id,)
        ).fetchone()
        held = conn.execute(
            "SELECT balance_paise FROM accounts WHERE trip_id = ? AND name = 'held'", (trip_id,)
        ).fetchone()
    assert rows["n"] == 1
    assert int(held["balance_paise"]) == 1_200_000


def test_second_active_flight_is_a_conflict(env):
    trip_id = _fresh_trip()
    quote_id, _ = _quote("DG101")
    _call("hold_flight", trip_id=trip_id, quote_id=quote_id)
    quote_id2, _ = _quote("SG202")
    with pytest.raises(Exception) as excinfo:
        _call("hold_flight", trip_id=trip_id, quote_id=quote_id2)
    assert getattr(excinfo.value, "code", "") == "Conflict"


def test_expired_hold_releases_funds(env):
    trip_id = _fresh_trip()
    quote_id, _ = _quote("DG101")
    held = _call("hold_flight", trip_id=trip_id, quote_id=quote_id)

    past = (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute("UPDATE bookings SET hold_expires_at = ? WHERE id = ?", (past, held["booking_id"]))

    itinerary = _call("get_itinerary", trip_id=trip_id)
    money = itinerary["money"]
    assert money["held_paise"] == 0
    assert money["remaining_budget_paise"] == 4_000_000

    token = _approve(trip_id, "confirm_flight", held["booking_id"])
    with pytest.raises(HoldExpired):
        _call("confirm_flight", trip_id=trip_id, booking_id=held["booking_id"], approval_token=token)


def test_cannot_confirm_twice_or_cancel_cancelled(env):
    trip_id = _fresh_trip()
    quote_id, _ = _quote("DG101")
    held = _call("hold_flight", trip_id=trip_id, quote_id=quote_id)
    token = _approve(trip_id, "confirm_flight", held["booking_id"])
    _call("confirm_flight", trip_id=trip_id, booking_id=held["booking_id"], approval_token=token)

    with pytest.raises(InvalidState):
        _call(
            "confirm_flight",
            trip_id=trip_id,
            booking_id=held["booking_id"],
            approval_token=_approve(trip_id, "confirm_flight", held["booking_id"]),
        )

    _call(
        "cancel_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_approve(trip_id, "cancel_flight", held["booking_id"]),
    )
    with pytest.raises(AlreadyFinal):
        _call(
            "cancel_flight",
            trip_id=trip_id,
            booking_id=held["booking_id"],
            approval_token=_approve(trip_id, "cancel_flight", held["booking_id"]),
        )


def test_expired_quote_is_refused(env):
    trip_id = _fresh_trip()
    quote_id, _ = _quote("DG101")
    past = (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute("UPDATE quotes SET expires_at = ? WHERE id = ?", (past, quote_id))
    with pytest.raises(QuoteExpired):
        _call("hold_flight", trip_id=trip_id, quote_id=quote_id)


def test_unknown_tool_is_rejected(env):
    _fresh_trip()
    with pytest.raises(Exception) as excinfo:
        _call("wire_money_to_me")
    assert getattr(excinfo.value, "code", "") == "InvalidInput"
