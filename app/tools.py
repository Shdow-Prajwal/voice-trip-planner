"""The MCP tool surface: schemas + handlers.

Every capability the voice agent has is listed here. Nothing else is reachable
over the wire, which is what "the MCP server checks all actions" means in
practice. Handlers run inside one serialised transaction; mutating handlers
honour an `idempotency_key` so a retried voice turn cannot double-book.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from datetime import date, timedelta
from typing import Any, Callable

from . import (
    approvals,
    audit_persist,
    bookings,
    capacity,
    certificate,
    config,
    db,
    inventory,
    ledger,
    recommend,
    saga,
    trips,
    trust_voice,
    xray,
)
from .errors import (
    Conflict,
    IdempotencyConflict,
    InvalidInput,
    NotApproved,
    NotFound,
    ToolError,
    Unauthorized,
)
from .money import format_inr_short, rupees_to_paise

Handler = Callable[[sqlite3.Connection, dict[str, Any]], dict[str, Any]]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _str(args: dict[str, Any], name: str, *, required: bool = True) -> str | None:
    value = args.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise InvalidInput(f"{name} is required", field=name)
        return None
    if isinstance(value, (bool, list, dict, tuple, set, float)):
        raise InvalidInput(f"{name} must be a string", field=name)
    return str(value).strip()


def _bool(args: dict[str, Any], name: str, *, default: bool = False) -> bool:
    raw = args.get(name)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ("true", "1", "yes"):
            return True
        if cleaned in ("false", "0", "no", ""):
            return False
    raise InvalidInput(f"{name} must be a boolean", field=name)


def _int(args: dict[str, Any], name: str, *, default: int) -> int:
    raw = args.get(name)
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise InvalidInput(f"{name} must be an integer", field=name)
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise InvalidInput(f"{name} must be an integer, got {raw!r}", field=name) from exc


def _parse_rupees_value(raw: Any, *, field: str) -> int:
    if isinstance(raw, bool):
        raise InvalidInput(f"{field} cannot be a boolean", field=field)
    # External JSON/MCP clients often send JSON numbers (e.g. 25000.0) as float.
    if isinstance(raw, float):
        if not math.isfinite(raw):
            raise InvalidInput(f"{field} must be a finite number", field=field)
        raw = f"{raw:.2f}" if (raw * 100) % 1 == 0 else str(raw)
    try:
        return rupees_to_paise(raw)
    except (ValueError, OverflowError) as exc:
        raise InvalidInput(str(exc), field=field) from exc


_PREFERENCE_KEYS = {
    "flight_preference",
    "preference",
    "min_hotel_rating",
    "echo_seal",
    "procl_lock",
    "voice_pin",
}


def _validate_preferences(raw: Any) -> dict[str, Any]:
    """Reject preference values the ranker cannot honour, instead of silently
    treating them as "no preference" and returning a plausible wrong answer."""
    if not isinstance(raw, dict):
        raise InvalidInput("preferences must be an object", field="preferences")
    prefs = dict(raw)
    unknown = sorted(set(prefs) - _PREFERENCE_KEYS)
    if unknown:
        raise InvalidInput(
            f"unknown preference(s): {', '.join(unknown)}",
            field="preferences",
            unknown_preferences=unknown,
            allowed_preferences=sorted(_PREFERENCE_KEYS),
        )
    for key in ("flight_preference", "preference"):
        value = prefs.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            prefs.pop(key, None)
            continue
        if not isinstance(value, str) or not recommend.is_known_preference(value):
            raise InvalidInput(
                f"{key} must be one of {', '.join(recommend.PREFERENCE_CHOICES)}",
                field=key,
                allowed=list(recommend.PREFERENCE_CHOICES),
            )
    if "min_hotel_rating" in prefs:
        raw_rating = prefs["min_hotel_rating"]
        if isinstance(raw_rating, bool):
            raise InvalidInput("min_hotel_rating must be a whole number from 1 to 5", field="min_hotel_rating")
        try:
            if isinstance(raw_rating, float) and raw_rating.is_integer():
                rating = int(raw_rating)
            else:
                rating = int(str(raw_rating).strip())
        except (TypeError, ValueError) as exc:
            raise InvalidInput(
                "min_hotel_rating must be a whole number from 1 to 5",
                field="min_hotel_rating",
            ) from exc
        if not 1 <= rating <= 5:
            raise InvalidInput(
                f"min_hotel_rating {rating} is outside the 1-5 star range; "
                "I cannot filter hotels by a rating that does not exist",
                field="min_hotel_rating",
                min_allowed=1,
                max_allowed=5,
            )
        prefs["min_hotel_rating"] = rating
    for key in ("echo_seal", "procl_lock"):
        if key in prefs:
            prefs[key] = _bool(prefs, key)
    return prefs


def _budget_from_args(args: dict[str, Any]) -> int | None:
    # Collect every supplied spelling first: silently preferring budget_paise
    # over budget_rupees (or vice versa) can create a trip at the wrong price.
    supplied: list[tuple[str, int]] = []
    if args.get("budget_paise") is not None:
        raw_paise = args["budget_paise"]
        if isinstance(raw_paise, bool) or not isinstance(raw_paise, int):
            raise InvalidInput("budget_paise must be an integer number of paise", field="budget_paise")
        supplied.append(("budget_paise", int(raw_paise)))
    for key in ("budget_rupees", "budget", "total_budget_rupees"):
        if key in args and args[key] is not None:
            supplied.append((key, _parse_rupees_value(args[key], field=key)))
    if not supplied:
        return None
    if len({value for _, value in supplied}) > 1:
        raise InvalidInput(
            "conflicting budget arguments: " + ", ".join(f"{k}={v}" for k, v in supplied),
            hint="send exactly one of budget_rupees, budget, total_budget_rupees or budget_paise",
            fields=[k for k, _ in supplied],
        )
    return supplied[0][1]


def _idempotent(
    conn: sqlite3.Connection,
    *,
    tool: str,
    trip_id: str | None,
    key: str | None,
    request: dict[str, Any],
    action: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Replay the stored response for a repeated key instead of repeating the effect."""
    if not key:
        return action()
    scope = f"{tool}:{trip_id or '-'}:{key}"
    digest = hashlib.sha256(
        json.dumps(request, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    row = conn.execute(
        "SELECT request_hash, response FROM idempotency WHERE scope = ?", (scope,)
    ).fetchone()
    if row is not None:
        if row["request_hash"] != digest:
            raise IdempotencyConflict(
                "that idempotency key was already used with different arguments",
                key=key,
                tool=tool,
            )
        cached = json.loads(row["response"])
        cached["replayed"] = True
        return cached
    result = action()
    conn.execute(
        "INSERT INTO idempotency(scope, request_hash, response, created_at) VALUES(?,?,?,?)",
        (scope, digest, json.dumps(result, default=str), db.utcnow()),
    )
    return result


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ].*)?$")


def _date_warnings(value: Any, field: str) -> list[str]:
    """A date in the past, or a non-ISO spelling, is stored but never hidden."""
    raw = str(value).strip()
    try:
        parsed = inventory.parse_date(raw, field)
    except ToolError:
        return []
    warnings: list[str] = []
    if raw.lower() not in ("today", "tomorrow") and not _ISO_DATE_RE.match(raw):
        warnings.append(
            f"{field} {raw!r} is not ISO (YYYY-MM-DD); it was read as {parsed.isoformat()}"
        )
    if parsed < date.today():
        warnings.append(
            f"{field} {parsed.isoformat()} is in the past; these results are for that date"
        )
    return warnings


def _trip_defaults(conn: sqlite3.Connection, args: dict[str, Any]) -> tuple[str, Any]:
    raw_tid = args.get("trip_id")
    if raw_tid is not None and not isinstance(raw_tid, str):
        raise InvalidInput("trip_id must be a string", field="trip_id")
    trip_id = _str(args, "trip_id")
    assert trip_id is not None
    row = trips.get_row(conn, trip_id)
    return trip_id, row


