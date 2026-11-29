"""Deferred refunds: authorised money is not spendable until it settles."""

from __future__ import annotations

import pytest

from app import config, db, tools
from app.errors import AlreadyFinal


def _call(name: str, **args):
    return tools.call_tool(name, args)


def _approve(trip_id: str, action: str, target_id: str) -> str:
    return _call(
        "request_approval", trip_id=trip_id, action=action, target_id=target_id
    )["approval_token"]


def _trip() -> str:
    return _call(
        "create_trip",
        user_id="anna",
        origin="Delhi",
        destination="Mumbai",
        start_date="2026-05-01",
        end_date="2026-05-04",
        budget_rupees="40000",
    )["trip_id"]


def _assert_partition(trip_id: str) -> None:
    with db.transaction() as conn:
        check = db.verify_ledger(conn, trip_id)
    assert check["ok"], check["problems"]


def test_pending_refund_is_not_spendable_until_it_settles(env, monkeypatch):
    monkeypatch.setattr(config, "SETTLE_REFUNDS_IMMEDIATELY", False)
    trip_id = _trip()

    hotel = _call("search_hotels", trip_id=trip_id)["ranked"]
    sunshine = next(item for item in hotel if item["item_id"] == "Hotel Sunshine")
    held = _call("hold_hotel", trip_id=trip_id, quote_id=sunshine["quote_id"])
    _call(
        "confirm_hotel",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_approve(trip_id, "confirm_hotel", held["booking_id"]),
    )
    _assert_partition(trip_id)

    cancelled = _call(
        "cancel_hotel",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_approve(trip_id, "cancel_hotel", held["booking_id"]),
    )
    assert cancelled["penalty_paise"] == 50_000
    assert cancelled["refund_status"] == "pending"
    assert "cannot be spent until it clears" in cancelled["spoken"]

    money = _call("get_budget", trip_id=trip_id)["money"]
    # Rs 40,000 - Rs 15,000 still committed? No: the booking was cancelled, so the
    # Rs 14,500 refund sits in refunds_pending and Rs 500 became a fee.
    assert money["committed_paise"] == 0
    assert money["penalties_paise"] == 50_000
    assert money["refunds_pending_paise"] == 1_450_000
    assert money["available_paise"] == 2_500_000
    assert money["remaining_budget_paise"] == 2_500_000, "pending money must not be spendable"
    assert money["refunds_settled_paise"] == 0
    assert money["reconciles"]
    _assert_partition(trip_id)

    refund_id = cancelled["refund_id"]
    settled = _call("settle_refund", trip_id=trip_id, refund_id=refund_id)
    assert settled["status"] == "settled"
    assert settled["amount_paise"] == 1_450_000

    money = _call("get_budget", trip_id=trip_id)["money"]
    assert money["refunds_pending_paise"] == 0
    assert money["available_paise"] == 3_950_000
    assert money["remaining_budget_paise"] == 3_950_000
    assert money["refunds_settled_paise"] == 1_450_000
    assert money["reconciles"]
    _assert_partition(trip_id)

    with pytest.raises(AlreadyFinal) as excinfo:
        _call("settle_refund", trip_id=trip_id, refund_id=refund_id)
    assert "already settled" in excinfo.value.message
    _assert_partition(trip_id)


def test_immediate_settlement_is_unchanged(env):
    """The default demo path: refund lands straight in available budget."""
    trip_id = _trip()
    hotel = _call("search_hotels", trip_id=trip_id)["ranked"]
    cheapest = hotel[0]
    held = _call("hold_hotel", trip_id=trip_id, quote_id=cheapest["quote_id"])
    _call(
        "confirm_hotel",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_approve(trip_id, "confirm_hotel", held["booking_id"]),
    )
    cancelled = _call(
        "cancel_hotel",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_approve(trip_id, "cancel_hotel", held["booking_id"]),
    )
    assert cancelled["refund_status"] == "settled"
    money = _call("get_budget", trip_id=trip_id)["money"]
    assert money["refunds_pending_paise"] == 0
    assert money["refunds_settled_paise"] == cancelled["refund_paise"]
    _assert_partition(trip_id)
