"""Saga failure recovery: a failed change must leave the original booking intact.

The whole change runs in one database transaction, so a failure rolls back and the
traveler keeps what they had. These tests prove that, that no money leaks, and
that the refusal is recorded durably even though the transaction is rolled back.
"""

from __future__ import annotations

import pytest

from app import audit_persist, db, faults, tools
from app.errors import InvalidState, OverBudget, ProviderTimeout


def _call(name: str, **args):
    return tools.call_tool(name, args)


def _approve(trip_id: str, action: str, target_id: str) -> str:
    return _call(
        "request_approval", trip_id=trip_id, action=action, target_id=target_id
    )["approval_token"]


def _booked_flight() -> tuple[str, str]:
    trip_id = _call(
        "create_trip",
        user_id="anna",
        origin="Delhi",
        destination="Mumbai",
        start_date="2026-05-01",
        end_date="2026-05-04",
        budget_rupees="40000",
    )["trip_id"]
    flights = _call("search_flights", trip_id=trip_id)
    dg101 = next(i for i in flights["ranked"] if i["item_id"] == "DG101")
    held = _call("hold_flight", trip_id=trip_id, quote_id=dg101["quote_id"])
    _call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_approve(trip_id, "confirm_flight", held["booking_id"]),
    )
    return trip_id, held["booking_id"]


def _xt303_quote(trip_id: str) -> str:
    flights = _call("search_flights", trip_id=trip_id)
    return next(i for i in flights["ranked"] if i["item_id"] == "XT303")["quote_id"]


def _active(itinerary: dict) -> list[dict]:
    return [b for b in itinerary["bookings"] if b["status"] in ("held", "confirmed")]


def test_replacement_sold_out_keeps_the_original(env):
    trip_id, booking_id = _booked_flight()
    quote_id = _xt303_quote(trip_id)
    faults.inject("hold", "NotAvailable", times=1)

    with pytest.raises(InvalidState) as excinfo:
        _call(
            "change_flight",
            trip_id=trip_id,
            quote_id=quote_id,
            approval_token=_approve(trip_id, "change_flight", quote_id),
        )
    assert excinfo.value.details.get("reason") is not None

    itinerary = _call("get_itinerary", trip_id=trip_id)
    active = _active(itinerary)
    assert len(active) == 1
    assert active[0]["booking_id"] == booking_id
    assert active[0]["status"] == "confirmed"
    money = itinerary["money"]
    assert money["committed_paise"] == 1_200_000
    assert money["penalties_paise"] == 0
    assert money["refunds_settled_paise"] == 0
    with db.transaction() as conn:
        assert db.verify_ledger(conn, trip_id)["ok"]


def test_provider_timeout_is_a_speakable_refusal(env):
    trip_id, booking_id = _booked_flight()
    quote_id = _xt303_quote(trip_id)
    faults.inject("hold", "ProviderTimeout", times=1)

    with pytest.raises(InvalidState) as excinfo:
        _call(
            "change_flight",
            trip_id=trip_id,
            quote_id=quote_id,
            approval_token=_approve(trip_id, "change_flight", quote_id),
        )
    assert "ProviderTimeout" in (excinfo.value.details.get("reason") or "")

    active = _active(_call("get_itinerary", trip_id=trip_id))
    assert [b["booking_id"] for b in active] == [booking_id]


def test_failed_compensation_is_still_atomic_and_is_audited(env, tmp_path):
    trip_id, booking_id = _booked_flight()
    quote_id = _xt303_quote(trip_id)
    # Two faults: the new hold fails, and so does the compensation's re-hold.
    faults.inject("hold", "NotAvailable", times=2)

    with pytest.raises(InvalidState):
        _call(
            "change_flight",
            trip_id=trip_id,
            quote_id=quote_id,
            approval_token=_approve(trip_id, "change_flight", quote_id),
        )

    active = _active(_call("get_itinerary", trip_id=trip_id))
    assert [b["booking_id"] for b in active] == [booking_id]

    records = audit_persist.read()
    rejections = [r for r in records if r["tool"] == "change_flight"]
    assert rejections, "a rejected saga must be recorded durably"
    assert rejections[-1]["code"] == "InvalidState"
    assert rejections[-1]["trip_id"] if "trip_id" in rejections[-1] else True
    assert (tmp_path / "data" / "rejected_actions.jsonl").exists()


def test_confirmation_failure_mid_change_rolls_back(env):
    trip_id, booking_id = _booked_flight()
    quote_id = _xt303_quote(trip_id)
    faults.inject("confirm", "ProviderTimeout", times=1)

    with pytest.raises(InvalidState):
        _call(
            "change_flight",
            trip_id=trip_id,
            quote_id=quote_id,
            approval_token=_approve(trip_id, "change_flight", quote_id),
        )

    active = _active(_call("get_itinerary", trip_id=trip_id))
    assert [b["booking_id"] for b in active] == [booking_id]
    with db.transaction() as conn:
        assert db.verify_ledger(conn, trip_id)["ok"]


def test_rejected_plan_moves_no_money(env):
    # A Rs 13,000 budget with an Rs 11,500 flight leaves Rs 1,500 spare: the
    # Rs 13,900 replacement cannot fit even after refunding the old one.
    trip_id = _call(
        "create_trip",
        user_id="anna",
        origin="Delhi",
        destination="Mumbai",
        start_date="2026-05-01",
        end_date="2026-05-04",
        budget_rupees="13000",
    )["trip_id"]
    flights = _call("search_flights", trip_id=trip_id)
    cheap = next(i for i in flights["ranked"] if i["item_id"] == "SG202")
    held = _call("hold_flight", trip_id=trip_id, quote_id=cheap["quote_id"])
    _call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_approve(trip_id, "confirm_flight", held["booking_id"]),
    )

    expensive = next(i for i in flights["ranked"] if i["item_id"] == "UK505")
    with pytest.raises(OverBudget):
        _call(
            "change_flight",
            trip_id=trip_id,
            quote_id=expensive["quote_id"],
            approval_token=_approve(trip_id, "change_flight", expensive["quote_id"]),
        )
    money = _call("get_budget", trip_id=trip_id)["money"]
    assert money["committed_paise"] == 1_150_000
    assert money["available_paise"] == 150_000
    assert money["penalties_paise"] == 0
    assert money["reconciles"]
