"""Inventory capacity and the race for the last seat."""

from __future__ import annotations

import threading

import pytest

from app import config, db, tools
from app.errors import NotAvailable


def _call(name: str, **args):
    return tools.call_tool(name, args)


def _trip(user: str, budget: int = 40_000) -> str:
    return _call(
        "create_trip",
        user_id=user,
        origin="Delhi",
        destination="Mumbai",
        start_date="2026-05-01",
        end_date="2026-05-04",
        budget_rupees=budget,
    )["trip_id"]


def _quote(trip_id: str, item_id: str) -> str:
    results = _call("search_flights", trip_id=trip_id)
    return next(i for i in results["ranked"] if i["item_id"] == item_id)["quote_id"]


def test_search_reports_live_capacity(env):
    trip_id = _trip("anna")
    results = _call("search_flights", trip_id=trip_id)
    for item in results["ranked"]:
        assert item["capacity_total"] == config.CAPACITY_BY_KIND["flight"]
        assert item["capacity_remaining"] == item["capacity_total"]


def test_last_seat_cannot_be_double_sold(env, monkeypatch):
    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 1)
    anna = _trip("anna")
    bob = _trip("bob")
    anna_quote = _quote(anna, "DG101")
    bob_quote = _quote(bob, "DG101")

    held = _call("hold_flight", trip_id=anna, quote_id=anna_quote)
    assert held["capacity_remaining"] == 0

    with pytest.raises(NotAvailable) as excinfo:
        _call("hold_flight", trip_id=bob, quote_id=bob_quote)
    assert excinfo.value.details["capacity_remaining"] == 0

    # Bob's budget was not touched: the refusal happened before any money moved.
    money = _call("get_budget", trip_id=bob)["money"]
    assert money["held_paise"] == 0
    assert money["available_paise"] == 4_000_000

    with db.transaction() as conn:
        assert db.verify_ledger(conn, bob)["ok"]


def test_cancelling_returns_the_seat(env, monkeypatch):
    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 1)
    anna = _trip("anna")
    bob = _trip("bob")
    held = _call("hold_flight", trip_id=anna, quote_id=_quote(anna, "DG101"))

    _call(
        "cancel_flight",
        trip_id=anna,
        booking_id=held["booking_id"],
        approval_token=_call(
            "request_approval",
            trip_id=anna,
            action="cancel_flight",
            target_id=held["booking_id"],
        )["approval_token"],
    )
    # The seat is free again, so the other trip can take it.
    assert _call("hold_flight", trip_id=bob, quote_id=_quote(bob, "DG101"))


def test_expiring_a_hold_returns_the_seat(env, monkeypatch):
    from datetime import datetime, timedelta

    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 1)
    anna = _trip("anna")
    bob = _trip("bob")
    held = _call("hold_flight", trip_id=anna, quote_id=_quote(anna, "DG101"))

    past = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute("UPDATE bookings SET hold_expires_at = ? WHERE id = ?", (past, held["booking_id"]))
    _call("get_itinerary", trip_id=anna)  # triggers the expiry sweep

    assert _call("hold_flight", trip_id=bob, quote_id=_quote(bob, "DG101"))


def test_two_threads_cannot_both_take_the_last_seat(env, monkeypatch):
    """The real race: two holds issued simultaneously against one remaining seat."""
    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 1)
    trips = {"anna": _trip("anna"), "bob": _trip("bob")}
    quotes = {name: _quote(trip_id, "DG101") for name, trip_id in trips.items()}

    results: dict[str, object] = {}
    barrier = threading.Barrier(2)

    def worker(name: str) -> None:
        barrier.wait()
        try:
            results[name] = _call(
                "hold_flight", trip_id=trips[name], quote_id=quotes[name]
            )
        except Exception as exc:  # noqa: BLE001 - the refusal is the point
            results[name] = exc

    threads = [threading.Thread(target=worker, args=(name,)) for name in trips]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    successes = [value for value in results.values() if isinstance(value, dict)]
    failures = [value for value in results.values() if isinstance(value, Exception)]
    assert len(successes) == 1, results
    assert len(failures) == 1, results
    assert getattr(failures[0], "code", "") == "NotAvailable"

    with db.transaction() as conn:
        reservations = conn.execute(
            "SELECT COUNT(*) AS n FROM capacity_reservations "
            "WHERE item_id = 'DG101' AND state IN ('held','confirmed')"
        ).fetchone()["n"]
        holds = conn.execute("SELECT COUNT(*) AS n FROM entries WHERE kind = 'HOLD'").fetchone()["n"]
    assert reservations == 1
    assert holds == 1
    with db.transaction() as conn:
        assert db.verify_ledger(conn)["ok"]


def test_parallel_travellers_each_get_their_own_hold(env, monkeypatch):
    """Different travellers holding the same flight keep separate money and seats."""
    monkeypatch.setitem(config.CAPACITY_BY_KIND, "flight", 3)
    names = ["anna", "bob", "chitra"]
    trip_ids = {name: _trip(name) for name in names}
    quotes = {name: _quote(trip_id, "DG101") for name, trip_id in trip_ids.items()}

    results: dict[str, object] = {}
    barrier = threading.Barrier(len(names))

    def worker(name: str) -> None:
        barrier.wait()
        try:
            results[name] = _call(
                "hold_flight", trip_id=trip_ids[name], quote_id=quotes[name]
            )
        except Exception as exc:  # noqa: BLE001 - a refusal is a result too
            results[name] = exc

    threads = [threading.Thread(target=worker, args=(name,)) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert all(isinstance(value, dict) for value in results.values()), results
    booking_ids = {value["booking_id"] for value in results.values()}  # type: ignore[index]
    assert len(booking_ids) == len(names)

    for name in names:
        money = _call("get_budget", trip_id=trip_ids[name])["money"]
        assert money["held_paise"] == results[name]["price_paise"]  # type: ignore[index]
        assert money["committed_paise"] == 0
        assert money["reconciles"]

    with db.transaction() as conn:
        reservations = conn.execute(
            "SELECT COUNT(*) AS n FROM capacity_reservations "
            "WHERE item_id = 'DG101' AND state IN ('held','confirmed')"
        ).fetchone()["n"]
    assert reservations == len(names)
    with db.transaction() as conn:
        assert db.verify_ledger(conn)["ok"]
