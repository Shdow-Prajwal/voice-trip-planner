"""Spoken-confirmation gate for irreversible money actions.

The agent may only confirm, cancel, change, or salvage a booking after the server
has issued an approval token for *that exact action, target, trip and amount*.
The phrase the agent has to read out is generated here from database rows with
phonetic disambiguations (EchoSeal) and front-loaded trap warnings (TrapRadar),
so the sentence the traveler hears cannot differ from the amount the token
authorises.

A token is:
- bound to one action (`confirm_flight`, `cancel_hotel`, `change_flight`, `execute_salvage`, ...),
- bound to one target (a booking id, quote id, or staged plan id),
- bound to the amount resolved from the database, not from the model,
- short lived (`APPROVAL_TTL_SECONDS`),
- single use (consumed inside the same transaction as the action, so a failed
  action rolls the consumption back and the traveler can retry).
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from typing import Any

from . import bookings, config, db, inventory, saga, trips, trust_voice
from .errors import (
    AlreadyFinal,
    HoldExpired,
    InvalidInput,
    InvalidState,
    NotApproved,
    NotFound,
    ToolError,
)
from .money import format_inr_short

# action -> (kind, target is a booking, a quote, or a staged plan)
ACTIONS: dict[str, tuple[str, str]] = {
    "confirm_flight": ("flight", "booking"),
    "confirm_hotel": ("hotel", "booking"),
    "cancel_flight": ("flight", "booking"),
    "cancel_hotel": ("hotel", "booking"),
    "cancel_activity": ("activity", "booking"),
    "change_flight": ("flight", "quote"),
    "change_hotel": ("hotel", "quote"),
    "book_activity": ("activity", "quote"),
    "execute_salvage": ("salvage", "plan"),
}

_ENTITY_STOPWORDS = {"the", "and", "for", "with", "hotel", "inn", "resort", "grand", "palace", "city", "tour", "day"}

# In-process brute-force state. A failed spoken PIN/echo attempt is recorded here
# (not in the database) so the rejection survives the transaction rollback that
# discards the action itself. A trip that exceeds the failure budget is locked for
# the configured window even if a correct PIN is later supplied.
_ATTEMPT_LOCK = threading.Lock()
_FAILED_ATTEMPTS: dict[str, list[float]] = {}
# A mismatched spoken readback is tracked separately: it may not burn the trip's
# money actions (a traveller fumbling one sentence must not freeze the budget for
# five minutes), but repeated guesses still void that specific approval.
_ECHO_FAILURES: dict[str, list[float]] = {}
_REQUEST_TIMES: dict[str, list[float]] = {}
_MAX_TRACKED_TRIPS = 4096


def _evict_if_needed(tracked: dict[str, list[float]], trip_id: str) -> None:
    if trip_id not in tracked and len(tracked) >= _MAX_TRACKED_TRIPS:
        tracked.pop(next(iter(tracked)), None)


def _within_window(stamps: list[float], now: float, window: float) -> list[float]:
    return [stamp for stamp in stamps if now - stamp < window]


def _lockout_remaining(trip_id: str) -> int:
    now = time.monotonic()
    window = float(config.APPROVAL_LOCKOUT_SECONDS)
    with _ATTEMPT_LOCK:
        stamps = _within_window(_FAILED_ATTEMPTS.get(trip_id, []), now, window)
        if stamps:
            _FAILED_ATTEMPTS[trip_id] = stamps
        else:
            _FAILED_ATTEMPTS.pop(trip_id, None)
        if len(stamps) < config.APPROVAL_MAX_FAILURES:
            return 0
        return max(1, int(window - (now - stamps[0])))


def lockout_remaining(trip_id: str) -> int:
    """Seconds left on the trip's money lockout (0 when not locked)."""
    return _lockout_remaining(trip_id)


