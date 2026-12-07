"""Trip aggregate: creation, budget headroom, and booking-time constraints."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from datetime import date, datetime
from typing import Any

from . import db, ledger
from .errors import Conflict, InvalidInput, NotApproved, NotFound, OverBudget
from .inventory import CODE_TO_CITY, city_code, parse_date
from .money import format_inr_short


def _hash_pin(trip_id: str, pin: str) -> str:
    return hashlib.sha256(f"{trip_id}:{pin.strip()}".encode("utf-8")).hexdigest()


def _validate_pin(pin: Any) -> str:
    cleaned = str(pin or "").strip()
    if len(cleaned) < 4 or len(cleaned) > 8 or not cleaned.isalnum():
        raise InvalidInput("voice_pin must be 4 to 8 letters or digits", field="voice_pin")
    return cleaned


def create_trip(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    origin: str,
    destination: str,
    start_date: str,
    end_date: str,
    budget_paise: int,
    preferences: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not user_id or not str(user_id).strip():
        raise InvalidInput("user_id is required")
    if not isinstance(budget_paise, int) or isinstance(budget_paise, bool):
        raise InvalidInput("budget_paise must be an integer number of paise")
    if budget_paise <= 0:
        raise InvalidInput("budget must be positive", budget_paise=budget_paise)

    origin_code = city_code(origin, "origin")
    destination_code = city_code(destination, "destination")
    if origin_code == destination_code:
        raise InvalidInput("origin and destination must differ")

    start = parse_date(start_date, "start_date")
    end = parse_date(end_date, "end_date")
    nights = (end - start).days
    if nights <= 0:
        raise InvalidInput(
            "end_date must be after start_date", start_date=str(start), end_date=str(end)
        )

    if preferences is not None and not isinstance(preferences, dict):
        raise InvalidInput("preferences must be an object", field="preferences")
    trip_id = db.new_id("trip")
    prefs = dict(preferences or {})
    raw_pin = prefs.pop("voice_pin", None)
    if raw_pin is not None and str(raw_pin).strip():
        prefs["voice_pin_hash"] = _hash_pin(trip_id, _validate_pin(raw_pin))

    now = db.utcnow()
    conn.execute(
        "INSERT INTO trips(id, user_id, origin, destination, start_date, end_date, nights, "
        "budget_paise, preferences, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            trip_id,
            str(user_id).strip(),
            origin_code,
            destination_code,
            str(start),
            str(end),
            nights,
            budget_paise,
            json.dumps(prefs),
            "planning",
            now,
        ),
    )
    # Opening balance: the budget enters the ledger as a balanced entry against
    # equity, so `verify_ledger` can reconcile stored balances with raw postings.
    ledger.post(
        conn,
        trip_id=trip_id,
        kind="OPENING",
        moves=[("budget_available", budget_paise), ("opening_equity", -budget_paise)],
        memo="initial trip budget",
    )
    db.audit("trip.created", trip_id=trip_id, budget_paise=budget_paise, nights=nights)

    trip = get_trip(conn, trip_id)
    trip["spoken"] = (
        f"Trip set up: {trip['origin_name']} to {trip['destination_name']}, "
        f"{nights} nights from {start.strftime('%d %B')} to {end.strftime('%d %B')}, "
        f"budget {format_inr_short(budget_paise)}."
    )
    return trip


def get_row(conn: sqlite3.Connection, trip_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
    if row is None:
        raise NotFound(f"trip {trip_id} does not exist", trip_id=trip_id)
    return row


def get_trip(conn: sqlite3.Connection, trip_id: str) -> dict[str, Any]:
    # Read paths report the real lifecycle state: planning -> booked as soon as
    # anything is held or confirmed, back to planning when all are cancelled.
    refresh_status(conn, trip_id)
    row = get_row(conn, trip_id)
    money = ledger.describe(conn, trip_id)
    prefs = json.loads(row["preferences"] or "{}")
    pin_enabled = bool(prefs.pop("voice_pin_hash", None))
    return {
        "trip_id": row["id"],
        "user_id": row["user_id"],
        "origin": row["origin"],
        "origin_name": CODE_TO_CITY.get(row["origin"], row["origin"]),
        "destination": row["destination"],
        "destination_name": CODE_TO_CITY.get(row["destination"], row["destination"]),
        "start_date": row["start_date"],
        "end_date": row["end_date"],
        "nights": row["nights"],
        "status": row["status"],
        "preferences": prefs,
        "voice_pin_enabled": pin_enabled,
        "budget_paise": int(row["budget_paise"]),
        "budget": format_inr_short(int(row["budget_paise"])),
        "money": money,
    }


def update_budget(conn: sqlite3.Connection, *, trip_id: str, new_budget_paise: int) -> dict[str, Any]:
    """Raise or adjust a trip budget via a balanced ADJUST_BUDGET ledger entry."""
    if not isinstance(new_budget_paise, int) or isinstance(new_budget_paise, bool):
        raise InvalidInput("new_budget_paise must be an integer number of paise")
    if new_budget_paise <= 0:
        raise InvalidInput("budget must be positive", budget_paise=new_budget_paise)
    row = get_row(conn, trip_id)
    old_budget = int(row["budget_paise"])
    allocated = old_budget - ledger.headroom(conn, trip_id)
    if new_budget_paise < allocated:
        raise OverBudget(
            f"Cannot lower budget to {format_inr_short(new_budget_paise)} because "
            f"{format_inr_short(allocated)} is already allocated across holds, bookings, "
            f"pending refunds, or cancellation fees.",
            hint=f"Set a budget of at least {format_inr_short(allocated)}.",
            minimum_paise=allocated,
            requested_paise=new_budget_paise,
            allocated_paise=allocated,
        )
    delta = new_budget_paise - old_budget
    conn.execute("UPDATE trips SET budget_paise = ? WHERE id = ?", (new_budget_paise, trip_id))
    if delta != 0:
        ledger.post(
            conn,
            trip_id=trip_id,
            kind="ADJUST_BUDGET",
            moves=[("budget_available", delta), ("opening_equity", -delta)],
            memo=f"budget adjusted from {format_inr_short(old_budget)} to {format_inr_short(new_budget_paise)}",
            ref=trip_id,
        )
    db.audit(
        "trip.budget_updated",
        trip_id=trip_id,
        previous_budget_paise=old_budget,
        new_budget_paise=new_budget_paise,
        delta_paise=delta,
    )
    money = ledger.describe(conn, trip_id)
    direction = "raised" if delta > 0 else ("lowered" if delta < 0 else "kept")
    spoken = (
        f"Budget {direction} from {format_inr_short(old_budget)} to {format_inr_short(new_budget_paise)}. "
        f"Unallocated spendable budget is now {money['remaining_budget']}."
    )
    return {
        "trip_id": trip_id,
        "previous_budget_paise": old_budget,
        "new_budget_paise": new_budget_paise,
        "delta_paise": delta,
        "money": money,
        "spoken": spoken,
    }


def set_voice_pin(
    conn: sqlite3.Connection,
    trip_id: str,
    pin: str,
    *,
    current_pin: str | None = None,
) -> dict[str, Any]:
    """Enable or update a spoken voice PIN required before moving money.

    Replacing an existing PIN requires the current one: otherwise any caller who
    can reach this tool can silently take over a traveler's PIN, which defeats
    the whole gate.
    """
    row = get_row(conn, trip_id)
    cleaned = _validate_pin(pin)
    prefs = json.loads(row["preferences"] or "{}")
    if prefs.get("voice_pin_hash") and not verify_voice_pin(conn, trip_id, current_pin):
        raise NotApproved(
            "this trip already has a voice PIN; changing it requires the current PIN",
            hint="ask the traveler for their existing PIN and pass it as current_pin",
            requires_pin=True,
            trip_id=trip_id,
        )
    prefs["voice_pin_hash"] = _hash_pin(trip_id, cleaned)
    conn.execute("UPDATE trips SET preferences = ? WHERE id = ?", (json.dumps(prefs), trip_id))
    db.audit("trip.voice_pin_set", trip_id=trip_id)
    return {
        "trip_id": trip_id,
        "voice_pin_enabled": True,
        "spoken": "Voice PIN security is now active. High-trust confirmations will require your spoken PIN.",
    }


def has_voice_pin(conn: sqlite3.Connection, trip_id: str) -> bool:
    row = get_row(conn, trip_id)
    prefs = json.loads(row["preferences"] or "{}")
    return bool(prefs.get("voice_pin_hash"))


def verify_voice_pin(conn: sqlite3.Connection, trip_id: str, pin: str | None) -> bool:
    row = get_row(conn, trip_id)
    prefs = json.loads(row["preferences"] or "{}")
    expected = prefs.get("voice_pin_hash")
    if not expected:
        return True
    if not pin:
        return False
    return hmac.compare_digest(str(expected), _hash_pin(trip_id, str(pin)))


def set_status(conn: sqlite3.Connection, trip_id: str, status: str) -> None:
    conn.execute("UPDATE trips SET status = ? WHERE id = ?", (status, trip_id))


def refresh_status(conn: sqlite3.Connection, trip_id: str) -> str:
    """Keep the trip status honest as bookings come and go.

    planning -> booked when anything is held or confirmed, back to planning when
    every booking is cancelled, and completed once a certificate is issued (that
    transition is set explicitly, and this function will not undo it).
    """
    row = get_row(conn, trip_id)
    if row["status"] == "completed":
        return "completed"
    active = conn.execute(
        "SELECT COUNT(*) AS n FROM bookings WHERE trip_id = ? AND status IN ('held','confirmed')",
        (trip_id,),
    ).fetchone()
    status = "booked" if int(active["n"]) > 0 else "planning"
    if status != row["status"]:
        set_status(conn, trip_id, status)
    return status


def budget_guard(conn: sqlite3.Connection, trip_id: str, price_paise: int, *, label: str) -> None:
    """Hard budget constraint. Refuses with the exact shortfall, in rupees."""
    if price_paise < 0:
        raise InvalidInput("price cannot be negative")
    spare = ledger.headroom(conn, trip_id)
    if price_paise > spare:
        raise OverBudget(
            f"{label} costs {format_inr_short(price_paise)} but only "
            f"{format_inr_short(spare)} of the budget is unallocated "
            f"(short by {format_inr_short(price_paise - spare)}).",
            hint="pick a cheaper option or raise the budget",
            price_paise=price_paise,
            available_paise=spare,
            shortfall_paise=price_paise - spare,
            shortfall=format_inr_short(price_paise - spare),
        )


def assert_bookable(
    conn: sqlite3.Connection,
    trip_id: str,
    candidate: dict[str, Any],
    *,
    ignore_booking_id: str | None = None,
) -> None:
    """Temporal constraints: no same-kind overlap, and you cannot land after checkout."""
    row = get_row(conn, trip_id)
    kind = candidate["kind"]
    start_at = candidate.get("start_at") or candidate.get("depart_at")
    end_at = candidate.get("end_at") or candidate.get("arrive_at")

    active = [
        b
        for b in conn.execute(
            "SELECT * FROM bookings WHERE trip_id = ? AND status IN ('held','confirmed') ORDER BY created_at",
            (trip_id,),
        ).fetchall()
        if b["id"] != ignore_booking_id
        and not (b["status"] == "held" and b["hold_expires_at"] and db.is_expired(b["hold_expires_at"]))
    ]

    for booking in active:
        if booking["kind"] == kind and start_at and end_at and booking["start_at"] and booking["end_at"]:
            overlaps = start_at < booking["end_at"] and booking["start_at"] < end_at
            if overlaps:
                raise Conflict(
                    f"you already have a {kind} booked for those dates "
                    f"({booking['title']}); cancel or change it first",
                    existing_booking_id=booking["id"],
                    existing_title=booking["title"],
                )

    # Flight must land before the hotel stay ends (checked before trip-window so
    # an overlapping early checkout gives the clearer arrival-after-checkout error).
    if kind == "flight" and active:
        hotels = [b for b in active if b["kind"] == "hotel"]
        for hotel in hotels:
            if hotel["end_at"] and candidate["arrive_at"] > hotel["end_at"]:
                raise Conflict(
                    f"that flight lands after your hotel checkout on {hotel['end_at'][:10]}",
                    hotel_booking_id=hotel["id"],
                    arrive_at=candidate["arrive_at"],
                    checkout=hotel["end_at"],
                )
    if kind == "hotel" and active:
        flights = [b for b in active if b["kind"] == "flight"]
        for flight in flights:
            details = json.loads(flight["details"] or "{}")
            arrive_at = details.get("arrive_at")
            if arrive_at and candidate["end_at"] and arrive_at > candidate["end_at"]:
                raise Conflict(
                    f"your flight lands on {arrive_at[:10]}, after that hotel's checkout",
                    flight_booking_id=flight["id"],
                )

    trip_start = date.fromisoformat(row["start_date"])
    trip_end = date.fromisoformat(row["end_date"])
    if kind == "flight":
        depart = datetime.fromisoformat(candidate["depart_at"]).date()
        if not (trip_start <= depart <= trip_end):
            raise Conflict(
                f"that flight departs {depart}, outside your trip window "
                f"({trip_start} to {trip_end})",
                depart_date=str(depart),
            )
    elif kind == "hotel":
        checkin = (
            datetime.fromisoformat(candidate["start_at"]).date()
            if candidate.get("start_at")
            else date.fromisoformat(candidate["checkin"])
        )
        checkout = (
            datetime.fromisoformat(candidate["end_at"]).date()
            if candidate.get("end_at")
            else date.fromisoformat(candidate["checkout"])
        )
        if checkin < trip_start or checkout > trip_end:
            raise Conflict(
                f"that hotel stay ({checkin} to {checkout}) is outside your trip window "
                f"({trip_start} to {trip_end})",
                checkin=str(checkin),
                checkout=str(checkout),
            )
    elif kind == "activity" and candidate.get("start_at"):
        act_day = datetime.fromisoformat(candidate["start_at"]).date()
        if not (trip_start <= act_day <= trip_end):
            raise Conflict(
                f"that activity is on {act_day}, outside your trip window "
                f"({trip_start} to {trip_end})",
                activity_date=str(act_day),
            )
