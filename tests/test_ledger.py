"""Ledger properties: balance, partition identity, tamper detection."""

from __future__ import annotations

import pytest

from app import db, inventory, ledger, trips
from app.errors import LedgerError
from app.money import format_inr, rupees_to_paise


def _trip(budget_rupees=40_000) -> str:
    with db.transaction() as conn:
        trip = trips.create_trip(
            conn,
            user_id="anna",
            origin="Delhi",
            destination="Mumbai",
            start_date="2026-05-01",
            end_date="2026-05-04",
            budget_paise=rupees_to_paise(budget_rupees),
        )
    return trip["trip_id"]


def _flight_booking(conn, trip_id: str, item_id: str) -> str:
    from app import bookings

    results = inventory.search_flights("DEL", "BOM", "2026-05-01")
    inventory.attach_quotes(conn, trip_id, results)
    item = next(i for i in results if i["item_id"] == item_id)
    held = bookings.hold(conn, trip_id=trip_id, kind="flight", quote_id=item["quote_id"], idempotency_key=None)
    return held["booking_id"]


def test_opening_entry_balances(env):
    trip_id = _trip()
    with db.transaction() as conn:
        balances = ledger.balances(conn, trip_id)
        check = db.verify_ledger(conn, trip_id)
    assert balances["budget_available"] == 4_000_000
    assert balances["opening_equity"] == -4_000_000
    assert check["ok"], check["problems"]


def test_unbalanced_entry_is_refused(env):
    trip_id = _trip()
    with pytest.raises(LedgerError):
        with db.transaction() as conn:
            ledger.post(
                conn,
                trip_id=trip_id,
                kind="BUG",
                moves=[("budget_available", 100), ("held", 50)],
            )


def test_flight_hold_commit_cancel_returns_to_budget(env):
    trip_id = _trip()
    from app import bookings

    with db.transaction() as conn:
        booking_id = _flight_booking(conn, trip_id, "DG101")
        held = ledger.balances(conn, trip_id)
        assert held["held"] == 1_200_000
        assert held["budget_available"] == 2_800_000

        bookings.confirm(conn, trip_id=trip_id, booking_id=booking_id)
        committed = ledger.balances(conn, trip_id)
        assert committed["held"] == 0
        assert committed["committed"] == 1_200_000

        cancelled = bookings.cancel(conn, trip_id=trip_id, booking_id=booking_id)
        final = ledger.balances(conn, trip_id)
        money = ledger.describe(conn, trip_id)

    assert cancelled["refund_paise"] == 1_200_000
    assert cancelled["penalty_paise"] == 0
    assert final["committed"] == 0
    assert final["budget_available"] == 4_000_000
    assert money["refunds_settled_paise"] == 1_200_000
    assert money["reconciles"]


def test_hotel_cancellation_splits_refund_and_penalty(env):
    trip_id = _trip()
    from app import bookings

    with db.transaction() as conn:
        results = inventory.search_hotels("Mumbai", "2026-05-01", "2026-05-04")
        inventory.attach_quotes(conn, trip_id, results)
        sunshine = next(i for i in results if i["item_id"] == "Hotel Sunshine")
        assert sunshine["price_paise"] == 1_500_000

        held = bookings.hold(
            conn, trip_id=trip_id, kind="hotel", quote_id=sunshine["quote_id"], idempotency_key=None
        )
        bookings.confirm(conn, trip_id=trip_id, booking_id=held["booking_id"])
        cancelled = bookings.cancel(conn, trip_id=trip_id, booking_id=held["booking_id"])
        balances = ledger.balances(conn, trip_id)
        money = ledger.describe(conn, trip_id)
        check = db.verify_ledger(conn, trip_id)

    assert cancelled["penalty_paise"] == 50_000
    assert cancelled["refund_paise"] == 1_450_000
    assert balances["penalties_spent"] == 50_000
    assert balances["budget_available"] == 3_950_000
    assert money["spent_paise"] == 50_000
    assert money["remaining_budget_paise"] == 3_950_000
    assert money["refunds_settled_paise"] == 1_450_000
    assert check["ok"], check["problems"]


def test_tampered_posting_is_detected(env):
    trip_id = _trip()
    with db.transaction() as conn:
        entry_id = ledger.post(
            conn,
            trip_id=trip_id,
            kind="HOLD",
            moves=[("budget_available", -1_000_000), ("held", 1_000_000)],
        )
        conn.execute(
            "INSERT INTO postings(entry_id, trip_id, account, amount_paise, created_at) "
            "VALUES(?,?,?,?,?)",
            (entry_id, trip_id, "budget_available", 100, db.utcnow()),
        )
        check = db.verify_ledger(conn, trip_id)
    assert not check["ok"]
    assert any("does not sum to zero" in problem for problem in check["problems"])


def test_money_formatting_is_indian_grouped():
    assert format_inr(4_000_000) == "\u20b940,000.00"
    # 123,456,789 paise = Rs 12,34,567.89
    assert format_inr(123_456_789) == "\u20b912,34,567.89"
    # 1,234,567,890 paise = Rs 1,23,45,678.90 (above a crore)
    assert format_inr(1_234_567_890) == "\u20b91,23,45,678.90"
    assert format_inr(-50_000) == "-\u20b9500.00"
