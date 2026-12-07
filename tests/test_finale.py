"""The finale, end to end: one trip, two changes of mind, one cancellation.

Asserts the exact rupee figures, not just "it ran". If any of these numbers drift,
the summary a judge hears is wrong, so they are pinned here. Every money-moving
step also proves it went through an explicit approval token.
"""

from __future__ import annotations

import json

from app import db, tools
from app.money import format_inr


def _call(name: str, **args):
    return tools.call_tool(name, args)


def _approve(trip_id: str, action: str, target_id: str) -> str:
    return _call(
        "request_approval", trip_id=trip_id, action=action, target_id=target_id
    )["approval_token"]


def test_finale_replay(env):
    trip = _call(
        "create_trip",
        user_id="anna",
        origin="Delhi",
        destination="Mumbai",
        start_date="2026-05-01",
        end_date="2026-05-04",
        budget_rupees="40000",
        preferences={"flight_preference": "morning"},
    )
    trip_id = trip["trip_id"]
    assert trip["money"]["initial_budget_paise"] == 4_000_000

    # Search + recommend.
    flights = _call("search_flights", trip_id=trip_id)
    assert flights["recommended"]["item_id"] == "DG101", "morning preference should pick DG101"
    assert flights["recommended"]["price_paise"] == 1_200_000
    assert set(flights["pareto_ids"]) <= {i["item_id"] for i in flights["ranked"]}
    assert all("capacity_remaining" in item for item in flights["ranked"])

    held = _call("hold_flight", trip_id=trip_id, quote_id=flights["recommended"]["quote_id"])
    _call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_approve(trip_id, "confirm_flight", held["booking_id"]),
    )

    hotels = _call("search_hotels", trip_id=trip_id)
    sunshine = next(i for i in hotels["ranked"] if i["item_id"] == "Hotel Sunshine")
    assert sunshine["price_paise"] == 1_500_000
    hotel_hold = _call("hold_hotel", trip_id=trip_id, quote_id=sunshine["quote_id"])
    _call(
        "confirm_hotel",
        trip_id=trip_id,
        booking_id=hotel_hold["booking_id"],
        approval_token=_approve(trip_id, "confirm_hotel", hotel_hold["booking_id"]),
    )

    activities = _call("search_activities", trip_id=trip_id, date="2026-05-02")
    tour = next(i for i in activities["ranked"] if i["item_id"] == "Mumbai City Tour")
    tour_booking = _call(
        "book_activity",
        trip_id=trip_id,
        quote_id=tour["quote_id"],
        approval_token=_approve(trip_id, "book_activity", tour["quote_id"]),
    )

    money = _call("get_budget", trip_id=trip_id)["money"]
    assert money["remaining_budget_paise"] == 1_000_000, money

    # Change 1: earlier flight.
    flights2 = _call("search_flights", trip_id=trip_id)
    xt303 = next(i for i in flights2["ranked"] if i["item_id"] == "XT303")
    flight_swap = _call(
        "change_flight",
        trip_id=trip_id,
        quote_id=xt303["quote_id"],
        approval_token=_approve(trip_id, "change_flight", xt303["quote_id"]),
    )
    assert flight_swap["previous_booking"]["refund_paise"] == 1_200_000
    assert flight_swap["new_booking"]["price_paise"] == 1_300_000
    assert flight_swap["price_delta_paise"] == 100_000
    assert flight_swap["money"]["remaining_budget_paise"] == 900_000

    # Change 2: cheaper hotel, and the hotel cancellation fee applies.
    hotels2 = _call("search_hotels", trip_id=trip_id)
    ocean = next(i for i in hotels2["ranked"] if i["item_id"] == "Hotel OceanView")
    hotel_swap = _call(
        "change_hotel",
        trip_id=trip_id,
        quote_id=ocean["quote_id"],
        approval_token=_approve(trip_id, "change_hotel", ocean["quote_id"]),
    )
    assert hotel_swap["previous_booking"]["penalty_paise"] == 50_000
    assert hotel_swap["previous_booking"]["refund_paise"] == 1_450_000
    assert hotel_swap["new_booking"]["price_paise"] == 1_350_000
    assert hotel_swap["money"]["remaining_budget_paise"] == 1_000_000

    # Final cancellation.
    cancelled = _call(
        "cancel_activity",
        trip_id=trip_id,
        booking_id=tour_booking["booking_id"],
        approval_token=_approve(trip_id, "cancel_activity", tour_booking["booking_id"]),
    )
    assert cancelled["penalty_paise"] == 0
    assert cancelled["refund_paise"] == 300_000

    ledger_view = _call("get_ledger", trip_id=trip_id)
    assert ledger_view["verification"]["ok"], ledger_view["verification"]["problems"]

    money = _call("get_budget", trip_id=trip_id)["money"]
    assert money["committed_paise"] == 2_650_000  # Rs 13,000 flight + Rs 13,500 hotel
    assert money["penalties_paise"] == 50_000     # Rs 500 hotel fee
    assert money["spent_paise"] == 2_700_000
    assert money["refunds_settled_paise"] == 2_950_000  # 12,000 + 14,500 + 3,000
    assert money["remaining_budget_paise"] == 1_300_000
    assert money["reconciles"] and money["identity_ok"]
    assert format_inr(money["spent_paise"]) == "\u20b927,000.00"
    assert format_inr(money["remaining_budget_paise"]) == "\u20b913,000.00"

    itinerary = _call("get_itinerary", trip_id=trip_id)
    active_kinds = sorted(b["kind"] for b in itinerary["bookings"] if b["status"] in ("held", "confirmed"))
    assert active_kinds == ["flight", "hotel"]

    # Certificate: signs, verifies, and refuses a single edited rupee.
    cert = _call("issue_certificate", trip_id=trip_id)
    verified = _call(
        "verify_certificate",
        payload=cert["payload"],
        signature_b64=cert["signature_b64"],
        public_key_pem=cert["public_key_pem"],
    )
    assert verified["valid"] is True

    tampered = json.loads(json.dumps(cert["payload"]))
    tampered["money"]["remaining_budget_paise"] += 100
    bad = _call(
        "verify_certificate",
        payload=tampered,
        signature_b64=cert["signature_b64"],
        public_key_pem=cert["public_key_pem"],
    )
    assert bad["valid"] is False

    exported = _call("export_certificate", trip_id=trip_id)
    # The signed document travels with the answer; a server-only path is useless
    # to a remote MCP client.
    assert exported["delivery"] == "inline"
    assert exported["certificate"]["signature_b64"] == cert["signature_b64"]
    assert exported["verified_locally"] is True
    assert "no email" in exported["spoken"].lower()

    with db.transaction() as conn:
        assert db.verify_ledger(conn, trip_id)["ok"]


def test_over_budget_change_is_refused_before_any_money_moves(env):
    trip = _call(
        "create_trip",
        user_id="anna",
        origin="Delhi",
        destination="Mumbai",
        start_date="2026-05-01",
        end_date="2026-05-04",
        budget_rupees="13000",
    )
    trip_id = trip["trip_id"]
    flights = _call("search_flights", trip_id=trip_id)
    cheap = next(i for i in flights["ranked"] if i["item_id"] == "SG202")
    held = _call("hold_flight", trip_id=trip_id, quote_id=cheap["quote_id"])
    _call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_approve(trip_id, "confirm_flight", held["booking_id"]),
    )

    pricey = next(i for i in flights["ranked"] if i["item_id"] == "UK505")
    import pytest

    from app.errors import OverBudget

    with pytest.raises(OverBudget):
        _call(
            "change_flight",
            trip_id=trip_id,
            quote_id=pricey["quote_id"],
            approval_token=_approve(trip_id, "change_flight", pricey["quote_id"]),
        )

    money = _call("get_budget", trip_id=trip_id)["money"]
    assert money["committed_paise"] == 1_150_000  # unchanged
    assert money["penalties_paise"] == 0
    assert money["refunds_settled_paise"] == 0
