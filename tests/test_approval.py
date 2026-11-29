"""The spoken-confirmation gate.

Every test here is a way a model could commit money without the traveler having
actually agreed to *that* price, *that* booking, *then*.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app import db, tools
from app.errors import NotApproved


def _call(name: str, **args):
    return tools.call_tool(name, args)


def _trip(user: str = "anna", budget: int = 40_000) -> str:
    return _call(
        "create_trip",
        user_id=user,
        origin="Delhi",
        destination="Mumbai",
        start_date="2026-05-01",
        end_date="2026-05-04",
        budget_rupees=budget,
    )["trip_id"]


def _flight_quote(trip_id: str, item_id: str = "DG101") -> str:
    results = _call("search_flights", trip_id=trip_id)
    return next(i for i in results["ranked"] if i["item_id"] == item_id)["quote_id"]


def _hold_flight(trip_id: str, item_id: str = "DG101") -> dict:
    return _call("hold_flight", trip_id=trip_id, quote_id=_flight_quote(trip_id, item_id))


def test_confirm_without_a_token_moves_no_money(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)

    with pytest.raises(NotApproved) as excinfo:
        _call("confirm_flight", trip_id=trip_id, booking_id=held["booking_id"])
    assert excinfo.value.code == "NotApproved"

    money = _call("get_budget", trip_id=trip_id)["money"]
    assert money["committed_paise"] == 0
    assert money["held_paise"] == 1_200_000
    assert money["reconciles"]


def test_token_is_bound_to_the_action(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    token = _call(
        "request_approval",
        trip_id=trip_id,
        action="cancel_flight",
        target_id=held["booking_id"],
    )["approval_token"]

    with pytest.raises(NotApproved) as excinfo:
        _call(
            "confirm_flight",
            trip_id=trip_id,
            booking_id=held["booking_id"],
            approval_token=token,
        )
    assert excinfo.value.details["expected_action"] == "cancel_flight"


def test_token_is_bound_to_the_trip(env):
    anna = _trip("anna")
    bob = _trip("bob")
    anna_hold = _hold_flight(anna)
    bob_hold = _hold_flight(bob)
    token = _call(
        "request_approval",
        trip_id=anna,
        action="confirm_flight",
        target_id=anna_hold["booking_id"],
    )["approval_token"]

    with pytest.raises(NotApproved) as excinfo:
        _call(
            "confirm_flight",
            trip_id=bob,
            booking_id=bob_hold["booking_id"],
            approval_token=token,
        )
    assert "different trip" in excinfo.value.message


def test_token_expires(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    token = _call(
        "request_approval",
        trip_id=trip_id,
        action="confirm_flight",
        target_id=held["booking_id"],
    )["approval_token"]

    past = (datetime.now() - timedelta(seconds=5)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute("UPDATE approvals SET expires_at = ? WHERE id = ?", (past, token))

    with pytest.raises(NotApproved) as excinfo:
        _call(
            "confirm_flight",
            trip_id=trip_id,
            booking_id=held["booking_id"],
            approval_token=token,
        )
    assert "expired" in excinfo.value.message


def test_token_is_single_use(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    token = _call(
        "request_approval",
        trip_id=trip_id,
        action="confirm_flight",
        target_id=held["booking_id"],
    )["approval_token"]
    _call("confirm_flight", trip_id=trip_id, booking_id=held["booking_id"], approval_token=token)

    hotel_hold = _call(
        "hold_hotel",
        trip_id=trip_id,
        quote_id=_call("search_hotels", trip_id=trip_id)["ranked"][0]["quote_id"],
    )
    with pytest.raises(NotApproved) as excinfo:
        _call(
            "confirm_hotel",
            trip_id=trip_id,
            booking_id=hotel_hold["booking_id"],
            approval_token=token,
        )
    assert "already used" in excinfo.value.message


def test_a_price_change_invalidates_the_approval(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    token = _call(
        "request_approval",
        trip_id=trip_id,
        action="confirm_flight",
        target_id=held["booking_id"],
    )["approval_token"]

    # Simulate drift between "here is the price" and "book it".
    with db.transaction() as conn:
        conn.execute(
            "UPDATE bookings SET price_paise = price_paise + 100 WHERE id = ?",
            (held["booking_id"],),
        )

    with pytest.raises(NotApproved) as excinfo:
        _call(
            "confirm_flight",
            trip_id=trip_id,
            booking_id=held["booking_id"],
            approval_token=token,
        )
    assert excinfo.value.details["current_paise"] != excinfo.value.details["approved_paise"]


def test_phrase_states_the_real_price_from_the_database(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    approval = _call(
        "request_approval",
        trip_id=trip_id,
        action="confirm_flight",
        target_id=held["booking_id"],
    )
    assert approval["amount_paise"] == 1_200_000
    assert "12,000" in approval["phrase"]
    assert "Shall I go ahead" in approval["phrase"]
    assert held["title"] in approval["phrase"]


def test_a_failed_approval_does_not_consume_the_token(env):
    """A refused action rolls back, so the traveler can retry without a new phrase."""
    trip_id = _trip()
    held = _hold_flight(trip_id)
    token = _call(
        "request_approval",
        trip_id=trip_id,
        action="confirm_flight",
        target_id=held["booking_id"],
    )["approval_token"]

    # The hold expires underneath the approval; confirmation fails...
    past = (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute("UPDATE bookings SET hold_expires_at = ? WHERE id = ?", (past, held["booking_id"]))
    with pytest.raises(Exception):
        _call(
            "confirm_flight",
            trip_id=trip_id,
            booking_id=held["booking_id"],
            approval_token=token,
        )
    with db.transaction() as conn:
        row = conn.execute("SELECT consumed_at FROM approvals WHERE id = ?", (token,)).fetchone()
    assert row["consumed_at"] is None
