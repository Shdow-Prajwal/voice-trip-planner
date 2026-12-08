"""Booking state machine: hold -> confirm -> cancel, with expiry and money moves.

Every transition is checked against `TRANSITIONS` and every money move goes
through the ledger. A caller cannot hold the same item twice, cannot confirm an
expired hold, and cannot cancel something already final.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import capacity, config, db, faults, inventory, ledger, trips, trust_voice
from .errors import AlreadyFinal, Conflict, HoldExpired, InvalidState, NotFound
from .money import format_inr_short

TRANSITIONS: dict[str, set[str]] = {
    "held": {"confirmed", "cancelled", "expired"},
    "confirmed": {"cancelled"},
    "cancelled": set(),
    "expired": set(),
}

ACTIVE_STATUSES = ("held", "confirmed")


def _require_transition(current: str, target: str) -> None:
    if target not in TRANSITIONS.get(current, set()):
        raise InvalidState(f"cannot move a booking from {current} to {target}", current=current, target=target)


def penalty_for(kind: str, price_paise: int) -> int:
    """Cancellation fee: flat fee plus basis points, never more than the price."""
    flat = config.PENALTY_FLAT_PAISE.get(kind, 0)
    basis = config.PENALTY_BASIS_POINTS.get(kind, 0)
    penalty = flat + (price_paise * basis) // 10_000
    return min(penalty, price_paise)


def _view(row: sqlite3.Row) -> dict[str, Any]:
    details = json.loads(row["details"] or "{}")
    view = {
        "booking_id": row["id"],
        "trip_id": row["trip_id"],
        "kind": row["kind"],
        "item_id": row["item_id"],
        "title": row["title"],
        "status": row["status"],
        "start_at": row["start_at"],
        "end_at": row["end_at"],
        "price_paise": int(row["price_paise"]),
        "price": format_inr_short(int(row["price_paise"])),
        "provider_ref": row["provider_ref"],
        "hold_expires_at": row["hold_expires_at"],
    }
    view.update({k: v for k, v in details.items() if k not in view})
    return view


def get_booking(conn: sqlite3.Connection, trip_id: str, booking_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM bookings WHERE id = ? AND trip_id = ?", (booking_id, trip_id)
    ).fetchone()
    if row is None:
        raise NotFound(f"booking {booking_id} not found on this trip", booking_id=booking_id)
    return row


def find_active(conn: sqlite3.Connection, trip_id: str, kind: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM bookings WHERE trip_id = ? AND kind = ? AND status IN ('held','confirmed') "
        "ORDER BY created_at DESC LIMIT 1",
        (trip_id, kind),
    ).fetchone()


# --------------------------------------------------------------------------- #
# Expiry sweep
# --------------------------------------------------------------------------- #

def expire_holds(conn: sqlite3.Connection, trip_id: str | None = None) -> list[str]:
    """Release any hold past its TTL. Safe to call on every request."""
    now = db.local_now_iso()
    sql = "SELECT * FROM bookings WHERE status = 'held' AND hold_expires_at IS NOT NULL AND hold_expires_at < ?"
    params: tuple[Any, ...] = (now,)
    if trip_id:
        sql += " AND trip_id = ?"
        params = (now, trip_id)
    expired: list[str] = []
    for row in conn.execute(sql, params).fetchall():
        _require_transition(row["status"], "expired")
        ledger.post(
            conn,
            trip_id=row["trip_id"],
            kind="RELEASE_HOLD",
            moves=[("held", -int(row["price_paise"])), ("budget_available", int(row["price_paise"]))],
            memo=f"hold expired: {row['title']}",
            ref=row["id"],
        )
        conn.execute(
            "UPDATE bookings SET status = 'expired', updated_at = ? WHERE id = ?", (db.utcnow(), row["id"])
        )
        capacity.release(conn, row["id"])
        db.audit("booking.hold_expired", trip_id=row["trip_id"], booking_id=row["id"])
        expired.append(row["id"])
    return expired


# --------------------------------------------------------------------------- #
# Hold
# --------------------------------------------------------------------------- #

def hold(conn: sqlite3.Connection, *, trip_id: str, kind: str, quote_id: str, idempotency_key: str | None) -> dict[str, Any]:
    trips.get_row(conn, trip_id)
    expire_holds(conn, trip_id)

    item = inventory.resolve_quote(conn, trip_id, quote_id, kind)
    price = int(item["price_paise"])

    existing = find_active(conn, trip_id, kind)
    if existing is not None:
        raise Conflict(
            f"you already have a {kind} on hold or booked ({existing['title']}); "
            f"use change_{kind} or cancel it first",
            existing_booking_id=existing["id"],
            existing_status=existing["status"],
        )

    trips.assert_bookable(conn, trip_id, item)
    trips.budget_guard(conn, trip_id, price, label=item.get("name") or item.get("number") or kind)
    faults.check("hold", item_id=item["item_id"], kind=kind)

    booking_id = db.new_id("bkg")
    now = db.utcnow()
    hold_expires = db.expires_after(config.HOLD_TTL_SECONDS)
    conn.execute(
        "INSERT INTO bookings(id, trip_id, kind, item_id, title, start_at, end_at, price_paise, status, "
        "hold_expires_at, provider_ref, details, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            booking_id,
            trip_id,
            kind,
            item["item_id"],
            item.get("name") or item.get("number") or item["item_id"],
            item.get("depart_at") or item.get("start_at"),
            item.get("arrive_at") or item.get("end_at"),
            price,
            "held",
            hold_expires,
            None,
            json.dumps(item),
            now,
            now,
        ),
    )
    # Capacity is reserved inside the same transaction as the ledger post, so a
    # lost race leaves neither a hold nor a reserved seat behind.
    capacity.reserve(conn, item, booking_id)
    ledger.post(
        conn,
        trip_id=trip_id,
        kind="HOLD",
        moves=[("budget_available", -price), ("held", price)],
        memo=f"hold {kind}: {item['item_id']}",
        ref=booking_id,
        idempotency_key=idempotency_key,
    )
    db.audit("booking.held", trip_id=trip_id, booking_id=booking_id, kind=kind, price_paise=price)
    trips.refresh_status(conn, trip_id)

    view = _view(get_booking(conn, trip_id, booking_id))
    view.update(capacity.availability(conn, item))
    seal, eq, _ = trust_voice.seal_footer(conn, trip_id)
    traps = trust_voice.scan_traps(conn, trip_id)
    body = (
        f"{view['title']} held for {view['price']} (expires in {config.HOLD_TTL_SECONDS}s). "
        f"Unallocated budget is now {format_inr_short(ledger.headroom(conn, trip_id))}."
    )
    view["voice_seal"] = seal
    view["spoken_equation"] = eq
    view["trap_flags"] = traps
    view["spoken"] = trust_voice.format_risk_first(traps, body)
    return view


# --------------------------------------------------------------------------- #
# Confirm
# --------------------------------------------------------------------------- #

def confirm(conn: sqlite3.Connection, *, trip_id: str, booking_id: str) -> dict[str, Any]:
    expire_holds(conn, trip_id)
    faults.check("confirm", booking_id=booking_id)
    row = get_booking(conn, trip_id, booking_id)
    if row["status"] == "expired":
        raise HoldExpired(
            "that hold expired before confirmation; search again and I will re-hold it",
            booking_id=booking_id,
            expired_at=row["hold_expires_at"],
        )
    _require_transition(row["status"], "confirmed")
    if row["status"] == "held" and row["hold_expires_at"]:
        if db.is_expired(row["hold_expires_at"]):
            raise HoldExpired(
                "that hold expired before confirmation; search again",
                booking_id=booking_id,
            )
    price = int(row["price_paise"])
    ledger.post(
        conn,
        trip_id=trip_id,
        kind="COMMIT",
        moves=[("held", -price), ("committed", price)],
        memo=f"confirm {row['kind']}: {row['item_id']}",
        ref=booking_id,
    )
    reference = f"{row['kind'][:2].upper()}-{db.new_id('ref').split('_')[1][:10].upper()}"
    conn.execute(
        "UPDATE bookings SET status = 'confirmed', provider_ref = ?, hold_expires_at = NULL, updated_at = ? "
        "WHERE id = ?",
        (reference, db.utcnow(), booking_id),
    )
    capacity.promote(conn, booking_id)
    db.audit("booking.confirmed", trip_id=trip_id, booking_id=booking_id, provider_ref=reference)
    trips.refresh_status(conn, trip_id)

    view = _view(get_booking(conn, trip_id, booking_id))
    # The stored details snapshot was taken before the hold reserved a seat, so
    # its capacity counters are stale here. Re-read live availability.
    capacity_item = json.loads(row["details"] or "{}")
    if capacity_item:
        view.update(capacity.availability(conn, capacity_item))
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id)
    traps = trust_voice.scan_traps(conn, trip_id)
    view["voice_seal"] = seal
    view["spoken_equation"] = eq
    view["trap_flags"] = traps
    view["spoken"] = trust_voice.format_risk_first(
        traps, f"Booked. {view['title']} is confirmed, reference {reference}. {footer}"
    )
    return view


# --------------------------------------------------------------------------- #
# Activity: small ticket, no hold
# --------------------------------------------------------------------------- #

def book_activity(conn: sqlite3.Connection, *, trip_id: str, quote_id: str) -> dict[str, Any]:
    trips.get_row(conn, trip_id)
    expire_holds(conn, trip_id)
    item = inventory.resolve_quote(conn, trip_id, quote_id, "activity")
    price = int(item["price_paise"])
    trips.assert_bookable(conn, trip_id, item)
    trips.budget_guard(conn, trip_id, price, label=item["name"])
    faults.check("book", item_id=item["item_id"], kind="activity")

    booking_id = db.new_id("bkg")
    now = db.utcnow()
    conn.execute(
        "INSERT INTO bookings(id, trip_id, kind, item_id, title, start_at, end_at, price_paise, status, "
        "hold_expires_at, provider_ref, details, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            booking_id,
            trip_id,
            "activity",
            item["item_id"],
            item["name"],
            item["start_at"],
            item["end_at"],
            price,
            "confirmed",
            None,
            f"ACT-{db.new_id('ref').split('_')[1][:10].upper()}",
            json.dumps(item),
            now,
            now,
        ),
    )
    # No hold for small tickets: the money moves straight from available to committed.
    ledger.post(
        conn,
        trip_id=trip_id,
        kind="COMMIT_DIRECT",
        moves=[("budget_available", -price), ("committed", price)],
        memo=f"book activity: {item['item_id']}",
        ref=booking_id,
    )
    capacity.reserve(conn, item, booking_id)
    capacity.promote(conn, booking_id)
    db.audit("activity.booked", trip_id=trip_id, booking_id=booking_id, price_paise=price)
    trips.refresh_status(conn, trip_id)

    view = _view(get_booking(conn, trip_id, booking_id))
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id)
    traps = trust_voice.scan_traps(conn, trip_id)
    view["voice_seal"] = seal
    view["spoken_equation"] = eq
    view["trap_flags"] = traps
    view["spoken"] = trust_voice.format_risk_first(
        traps,
        f"{view['title']} booked for {view['price']}. "
        f"Unallocated budget is now {format_inr_short(ledger.headroom(conn, trip_id))}. {footer}",
    )
    return view


# --------------------------------------------------------------------------- #
# Cancel
# --------------------------------------------------------------------------- #

def cancel(
    conn: sqlite3.Connection, *, trip_id: str, booking_id: str, reason: str = "change_of_mind"
) -> dict[str, Any]:
    expire_holds(conn, trip_id)
    row = get_booking(conn, trip_id, booking_id)
    if row["status"] not in ACTIVE_STATUSES:
        raise AlreadyFinal(
            f"that booking is already {row['status']}", booking_id=booking_id, status=row["status"]
        )
    _require_transition(row["status"], "cancelled")
    faults.check("cancel", booking_id=booking_id, kind=row["kind"])

    price = int(row["price_paise"])
    kind = row["kind"]
    was_held = row["status"] == "held"
    refunded = 0
    penalty = 0

    if row["status"] == "held":
        ledger.post(
            conn,
            trip_id=trip_id,
            kind="RELEASE_HOLD",
            moves=[("held", -price), ("budget_available", price)],
            memo=f"cancel held {kind}: {row['item_id']}",
            ref=booking_id,
        )
    else:
        penalty = penalty_for(kind, price)
        refunded = price - penalty
        ledger.post(
            conn,
            trip_id=trip_id,
            kind="CANCEL_CONFIRMED",
            moves=[
                ("committed", -price),
                ("penalties_spent", penalty),
                ("refunds_pending", refunded),
            ],
            memo=f"cancel confirmed {kind}: {row['item_id']} (penalty {format_inr_short(penalty)})",
            ref=booking_id,
        )
        refund_id = db.new_id("rfd")
        status = "pending"
        settled_at = None
        if config.SETTLE_REFUNDS_IMMEDIATELY:
            if refunded > 0:
                ledger.post(
                    conn,
                    trip_id=trip_id,
                    kind="SETTLE_REFUND",
                    moves=[("refunds_pending", -refunded), ("budget_available", refunded)],
                    memo=f"refund settled for {row['item_id']}",
                    ref=booking_id,
                )
            status = "settled"
            settled_at = db.utcnow()
        conn.execute(
            "INSERT INTO refunds(id, trip_id, booking_id, amount_paise, penalty_paise, status, created_at, settled_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (refund_id, trip_id, booking_id, refunded, penalty, status, db.utcnow(), settled_at),
        )

    conn.execute(
        "UPDATE bookings SET status = 'cancelled', hold_expires_at = NULL, updated_at = ? WHERE id = ?",
        (db.utcnow(), booking_id),
    )
    capacity.release(conn, booking_id)
    trips.refresh_status(conn, trip_id)
    db.audit(
        "booking.cancelled",
        trip_id=trip_id,
        booking_id=booking_id,
        kind=kind,
        penalty_paise=penalty,
        refund_paise=refunded,
        reason=reason,
    )

    view = _view(get_booking(conn, trip_id, booking_id))
    view["penalty_paise"] = penalty
    view["penalty"] = format_inr_short(penalty)
    view["refund_paise"] = refunded
    view["refund"] = format_inr_short(refunded)
    refund_row = conn.execute(
        "SELECT id, status FROM refunds WHERE booking_id = ? ORDER BY created_at DESC LIMIT 1",
        (booking_id,),
    ).fetchone()
    view["refund_id"] = refund_row["id"] if refund_row else None
    view["refund_status"] = refund_row["status"] if refund_row else "none"
    headroom = ledger.headroom(conn, trip_id)
    pending = view["refund_status"] == "pending"
    if was_held:
        # Nothing was ever charged, so "₹0 refunded in full" is both wrong and
        # alarming; what actually happened is that the hold was released.
        body = (
            f"Released the hold on {view['title']}. Nothing was charged, so the "
            f"{format_inr_short(price)} is spendable again. "
            f"Unallocated budget is {format_inr_short(headroom)}."
        )
    elif penalty:
        body = (
            f"Cancelled {view['title']}. "
            + (f"{format_inr_short(refunded)} is refunded, " if not pending
               else f"{format_inr_short(refunded)} is queued for refund, ")
            + f"{format_inr_short(penalty)} kept as the cancellation fee. "
            f"Unallocated budget is {format_inr_short(headroom)}."
        )
    else:
        body = (
            f"Cancelled {view['title']}. "
            + (f"{format_inr_short(refunded)} refunded in full. " if not pending
               else f"{format_inr_short(refunded)} queued for refund and not spendable until it settles. ")
            + f"Unallocated budget is {format_inr_short(headroom)}."
        )
    body += " It is pending settlement and cannot be spent until it clears." if pending else ""
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id)
    traps = trust_voice.scan_traps(conn, trip_id)
    view["voice_seal"] = seal
    view["spoken_equation"] = eq
    view["trap_flags"] = traps
    view["spoken"] = trust_voice.format_risk_first(traps, f"{body} {footer}")
    return view


# --------------------------------------------------------------------------- #
# Refund settlement
# --------------------------------------------------------------------------- #

def settle_refund(conn: sqlite3.Connection, *, trip_id: str, refund_id: str) -> dict[str, Any]:
    """Move an authorised refund into spendable budget. Exactly once."""
    row = conn.execute(
        "SELECT * FROM refunds WHERE id = ? AND trip_id = ?", (refund_id, trip_id)
    ).fetchone()
    if row is None:
        raise NotFound(f"refund {refund_id} not found on this trip", refund_id=refund_id)
    if row["status"] == "settled":
        raise AlreadyFinal(
            "that refund has already settled; settling it again would invent money",
            hint=(
                "this deployment settles refunds immediately, so settle_refund has nothing "
                "to do; the money is already back in the budget"
                if config.SETTLE_REFUNDS_IMMEDIATELY
                else "a settled refund cannot be settled twice"
            ),
            refund_id=refund_id,
            settled_at=row["settled_at"],
        )
    if row["status"] != "pending":
        raise InvalidState(
            f"that refund is {row['status']}, not pending", refund_id=refund_id, status=row["status"]
        )
    amount = int(row["amount_paise"])
    if amount > 0:
        ledger.post(
            conn,
            trip_id=trip_id,
            kind="SETTLE_REFUND",
            moves=[("refunds_pending", -amount), ("budget_available", amount)],
            memo=f"refund settled for booking {row['booking_id']}",
            ref=refund_id,
        )
    conn.execute(
        "UPDATE refunds SET status = 'settled', settled_at = ? WHERE id = ?",
        (db.utcnow(), refund_id),
    )
    db.audit("refund.settled", trip_id=trip_id, refund_id=refund_id, amount_paise=amount)
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id)
    return {
        "refund_id": refund_id,
        "trip_id": trip_id,
        "status": "settled",
        "amount_paise": amount,
        "amount": format_inr_short(amount),
        "available_paise": ledger.headroom(conn, trip_id),
        "voice_seal": seal,
        "spoken_equation": eq,
        "spoken": (
            f"Refund of {format_inr_short(amount)} settled. "
            f"Unallocated budget is now {format_inr_short(ledger.headroom(conn, trip_id))}. {footer}"
        ),
    }


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #

def list_bookings(conn: sqlite3.Connection, trip_id: str, *, include_cancelled: bool = True) -> list[dict[str, Any]]:
    sql = "SELECT * FROM bookings WHERE trip_id = ?"
    if not include_cancelled:
        sql += " AND status IN ('held','confirmed')"
    sql += " ORDER BY start_at, created_at"
    return [_view(row) for row in conn.execute(sql, (trip_id,)).fetchall()]


def itinerary(conn: sqlite3.Connection, trip_id: str) -> dict[str, Any]:
    expire_holds(conn, trip_id)
    trip = trips.get_trip(conn, trip_id)
    bookings = list_bookings(conn, trip_id)
    active = [b for b in bookings if b["status"] in ACTIVE_STATUSES]
    money = ledger.describe(conn, trip_id)
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id, money)
    traps = trust_voice.scan_traps(conn, trip_id)
    lines = [
        f"{b['kind'].title()}: {b['title']} ({(b.get('start_at') or '')[:16].replace('T', ' ')}) {b['price']}"
        for b in active
    ]
    body = (
        f"Your trip to {trip['destination_name']} ({trip['destination']}) has {len(active)} active bookings. "
        + ("; ".join(lines) + ". " if lines else "")
        + f"Total spent {money['spent']} of {money['initial_budget']}, "
        f"{money['remaining_budget']} still unallocated. {footer}"
    )
    return {
        "trip_id": trip_id,
        "origin": trip["origin"],
        "destination": trip["destination"],
        "start_date": trip["start_date"],
        "end_date": trip["end_date"],
        "nights": trip["nights"],
        "bookings": bookings,
        "active_booking_ids": [b["booking_id"] for b in active],
        "money": money,
        "voice_seal": seal,
        "spoken_equation": eq,
        "trap_flags": traps,
        "spoken": trust_voice.format_risk_first(traps, body),
    }