def _quote_price(conn: sqlite3.Connection, trip_id: str, quote_id: str) -> int:
    """The authoritative price a quote authorises, read without consuming it."""
    row = conn.execute(
        "SELECT price_paise, trip_id FROM quotes WHERE id = ?", (quote_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"unknown quote {quote_id}", quote_id=quote_id)
    if row["trip_id"] != trip_id:
        raise InvalidInput("that quote belongs to a different trip", quote_id=quote_id)
    return int(row["price_paise"])


# --------------------------------------------------------------------------- #
# Trip
# --------------------------------------------------------------------------- #

def _create_trip(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    budget = _budget_from_args(args)
    budget_defaulted = False
    if budget is None:
        budget = 5_000_000  # Rs 50,000 default when caller omits budget
        budget_defaulted = True
    origin = _str(args, "origin", required=False) or _str(args, "from_city", required=False) or _str(args, "from", required=False)
    if not origin:
        raise InvalidInput("origin is required", field="origin")
    destination = _str(args, "destination", required=False) or _str(args, "to_city", required=False) or _str(args, "to", required=False)
    if not destination:
        raise InvalidInput("destination is required", field="destination")
    start_raw = _str(args, "start_date", required=False) or _str(args, "checkin", required=False)
    start_defaulted = start_raw is None
    if start_defaulted:
        start_raw = (date.today() + timedelta(days=30)).isoformat()
    end_raw = _str(args, "end_date", required=False) or _str(args, "checkout", required=False)
    end_defaulted = end_raw is None
    if end_defaulted:
        parsed_start = inventory.parse_date(start_raw, "start_date")
        end_raw = (parsed_start + timedelta(days=3)).isoformat()
    user_id = (
        _str(args, "user_id", required=False)
        or _str(args, "traveler_name", required=False)
        or _str(args, "traveller_name", required=False)
        or "traveler"
    )
    raw_prefs = args.get("preferences")
    prefs = _validate_preferences(raw_prefs if raw_prefs is not None else {})
    trip = trips.create_trip(
        conn,
        user_id=user_id,
        origin=origin,
        destination=destination,
        start_date=start_raw,
        end_date=end_raw,
        budget_paise=budget,
        preferences=prefs,
    )
    warnings = _date_warnings(start_raw, "start_date") + _date_warnings(end_raw, "end_date")
    parsed_start = inventory.parse_date(start_raw, "start_date")
    parsed_end = inventory.parse_date(end_raw, "end_date")
    if start_defaulted:
        trip["start_date_defaulted"] = True
        warnings.append(
            f"no start_date was given, so it defaulted to {parsed_start.isoformat()} (today + 30 days)"
        )
    if end_defaulted:
        trip["end_date_defaulted"] = True
        warnings.append(
            f"no end_date was given, so it defaulted to {parsed_end.isoformat()} (start + 3 days)"
        )
    if warnings:
        trip["date_warnings"] = warnings
        trip["spoken"] = trip["spoken"] + " Note: " + "; ".join(warnings) + "."
    seal, eq, _ = trust_voice.seal_footer(conn, trip["trip_id"], trip["money"])
    trip["voice_seal"] = seal
    trip["spoken_equation"] = eq
    if budget_defaulted:
        db.audit("trip.silent_default", trip_id=trip["trip_id"], budget_defaulted=True)
        trip["budget_defaulted"] = True
        budget_warning = "no budget was given, so it defaulted to ₹50,000"
        trip["budget_warnings"] = [budget_warning]
        traps = trust_voice.scan_traps(conn, trip["trip_id"], budget_defaulted=True)
        trip["trap_flags"] = traps
        trip["spoken"] = trust_voice.format_risk_first(
            traps,
            trip["spoken"] + f" ({budget_warning[0].upper()}{budget_warning[1:]}.)",
        )
    return trip


def _get_trip(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id, _ = _trip_defaults(conn, args)
    trips.refresh_status(conn, trip_id)
    trip = trips.get_trip(conn, trip_id)
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id, trip["money"])
    traps = trust_voice.scan_traps(conn, trip_id)
    trip["voice_seal"] = seal
    trip["spoken_equation"] = eq
    trip["trap_flags"] = traps
    body = (
        f"Trip {trip['origin_name']} to {trip['destination_name']}, "
        f"{trip['start_date']} to {trip['end_date']} ({trip['nights']} nights), "
        f"status {trip['status']}. {footer}"
    )
    trip["spoken"] = trust_voice.format_risk_first(traps, body)
    return trip


# --------------------------------------------------------------------------- #
# Search
# --------------------------------------------------------------------------- #

def _search_flights(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id = _str(args, "trip_id", required=False)
    trip = trips.get_row(conn, trip_id) if trip_id else None
    if trip_id:
        bookings.expire_holds(conn, trip_id)
    explicit_origin = _str(args, "origin", required=False) or _str(args, "from_city", required=False) or _str(args, "from", required=False)
    explicit_dest = _str(args, "destination", required=False) or _str(args, "to_city", required=False) or _str(args, "to", required=False)
    if trip is not None:
        if explicit_origin and inventory.city_code(explicit_origin, "origin") != trip["origin"]:
            raise InvalidInput(
                f"origin {explicit_origin!r} conflicts with this trip's origin ({trip['origin']}); omit trip_id for a stateless search",
                field="origin",
                trip_origin=trip["origin"],
            )
        if explicit_dest and inventory.city_code(explicit_dest, "destination") != trip["destination"]:
            raise InvalidInput(
                f"destination {explicit_dest!r} conflicts with this trip's destination ({trip['destination']}); omit trip_id for a stateless search",
                field="destination",
                trip_destination=trip["destination"],
            )
    origin = explicit_origin or (trip["origin"] if trip else None)
    destination = explicit_dest or (trip["destination"] if trip else None)
    depart_date = (
        _str(args, "depart_date", required=False)
        or _str(args, "departure_date", required=False)
        or _str(args, "date", required=False)
        or (trip["start_date"] if trip else (date.today() + timedelta(days=30)).isoformat())
    )
    if not origin or not destination:
        raise InvalidInput("origin and destination are required when trip_id is omitted")
    results = inventory.search_flights(str(origin), str(destination), str(depart_date))
    capacity.annotate(conn, results)
    if trip_id:
        inventory.attach_quotes(conn, trip_id, results)
    prefs = json.loads(trip["preferences"] or "{}") if trip else {}
    ranking = recommend.rank_flights(results, prefs)
    capacity.annotate(conn, ranking["ranked"])
    query = {
        "origin": origin,
        "destination": destination,
        # Resolved codes travel with the raw words, so a caller can echo the
        # airport the server actually searched instead of guessing.
        "origin_code": inventory.city_code(str(origin), "origin"),
        "destination_code": inventory.city_code(str(destination), "destination"),
        "depart_date": str(depart_date),
    }
    warnings = _date_warnings(depart_date, "depart_date")
    if trip_id:
        spare = ledger.headroom(conn, trip_id)
        affordable = [item for item in ranking["ranked"] if item["price_paise"] <= spare]
        for item in ranking["ranked"]:
            item["affordable"] = item["price_paise"] <= spare
        stress = trust_voice.stress_replay_itinerary(conn, trip_id, candidate=ranking.get("recommended"))
        spoken = (
            f"{len(results)} flights on {depart_date}. " + ranking["spoken"]
            + f" You have {format_inr_short(spare)} of the budget unallocated."
        )
        if results and not affordable:
            spoken += " None of these fits the remaining budget, so a hold would be refused."
        return {
            "trip_id": trip_id,
            "provider": config.PROVIDER_MODE,
            "query": query,
            "count": len(results),
            "unallocated_budget_paise": spare,
            "unallocated_budget": format_inr_short(spare),
            "affordable_item_ids": [item["item_id"] for item in affordable],
            "stress_replay": stress,
            "date_warnings": warnings,
            **ranking,
            "spoken": spoken,
        }
    return {
        "trip_id": None,
        "provider": config.PROVIDER_MODE,
        "query": query,
        "count": len(results),
        "date_warnings": warnings,
        "note": "Stateless search. Call create_trip then search_flights(trip_id=...) to get bookable quote_ids.",
        **ranking,
        "spoken": f"{len(results)} flights on {depart_date}. " + ranking["spoken"],
    }


def _search_hotels(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id = _str(args, "trip_id", required=False)
    trip = trips.get_row(conn, trip_id) if trip_id else None
    if trip_id:
        bookings.expire_holds(conn, trip_id)
    explicit_city = _str(args, "city", required=False) or _str(args, "destination", required=False)
    if trip is not None and explicit_city:
        if inventory.city_code(explicit_city, "city") != trip["destination"]:
            raise InvalidInput(
                f"city {explicit_city!r} conflicts with this trip's destination ({trip['destination']}); omit trip_id for a stateless search",
                field="city",
                trip_destination=trip["destination"],
            )
    city = explicit_city or (trip["destination"] if trip else None)
    default_in = (date.today() + timedelta(days=30)).isoformat()
    default_out = (date.today() + timedelta(days=33)).isoformat()
    checkin = _str(args, "checkin", required=False) or _str(args, "check_in", required=False) or _str(args, "start_date", required=False) or (trip["start_date"] if trip else default_in)
    checkout = _str(args, "checkout", required=False) or _str(args, "check_out", required=False) or _str(args, "end_date", required=False) or (trip["end_date"] if trip else default_out)
    if not city:
        raise InvalidInput("city is required when trip_id is omitted")
    results = inventory.search_hotels(str(city), str(checkin), str(checkout))
    if trip_id:
        inventory.attach_quotes(conn, trip_id, results)
    prefs = json.loads(trip["preferences"] or "{}") if trip else {}
    ranking = recommend.rank_hotels(results, prefs)
    capacity.annotate(conn, ranking["ranked"])
    query = {"city": city, "city_code": inventory.city_code(str(city), "city"), "checkin": str(checkin), "checkout": str(checkout)}
    warnings = _date_warnings(checkin, "checkin") + _date_warnings(checkout, "checkout")
    for item in ranking["ranked"]:
        item["affordable"] = None
    if trip_id:
        spare = ledger.headroom(conn, trip_id)
        for item in ranking["ranked"]:
            item["affordable"] = item["price_paise"] <= spare
        affordable = [i for i in ranking["ranked"] if i["affordable"]]
        spoken = (
            f"{len(results)} hotels for those dates. " + ranking["spoken"]
            + f" You have {format_inr_short(spare)} of the budget unallocated."
        )
        if results and not affordable:
            spoken += " None of these fits the remaining budget, so a hold would be refused."
        return {
            "trip_id": trip_id,
            "provider": config.PROVIDER_MODE,
            "query": query,
            "count": len(results),
            # `count` is everything the city has; `matched_count` is what survived
            # the preferences filter and therefore fills `ranked`.
            "matched_count": len(ranking["ranked"]),
            "unallocated_budget_paise": spare,
            "unallocated_budget": format_inr_short(spare),
            "affordable_item_ids": [i["item_id"] for i in affordable],
            "date_warnings": warnings,
            **ranking,
            "spoken": spoken,
        }
    return {
        "trip_id": None,
        "provider": config.PROVIDER_MODE,
        "query": query,
        "count": len(results),
        "matched_count": len(ranking["ranked"]),
        "date_warnings": warnings,
        "note": "Stateless search. Call create_trip then search_hotels(trip_id=...) to get bookable quote_ids.",
        **ranking,
        "spoken": f"{len(results)} hotels for those dates. " + ranking["spoken"],
    }


def _search_activities(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id = _str(args, "trip_id", required=False)
    trip = trips.get_row(conn, trip_id) if trip_id else None
    if trip_id:
        bookings.expire_holds(conn, trip_id)
    explicit_city = _str(args, "city", required=False) or _str(args, "destination", required=False)
    if trip is not None and explicit_city:
        if inventory.city_code(explicit_city, "city") != trip["destination"]:
            raise InvalidInput(
                f"city {explicit_city!r} conflicts with this trip's destination ({trip['destination']}); omit trip_id for a stateless search",
                field="city",
                trip_destination=trip["destination"],
            )
    city = explicit_city or (trip["destination"] if trip else None)
    day = _str(args, "date", required=False) or _str(args, "day", required=False) or (trip["start_date"] if trip else (date.today() + timedelta(days=30)).isoformat())
    if not city:
        raise InvalidInput("city is required when trip_id is omitted")
    results = inventory.search_activities(str(city), str(day))
    if trip_id:
        inventory.attach_quotes(conn, trip_id, results)
    ranking = recommend.rank_activities(results)
    capacity.annotate(conn, ranking["ranked"])
    query = {"city": city, "city_code": inventory.city_code(str(city), "city"), "date": str(day)}
    warnings = _date_warnings(day, "date")
    for item in ranking["ranked"]:
        item["affordable"] = None
    if trip_id:
        spare = ledger.headroom(conn, trip_id)
        for item in ranking["ranked"]:
            item["affordable"] = item["price_paise"] <= spare
        affordable = [i for i in ranking["ranked"] if i["affordable"]]
        spoken = ranking["spoken"] + f" You have {format_inr_short(spare)} unallocated."
        if results and not affordable:
            spoken += " None of these fits the remaining budget, so booking one would be refused."
        return {
            "trip_id": trip_id,
            "provider": config.PROVIDER_MODE,
            "query": query,
            "count": len(results),
            "unallocated_budget_paise": spare,
            "unallocated_budget": format_inr_short(spare),
            "affordable_item_ids": [i["item_id"] for i in affordable],
            "date_warnings": warnings,
            **ranking,
            "spoken": spoken,
        }
    return {
        "trip_id": None,
        "provider": config.PROVIDER_MODE,
        "query": query,
        "count": len(results),
        "date_warnings": warnings,
        "note": "Stateless search. Call create_trip then search_activities(trip_id=...) to get bookable quote_ids.",
        **ranking,
        "spoken": ranking["spoken"],
    }


# --------------------------------------------------------------------------- #
# Book / change / cancel
# --------------------------------------------------------------------------- #

def _hold(kind: str) -> Handler:
    def handler(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
        trip_id = _str(args, "trip_id")
        quote_id = _str(args, "quote_id")
        key = _str(args, "idempotency_key", required=False)

        def action() -> dict[str, Any]:
            held = bookings.hold(
                conn, trip_id=trip_id, kind=kind, quote_id=quote_id, idempotency_key=key
            )
            held["next_step"] = (
                f"Call request_approval(trip_id={trip_id!r}, action='confirm_{kind}', "
                f"target_id={held['booking_id']!r}), then call confirm_{kind} with the approval_token."
            )
            return held

        return _idempotent(
            conn,
            tool=f"hold_{kind}",
            trip_id=trip_id,
            key=key,
            request={"quote_id": quote_id},
            action=action,
        )

    return handler


def _confirm(kind: str) -> Handler:
    def handler(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
        trip_id = _str(args, "trip_id")
        booking_id = _str(args, "booking_id")
        token = _str(args, "approval_token", required=False)
        voice_pin = _str(args, "voice_pin", required=False)
        spoken_echo = _str(args, "spoken_echo", required=False)
        key = _str(args, "idempotency_key", required=False)

        def action() -> dict[str, Any]:
            row = bookings.get_booking(conn, trip_id, booking_id)
            if row["kind"] != kind:
                raise InvalidInput(
                    f"confirm_{kind} needs a {kind}, but that booking is a {row['kind']}",
                    booking_id=booking_id,
                )
            approvals.require(
                conn,
                trip_id=trip_id,
                action=f"confirm_{kind}",
                target_id=booking_id,
                token=token,
                amount_paise=int(row["price_paise"]),
                voice_pin=voice_pin,
                spoken_echo=spoken_echo,
            )
            return bookings.confirm(conn, trip_id=trip_id, booking_id=booking_id)

        return _idempotent(
            conn,
            tool=f"confirm_{kind}",
            trip_id=trip_id,
            key=key,
            request={"booking_id": booking_id},
            action=action,
        )

    return handler


def _cancel(kind: str) -> Handler:
    def handler(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
        trip_id = _str(args, "trip_id")
        booking_id = _str(args, "booking_id")
        reason = _str(args, "reason", required=False) or "change_of_mind"
        token = _str(args, "approval_token", required=False)
        voice_pin = _str(args, "voice_pin", required=False)
        spoken_echo = _str(args, "spoken_echo", required=False)
        key = _str(args, "idempotency_key", required=False)

        def action() -> dict[str, Any]:
            row = bookings.get_booking(conn, trip_id, booking_id)
            if row["kind"] != kind:
                raise InvalidInput(
                    f"cancel_{kind} needs a {kind}, but that booking is a {row['kind']}",
                    booking_id=booking_id,
                )
            approvals.require(
                conn,
                trip_id=trip_id,
                action=f"cancel_{kind}",
                target_id=booking_id,
                token=token,
                amount_paise=int(row["price_paise"]),
                voice_pin=voice_pin,
                spoken_echo=spoken_echo,
            )
            return bookings.cancel(
                conn, trip_id=trip_id, booking_id=booking_id, reason=reason
            )

        return _idempotent(
            conn,
            tool=f"cancel_{kind}",
            trip_id=trip_id,
            key=key,
            request={"booking_id": booking_id, "reason": reason},
            action=action,
        )

    return handler


def _change(kind: str) -> Handler:
    def handler(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
        trip_id = _str(args, "trip_id")
        quote_id = _str(args, "quote_id")
        token = _str(args, "approval_token", required=False)
        voice_pin = _str(args, "voice_pin", required=False)
        spoken_echo = _str(args, "spoken_echo", required=False)
        key = _str(args, "idempotency_key", required=False)

        def action() -> dict[str, Any]:
            approvals.require(
                conn,
                trip_id=trip_id,
                action=f"change_{kind}",
                target_id=quote_id,
                token=token,
                amount_paise=_quote_price(conn, trip_id, quote_id),
                voice_pin=voice_pin,
                spoken_echo=spoken_echo,
            )
            return saga.change(conn, trip_id=trip_id, kind=kind, quote_id=quote_id)

        return _idempotent(
            conn,
            tool=f"change_{kind}",
            trip_id=trip_id,
            key=key,
            request={"quote_id": quote_id},
            action=action,
        )

    return handler


def _book_activity(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id = _str(args, "trip_id")
    quote_id = _str(args, "quote_id")
    token = _str(args, "approval_token", required=False)
    voice_pin = _str(args, "voice_pin", required=False)
    spoken_echo = _str(args, "spoken_echo", required=False)
    key = _str(args, "idempotency_key", required=False)

    def action() -> dict[str, Any]:
        approvals.require(
            conn,
            trip_id=trip_id,
            action="book_activity",
            target_id=quote_id,
            token=token,
            amount_paise=_quote_price(conn, trip_id, quote_id),
            voice_pin=voice_pin,
            spoken_echo=spoken_echo,
        )
        return bookings.book_activity(conn, trip_id=trip_id, quote_id=quote_id)

    return _idempotent(
        conn,
        tool="book_activity",
        trip_id=trip_id,
        key=key,
        request={"quote_id": quote_id},
        action=action,
    )


def _set_voice_pin(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id = _str(args, "trip_id")
    # A locked-out trip must not be re-keyed: otherwise the lockout is bypassed
    # by replacing the PIN and starting fresh guesses.
    locked_for = approvals.lockout_remaining(trip_id)
    if locked_for:
        raise NotApproved(
            "this trip is temporarily locked after failed confirmation attempts; the voice PIN cannot be changed",
            retry_after_seconds=locked_for,
            trip_id=trip_id,
        )
    pin = _str(args, "voice_pin", required=False) or _str(args, "pin", required=False) or ""
    current = _str(args, "current_pin", required=False) or _str(args, "old_pin", required=False)
    return trips.set_voice_pin(conn, trip_id=trip_id, pin=pin, current_pin=current)


def _reset_demo_data(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    # Checked here, not in `_assert_owns`, because public-mode calls have no
    # principal and would otherwise skip ownership checks entirely.
    if not config.ALLOW_DEMO_RESET:
        raise Unauthorized(
            "reset_demo_data is disabled; set TRIP_ALLOW_DEMO_RESET=1 to enable it"
        )
    for table in (
        "postings",
        "entries",
        "accounts",
        "refunds",
        "approvals",
        "staged_plans",
        "mental_models",
        "capacity_reservations",
        "bookings",
        "quotes",
        "idempotency",
        "saga_log",
        "certificates",
        "audit_log",
        "trips",
    ):
        conn.execute(f"DELETE FROM {table}")
    rejected_path = config.DATA_DIR / "rejected_actions.jsonl"
    if rejected_path.exists():
        try:
            rejected_path.unlink()
        except OSError:
            pass
    db.audit("demo.reset")
    xray.clear_mcp_feed()
    return {
        "ok": True,
        "spoken": "Demo data has been reset. You can start a fresh trip now.",
    }


_DISRUPTION_KIND_ALIASES = {
    "delay": "flight",
    "delayed": "flight",
    "cancellation": "flight",
    "cancelled": "flight",
    "cancel": "flight",
    "flight_delay": "flight",
    "flight_cancellation": "flight",
    "hotel_delay": "hotel",
    "hotel_cancellation": "hotel",
}


_CANCELLATION_KINDS = {"cancellation", "cancelled", "cancel", "flight_cancellation", "hotel_cancellation"}


def _disruption_kind(args: dict[str, Any]) -> str:
    raw = (_str(args, "kind", required=False) or "flight").strip().lower()
    return _DISRUPTION_KIND_ALIASES.get(raw, raw)


def _disruption_cancelled(args: dict[str, Any]) -> bool:
    raw = (_str(args, "kind", required=False) or "flight").strip().lower()
    return _bool(args, "cancelled", default=False) or raw in _CANCELLATION_KINDS


def _simulate_disruption(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    return saga.evaluate_disruption(
        conn,
        trip_id=_str(args, "trip_id"),
        kind=_disruption_kind(args),
        delay_minutes=_int(args, "delay_minutes", default=240),
        cancelled=_disruption_cancelled(args),
        reason=_str(args, "reason", required=False) or "Severe weather delay",
    )


def _solve_disruption_salvage(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    return saga.solve_disruption_salvage(
        conn,
        trip_id=_str(args, "trip_id"),
        kind=_disruption_kind(args),
        delay_minutes=_int(args, "delay_minutes", default=240),
        cancelled=_disruption_cancelled(args),
        reason=_str(args, "reason", required=False) or "Weather disruption",
        preserve_stars=_bool(args, "preserve_stars", default=False),
    )


def _execute_salvage_plan(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id = _str(args, "trip_id")
    plan_id = _str(args, "plan_id")
    token = _str(args, "approval_token", required=False)
    voice_pin = _str(args, "voice_pin", required=False)
    spoken_echo = _str(args, "spoken_echo", required=False)
    key = _str(args, "idempotency_key", required=False)

    def action() -> dict[str, Any]:
        plan_row, _ = saga.get_staged_plan(conn, trip_id, plan_id)
        approvals.require(
            conn,
            trip_id=trip_id,
            action="execute_salvage",
            target_id=plan_id,
            token=token,
            amount_paise=int(plan_row["amount_paise"]),
            voice_pin=voice_pin,
            spoken_echo=spoken_echo,
        )
        return saga.execute_salvage_plan(conn, trip_id=trip_id, plan_id=plan_id)

    return _idempotent(
        conn,
        tool="execute_salvage_plan",
        trip_id=trip_id,
        key=key,
        request={"plan_id": plan_id},
        action=action,
    )


def _request_approval(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    return approvals.request(
        conn,
        trip_id=_str(args, "trip_id"),
        action=_str(args, "action"),
        target_id=_str(args, "target_id"),
        require_echo=_bool(args, "require_echo", default=False),
        require_procl=_bool(args, "require_procl", default=False),
    )


def _settle_refund(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    return bookings.settle_refund(
        conn, trip_id=_str(args, "trip_id"), refund_id=_str(args, "refund_id")
    )


def _update_budget(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id, _ = _trip_defaults(conn, args)
    key = _str(args, "idempotency_key", required=False)
    bookings.expire_holds(conn, trip_id)

    explicit_budget = _budget_from_args(args)
    has_delta = args.get("delta_rupees") is not None
    if explicit_budget is not None and has_delta:
        raise InvalidInput(
            "provide either budget_rupees (the new total) or delta_rupees (the change), not both",
            hint="two conflicting totals cannot both be honoured; a dropped delta is a silent misquote",
            fields=["budget_rupees", "delta_rupees"],
        )
    if explicit_budget is not None:
        return _idempotent(
            conn,
            tool="update_budget",
            trip_id=trip_id,
            key=key,
            request={"budget_paise": explicit_budget},
            action=lambda: trips.update_budget(conn, trip_id=trip_id, new_budget_paise=explicit_budget),
        )
    if args.get("delta_rupees") is not None:
        delta_paise = _parse_rupees_value(args["delta_rupees"], field="delta_rupees")
        return _idempotent(
            conn,
            tool="update_budget",
            trip_id=trip_id,
            key=key,
            request={"delta_paise": delta_paise},
            action=lambda: trips.update_budget(
                conn,
                trip_id=trip_id,
                new_budget_paise=int(trips.get_row(conn, trip_id)["budget_paise"]) + delta_paise,
            ),
        )
    raise InvalidInput(
        "provide budget_rupees (new total) or delta_rupees (change amount)",
        field="budget_rupees",
    )


def _recommend_trip_packages(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id = _str(args, "trip_id", required=False)
    trip = trips.get_row(conn, trip_id) if trip_id else None
    if trip_id:
        bookings.expire_holds(conn, trip_id)

    origin = args.get("origin") or args.get("from_city") or args.get("from") or (trip["origin"] if trip else None)
    destination = args.get("destination") or args.get("to_city") or args.get("to") or (trip["destination"] if trip else None)
    if not origin or not destination:
        raise InvalidInput("origin and destination are required when trip_id is omitted")

    start_date = (
        args.get("start_date")
        or args.get("depart_date")
        or (trip["start_date"] if trip else (date.today() + timedelta(days=30)).isoformat())
    )
    end_date = args.get("end_date") or (
        trip["end_date"]
        if trip
        else (inventory.parse_date(str(start_date), "start_date") + timedelta(days=3)).isoformat()
    )
    raw_prefs = args.get("preferences")
    prefs = (
        _validate_preferences(raw_prefs)
        if raw_prefs is not None
        else (json.loads(trip["preferences"] or "{}") if trip else {})
    )

    budget_paise = _budget_from_args(args)
    budget_defaulted = budget_paise is None and not trip_id
    if budget_paise is None:
        budget_paise = ledger.headroom(conn, trip_id) if trip_id else 5_000_000

    parsed_start = inventory.parse_date(str(start_date), "start_date")
    parsed_end = inventory.parse_date(str(end_date), "end_date")
    flights = inventory.search_flights(str(origin), str(destination), parsed_start.isoformat())
    hotels = inventory.search_hotels(str(destination), parsed_start.isoformat(), parsed_end.isoformat())
    activities = inventory.search_activities(str(destination), parsed_start.isoformat())
    if (parsed_end - parsed_start).days >= 2:
        day2 = (parsed_start + timedelta(days=1)).isoformat()
        activities.extend(inventory.search_activities(str(destination), day2))
    if trip_id:
        inventory.attach_quotes(conn, trip_id, flights)
        inventory.attach_quotes(conn, trip_id, hotels)
        inventory.attach_quotes(conn, trip_id, activities)
    capacity.annotate(conn, flights)
    capacity.annotate(conn, hotels)
    capacity.annotate(conn, activities)

    solved = recommend.build_packages(
        flights, hotels, activities, budget_paise=budget_paise, prefs=prefs
    )
    if trip_id:
        traps = trust_voice.scan_traps(conn, trip_id)
        seal, _, _ = trust_voice.trip_voice_seal(conn, trip_id)
        solved["voice_seal"] = seal
        solved["trap_flags"] = traps
        solved["spoken"] = trust_voice.format_risk_first(traps, solved["spoken"])
    result = {
        "trip_id": trip_id,
        "provider": config.PROVIDER_MODE,
        "query": {
            "origin": origin,
            "destination": destination,
            "start_date": str(start_date),
            "end_date": str(end_date),
        },
        "date_warnings": _date_warnings(str(start_date), "start_date")
        + _date_warnings(str(end_date), "end_date"),
        **solved,
    }
    if budget_defaulted:
        result["budget_defaulted"] = True
        result["budget_warnings"] = ["no budget was given, so it defaulted to ₹50,000"]
    return result


def _effective_booking_status(row: Any) -> str:
    if row["status"] == "held" and row["hold_expires_at"] and db.is_expired(row["hold_expires_at"]):
        return "expired"
    return str(row["status"])


def _live_availability(conn: sqlite3.Connection, item: dict[str, Any]) -> dict[str, Any]:
    """Read-only availability ignoring un-swept expired holds in capacity_reservations."""
    avail = capacity.availability(conn, item)
    rows = conn.execute(
        "SELECT b.hold_expires_at FROM capacity_reservations cr "
        "JOIN bookings b ON b.id = cr.booking_id "
        "WHERE cr.item_id = ? AND cr.service_date = ? AND cr.state = 'held' AND b.status = 'held'",
        (str(item["item_id"]), avail["service_date"]),
    ).fetchall()
    expired_count = sum(1 for r in rows if db.is_expired(r["hold_expires_at"]))
    if expired_count:
        used = max(avail["capacity_used"] - expired_count, 0)
        return {
            **avail,
            "capacity_used": used,
            "capacity_remaining": max(avail["capacity_total"] - used, 0),
        }
    return avail


def _preview_budget_impact(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    """Read-only dry run mirroring quote, capacity, status, temporal, and budget guards."""
    trip_id, _ = _trip_defaults(conn, args)
    action = _str(args, "action")
    target_id = _str(args, "target_id")
    supported = set(approvals.ACTIONS) | {"hold_flight", "hold_hotel"}
    if action not in supported:
        raise InvalidInput(
            f"unknown action {action!r}",
            action=action,
            known_actions=sorted(supported),
        )

    money = ledger.describe(conn, trip_id)
    expired_held_paise = sum(
        int(b["price_paise"])
        for b in conn.execute(
            "SELECT price_paise, hold_expires_at FROM bookings WHERE trip_id = ? AND status = 'held'",
            (trip_id,),
        ).fetchall()
        if db.is_expired(b["hold_expires_at"])
    )
    available_before = int(money["available_paise"]) + expired_held_paise
    fee = 0
    refund = 0
    blocking_reason: str | None = None
    kind = action.split("_")[1] if "_" in action else "activity"

    stress_candidate: dict[str, Any] | None = None
    if action in ("hold_flight", "hold_hotel", "book_activity"):
        item = inventory.resolve_quote(conn, trip_id, target_id, kind, consume=False)
        stress_candidate = item
        price = int(item["price_paise"])
        projected = available_before - price
        budget_ok = projected >= 0
        shortfall = max(-projected, 0)
        label = item.get("name") or f"{item.get('airline', '')} {item['item_id']}".strip()
        avail = _live_availability(conn, item)
        if avail["capacity_remaining"] <= 0:
            blocking_reason = f"no capacity left for {label} on {avail['service_date']}"
        elif action in ("hold_flight", "hold_hotel"):
            existing = bookings.find_active(conn, trip_id, kind)
            if existing is not None and _effective_booking_status(existing) in bookings.ACTIVE_STATUSES:
                blocking_reason = f"active {kind} already exists ({existing['title']}); use change_{kind} or cancel it first"
        if blocking_reason is None:
            try:
                trips.assert_bookable(conn, trip_id, item)
            except Conflict as exc:
                blocking_reason = exc.message
        feasible = budget_ok and blocking_reason is None
        spoken = (
            f"Dry run {action} for {label} ({format_inr_short(price)}): "
            + (
                f"fits budget, leaving {format_inr_short(projected)} unallocated."
                if feasible
                else (
                    f"blocked: {blocking_reason}."
                    if blocking_reason and budget_ok
                    else f"over budget by {format_inr_short(shortfall)} (only {format_inr_short(available_before)} free)."
                )
            )
        )
    elif action in ("confirm_flight", "confirm_hotel"):
        row = bookings.get_booking(conn, trip_id, target_id)
        price = int(row["price_paise"])
        eff_status = _effective_booking_status(row)
        projected = available_before
        shortfall = 0
        if eff_status != "held":
            blocking_reason = f"booking {row['title']} is {eff_status}; only an active hold can be confirmed"
        budget_ok = blocking_reason is None
        feasible = budget_ok
        spoken = (
            f"Dry run {action} for {row['title']} ({format_inr_short(price)}): "
            + (
                f"moves already-held funds to committed; spendable budget stays {format_inr_short(projected)}."
                if feasible
                else blocking_reason + "."
            )
        )
    elif action.startswith("cancel_"):
        row = bookings.get_booking(conn, trip_id, target_id)
        price = int(row["price_paise"])
        eff_status = _effective_booking_status(row)
        if eff_status not in bookings.ACTIVE_STATUSES:
            blocking_reason = f"booking {row['title']} is already {eff_status}"
            projected = available_before
            budget_ok = False
            feasible = False
            shortfall = 0
            spoken = f"Dry run {action}: {blocking_reason}."
        else:
            fee = bookings.penalty_for(row["kind"], price) if eff_status == "confirmed" else 0
            refund = price - fee if eff_status == "confirmed" else price
            projected = available_before + (refund if (eff_status == "held" or config.SETTLE_REFUNDS_IMMEDIATELY) else 0)
            budget_ok = True
            feasible = True
            shortfall = 0
            spoken = (
                f"Dry run {action} for {row['title']}: fee {format_inr_short(fee)}, "
                f"refund {format_inr_short(refund)}, projected spendable {format_inr_short(projected)}."
            )
    elif action == "execute_salvage":
        _, plan = saga.get_staged_plan(conn, trip_id, target_id)
        price = int(plan["amount_paise"])
        fee = int(plan.get("total_penalties_paise", 0))
        refund = int(plan.get("total_refund_paise", 0))
        immediate_return = int(plan.get("cash_returned_paise", 0))
        projected = available_before + immediate_return - price
        budget_ok = projected >= 0
        shortfall = max(-projected, 0)
        for p_spec in plan.get("purchases", []):
            p_item = inventory.resolve_quote(conn, trip_id, p_spec["quote_id"], p_spec["kind"], consume=False)
            avail = _live_availability(conn, p_item)
            if avail["capacity_remaining"] <= 0:
                blocking_reason = f"no capacity left for {p_item.get('name') or p_item['item_id']} on {avail['service_date']}"
                break
        feasible = budget_ok and blocking_reason is None
        spoken = (
            f"Dry run {action} ({target_id}): fee {format_inr_short(fee)}, refund {format_inr_short(refund)}, "
            f"projected spendable {format_inr_short(projected)}."
            if feasible
            else f"Dry run {action} blocked: {blocking_reason or f'over budget by {format_inr_short(shortfall)}'}."
        )
    else:  # change_flight / change_hotel
        new_item = inventory.resolve_quote(conn, trip_id, target_id, kind, consume=False)
        stress_candidate = new_item
        old = bookings.find_active(conn, trip_id, kind)
        old_eff = _effective_booking_status(old) if old is not None else "none"
        old_active = old is not None and old_eff in bookings.ACTIVE_STATUSES
        price = int(new_item["price_paise"])
        old_price = int(old["price_paise"]) if old_active else 0
        fee = bookings.penalty_for(kind, old_price) if (old_active and old_eff == "confirmed") else 0
        refund = old_price - fee
        immediate_return = refund if (old_eff == "held" or config.SETTLE_REFUNDS_IMMEDIATELY) else 0
        projected = available_before + immediate_return - price
        budget_ok = old_active and projected >= 0
        shortfall = max(price - (available_before + immediate_return), 0) if old_active else 0
        avail = _live_availability(conn, new_item)
        label = new_item.get("name") or new_item["item_id"]
        if not old_active:
            blocking_reason = f"no active {kind} exists yet; hold and confirm one before using {action}"
        elif avail["capacity_remaining"] <= 0:
            blocking_reason = f"no capacity left for {label} on {avail['service_date']}"
        else:
            try:
                trips.assert_bookable(conn, trip_id, new_item, ignore_booking_id=old["id"])
            except Conflict as exc:
                blocking_reason = exc.message
        feasible = budget_ok and blocking_reason is None
        if blocking_reason:
            spoken = f"Dry run {action}: {blocking_reason}."
        elif budget_ok:
            spoken = (
                f"Dry run {action} to {label} ({format_inr_short(price)}): replaces {old['title']} "
                f"(refund {format_inr_short(refund)}, fee {format_inr_short(fee)}), "
                f"projected spendable {format_inr_short(projected)}."
            )
        else:
            spoken = (
                f"Dry run {action} to {label} ({format_inr_short(price)}): exceeds affordable ceiling by "
                f"{format_inr_short(shortfall)} after {format_inr_short(fee)} fee."
            )

    stress = trust_voice.stress_replay_itinerary(conn, trip_id, candidate=stress_candidate)
    if stress["cliff_first"] and feasible:
        spoken = f"{stress['stress_summary']} {spoken}"

    return {
        "trip_id": trip_id,
        "action": action,
        "target_id": target_id,
        "price_paise": price,
        "fee_paise": fee,
        "refund_paise": refund,
        "available_before_paise": available_before,
        "projected_available_paise": projected,
        "within_budget": budget_ok,
        "feasible": feasible,
        "blocking_reason": blocking_reason,
        "shortfall_paise": shortfall,
        "stress_replay": stress,
        "spoken": spoken,
    }


# --------------------------------------------------------------------------- #
# Reads and audit
# --------------------------------------------------------------------------- #

def _get_itinerary(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id, _ = _trip_defaults(conn, args)
    return bookings.itinerary(conn, trip_id)


def _get_budget(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id, _ = _trip_defaults(conn, args)
    bookings.expire_holds(conn, trip_id)
    money = ledger.describe(conn, trip_id)
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id, money)
    traps = trust_voice.scan_traps(conn, trip_id)
    held = int(money.get("held_paise") or 0)
    held_note = f", and another {money['held']} is on hold" if held else ""
    body = (
        f"You have spent {money['spent']} of your {money['initial_budget']} budget. "
        f"{money['remaining_budget']} is spendable now{held_note}; "
        f"{money['unallocated']} is unspent in total, and "
        f"{format_inr_short(int(money['refunds_settled_paise']))} has been refunded so far. "
        + footer
    )
    return {
        "trip_id": trip_id,
        "money": money,
        "voice_seal": seal,
        "spoken_equation": eq,
        "trap_flags": traps,
        "spoken": trust_voice.format_risk_first(traps, body),
    }


def _get_ledger(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id, _ = _trip_defaults(conn, args)
    verification = db.verify_ledger(conn, trip_id)
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id)
    return {
        "trip_id": trip_id,
        "verification": verification,
        "entries": ledger.entries(conn, trip_id),
        "sagas": saga.history(conn, trip_id),
        "voice_seal": seal,
        "spoken_equation": eq,
        "spoken": (
            f"Ledger verification passed: every entry balances and the buckets sum to the budget. {footer}"
            if verification["ok"]
            else "Ledger verification FAILED: " + "; ".join(verification["problems"])
        ),
    }


def _verify_spoken_claim(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id, _ = _trip_defaults(conn, args)
    bookings.expire_holds(conn, trip_id)
    spent_paise = (
        _parse_rupees_value(args["claimed_spent_rupees"], field="claimed_spent_rupees")
        if args.get("claimed_spent_rupees") is not None and str(args.get("claimed_spent_rupees")).strip() != ""
        else None
    )
    remaining_paise = (
        _parse_rupees_value(args["claimed_remaining_rupees"], field="claimed_remaining_rupees")
        if args.get("claimed_remaining_rupees") is not None and str(args.get("claimed_remaining_rupees")).strip() != ""
        else None
    )
    claimed_dest = _str(args, "claimed_destination", required=False)
    claimed_seal = _str(args, "claimed_seal", required=False)
    claimed_fee_free = (
        _bool(args, "claimed_fee_free", default=False)
        if "claimed_fee_free" in args and args["claimed_fee_free"] is not None
        else None
    )
    return trust_voice.verify_spoken_claim(
        conn,
        trip_id=trip_id,
        claimed_spent_paise=spent_paise,
        claimed_remaining_paise=remaining_paise,
        claimed_destination=claimed_dest,
        claimed_seal=claimed_seal,
        claimed_fee_free=claimed_fee_free,
    )


def _sync_mental_model(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id, _ = _trip_defaults(conn, args)
    bookings.expire_holds(conn, trip_id)
    return trust_voice.sync_mental_model(
        conn,
        trip_id,
        acknowledge=_bool(args, "acknowledge", default=True),
        save_branch=_str(args, "save_branch", required=False),
        switch_branch=_str(args, "switch_branch", required=False),
    )


def _issue_certificate(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id, _ = _trip_defaults(conn, args)
    bookings.expire_holds(conn, trip_id)
    return certificate.issue(conn, trip_id)


def _export_certificate(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    trip_id, _ = _trip_defaults(conn, args)
    path = certificate.write_to_disk(conn, trip_id)
    db.audit("certificate.exported", trip_id=trip_id, path=str(path))
    # The file lives on the server, which a remote MCP client cannot read. Return
    # the signed document itself so the caller can archive or re-verify it.
    record = conn.execute(
        "SELECT id, payload, digest, signature FROM certificates WHERE trip_id = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (trip_id,),
    ).fetchone()
    document = {
        "certificate_id": record["id"],
        "digest_sha256": record["digest"],
        "signature_b64": record["signature"],
        "payload": json.loads(record["payload"]),
    }
    return {
        "trip_id": trip_id,
        "delivery": "inline",
        "certificate": document,
        "server_path": str(path),
        "path": str(path),
        "verified_locally": certificate.verify(document["payload"], document["signature_b64"])["valid"],
        "spoken": (
            f"The signed reconciliation certificate for {trip_id} is attached in full "
            f"(digest {record['digest'][:16]}), so it can be verified without reaching the server. "
            "A copy was also written on the server; no email is sent."
        ),
    }


def _verify_certificate(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    payload = args.get("payload")
    if payload is None:
        payload = args.get("certificate")
    signature = args.get("signature_b64")
    unwrapped = None
    # Accept the natural export shapes: the whole export_certificate result
    # ({"certificate": {...}}), its certificate object ({"payload", "signature_b64"}),
    # or the bare payload + signature. Refusing the first two made an untampered
    # certificate look forged (valid: false) instead of malformed.
    if isinstance(payload, dict) and isinstance(payload.get("certificate"), dict):
        payload = payload["certificate"]
        unwrapped = "export_result"
    if isinstance(payload, dict) and isinstance(payload.get("payload"), dict):
        if not signature:
            signature = payload.get("signature_b64")
        payload = payload["payload"]
        unwrapped = unwrapped or "certificate_object"
    if not isinstance(payload, dict):
        raise InvalidInput(
            "payload must be the certificate payload, the certificate object from "
            "export_certificate, or the whole export result"
        )
    if not signature:
        raise InvalidInput("signature_b64 is required")
    result = certificate.verify(payload, str(signature), args.get("public_key_pem"))
    response = {
        **result,
        # The check itself ran fine, so this is not a tool error; branch on `valid`
        # (or its alias `ok`) instead of isError.
        "ok": result["valid"],
        "status": "valid" if result["valid"] else "invalid",
        "spoken": "Signature valid." if result["valid"] else f"Signature invalid: {result['reason']}",
    }
    if unwrapped:
        response["accepted_as"] = unwrapped
    return response


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #

_TRIP_ID = {"type": "string", "description": "Trip id returned by create_trip."}
_QUOTE_ID = {"type": "string", "description": "quote_id from a search result."}
_BOOKING_ID = {"type": "string", "description": "booking_id from a hold or booking result."}
_IDEMPOTENCY = {
    "type": "string",
    "description": "Optional. Repeat the same key to safely retry a mutation without double-booking.",
}
_APPROVAL = {
    "type": "string",
    "description": (
        "approval_token from request_approval. Required for every action that commits money; "
        "it is bound to this booking or quote and to the price the traveler was told."
    ),
}
_VOICE_PIN = {
    "type": "string",
    "description": (
        "Spoken voice PIN (4-8 digits/chars). Required ONLY if request_approval returned "
        "requires_pin=true; never invent this — pass only what the traveler just spoke."
    ),
}
_SPOKEN_ECHO = {
    "type": "string",
    "description": (
        "Optional spoken readback from the traveler confirming the exact rupee amount and "
        "destination/item. Required when request_approval returned requires_echo=true; "
        "validated whenever provided."
    ),
}


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TOOLS: dict[str, dict[str, Any]] = {
    "create_trip": {
        "description": (
            "Create a trip from the traveler's request. Budget may be given in rupees "
            "(defaults to ₹50,000 if omitted; that default is reported in budget_warnings and "
            "budget_defaulted, never applied silently). start_date defaults to today + 30 days "
            "and end_date to start + 3 days; both defaults, past dates, and non-ISO spellings "
            "(e.g. 20/12/2026 read as 2026-12-20) are reported as date_warnings. "
            "A start date in the past is accepted but flagged, never silently corrected. "
            "Preferences are validated: min_hotel_rating must be 1-5 and flight_preference "
            "one of cheapest/fastest/morning/balanced; an impossible preference is refused. "
            "These defaults exist for direct API callers only: a voice agent must pass the "
            "traveler's spoken budget and dates and must never rely on them."
        ),
        "inputSchema": _schema(
            {
                "user_id": {"type": "string", "description": "Traveler name or id (optional)."},
                "origin": {"type": "string", "description": "City or airport code, e.g. Delhi or DEL."},
                "destination": {"type": "string"},
                "start_date": {"type": "string", "description": "ISO date, the outbound day (optional)."},
                "end_date": {"type": "string", "description": "ISO date, the return day (optional; defaults to +3 days)."},
                "budget_rupees": {"type": ["string", "number"], "description": "Total budget in rupees."},
                "budget": {"type": ["string", "number"], "description": "Alias for budget_rupees."},
                "budget_paise": {"type": "integer"},
                "preferences": {
                    "type": "object",
                    "description": (
                        'Soft preferences, e.g. {"flight_preference": "morning", "min_hotel_rating": 4, "echo_seal": false}. '
                        "min_hotel_rating must be 1-5; flight_preference must be cheapest, fastest, morning, or balanced."
                    ),
                    "properties": {
                        "flight_preference": {
                            "type": "string",
                            "enum": list(recommend.PREFERENCE_CHOICES),
                        },
                        "min_hotel_rating": {"type": "integer", "minimum": 1, "maximum": 5},
                        "echo_seal": {"type": "boolean"},
                        "procl_lock": {"type": "boolean"},
                        "voice_pin": {"type": "string"},
                    },
                },
            },
            ["origin", "destination"],
        ),
        "aliases": {"from_city", "from", "to_city", "to", "checkin", "checkout", "total_budget_rupees", "traveler_name", "traveller_name"},
        "handler": _create_trip,
        "mutating": True,
    },
    "get_trip": {
        "description": "Read a trip and its current money summary.",
        "inputSchema": _schema({"trip_id": _TRIP_ID}, ["trip_id"]),
        "handler": _get_trip,
        "mutating": False,
    },
    "search_flights": {
        "description": (
            "Search flights (pass trip_id for bookable quote_ids, or origin/destination/depart_date directly). "
            f"Quotes stay bookable for {config.QUOTE_TTL_SECONDS} seconds. With trip_id, each option "
            "carries affordable=true/false against the remaining budget. Results are under `ranked` "
            "(best first) with the top pick also in `recommended`; `count` is how many were found. "
            "Response fields: `pareto_ids` are the non-dominated item_ids on price and duration; "
            "`hdss_schedule` is the recommended spoken order with true_cost; `stress_replay` is a "
            "read-only robustness check for the top pick; `trap_flags` are advisory risk clauses; "
            "`date_warnings` reports past or non-ISO dates; `unallocated_budget` is spendable now. "
            "A flight_preference of 'morning' means a 05:00-11:59 departure, and non-morning "
            "options are flagged with PREFERENCE_DRIFT rather than reported as applied."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "origin": {"type": "string"},
                "destination": {"type": "string"},
                "depart_date": {"type": "string"},
            },
            [],
        ),
        "aliases": {"from_city", "from", "to_city", "to", "departure_date", "date"},
        "handler": _search_flights,
        "mutating": False,
    },
    "search_hotels": {
        "description": (
            "Search hotels (pass trip_id for bookable quote_ids, or city/checkin/checkout directly). "
            f"Quotes stay bookable for {config.QUOTE_TTL_SECONDS} seconds. With trip_id, each option "
            "carries affordable=true/false against the remaining budget. Results are under `ranked` "
            "(best first) with the top pick also in `recommended`; `count` is how many the city has "
            "and `matched_count` is how many passed the trip's preferences. `pareto_ids` are the "
            "non-dominated item_ids on price and rating, and the explanation states when a "
            "min_hotel_rating filter matched nothing and all hotels are being shown. Call this only "
            "when the traveler asks about hotels or stays, never as a follow-up to a flight search."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "city": {"type": "string"},
                "checkin": {"type": "string"},
                "checkout": {"type": "string"},
            },
            [],
        ),
        "aliases": {"destination", "check_in", "start_date", "check_out", "end_date"},
        "handler": _search_hotels,
        "mutating": False,
    },
    "search_activities": {
        "description": (
            "Search tours and activities in a city (pass trip_id for bookable quote_ids, or city/date directly). "
            f"Quotes stay bookable for {config.QUOTE_TTL_SECONDS} seconds. With trip_id it returns the "
            "same unallocated_budget, affordable_item_ids and per-item affordable flag as flight/hotel search. "
            "Results are under `ranked` (best first) with the top pick also in `recommended`; "
            "`pareto_ids` are the non-dominated item_ids on price."
        ),
        "inputSchema": _schema(
            {"trip_id": _TRIP_ID, "city": {"type": "string"}, "date": {"type": "string"}}, []
        ),
        "aliases": {"destination", "day"},
        "handler": _search_activities,
        "mutating": False,
    },
    "hold_flight": {
        "description": (
            "Step 1 of flight booking: reserve quote_id and return booking_id. Next call "
            f"request_approval then confirm_flight. The hold expires after {config.HOLD_TTL_SECONDS} seconds. "
            "Call it only after the traveler chooses that option in their latest turn."
        ),
        "inputSchema": _schema(
            {"trip_id": _TRIP_ID, "quote_id": _QUOTE_ID, "idempotency_key": _IDEMPOTENCY},
            ["trip_id", "quote_id"],
        ),
        "handler": _hold("flight"),
        "mutating": True,
    },
    "confirm_flight": {
        "description": "Commit a held flight. Requires the traveler's spoken confirmation first.",
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "booking_id": _BOOKING_ID,
                "approval_token": _APPROVAL,
                "voice_pin": _VOICE_PIN,
                "spoken_echo": _SPOKEN_ECHO,
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id", "booking_id", "approval_token"],
        ),
        "handler": _confirm("flight"),
        "mutating": True,
    },
    "cancel_flight": {
        "description": "Cancel a held or booked flight, refunding to the budget.",
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "booking_id": _BOOKING_ID,
                "reason": {"type": "string"},
                "approval_token": _APPROVAL,
                "voice_pin": _VOICE_PIN,
                "spoken_echo": _SPOKEN_ECHO,
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id", "booking_id", "approval_token"],
        ),
        "handler": _cancel("flight"),
        "mutating": True,
    },
    "change_flight": {
        "description": (
            "Swap the active flight for a newly quoted one. Cancels, refunds, and rebooks as one saga. "
            "Changing to the flight already booked is refused up front: no fee is charged for a no-op."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "quote_id": _QUOTE_ID,
                "approval_token": _APPROVAL,
                "voice_pin": _VOICE_PIN,
                "spoken_echo": _SPOKEN_ECHO,
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id", "quote_id", "approval_token"],
        ),
        "handler": _change("flight"),
        "mutating": True,
    },
    "hold_hotel": {
        "description": (
            "Step 1 of hotel booking: reserve quote_id and return booking_id. Next call "
            f"request_approval then confirm_hotel. The hold expires after {config.HOLD_TTL_SECONDS} seconds. "
            "Call it only after the traveler chooses that option in their latest turn."
        ),
        "inputSchema": _schema(
            {"trip_id": _TRIP_ID, "quote_id": _QUOTE_ID, "idempotency_key": _IDEMPOTENCY},
            ["trip_id", "quote_id"],
        ),
        "handler": _hold("hotel"),
        "mutating": True,
    },
    "confirm_hotel": {
        "description": "Commit a held hotel. Requires the traveler's spoken confirmation first.",
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "booking_id": _BOOKING_ID,
                "approval_token": _APPROVAL,
                "voice_pin": _VOICE_PIN,
                "spoken_echo": _SPOKEN_ECHO,
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id", "booking_id", "approval_token"],
        ),
        "handler": _confirm("hotel"),
        "mutating": True,
    },
    "cancel_hotel": {
        "description": "Cancel a held or booked hotel. Confirmed hotels lose the flat cancellation fee.",
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "booking_id": _BOOKING_ID,
                "reason": {"type": "string"},
                "approval_token": _APPROVAL,
                "voice_pin": _VOICE_PIN,
                "spoken_echo": _SPOKEN_ECHO,
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id", "booking_id", "approval_token"],
        ),
        "handler": _cancel("hotel"),
        "mutating": True,
    },
    "change_hotel": {
        "description": (
            "Swap the active hotel for a newly quoted one, with refund and penalty handled by the saga. "
            "Changing to the hotel already booked is refused up front: no fee is charged for a no-op."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "quote_id": _QUOTE_ID,
                "approval_token": _APPROVAL,
                "voice_pin": _VOICE_PIN,
                "spoken_echo": _SPOKEN_ECHO,
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id", "quote_id", "approval_token"],
        ),
        "handler": _change("hotel"),
        "mutating": True,
    },
    "book_activity": {
        "description": "Book an activity. Small ticket, so it is confirmed immediately without a hold.",
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "quote_id": _QUOTE_ID,
                "approval_token": _APPROVAL,
                "voice_pin": _VOICE_PIN,
                "spoken_echo": _SPOKEN_ECHO,
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id", "quote_id", "approval_token"],
        ),
        "handler": _book_activity,
        "mutating": True,
    },
    "cancel_activity": {
        "description": "Cancel a booked activity with a full refund.",
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "booking_id": _BOOKING_ID,
                "reason": {"type": "string"},
                "approval_token": _APPROVAL,
                "voice_pin": _VOICE_PIN,
                "spoken_echo": _SPOKEN_ECHO,
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id", "booking_id", "approval_token"],
        ),
        "handler": _cancel("activity"),
        "mutating": True,
    },
    "request_approval": {
        "description": (
            "Ask for permission to commit money. Returns a single-use token bound to the exact "
            "action, target, trip and price, plus the sentence to say out loud. Read the phrase, "
            f"wait for a spoken yes, then pass the token to the action. The token expires after "
            f"{config.APPROVAL_TTL_SECONDS} seconds. Refused for a target that is already final "
            "(confirmed, cancelled, or already used) — there is nothing left to approve. "
            "`target_id_kind` names the id type for this action (booking_id, quote_id, or plan_id). "
            "`echo_challenge` is the readback spec when echo is required; `procl_lock` is the "
            "contrast cue when PROCL is required; `mandatory_disclosures` and `trap_flags` are the "
            "risk clauses already prefixed to `phrase`; `requires_pin`/`requires_echo` say what the "
            "action will demand."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "action": {
                    "type": "string",
                    "enum": sorted(approvals.ACTIONS),
                    "description": "The money-moving tool you intend to call.",
                },
                "target_id": {
                    "type": "string",
                    "description": "booking_id for confirm_/cancel_, quote_id for change_/book_activity, plan_id for execute_salvage.",
                },
                "require_echo": {
                    "type": "boolean",
                    "description": "Optional. If true, require traveler EchoSeal readback (spoken_echo) before executing.",
                },
                "require_procl": {
                    "type": "boolean",
                    "description": "Optional. If true, require PROCL 1-2 word orthogonal contrast cue in spoken_echo.",
                },
            },
            ["trip_id", "action", "target_id"],
        ),
        "handler": _request_approval,
        "mutating": True,
    },
    "settle_refund": {
        "description": (
            "Settle a pending refund once a provider confirms it."
            + (
                " This deployment settles refunds immediately, so cancellations already report "
                "status 'settled' and calling this returns AlreadyFinal; it only has work to do when "
                "the server runs with SETTLE_REFUNDS_IMMEDIATELY=0."
                if config.SETTLE_REFUNDS_IMMEDIATELY
                else " Refunds stay pending (SETTLE_REFUNDS_IMMEDIATELY=0) until this is called."
            )
            + " Rejects a second settlement."
        ),
        "inputSchema": _schema(
            {"trip_id": _TRIP_ID, "refund_id": {"type": "string", "description": "refund_id from a cancellation."}},
            ["trip_id", "refund_id"],
        ),
        "handler": _settle_refund,
        "mutating": True,
    },
    "get_itinerary": {
        "description": "Read the full itinerary with money totals, formatted for speech.",
        "inputSchema": _schema({"trip_id": _TRIP_ID}, ["trip_id"]),
        "handler": _get_itinerary,
        "mutating": False,
    },
    "get_budget": {
        "description": "Read spent, unallocated, and refunded amounts for the trip.",
        "inputSchema": _schema({"trip_id": _TRIP_ID}, ["trip_id"]),
        "handler": _get_budget,
        "mutating": False,
    },
    "get_ledger": {
        "description": "Full double-entry journal plus a verification result. Use before claiming the money reconciles.",
        "inputSchema": _schema({"trip_id": _TRIP_ID}, ["trip_id"]),
        "handler": _get_ledger,
        "mutating": False,
    },
    "verify_spoken_claim": {
        "description": (
            "Read-only GlassEar auditor: check spoken budget, spent, destination, fee-free, "
            "or VoiceSeal claims against live SQLite ledger balances and active trap radar."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "claimed_spent_rupees": {"type": "string", "description": "Optional spent rupee amount claimed aloud."},
                "claimed_remaining_rupees": {"type": "string", "description": "Optional remaining spendable rupee amount claimed aloud."},
                "claimed_destination": {"type": "string", "description": "Optional destination city or IATA code claimed aloud."},
                "claimed_seal": {"type": "string", "description": "Optional VoiceSeal word-number token claimed aloud (e.g. 'Amber-47')."},
                "claimed_fee_free": {"type": "boolean", "description": "Optional true if zero cancellation fees were claimed."},
            },
            ["trip_id"],
        ),
        "handler": _verify_spoken_claim,
        "mutating": False,
    },
    "issue_certificate": {
        "description": "Build and RSA-sign the reconciliation certificate for the trip.",
        "inputSchema": _schema({"trip_id": _TRIP_ID}, ["trip_id"]),
        "handler": _issue_certificate,
        "mutating": True,
    },
    "export_certificate": {
        "description": (
            "Export the signed certificate. Returns the full payload + signature inline so a remote "
            "client can archive and re-verify it, and also writes a copy on the server. No email is sent."
        ),
        "inputSchema": _schema({"trip_id": _TRIP_ID}, ["trip_id"]),
        "handler": _export_certificate,
        "mutating": True,
    },
    "verify_certificate": {
        "description": (
            "Verify a certificate's signature against the payload. Accepts the bare payload plus "
            "signature_b64, the `certificate` object returned by export_certificate, or the whole "
            "export_certificate result. A forged or edited certificate is a successful check with a "
            "negative answer: isError stays false, so branch on 'valid' (alias 'ok'); 'status' is "
            "'valid' or 'invalid'. `accepted_as` names the wrapper that was unwrapped, if any."
        ),
        "inputSchema": _schema(
            {
                "payload": {"type": "object", "description": "Certificate payload, or the certificate object."},
                "certificate": {
                    "type": "object",
                    "description": "The `certificate` object from export_certificate; alternative to payload.",
                },
                "signature_b64": {"type": "string"},
                "public_key_pem": {"type": "string"},
            },
            [],
        ),
        "handler": _verify_certificate,
        "mutating": False,
    },
    "set_voice_pin": {
        "description": (
            "Set or update a 4-to-8 character spoken voice PIN required before any money moves on this trip. "
            "The first PIN needs no proof; replacing an existing PIN requires current_pin, and the change "
            "is refused while the trip is locked out after failed attempts."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "voice_pin": {"type": "string", "description": "4 to 8 digits/characters chosen by the traveler."},
                "current_pin": {
                    "type": "string",
                    "description": "The existing PIN. Required only when replacing a PIN already set on this trip.",
                },
            },
            ["trip_id", "voice_pin"],
        ),
        "aliases": {"pin", "old_pin"},
        "handler": _set_voice_pin,
        "mutating": True,
    },
    "simulate_disruption": {
        "description": (
            "Evaluate a disruption to the active flight or hotel booking: a delay (delay_minutes) "
            "or a cancellation (cancelled=true), check itinerary collisions, and compute budget-safe "
            "replacement quotes ready for request_approval + change_*. `kind` selects which booking "
            "is disrupted; it is not the disruption type."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "kind": {
                    "type": "string",
                    "enum": ["flight", "hotel"],
                    "description": "Which active booking is disrupted: flight or hotel (default flight). For flights, 'delay' is a delay alias and 'cancellation' implies cancelled=true.",
                },
                "delay_minutes": {"type": "integer", "description": "Delay duration in minutes."},
                "cancelled": {"type": "boolean", "description": "True if the provider cancelled the booking."},
                "reason": {"type": "string", "description": "Short reason such as 'Weather delay at DEL'."},
            },
            ["trip_id"],
        ),
        "handler": _simulate_disruption,
        "mutating": True,
    },
    "solve_disruption_salvage": {
        "description": (
            "Joint multi-leg disruption salvage solver across flight, hotel, and activities. "
            "Finds budget-safe coordinated recovery plans (dropping colliding/costly activities or "
            "downgrading hotels if needed) and stages plan_id for one-step approval."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "kind": {
                    "type": "string",
                    "enum": ["flight", "hotel"],
                    "description": "Disrupted booking kind (default 'flight'). For flights, 'delay' is a delay alias and 'cancellation' implies cancelled=true.",
                },
                "delay_minutes": {"type": "integer", "description": "Delay duration in minutes."},
                "cancelled": {"type": "boolean", "description": "True if the provider cancelled the booking."},
                "reason": {"type": "string", "description": "Short disruption reason."},
                "preserve_stars": {"type": "boolean", "description": "If true, avoid downgrading hotel star rating."},
            },
            ["trip_id"],
        ),
        "handler": _solve_disruption_salvage,
        "mutating": True,
    },
    "execute_salvage_plan": {
        "description": (
            "Atomically execute a staged joint disruption salvage plan in one transaction. "
            "Requires approval_token from request_approval(action='execute_salvage', target_id=plan_id)."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "plan_id": {"type": "string", "description": "plan_id returned by solve_disruption_salvage."},
                "approval_token": _APPROVAL,
                "voice_pin": _VOICE_PIN,
                "spoken_echo": _SPOKEN_ECHO,
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id", "plan_id", "approval_token"],
        ),
        "handler": _execute_salvage_plan,
        "mutating": True,
    },
    "reset_demo_data": {
        "description": (
            "Clear all trips, bookings, and ledger state so evaluators can start fresh between tests. "
            "Disabled unless the operator starts the server with TRIP_ALLOW_DEMO_RESET=1; when "
            "disabled it returns Unauthorized and changes nothing."
        ),
        "inputSchema": _schema({}, []),
        "handler": _reset_demo_data,
        "mutating": True,
    },
    "update_budget": {
        "description": (
            "Raise or safely adjust a trip's budget via a balanced ADJUST_BUDGET ledger entry. "
            "Pass either budget_rupees (the new total) or delta_rupees (the change), never both; "
            "sending both is rejected instead of silently dropping the delta. Call it only when "
            "the traveler explicitly asks to change the budget; never raise a budget to make an "
            "option affordable."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "budget_rupees": {"type": ["string", "number"], "description": "New total budget in rupees."},
                "budget": {"type": ["string", "number"], "description": "Alias for budget_rupees."},
                "budget_paise": {"type": "integer"},
                "delta_rupees": {"type": ["string", "number"], "description": "Optional change to add/subtract from current budget."},
                "idempotency_key": _IDEMPOTENCY,
            },
            ["trip_id"],
        ),
        "aliases": {"total_budget_rupees"},
        "handler": _update_budget,
        "mutating": True,
    },
    "recommend_trip_packages": {
        "description": (
            "Solve budget-safe complete Flight + Hotel + Activity combinations in one call. "
            "Pass trip_id to attach bookable quote_ids, or origin/destination/budget_rupees statelessly."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "origin": {"type": "string"},
                "destination": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "budget_rupees": {"type": ["string", "number"]},
                "budget": {"type": ["string", "number"]},
                "preferences": {
                    "type": "object",
                    "description": (
                        'Soft preferences, e.g. {"flight_preference": "morning", "min_hotel_rating": 4}. '
                        "min_hotel_rating must be 1-5; flight_preference must be cheapest, fastest, morning, or balanced."
                    ),
                    "properties": {
                        "flight_preference": {
                            "type": "string",
                            "enum": list(recommend.PREFERENCE_CHOICES),
                        },
                        "min_hotel_rating": {"type": "integer", "minimum": 1, "maximum": 5},
                    },
                },
            },
            [],
        ),
        "aliases": {"from_city", "from", "to_city", "to", "depart_date", "budget_paise", "total_budget_rupees"},
        "handler": _recommend_trip_packages,
        "mutating": False,
    },
    "preview_budget_impact": {
        "description": (
            "Read-only financial dry run for any hold, booking, swap, salvage plan, or cancellation. "
            "Computes exact fee, refund, and projected unallocated budget without mutating state."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "action": {
                    "type": "string",
                    "enum": sorted(set(approvals.ACTIONS) | {"hold_flight", "hold_hotel"}),
                    "description": "Action to dry-run.",
                },
                "target_id": {
                    "type": "string",
                    "description": "quote_id for hold_/change_/book_activity, booking_id for confirm_/cancel_, plan_id for execute_salvage.",
                },
            },
            ["trip_id", "action", "target_id"],
        ),
        "handler": _preview_budget_impact,
        "mutating": False,
    },
    "sync_mental_model": {
        "description": (
            "Mental-Model Diff Synchronization (MMDS): compute minimal causal diff from last heard state, "
            "emit a 2-number Conservation Beat (spent vs spendable left), and optionally save or compare named voice branches. "
            "switch_branch with a name that was never saved is a NotFound error listing the branches that exist."
        ),
        "inputSchema": _schema(
            {
                "trip_id": _TRIP_ID,
                "acknowledge": {"type": "boolean", "description": "If true (default), advance the acknowledged snapshot."},
                "save_branch": {"type": "string", "description": "Optional handle name (e.g. 'Alpha') to bookmark current state."},
                "switch_branch": {"type": "string", "description": "Optional branch handle name to diff live state against."},
            },
            ["trip_id"],
        ),
        "handler": _sync_mental_model,
        "mutating": True,
    },
}


def list_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "description": spec["description"],
            "inputSchema": spec["inputSchema"],
        }
        for name, spec in TOOLS.items()
    ]


def _assert_owns(
    conn: sqlite3.Connection, name: str, args: dict[str, Any], principal: str
) -> None:
    """A bearer token may only touch its own trips, and may only plan for itself."""
    if name == "create_trip":
        requested = args.get("user_id") or args.get("traveler_name") or args.get("traveller_name")
        if requested is None:
            args["user_id"] = principal
        elif not isinstance(requested, str) or not requested.strip():
            raise InvalidInput("user_id must be a non-empty string", field="user_id")
        elif requested.strip() != principal:
            raise Unauthorized(
                "a traveler can only create trips for themselves",
                requested_user_id=requested.strip(),
            )
        return
    trip_id = args.get("trip_id")
    if trip_id is not None:
        if not isinstance(trip_id, str) or isinstance(trip_id, bool):
            raise InvalidInput("trip_id must be a string", field="trip_id")
        cleaned_id = trip_id.strip()
        if cleaned_id:
            row = conn.execute("SELECT user_id FROM trips WHERE id = ?", (cleaned_id,)).fetchone()
            if row is None:
                raise NotFound(f"trip {cleaned_id} does not exist", trip_id=cleaned_id)
            if row["user_id"] != principal:
                raise Unauthorized(
                    "that trip belongs to a different traveler",
                    trip_id=cleaned_id,
                )


def call_tool(
    name: str, arguments: dict[str, Any] | None, principal: str | None = None
) -> dict[str, Any]:
    """Run one tool. `principal` is set by the HTTP layer; local calls may omit it."""
    started = time.perf_counter()
    spec = TOOLS.get(name)
    if spec is None:
        exc = InvalidInput(f"unknown tool {name!r}", tool=name, known=sorted(TOOLS))
        xray.record_mcp_call(
            tool=str(name),
            trip_id=None,
            args=arguments if isinstance(arguments, dict) else {},
            duration_ms=(time.perf_counter() - started) * 1000.0,
            ok=False,
            error_code=exc.code,
            spoken_preview=exc.message,
        )
        raise exc
    args = {} if arguments is None else arguments
    if not isinstance(args, dict):
        exc = InvalidInput("arguments must be an object")
        audit_persist.record(tool=name, args={"raw_type": type(args).__name__}, error=exc, principal=principal)
        xray.record_mcp_call(
            tool=name,
            trip_id=None,
            args={"raw_type": type(args).__name__},
            duration_ms=(time.perf_counter() - started) * 1000.0,
            ok=False,
            error_code=exc.code,
            spoken_preview=exc.message,
        )
        raise exc
    args = dict(args)
    allowed_keys = set(spec["inputSchema"]["properties"]) | set(spec.get("aliases", ()))
    log_tid = args.get("trip_id") if isinstance(args.get("trip_id"), str) else None
    with db.transaction() as conn:
        try:
            if principal is not None:
                _assert_owns(conn, name, args, principal)
            unknown = sorted(k for k in args if k not in allowed_keys)
            if unknown:
                raise InvalidInput(
                    f"unknown argument(s) for {name}: {', '.join(unknown)}",
                    unknown_args=unknown,
                    allowed=sorted(spec["inputSchema"]["properties"]),
                )
            out = spec["handler"](conn, args)
        except ToolError as exc:
            # Written outside the transaction on purpose: this record must survive
            # the rollback that discards every database effect of the rejection.
            audit_persist.record(tool=name, args=args, error=exc, principal=principal)
            xray.record_mcp_call(
                tool=name,
                trip_id=log_tid,
                args=args,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                ok=False,
                error_code=exc.code,
                spoken_preview=exc.message,
            )
            raise
    xray.record_mcp_call(
        tool=name,
        trip_id=out.get("trip_id") or log_tid,
        args=args,
        duration_ms=(time.perf_counter() - started) * 1000.0,
        ok=True,
        spoken_preview=out.get("spoken") or out.get("statement"),
    )
    return out


__all__ = ["TOOLS", "list_tools", "call_tool", "ToolError"]
