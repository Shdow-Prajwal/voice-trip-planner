"""Property test: random sequences of booking actions must never break the ledger.

Hypothesis generates the action sequence; after *every* step the test recomputes
the ledger from raw postings and checks the partition identity. A bug that only
appears after, say, hold -> expire -> hold -> change -> cancel will be found by
one of these runs rather than by luck in a hand-written script.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app import config, db, tools
from app.errors import ToolError

ACTIONS = [
    "hold_flight",
    "confirm_flight",
    "cancel_flight",
    "hold_hotel",
    "confirm_hotel",
    "cancel_hotel",
    "book_activity",
    "cancel_activity",
    "expire_holds",
]


def _call(name: str, **args):
    return tools.call_tool(name, args)


def _bookings(trip_id: str) -> list[dict]:
    return _call("get_itinerary", trip_id=trip_id)["bookings"]


def _first(trip_id: str, kind: str, statuses: tuple[str, ...]) -> dict | None:
    for booking in _bookings(trip_id):
        if booking["kind"] == kind and booking["status"] in statuses:
            return booking
    return None


def _approve(trip_id: str, action: str, target_id: str) -> str:
    return _call(
        "request_approval", trip_id=trip_id, action=action, target_id=target_id
    )["approval_token"]


def _apply(action: str, trip_id: str) -> None:
    if action == "hold_flight":
        ranking = _call("search_flights", trip_id=trip_id)
        option = next(
            (i for i in ranking["ranked"] if i["capacity_remaining"] > 0), None
        )
        if option:
            _call("hold_flight", trip_id=trip_id, quote_id=option["quote_id"])
    elif action == "hold_hotel":
        ranking = _call("search_hotels", trip_id=trip_id)
        option = next(
            (i for i in ranking["ranked"] if i["capacity_remaining"] > 0), None
        )
        if option:
            _call("hold_hotel", trip_id=trip_id, quote_id=option["quote_id"])
    elif action in ("confirm_flight", "confirm_hotel"):
        kind = action.split("_")[1]
        booking = _first(trip_id, kind, ("held",))
        if booking:
            _call(
                action,
                trip_id=trip_id,
                booking_id=booking["booking_id"],
                approval_token=_approve(trip_id, action, booking["booking_id"]),
            )
    elif action in ("cancel_flight", "cancel_hotel", "cancel_activity"):
        kind = action.split("_")[1]
        booking = _first(trip_id, kind, ("held", "confirmed"))
        if booking:
            _call(
                action,
                trip_id=trip_id,
                booking_id=booking["booking_id"],
                approval_token=_approve(trip_id, action, booking["booking_id"]),
            )
    elif action == "book_activity":
        ranking = _call("search_activities", trip_id=trip_id)
        option = next(
            (i for i in ranking["ranked"] if i["capacity_remaining"] > 0), None
        )
        if option:
            _call(
                "book_activity",
                trip_id=trip_id,
                quote_id=option["quote_id"],
                approval_token=_approve(trip_id, "book_activity", option["quote_id"]),
            )
    elif action == "expire_holds":
        past = (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds")
        with db.transaction() as conn:
            conn.execute(
                "UPDATE bookings SET hold_expires_at = ? WHERE trip_id = ? AND status = 'held'",
                (past, trip_id),
            )
        _call("get_itinerary", trip_id=trip_id)


@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(sequence=st.lists(st.sampled_from(ACTIONS), max_size=10))
def test_random_sequences_keep_the_partition_exact(env, sequence):
    saved_capacity = dict(config.CAPACITY_BY_KIND)
    config.CAPACITY_BY_KIND.update({"flight": 500, "hotel": 500, "activity": 500})
    try:
        trip_id = _call(
            "create_trip",
            user_id="anna",
            origin="Delhi",
            destination="Mumbai",
            start_date="2026-05-01",
            end_date="2026-05-04",
            budget_rupees="40000",
        )["trip_id"]

        for step, action in enumerate(sequence):
            try:
                _apply(action, trip_id)
            except ToolError:
                # A refusal is a valid outcome; it must still leave the books clean.
                pass

            with db.transaction() as conn:
                check = db.verify_ledger(conn, trip_id)
            assert check["ok"], f"after {sequence[: step + 1]}: {check['problems']}"

            money = _call("get_budget", trip_id=trip_id)["money"]
            assert money["reconciles"], (sequence[: step + 1], money)
            assert money["identity_ok"]
            for bucket in ("available_paise", "held_paise", "refunds_pending_paise"):
                assert money[bucket] >= 0, (bucket, money)
    finally:
        config.CAPACITY_BY_KIND.clear()
        config.CAPACITY_BY_KIND.update(saved_capacity)
