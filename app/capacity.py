"""Simulated inventory capacity: seats, rooms, activity slots.

Capacity is per *item per service date* and is global across trips, so two
travelers holding the same flight genuinely compete for the same seats. A hold
reserves one unit, a confirmation keeps it, and every release path (cancel,
expiry, failed saga step) returns it.

Races are prevented by the caller's `BEGIN IMMEDIATE` transaction: the count and
the insert happen under one write lock, so two concurrent holds cannot both see
the last seat as free.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import config, db
from .errors import NotAvailable


def service_date(item: dict[str, Any]) -> str:
    stamp = item.get("depart_at") or item.get("start_at") or item.get("checkin") or ""
    return str(stamp)[:10]


def total_for(kind: str) -> int:
    if config.PUBLIC_MCP and not config._CAPACITY_OVERRIDES.get(kind, False):
        return max(50, int(config.CAPACITY_BY_KIND.get(kind, 1)))
    return int(config.CAPACITY_BY_KIND.get(kind, 1))


def _key(item: dict[str, Any]) -> tuple[str, str]:
    return str(item["item_id"]), service_date(item)


def usage(conn: sqlite3.Connection, item_id: str, day: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM capacity_reservations "
        "WHERE item_id = ? AND service_date = ? AND state IN ('held','confirmed')",
        (item_id, day),
    ).fetchone()
    return int(row["n"])


def availability(conn: sqlite3.Connection, item: dict[str, Any]) -> dict[str, Any]:
    item_id, day = _key(item)
    total = total_for(str(item.get("kind", "")))
    used = usage(conn, item_id, day)
    return {
        "capacity_total": total,
        "capacity_used": used,
        "capacity_remaining": max(total - used, 0),
        "service_date": day,
    }


def annotate(conn: sqlite3.Connection, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach live capacity to search results, so "last seat" is visible before a hold."""
    for item in results:
        item.update(availability(conn, item))
    return results


def reserve(conn: sqlite3.Connection, item: dict[str, Any], booking_id: str) -> None:
    item_id, day = _key(item)
    kind = str(item.get("kind", ""))
    total = total_for(kind)
    used = usage(conn, item_id, day)
    if used >= total:
        raise NotAvailable(
            f"the last {kind} on {day} was taken while you were deciding; "
            f"nothing has been reserved and no money has moved",
            item_id=item_id,
            service_date=day,
            capacity_total=total,
            capacity_remaining=0,
            hint="search again for the next available option",
        )
    conn.execute(
        "INSERT INTO capacity_reservations(booking_id, item_id, service_date, kind, state, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (booking_id, item_id, day, kind, "held", db.utcnow()),
    )


def promote(conn: sqlite3.Connection, booking_id: str) -> None:
    conn.execute(
        "UPDATE capacity_reservations SET state = 'confirmed' WHERE booking_id = ?",
        (booking_id,),
    )


def release(conn: sqlite3.Connection, booking_id: str) -> None:
    conn.execute("DELETE FROM capacity_reservations WHERE booking_id = ?", (booking_id,))
