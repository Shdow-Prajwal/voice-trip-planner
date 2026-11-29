"""Temporal constraints: flights and hotel stays must be physically possible."""

from __future__ import annotations

import pytest

from app import tools
from app.errors import Conflict


def _call(name: str, **args):
    return tools.call_tool(name, args)


def _trip() -> str:
    return _call(
        "create_trip",
        user_id="anna",
        origin="Delhi",
        destination="Mumbai",
        start_date="2026-05-01",
        end_date="2026-05-04",
        budget_rupees="80000",
    )["trip_id"]


def _hold_hotel(trip_id: str, checkin: str, checkout: str) -> dict:
    ranking = _call("search_hotels", trip_id=trip_id, checkin=checkin, checkout=checkout)
    return _call("hold_hotel", trip_id=trip_id, quote_id=ranking["ranked"][0]["quote_id"])


def _flight_quote(trip_id: str, depart_date: str, item_id: str = "DG101") -> str:
    ranking = _call("search_flights", trip_id=trip_id, depart_date=depart_date)
    return next(i for i in ranking["ranked"] if i["item_id"] == item_id)["quote_id"]


def test_flight_landing_after_checkout_is_refused(env):
    trip_id = _trip()
    _hold_hotel(trip_id, "2026-05-01", "2026-05-02")
    # DG101 lands 2026-05-03 11:15, but that stay ended at 11:00 on 2026-05-02.
    with pytest.raises(Conflict) as excinfo:
        _call("hold_flight", trip_id=trip_id, quote_id=_flight_quote(trip_id, "2026-05-03"))
    assert "lands after your hotel checkout" in excinfo.value.message


def test_hotel_ending_before_flight_lands_is_refused(env):
    trip_id = _trip()
    quote_id = _flight_quote(trip_id, "2026-05-01")
    _call("hold_flight", trip_id=trip_id, quote_id=quote_id)
    # A stay that ends at 11:00 cannot be the one the 11:15 arrival checks into.
    with pytest.raises(Conflict) as excinfo:
        _hold_hotel(trip_id, "2026-04-30", "2026-05-01")
    assert "after that hotel's checkout" in excinfo.value.message


def test_flight_outside_the_trip_window_is_refused(env):
    trip_id = _trip()
    with pytest.raises(Conflict) as excinfo:
        _call("hold_flight", trip_id=trip_id, quote_id=_flight_quote(trip_id, "2026-06-01"))
    assert "outside your trip window" in excinfo.value.message


def test_consistent_flight_and_hotel_are_accepted(env):
    trip_id = _trip()
    _hold_hotel(trip_id, "2026-05-01", "2026-05-04")
    held = _call("hold_flight", trip_id=trip_id, quote_id=_flight_quote(trip_id, "2026-05-01"))
    assert held["status"] == "held"
    itinerary = _call("get_itinerary", trip_id=trip_id)
    assert {b["kind"] for b in itinerary["bookings"] if b["status"] == "held"} == {"flight", "hotel"}
    assert itinerary["money"]["reconciles"]
