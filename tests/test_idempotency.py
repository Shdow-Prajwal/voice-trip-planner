"""Idempotency: a retried request must not charge twice, and keys must not live forever."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import db, tools
from app.errors import IdempotencyConflict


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
        budget_rupees="40000",
    )["trip_id"]


def _quote(trip_id: str, item_id: str) -> str:
    ranking = _call("search_flights", trip_id=trip_id)
    return next(i for i in ranking["ranked"] if i["item_id"] == item_id)["quote_id"]


def test_reusing_a_key_with_different_arguments_is_refused(env):
    trip_id = _trip()
    first = _quote(trip_id, "DG101")
    second = _quote(trip_id, "SG202")
    _call("hold_flight", trip_id=trip_id, quote_id=first, idempotency_key="turn-7")

    with pytest.raises(IdempotencyConflict) as excinfo:
        _call("hold_flight", trip_id=trip_id, quote_id=second, idempotency_key="turn-7")
    assert excinfo.value.details["key"] == "turn-7"


def test_retention_sweep_keeps_recent_records(env):
    trip_id = _trip()
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO idempotency(scope, request_hash, response, created_at) VALUES(?,?,?,?)",
            ("hold_flight:x:old", "h", "{}", old),
        )
        conn.execute(
            "INSERT INTO idempotency(scope, request_hash, response, created_at) VALUES(?,?,?,?)",
            ("hold_flight:x:new", "h", "{}", db.utcnow()),
        )
        removed = db.sweep_idempotency(conn, hours=24)
        remaining = {
            row["scope"]
            for row in conn.execute("SELECT scope FROM idempotency").fetchall()
        }
    assert removed == 1
    assert remaining == {"hold_flight:x:new"}