def _record_failure(trip_id: str) -> None:
    now = time.monotonic()
    window = float(config.APPROVAL_LOCKOUT_SECONDS)
    with _ATTEMPT_LOCK:
        _evict_if_needed(_FAILED_ATTEMPTS, trip_id)
        stamps = _within_window(_FAILED_ATTEMPTS.get(trip_id, []), now, window)
        stamps.append(now)
        _FAILED_ATTEMPTS[trip_id] = stamps


def _clear_failures(trip_id: str) -> None:
    with _ATTEMPT_LOCK:
        _FAILED_ATTEMPTS.pop(trip_id, None)
        _ECHO_FAILURES.pop(trip_id, None)


def _record_echo_failure(trip_id: str) -> int:
    now = time.monotonic()
    window = float(config.APPROVAL_LOCKOUT_SECONDS)
    with _ATTEMPT_LOCK:
        _evict_if_needed(_ECHO_FAILURES, trip_id)
        stamps = _within_window(_ECHO_FAILURES.get(trip_id, []), now, window)
        stamps.append(now)
        _ECHO_FAILURES[trip_id] = stamps
        return len(stamps)


def _request_throttle_remaining(trip_id: str) -> int:
    now = time.monotonic()
    window = float(config.APPROVAL_REQUEST_WINDOW_SECONDS)
    with _ATTEMPT_LOCK:
        stamps = _within_window(_REQUEST_TIMES.get(trip_id, []), now, window)
        if stamps:
            _REQUEST_TIMES[trip_id] = stamps
        else:
            _REQUEST_TIMES.pop(trip_id, None)
        if len(stamps) < config.APPROVAL_MAX_REQUESTS:
            return 0
        return max(1, int(window - (now - stamps[0])))


def _record_request(trip_id: str) -> None:
    now = time.monotonic()
    window = float(config.APPROVAL_REQUEST_WINDOW_SECONDS)
    with _ATTEMPT_LOCK:
        _evict_if_needed(_REQUEST_TIMES, trip_id)
        stamps = _within_window(_REQUEST_TIMES.get(trip_id, []), now, window)
        stamps.append(now)
        _REQUEST_TIMES[trip_id] = stamps


def _when(stamp: str | None) -> str:
    return trust_voice.phonetic_time(stamp)


def _words_of(text: str) -> list[str]:
    return [
        w
        for w in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(w) >= 3 and w not in _ENTITY_STOPWORDS
    ]


def _city_tokens(code: str, *, include_forbidden: bool = True) -> tuple[list[str], list[str]]:
    upper = str(code or "").strip().upper()
    if not upper:
        return [], []
    city = inventory.CODE_TO_CITY.get(upper, "")
    expected = [upper.lower()]
    if city:
        expected.append(city.lower())
        expected.extend(_words_of(city))
    forbidden: list[str] = []
    if include_forbidden and upper in trust_voice.CITY_PHONETIC:
        _, _, partners = trust_voice.CITY_PHONETIC[upper]
        for p in partners:
            forbidden.append(p.lower())
            p_city = inventory.CODE_TO_CITY.get(p, "")
            if p_city:
                forbidden.append(p_city.lower())
                forbidden.extend(_words_of(p_city))
    return expected, forbidden


def _from_booking(
    trip: dict[str, Any], row: sqlite3.Row
) -> tuple[int, str, str, list[str], list[str], list[str], str]:
    details = json.loads(row["details"] or "{}")
    title = row["title"]
    disambiguations: list[str] = []
    entity_tokens: list[str] = [title.lower(), *_words_of(title)]
    forbidden: list[str] = []
    dest_code = trip["destination"]

    if row["kind"] == "flight":
        o_code = details.get("origin") or trip["origin"]
        d_code = details.get("destination") or trip["destination"]
        dest_code = d_code
        o_spoken = trust_voice.phonetic_city(o_code)
        d_spoken = trust_voice.phonetic_city(d_code)
        f_spoken = trust_voice.phonetic_flight_code(title)
        when_spoken = _when(row["start_at"])
        airline = details.get("airline", "the flight")
        summary = f"{airline} {f_spoken} departing {when_spoken} from {o_spoken} to {d_spoken}"
        entity_tokens.extend(_words_of(airline))
        o_exp, o_forb = _city_tokens(o_code)
        d_exp, d_forb = _city_tokens(d_code)
        entity_tokens.extend(o_exp + d_exp)
        forbidden.extend([t for t in (o_forb + d_forb) if t not in set(entity_tokens)])
        disambiguations.extend([f_spoken, o_spoken, d_spoken, when_spoken])
    elif row["kind"] == "hotel":
        c_code = details.get("city") or trip["destination"]
        dest_code = c_code
        c_spoken = trust_voice.phonetic_city(c_code)
        when_spoken = _when(row["start_at"])
        summary = f"{title} in {c_spoken} for {details.get('nights', trip['nights'])} nights from {when_spoken}"
        c_exp, c_forb = _city_tokens(c_code)
        entity_tokens.extend(c_exp)
        forbidden.extend(c_forb)
        disambiguations.extend([c_spoken, when_spoken])
    else:
        c_code = details.get("city") or trip["destination"]
        dest_code = c_code
        c_spoken = trust_voice.phonetic_city(c_code)
        when_spoken = _when(row["start_at"])
        summary = f"{title} in {c_spoken} on {when_spoken}"
        c_exp, c_forb = _city_tokens(c_code)
        entity_tokens.extend(c_exp)
        forbidden.extend(c_forb)
        disambiguations.extend([c_spoken, when_spoken])

    return int(row["price_paise"]), summary, row["id"], entity_tokens, forbidden, disambiguations, dest_code


def _from_quote(
    conn: sqlite3.Connection, trip: dict[str, Any], quote_id: str, kind: str
) -> tuple[int, str, str, list[str], list[str], list[str], str]:
    item = inventory.resolve_quote(conn, trip["trip_id"], quote_id, kind)
    disambiguations: list[str] = []
    entity_tokens: list[str] = [item["item_id"].lower(), *_words_of(item.get("name") or item["item_id"])]
    forbidden: list[str] = []
    dest_code = trip["destination"]

    if kind == "flight":
        o_code = item.get("origin") or trip["origin"]
        d_code = item.get("destination") or trip["destination"]
        dest_code = d_code
        o_spoken = trust_voice.phonetic_city(o_code)
        d_spoken = trust_voice.phonetic_city(d_code)
        f_spoken = trust_voice.phonetic_flight_code(item["item_id"])
        when_spoken = _when(item.get("depart_at"))
        airline = item.get("airline", "the flight")
        summary = f"{airline} {f_spoken} departing {when_spoken} from {o_spoken} to {d_spoken}"
        entity_tokens.extend(_words_of(airline))
        o_exp, o_forb = _city_tokens(o_code)
        d_exp, d_forb = _city_tokens(d_code)
        entity_tokens.extend(o_exp + d_exp)
        forbidden.extend([t for t in (o_forb + d_forb) if t not in set(entity_tokens)])
        disambiguations.extend([f_spoken, o_spoken, d_spoken, when_spoken])
    elif kind == "hotel":
        c_code = item.get("city") or trip["destination"]
        dest_code = c_code
        c_spoken = trust_voice.phonetic_city(c_code)
        summary = f"{item.get('name', item['item_id'])} in {c_spoken} for {item.get('nights')} nights"
        c_exp, c_forb = _city_tokens(c_code)
        entity_tokens.extend(c_exp)
        forbidden.extend(c_forb)
        disambiguations.append(c_spoken)
    else:
        c_code = item.get("city") or trip["destination"]
        dest_code = c_code
        c_spoken = trust_voice.phonetic_city(c_code)
        when_spoken = _when(item.get("start_at"))
        summary = f"{item.get('name', item['item_id'])} in {c_spoken} on {when_spoken}"
        c_exp, c_forb = _city_tokens(c_code)
        entity_tokens.extend(c_exp)
        forbidden.extend(c_forb)
        disambiguations.extend([c_spoken, when_spoken])

    return int(item["price_paise"]), summary, quote_id, entity_tokens, forbidden, disambiguations, dest_code


def request(
    conn: sqlite3.Connection,
    *,
    trip_id: str,
    action: str,
    target_id: str,
    require_echo: bool = False,
    require_procl: bool = False,
) -> dict[str, Any]:
    trip = trips.get_trip(conn, trip_id)
    bookings.expire_holds(conn, trip_id)
    locked_for = _lockout_remaining(trip_id)
    if locked_for:
        raise NotApproved(
            "too many failed confirmation attempts on this trip; money actions are temporarily locked",
            retry_after_seconds=locked_for,
            trip_id=trip_id,
        )
    throttled_for = _request_throttle_remaining(trip_id)
    if throttled_for:
        raise NotApproved(
            "too many approval requests for this trip; slow down and try again shortly",
            retry_after_seconds=throttled_for,
            trip_id=trip_id,
        )
    _record_request(trip_id)
    if action not in ACTIONS:
        raise InvalidInput(
            f"unknown action {action!r}",
            action=action,
            known_actions=sorted(ACTIONS),
        )
    kind, target_kind = ACTIONS[action]
    accepted_amounts: list[int] | None = None
    penalty_for_spec = 0
    procl_stamp: str | None = None
    procl_flight_code: str | None = None

    if target_kind == "booking":
        if str(target_id).startswith("qte_"):
            raise NotFound(
                f"booking {target_id} not found on this trip",
                booking_id=target_id,
                hint=f"for {action}, target_id must be a booking_id (starts with 'bkg_') from hold_* or get_itinerary, not a quote_id",
            )
        row = bookings.get_booking(conn, trip_id, target_id)
        if row["kind"] != kind:
            raise InvalidInput(
                f"{action} needs a {kind}, but that booking is a {row['kind']}",
                booking_id=target_id,
            )
        status = trust_voice._effective_status(row)
        if action.startswith("confirm_") and status == "confirmed":
            raise InvalidState(
                f"that {kind} is already confirmed; there is nothing left to approve",
                hint="hold a different option if you want to book something else",
                booking_id=target_id,
                status=status,
            )
        if action.startswith("cancel_") and status == "cancelled":
            raise AlreadyFinal(
                f"that {kind} is already cancelled; there is nothing left to approve",
                booking_id=target_id,
                status=status,
            )
        if action.startswith("cancel_") and status == "expired":
            raise HoldExpired(
                f"that hold already expired; there is nothing left to cancel and no money moved",
                booking_id=target_id,
                status=status,
            )
        procl_stamp = row["start_at"]
        if row["kind"] == "flight":
            procl_flight_code = row["item_id"]
        amount, summary, target_id, entity_tokens, forbidden, disambiguations, dest_code = _from_booking(trip, row)
        if action.startswith("cancel_"):
            penalty_for_spec = bookings.penalty_for(row["kind"], amount) if row["status"] == "confirmed" else 0
            refund = amount - penalty_for_spec
            price_line = (
                f"cancelling refunds {trust_voice.phonetic_amount(refund)}"
                + (f" after a {trust_voice.phonetic_amount(penalty_for_spec)} fee" if penalty_for_spec else " in full")
            )
            accepted_amounts = [refund, amount] + ([penalty_for_spec] if penalty_for_spec else [])
        else:
            price_line = f"it costs {trust_voice.phonetic_amount(amount)}"
            if kind == "hotel":
                fee = bookings.penalty_for("hotel", amount)
                penalty_for_spec = fee
                if fee:
                    price_line += f" (with a {format_inr_short(fee)} cancellation fee if cancelled after confirming)"
    elif target_kind == "plan":
        plan_row, plan = saga.get_staged_plan(conn, trip_id, target_id)
        amount = int(plan_row["amount_paise"])
        dest_code = trip["destination"]
        c_spoken = trust_voice.phonetic_city(dest_code)
        summary = f"{plan['approval_summary']} in {c_spoken}"
        entity_tokens, forbidden = _city_tokens(dest_code)
        entity_tokens.append(target_id.lower())
        for p in plan.get("purchases", []):
            entity_tokens.append(str(p.get("item_id", "")).lower())
            entity_tokens.extend(_words_of(str(p.get("item_id", ""))))
        disambiguations = [c_spoken]
        penalty_for_spec = int(plan.get("total_penalties_paise", 0))
        net_delta = int(plan.get("net_budget_delta_paise", 0))
        net_note = (
            f"net {format_inr_short(net_delta)} extra"
            if net_delta > 0
            else (f"net {format_inr_short(-net_delta)} saved" if net_delta < 0 else "zero net change")
        )
        price_line = f"the rescue costs {trust_voice.phonetic_amount(amount)} ({net_note}" + (
            f", {format_inr_short(penalty_for_spec)} fee)" if penalty_for_spec else ")"
        )
    else:
        amount, summary, target_id, entity_tokens, forbidden, disambiguations, dest_code = _from_quote(
            conn, trip, target_id, kind
        )
        q_item = inventory.resolve_quote(conn, trip["trip_id"], target_id, kind)
        procl_stamp = q_item.get("depart_at") or q_item.get("start_at")
        if kind == "flight":
            procl_flight_code = q_item.get("item_id")
        price_line = f"it costs {trust_voice.phonetic_amount(amount)}"
        if action.startswith("change_"):
            old = bookings.find_active(conn, trip_id, kind)
            if old is not None:
                if str(old["item_id"]) == str(q_item.get("item_id")):
                    raise InvalidInput(
                        f"that is the same {kind} you already have ({old['title']}); "
                        "a no-op swap is refused and no fee is charged",
                        hint=f"pick a different {kind} from the search results",
                        kind=kind,
                        item_id=old["item_id"],
                    )
                # Refuse an unaffordable swap now, not after the traveler has
                # repeated the price back: the saga would reject it anyway.
                saga.change_affordability(
                    conn, trip_id=trip_id, kind=kind, old=old, new_item=q_item
                )
                old_price = int(old["price_paise"])
                penalty_for_spec = bookings.penalty_for(kind, old_price) if old["status"] == "confirmed" else 0
                refund = old_price - penalty_for_spec
                net_delta = amount - refund
                net_note = (
                    f", net {format_inr_short(net_delta)} extra"
                    if net_delta > 0
                    else (f", net {format_inr_short(-net_delta)} saved" if net_delta < 0 else ", zero net change")
                )
                price_line += (
                    f", replacing {old['title']} "
                    f"(refund {format_inr_short(refund)}"
                    + (f" after a {format_inr_short(penalty_for_spec)} fee{net_note})" if penalty_for_spec else f"{net_note})")
                )

    amount_phonetic = trust_voice.phonetic_amount(amount)
    if amount_phonetic not in disambiguations:
        disambiguations.insert(0, amount_phonetic)
    disambiguations = list(dict.fromkeys(disambiguations))

    prefs = trip["preferences"] if isinstance(trip.get("preferences"), dict) else {}
    requires_echo = bool(require_echo or prefs.get("echo_seal") or trust_voice.echo_seal_env_enabled())
    requires_procl = bool(require_procl or prefs.get("procl_lock") or trust_voice.procl_lock_env_enabled())
    pin_required = trips.has_voice_pin(conn, trip_id)

    procl_lock = trust_voice.compute_procl_challenge(
        amount_paise=amount,
        dest_code=dest_code,
        origin_code=trip.get("origin"),
        stamp=procl_stamp or trip.get("start_date"),
        flight_code=procl_flight_code,
        penalty_paise=penalty_for_spec,
    )

    dest_label = inventory.CODE_TO_CITY.get(dest_code, dest_code)
    ask = "Say yes and your voice PIN to go ahead." if pin_required else "Shall I go ahead?"
    if requires_echo:
        ask = f"Repeat back the price ({format_inr_short(amount)}) and {dest_label}. {ask}"
    elif requires_procl:
        ask = f"{procl_lock['prompt']} {ask}"

    core_phrase = f"{summary}. {price_line[0].upper()}{price_line[1:]}. {ask}"
    traps = trust_voice.scan_traps(conn, trip_id, action=action, target_id=target_id)
    phrase = trust_voice.format_risk_first(traps, core_phrase)

    echo_prompt = f"Repeat the amount ({amount_phonetic}) and destination ({dest_label})."
    example_reply = f"{format_inr_short(amount)} {dest_label}"
    echo_spec = trust_voice.build_echo_spec(
        amount_paise=amount,
        penalty_paise=penalty_for_spec,
        accepted_amounts_paise=accepted_amounts,
        entity_tokens=entity_tokens,
        forbidden_near_tokens=forbidden,
        phrase_norm=trust_voice._normalize_echo_text(phrase),
        disambiguations=disambiguations,
        prompt=echo_prompt,
        example_reply=example_reply,
        procl_lock={**procl_lock, "requires_procl": requires_procl},
    )
    echo_spec["requires_procl"] = requires_procl

    token = db.new_id("apr")
    expires_at = db.expires_after(config.APPROVAL_TTL_SECONDS)
    conn.execute(
        "INSERT INTO approvals(id, trip_id, action, target_id, amount_paise, phrase, requires_echo, echo_spec, expires_at, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            token,
            trip_id,
            action,
            target_id,
            amount,
            phrase,
            1 if requires_echo else 0,
            json.dumps(echo_spec),
            expires_at,
            db.utcnow(),
        ),
    )
    db.audit(
        "approval.requested",
        trip_id=trip_id,
        action=action,
        target_id=target_id,
        amount_paise=amount,
        requires_pin=pin_required,
        requires_echo=requires_echo,
        requires_procl=requires_procl,
    )
    seal, _, _ = trust_voice.trip_voice_seal(conn, trip_id)
    target_field = {"booking": "booking_id", "quote": "quote_id", "plan": "plan_id"}[target_kind]
    return {
        "approval_token": token,
        "trip_id": trip_id,
        "action": action,
        "target_id": target_id,
        # The token target is polymorphic across actions; name the id type so a
        # caller can tell a booking_id from a quote_id without guessing.
        "target_id_kind": target_field,
        "target_id_help": f"{action} takes this value as {target_field}",
        "amount_paise": amount,
        "amount": format_inr_short(amount),
        "requires_pin": pin_required,
        "requires_echo": requires_echo,
        "requires_procl": requires_procl,
        "procl_lock": procl_lock,
        "echo_challenge": {
            "prompt": echo_prompt,
            "expected_facts": ["amount_rupees", "entity_or_city"],
            "example_reply": example_reply,
            "disambiguations": disambiguations,
        },
        "trap_flags": traps,
        "mandatory_disclosures": [t["clause"] for t in traps],
        "voice_seal": seal,
        "phrase": phrase,
        "expires_at": expires_at,
        "spoken": f"{phrase}" if pin_required else f"{phrase} If yes, say yes.",
    }


def require(
    conn: sqlite3.Connection,
    *,
    trip_id: str,
    action: str,
    target_id: str,
    token: str | None,
    amount_paise: int,
    voice_pin: str | None = None,
    spoken_echo: str | None = None,
) -> dict[str, Any]:
    """Consume a token, or refuse the action. Never adjusts the amount to fit."""
    locked_for = _lockout_remaining(trip_id)
    if locked_for:
        raise NotApproved(
            "too many failed confirmation attempts on this trip; money actions are temporarily locked",
            retry_after_seconds=locked_for,
            trip_id=trip_id,
        )
    if not token:
        raise NotApproved(
            "that action needs an explicit yes bound to the exact price first",
            hint="call request_approval, read the phrase to the traveler, then retry with the token",
            action=action,
            target_id=target_id,
            amount_paise=amount_paise,
        )
    row = conn.execute("SELECT * FROM approvals WHERE id = ?", (token,)).fetchone()
    if row is None:
        raise NotApproved("that approval token is not one I issued", token=token)
    if row["trip_id"] != trip_id:
        raise NotApproved("that approval token belongs to a different trip", token=token)
    if row["consumed_at"]:
        raise NotApproved(
            "that approval was already used; ask for a fresh one so the price is re-confirmed",
            token=token,
            consumed_at=row["consumed_at"],
        )
    if db.is_expired(row["expires_at"]):
        raise NotApproved(
            "that approval has expired; ask again so the traveler is re-confirming today's price",
            token=token,
            expired_at=row["expires_at"],
        )
    if row["action"] != action:
        raise NotApproved(
            f"that approval was for {row['action']}, not {action}",
            expected_action=row["action"],
            got_action=action,
        )
    if row["target_id"] != target_id:
        raise NotApproved(
            "that approval was for a different booking or quote",
            approved_target=row["target_id"],
            requested_target=target_id,
        )
    if int(row["amount_paise"]) != int(amount_paise):
        raise NotApproved(
            "the price changed after that approval; say the new price before booking",
            approved_paise=int(row["amount_paise"]),
            current_paise=int(amount_paise),
        )
    if action == "execute_salvage":
        saga.get_staged_plan(conn, trip_id, target_id)
    if trips.has_voice_pin(conn, trip_id):
        if not voice_pin:
            raise NotApproved(
                "this trip requires your spoken voice PIN before money can move",
                hint="ask the traveler for their voice PIN and retry",
                requires_pin=True,
                action=action,
                target_id=target_id,
            )
        if not trips.verify_voice_pin(conn, trip_id, voice_pin):
            _record_failure(trip_id)
            raise NotApproved(
                "incorrect voice PIN; no money was moved",
                hint="ask the traveler to repeat their voice PIN",
                requires_pin=True,
                action=action,
                target_id=target_id,
            )

    requires_echo = bool(row["requires_echo"]) if "requires_echo" in row.keys() else False
    raw_spec = row["echo_spec"] if "echo_spec" in row.keys() else None
    echo_spec = json.loads(raw_spec) if raw_spec else {"amount_paise": int(row["amount_paise"]), "accepted_amounts_paise": [int(row["amount_paise"])]}
    requires_procl = bool(echo_spec.get("requires_procl"))
    has_echo_input = spoken_echo is not None and str(spoken_echo).strip() != ""
    if requires_echo or requires_procl or has_echo_input:
        try:
            trust_voice.verify_spoken_echo(
                spoken_echo,
                echo_spec=echo_spec,
                action=action,
                requires_echo=requires_echo,
                requires_procl=requires_procl,
            )
        except ToolError:
            # Repeated readback guesses void this approval without locking the
            # trip: the traveller can still act after asking for a fresh phrase.
            attempts = _record_echo_failure(trip_id)
            if attempts >= config.APPROVAL_MAX_FAILURES:
                conn.execute(
                    "UPDATE approvals SET consumed_at = ? WHERE id = ?", (db.utcnow(), token)
                )
                raise NotApproved(
                    "too many mismatched spoken readbacks; that approval is void and no money moved",
                    hint="say the exact amount and destination again, then request a fresh approval",
                    attempts=attempts,
                    action=action,
                    target_id=target_id,
                )
            raise

    conn.execute("UPDATE approvals SET consumed_at = ? WHERE id = ?", (db.utcnow(), token))
    db.audit("approval.consumed", trip_id=trip_id, action=action, token=token)
    _clear_failures(trip_id)
    return dict(row)
