"""Orchestrated saga for change-of-mind operations.

`change_*` is the only path that swaps a booked item for another one. It is a
three-step saga with explicit compensations, not a two-phase commit:

    1. plan      — check the swap is affordable *before* touching anything
    2. release   — cancel the old booking (refund, minus penalty)
    3. rebook    — hold + confirm the new booking
                 on failure, compensate by re-holding the previous item

Every step is written to `saga_log`. Locally the whole saga runs inside one
database transaction, so a failure rolls back to the pre-saga state and the
traveler keeps the booking they had; the compensating re-hold is what a real
provider (which cannot un-cancel) would need. A refusal is therefore never a
half-applied itinerary, and the durable record of the attempt lives in
`audit_persist` (written outside the rollback) rather than in `saga_log`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from . import bookings, capacity, config, db, inventory, ledger, recommend, trips, trust_voice
from .errors import InvalidInput, InvalidState, NotAvailable, NotFound, OverBudget, QuoteExpired
from .money import format_inr_short


def _log(conn: sqlite3.Connection, saga_id: str, trip_id: str, step: str, status: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO saga_log(trip_id, saga_id, step, status, detail, created_at) VALUES(?,?,?,?,?,?)",
        (trip_id, saga_id, step, status, detail, db.utcnow()),
    )


def _rehold_previous(conn: sqlite3.Connection, trip_id: str, previous: dict[str, Any], kind: str) -> str | None:
    """Compensation: put the cancelled item back on hold at its original price."""
    try:
        quote = inventory.issue_quote(conn, trip_id, previous)
        restored = bookings.hold(
            conn, trip_id=trip_id, kind=kind, quote_id=quote["quote_id"], idempotency_key=None
        )
        return restored["booking_id"]
    except Exception as exc:  # compensation failure must be reported, never swallowed silently
        db.audit("saga.compensation_failed", trip_id=trip_id, kind=kind, error=str(exc))
        return None


def change_affordability(
    conn: sqlite3.Connection,
    *,
    trip_id: str,
    kind: str,
    old: sqlite3.Row | dict[str, Any],
    new_item: dict[str, Any],
) -> dict[str, Any]:
    """Decide whether swapping `old` for `new_item` fits the budget, before any money moves.

    Shared with `approvals.create` so a change the saga would refuse is also
    refused when the approval is requested, instead of after the traveler has
    already repeated the price back.
    """
    new_price = int(new_item["price_paise"])
    old_price = int(old["price_paise"])
    penalty = bookings.penalty_for(kind, old_price) if old["status"] == "confirmed" else 0
    immediate_return = (
        (old_price - penalty)
        if (old["status"] == "held" or config.SETTLE_REFUNDS_IMMEDIATELY)
        else 0
    )
    ceiling = ledger.headroom(conn, trip_id) + immediate_return
    if new_price > ceiling:
        if old["status"] == "confirmed" and not config.SETTLE_REFUNDS_IMMEDIATELY:
            msg = (
                f"The new {kind} costs {format_inr_short(new_price)}, but because refunds are deferred "
                f"until settlement, only {format_inr_short(ceiling)} is currently spendable "
                f"(short by {format_inr_short(new_price - ceiling)})."
            )
            hint = "settle pending refunds, pick a cheaper option, or raise the budget"
        else:
            msg = (
                f"The new {kind} costs {format_inr_short(new_price)} but after refunding the old one "
                f"({format_inr_short(old_price)} minus {format_inr_short(penalty)} fee) only "
                f"{format_inr_short(ceiling)} is available (short by {format_inr_short(new_price - ceiling)})."
            )
            hint = "pick a cheaper option or cancel something else first"
        raise OverBudget(
            msg,
            hint=hint,
            shortfall_paise=new_price - ceiling,
            shortfall=format_inr_short(new_price - ceiling),
            kind=kind,
            old_price_paise=old_price,
            new_price_paise=new_price,
            penalty_paise=penalty,
            affordable_ceiling_paise=ceiling,
        )
    return {
        "kind": kind,
        "old_price_paise": old_price,
        "new_price_paise": new_price,
        "penalty_paise": penalty,
        "affordable_ceiling_paise": ceiling,
    }


def change(
    conn: sqlite3.Connection,
    *,
    trip_id: str,
    kind: str,
    quote_id: str,
) -> dict[str, Any]:
    trips.get_row(conn, trip_id)
    bookings.expire_holds(conn, trip_id)

    old = bookings.find_active(conn, trip_id, kind)
    if old is None:
        raise InvalidState(
            f"there is no {kind} to change; book one first", kind=kind
        )

    new_item = inventory.resolve_quote(conn, trip_id, quote_id, kind)
    if str(new_item.get("item_id")) == str(old["item_id"]):
        # Cancelling and rebooking the identical item only burns a fee. Refuse it
        # before any money moves; the ghost-swap is the bug, not the saga.
        raise InvalidInput(
            f"that is the same {kind} you already have ({old['title']}); "
            "no change was made and no fee was charged",
            hint=f"search again and pick a different {kind}",
            kind=kind,
            item_id=old["item_id"],
        )
    new_price = int(new_item["price_paise"])
    old_price = int(old["price_paise"])
    old_view = json.loads(old["details"] or "{}")

    # 1. Plan. The old booking's money is only reusable after it is cancelled
    #    and settled (holds always release immediately; confirmed bookings only
    #    return immediately when SETTLE_REFUNDS_IMMEDIATELY is enabled).
    plan = change_affordability(
        conn, trip_id=trip_id, kind=kind, old=old, new_item=new_item
    )
    penalty = plan["penalty_paise"]
    ceiling = plan["affordable_ceiling_paise"]
    saga_id = db.new_id("saga")
    # A rejected plan is raised, not logged: the tool's transaction rolls back,
    # so a "rejected" row would vanish anyway. saga_log therefore only ever
    # contains sagas that actually ran.

    _log(
        conn,
        saga_id,
        trip_id,
        "plan",
        "ok",
        json.dumps(
            {
                "kind": kind,
                "old_price_paise": old_price,
                "new_price_paise": new_price,
                "penalty_paise": penalty,
                "affordable_ceiling_paise": ceiling,
            }
        ),
    )

    # 2. Release the old booking.
    cancelled = bookings.cancel(conn, trip_id=trip_id, booking_id=old["id"], reason=f"change_{kind}")
    _log(conn, saga_id, trip_id, "release", "ok", f"cancelled {old['id']}")

    # 3. Rebook. Hold, then confirm; compensate if either step fails.
    try:
        held = bookings.hold(
            conn, trip_id=trip_id, kind=kind, quote_id=quote_id, idempotency_key=None
        )
        _log(conn, saga_id, trip_id, "hold_new", "ok", f"held {held['booking_id']}")
    except Exception as exc:
        restored = _rehold_previous(conn, trip_id, old_view, kind)
        _log(conn, saga_id, trip_id, "hold_new", "failed", str(exc))
        _log(
            conn,
            saga_id,
            trip_id,
            "compensate",
            "ok" if restored else "failed",
            f"restored {restored}" if restored else "could not restore the previous booking",
        )
        raise InvalidState(
            f"I could not book the new {kind}, so no change was made: "
            f"your original {kind} is still confirmed.",
            reason=str(exc),
            compensated=restored is not None,
        ) from exc

    try:
        confirmed = bookings.confirm(conn, trip_id=trip_id, booking_id=held["booking_id"])
        _log(conn, saga_id, trip_id, "confirm_new", "ok", f"confirmed {held['booking_id']}")
    except Exception as exc:
        bookings.cancel(conn, trip_id=trip_id, booking_id=held["booking_id"], reason="change_failed")
        restored = _rehold_previous(conn, trip_id, old_view, kind)
        _log(conn, saga_id, trip_id, "confirm_new", "failed", str(exc))
        _log(
            conn,
            saga_id,
            trip_id,
            "compensate",
            "ok" if restored else "failed",
            f"restored {restored}" if restored else "could not restore the previous booking",
        )
        raise InvalidState(
            f"I could not confirm the new {kind}, so no change was made: "
            f"your original {kind} is still confirmed.",
            reason=str(exc),
            compensated=restored is not None,
        ) from exc

    _log(conn, saga_id, trip_id, "done", "ok", f"{old['id']} -> {confirmed['booking_id']}")
    money = ledger.describe(conn, trip_id)
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id, money)
    traps = trust_voice.scan_traps(conn, trip_id)
    delta = new_price - old_price
    direction = "more" if delta > 0 else ("less" if delta < 0 else "the same")
    body = (
        f"Swapped the {kind}: {cancelled['title']} cancelled"
        f"{' with a ' + cancelled['penalty'] + ' fee' if cancelled['penalty_paise'] else ' with a full refund'}, "
        f"and {confirmed['title']} is confirmed at {confirmed['price']}. "
        f"That is {format_inr_short(abs(delta))} {direction} than before. "
        f"Unallocated budget is now {money['remaining_budget']}. {footer}"
    )
    return {
        "saga_id": saga_id,
        "kind": kind,
        "previous_booking": {
            "booking_id": cancelled["booking_id"],
            "title": cancelled["title"],
            "refund_paise": cancelled["refund_paise"],
            "refund": cancelled["refund"],
            "penalty_paise": cancelled["penalty_paise"],
            "penalty": cancelled["penalty"],
        },
        "new_booking": confirmed,
        "price_delta_paise": delta,
        "money": money,
        "voice_seal": seal,
        "spoken_equation": eq,
        "trap_flags": traps,
        "spoken": trust_voice.format_risk_first(traps, body),
    }


def history(conn: sqlite3.Connection, trip_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT saga_id, step, status, detail, created_at FROM saga_log WHERE trip_id = ? ORDER BY id",
        (trip_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def evaluate_disruption(
    conn: sqlite3.Connection,
    *,
    trip_id: str,
    kind: str = "flight",
    delay_minutes: int = 240,
    cancelled: bool = False,
    reason: str = "Weather disruption",
) -> dict[str, Any]:
    """Inspect a live travel disruption and compute budget-safe recovery quotes."""
    if kind not in ("flight", "hotel"):
        raise InvalidInput("kind must be 'flight' or 'hotel'", kind=kind)
    trip = trips.get_trip(conn, trip_id)
    bookings.expire_holds(conn, trip_id)

    old = bookings.find_active(conn, trip_id, kind)
    if old is None:
        raise InvalidState(f"no active {kind} booking to check for disruption", kind=kind)

    old_price = int(old["price_paise"])
    penalty = bookings.penalty_for(kind, old_price) if old["status"] == "confirmed" else 0
    headroom = ledger.headroom(conn, trip_id)
    immediate_return = (
        (old_price - penalty)
        if (old["status"] == "held" or config.SETTLE_REFUNDS_IMMEDIATELY)
        else 0
    )
    ceiling = headroom + immediate_return

    collides = cancelled
    delayed_arrive = None
    colliding_activities: list[str] = []
    hotel = bookings.find_active(conn, trip_id, "hotel")
    flight = bookings.find_active(conn, trip_id, "flight")
    if kind == "flight" and old["end_at"]:
        try:
            arrive_dt = datetime.fromisoformat(old["end_at"]) + timedelta(minutes=max(delay_minutes, 0))
            delayed_arrive = arrive_dt.isoformat(timespec="minutes")
            if hotel and hotel["end_at"] and delayed_arrive > hotel["end_at"]:
                collides = True
            if delayed_arrive[:10] > trip["end_date"]:
                collides = True
            for act in bookings.list_bookings(conn, trip_id, include_cancelled=False):
                if act["kind"] == "activity" and act["start_at"]:
                    if act["start_at"] >= (old["start_at"] or "") and delayed_arrive > act["start_at"]:
                        collides = True
                        colliding_activities.append(act["title"])
        except ValueError:
            pass

    if kind == "flight":
        depart_day = (old["start_at"] or trip["start_date"])[:10]
        raw = inventory.search_flights(trip["origin"], trip["destination"], depart_day)
        inventory.attach_quotes(conn, trip_id, raw)
        ranked = recommend.rank_flights(raw, trip["preferences"])["ranked"]
    else:
        checkin_day = (old["start_at"] or trip["start_date"])[:10]
        checkout_day = (old["end_at"] or trip["end_date"])[:10]
        raw = inventory.search_hotels(trip["destination"], checkin_day, checkout_day)
        inventory.attach_quotes(conn, trip_id, raw)
        ranked = recommend.rank_hotels(raw, trip["preferences"])["ranked"]

    capacity.annotate(conn, ranked)
    hotel_end = hotel["end_at"] if (kind == "flight" and hotel) else None
    flight_arrive = flight["end_at"] if (kind == "hotel" and flight) else None
    feasible = [
        item
        for item in ranked
        if item["item_id"] != old["item_id"]
        and item["capacity_remaining"] > 0
        and item["price_paise"] <= ceiling
        and not (hotel_end and item["arrive_at"] > hotel_end)
        and not (flight_arrive and item.get("end_at") and flight_arrive > item["end_at"])
    ]
    if kind == "flight" and colliding_activities:
        act_rows = [
            b for b in bookings.list_bookings(conn, trip_id, include_cancelled=False)
            if b["kind"] == "activity" and b["start_at"] and b["start_at"] >= (old["start_at"] or "")
        ]
        if act_rows:
            earliest_act = min(b["start_at"] for b in act_rows)
            feasible.sort(key=lambda it: (0 if it["arrive_at"] <= earliest_act else 1))
    replacement = feasible[0] if feasible else None

    db.audit(
        "disruption.detected",
        trip_id=trip_id,
        kind=kind,
        booking_id=old["id"],
        item_id=old["item_id"],
        cancelled=cancelled,
        delay_minutes=delay_minutes,
        reason=reason,
        collides=collides,
        colliding_activities=colliding_activities,
        recommended_item=replacement["item_id"] if replacement else None,
    )

    issue = (
        f"cancelled ({reason})"
        if cancelled
        else f"delayed by {delay_minutes} minutes ({reason})"
    )
    if colliding_activities:
        collision_note = f" That would make you miss {', '.join(colliding_activities)}."
    elif collides:
        collision_note = " That collides with your itinerary."
    else:
        collision_note = ""
    salvage_hint = None
    if replacement:
        delta = replacement["price_paise"] - old_price
        if delta < 0:
            cost_note = f"saving {format_inr_short(-delta)}"
        elif delta > 0:
            cost_note = f"for {format_inr_short(delta)} more"
        else:
            cost_note = "at the same price"
        label = replacement.get("name") or f"{replacement.get('airline', '')} {replacement['item_id']}".strip()
        fee_note = f" after the {format_inr_short(penalty)} fee" if penalty else " with zero fee"
        body = (
            f"Disruption alert: {old['title']} is {issue}.{collision_note} "
            f"Within your {format_inr_short(ceiling)} budget ceiling{fee_note}, I can move you to "
            f"{label} at {replacement['price']}, {cost_note}. Shall I ask approval to switch?"
        )
    else:
        salvage_hint = (
            "Call solve_disruption_salvage to check joint multi-leg recovery "
            "(dropping a colliding activity or downgrading the hotel if needed)."
        )
        body = (
            f"Disruption alert: {old['title']} is {issue}.{collision_note} "
            f"No isolated replacement fits inside your {format_inr_short(ceiling)} ceiling right now. "
            f"Call solve_disruption_salvage to check joint recovery options."
        )

    seal, _, _ = trust_voice.trip_voice_seal(conn, trip_id)
    traps = trust_voice.scan_traps(conn, trip_id)
    return {
        "trip_id": trip_id,
        "disruption": {
            "kind": kind,
            "booking_id": old["id"],
            "item_id": old["item_id"],
            "title": old["title"],
            "cancelled": cancelled,
            "delay_minutes": delay_minutes,
            "delayed_arrive_at": delayed_arrive,
            "reason": reason,
            "collides_with_itinerary": collides,
            "colliding_activities": colliding_activities,
        },
        "affordable_ceiling_paise": ceiling,
        "affordable_ceiling": format_inr_short(ceiling),
        "penalty_paise": penalty,
        "recommended_replacement": replacement,
        "alternatives": feasible[:3],
        "salvage_hint": salvage_hint,
        "voice_seal": seal,
        "trap_flags": traps,
        "spoken": trust_voice.format_risk_first(traps, body),
    }


# --------------------------------------------------------------------------- #
# Joint Disruption Salvage (Phase B)
# --------------------------------------------------------------------------- #

def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _plan_hash(plan_core: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(plan_core).encode("utf-8")).hexdigest()


def _booking_cash_profile(row: dict[str, Any]) -> tuple[int, int, int]:
    """Return (penalty_paise, immediate_cash_paise, pending_refund_paise) if cancelled."""
    price = int(row["price_paise"])
    if row["status"] == "held":
        return 0, price, 0
    penalty = bookings.penalty_for(row["kind"], price)
    refund = price - penalty
    if config.SETTLE_REFUNDS_IMMEDIATELY:
        return penalty, refund, 0
    return penalty, 0, refund


def get_staged_plan(conn: sqlite3.Connection, trip_id: str, plan_id: str) -> tuple[sqlite3.Row, dict[str, Any]]:
    row = conn.execute("SELECT * FROM staged_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise NotFound(
            f"salvage plan {plan_id} not found",
            plan_id=plan_id,
            hint="call solve_disruption_salvage first to generate a plan_id",
        )
    if row["trip_id"] != trip_id:
        raise InvalidInput("that salvage plan belongs to a different trip", plan_id=plan_id)
    if row["consumed_at"]:
        raise InvalidState("that salvage plan was already executed", plan_id=plan_id)
    if db.is_expired(row["expires_at"]):
        raise QuoteExpired(
            "that salvage plan has expired; call solve_disruption_salvage again",
            plan_id=plan_id,
            expired_at=row["expires_at"],
        )
    payload = json.loads(row["payload"])
    expected_hash = _plan_hash(payload["canonical_core"])
    if expected_hash != row["plan_hash"]:
        raise InvalidState("salvage plan integrity check failed", plan_id=plan_id)
    return row, payload


def solve_disruption_salvage(
    conn: sqlite3.Connection,
    *,
    trip_id: str,
    kind: str = "flight",
    delay_minutes: int = 240,
    cancelled: bool = False,
    reason: str = "Weather disruption",
    preserve_stars: bool = False,
) -> dict[str, Any]:
    """Jointly solve flight + hotel + activity recovery within the 5-bucket liquidity invariant."""
    if kind not in ("flight", "hotel"):
        raise InvalidInput("kind must be 'flight' or 'hotel'", kind=kind)
    trip = trips.get_trip(conn, trip_id)
    bookings.expire_holds(conn, trip_id)

    old_row = bookings.find_active(conn, trip_id, kind)
    if old_row is None:
        raise InvalidState(f"no active {kind} booking to salvage", kind=kind)
    old = bookings._view(old_row)

    active_all = bookings.list_bookings(conn, trip_id, include_cancelled=False)
    other_hotel_row = bookings.find_active(conn, trip_id, "hotel") if kind == "flight" else None
    other_hotel = bookings._view(other_hotel_row) if other_hotel_row else None
    other_flight_row = bookings.find_active(conn, trip_id, "flight") if kind == "hotel" else None
    other_flight = bookings._view(other_flight_row) if other_flight_row else None
    active_acts = [b for b in active_all if b["kind"] == "activity"]

    headroom = ledger.headroom(conn, trip_id)
    old_pen, old_cash, _ = _booking_cash_profile(old)

    if kind == "flight":
        depart_day = (old.get("start_at") or trip["start_date"])[:10]
        raw = inventory.search_flights(trip["origin"], trip["destination"], depart_day)
        inventory.attach_quotes(conn, trip_id, raw)
        ranked = recommend.rank_flights(raw, trip["preferences"])["ranked"]
    else:
        checkin_day = (old.get("start_at") or trip["start_date"])[:10]
        checkout_day = (old.get("end_at") or trip["end_date"])[:10]
        raw = inventory.search_hotels(trip["destination"], checkin_day, checkout_day)
        inventory.attach_quotes(conn, trip_id, raw)
        ranked = recommend.rank_hotels(raw, trip["preferences"])["ranked"]

    capacity.annotate(conn, ranked)
    candidates = [
        item for item in ranked if item["item_id"] != old["item_id"] and item["capacity_remaining"] > 0
    ]

    hotel_choices: list[dict[str, Any] | None] = [None]
    if kind == "flight" and other_hotel is not None:
        h_in = (other_hotel.get("start_at") or trip["start_date"])[:10]
        h_out = (other_hotel.get("end_at") or trip["end_date"])[:10]
        h_raw = inventory.search_hotels(trip["destination"], h_in, h_out)
        inventory.attach_quotes(conn, trip_id, h_raw)
        h_ranked = recommend.rank_hotels(h_raw, trip["preferences"])["ranked"]
        capacity.annotate(conn, h_ranked)
        for h in h_ranked:
            if h["item_id"] == other_hotel["item_id"] or h["capacity_remaining"] <= 0:
                continue
            if preserve_stars and int(h.get("rating", 3)) < int(other_hotel.get("rating", 3)):
                continue
            hotel_choices.append(h)

    feasible_plans: list[dict[str, Any]] = []
    min_shortfall: int | None = None

    for rep in candidates:
        for h_choice in hotel_choices:
            if kind == "flight":
                h_target = h_choice or other_hotel
                h_end = h_target.get("end_at") if h_target else None
                if h_end and rep["arrive_at"] > h_end:
                    continue
                colliding_acts = [
                    a
                    for a in active_acts
                    if a.get("start_at")
                    and a["start_at"][:10] >= rep["depart_at"][:10]
                    and rep["arrive_at"] > a["start_at"]
                ]
            else:
                f_arr = other_flight.get("end_at") if other_flight else None
                if f_arr and rep.get("end_at") and f_arr > rep["end_at"]:
                    continue
                colliding_acts = []

            colliding_ids = {a["booking_id"] for a in colliding_acts}
            non_colliding_acts = sorted(
                [a for a in active_acts if a["booking_id"] not in colliding_ids],
                key=lambda a: (int(a["price_paise"]), int(a.get("duration_minutes") or 0)),
            )

            base_cancels = [old] + ([other_hotel] if h_choice and other_hotel else []) + colliding_acts
            purchases = [rep] + ([h_choice] if h_choice else [])
            buy_cost = sum(int(p["price_paise"]) for p in purchases)
            cash_now = sum(_booking_cash_profile(b)[1] for b in base_cancels)
            projected_avail = headroom + cash_now - buy_cost

            extra_drops: list[dict[str, Any]] = []
            if projected_avail < 0:
                for act in non_colliding_acts:
                    _, act_cash, _ = _booking_cash_profile(act)
                    if act_cash <= 0:
                        continue
                    extra_drops.append(act)
                    cash_now += act_cash
                    projected_avail += act_cash
                    if projected_avail >= 0:
                        break

            if projected_avail < 0:
                sf = -projected_avail
                if min_shortfall is None or sf < min_shortfall:
                    min_shortfall = sf
                continue

            all_cancels = base_cancels + extra_drops
            dropped_acts = colliding_acts + extra_drops
            total_penalties = sum(_booking_cash_profile(b)[0] for b in all_cancels)
            total_cash_returned = sum(_booking_cash_profile(b)[1] for b in all_cancels)
            total_pending_refunds = sum(_booking_cash_profile(b)[2] for b in all_cancels)
            total_refunds = total_cash_returned + total_pending_refunds

            if h_choice:
                tier = 3
                tier_label = "downgrade_hotel"
            elif extra_drops:
                tier = 2
                tier_label = "drop_activity_for_budget"
            elif colliding_acts:
                tier = 1
                tier_label = "drop_colliding_activity"
            else:
                tier = 0
                tier_label = "zero_sacrifice"

            star_drop = (
                max(int(other_hotel.get("rating", 3)) - int(h_choice.get("rating", 3)), 0)
                if (h_choice and other_hotel)
                else 0
            )
            dropped_val = sum(int(a["price_paise"]) for a in dropped_acts)
            net_extra = buy_cost - total_cash_returned
            sort_key = (
                tier,
                len(dropped_acts),
                dropped_val,
                star_drop,
                total_penalties,
                max(0, net_extra),
                buy_cost,
            )

            actions_list = [
                {
                    "op": "cancel",
                    "kind": b["kind"],
                    "booking_id": b["booking_id"],
                    "item_id": b["item_id"],
                    "title": b["title"],
                    "price_paise": int(b["price_paise"]),
                    "penalty_paise": _booking_cash_profile(b)[0],
                    "refund_paise": _booking_cash_profile(b)[1] + _booking_cash_profile(b)[2],
                }
                for b in all_cancels
            ] + [
                {
                    "op": "book",
                    "kind": p["kind"],
                    "quote_id": p["quote_id"],
                    "item_id": p["item_id"],
                    "title": p.get("name") or f"{p.get('airline', '')} {p['item_id']}".strip(),
                    "price_paise": int(p["price_paise"]),
                }
                for p in purchases
            ]

            rep_label = rep.get("name") or f"{rep.get('airline', '')} {rep['item_id']}".strip()
            sacrificed_names = [a["title"] for a in dropped_acts]
            if h_choice and other_hotel:
                sacrificed_names.append(f"{other_hotel['title']} -> {h_choice['name']}")

            drop_clause = (
                f", dropping {', '.join(a['title'] for a in dropped_acts)}"
                if dropped_acts
                else ""
            )
            hotel_clause = (
                f", switching hotel to {h_choice['name']}"
                if h_choice
                else ""
            )
            approval_summary = (
                f"Salvage plan: cancel {old['title']}{drop_clause}{hotel_clause} and book {rep_label}"
            )
            canonical_core = {
                "trip_id": trip_id,
                "kind": kind,
                "cancellations": [
                    {
                        "booking_id": b["booking_id"],
                        "kind": b["kind"],
                        "item_id": b["item_id"],
                        "price_paise": int(b["price_paise"]),
                    }
                    for b in all_cancels
                ],
                "purchases": [
                    {
                        "kind": p["kind"],
                        "quote_id": p["quote_id"],
                        "item_id": p["item_id"],
                        "price_paise": int(p["price_paise"]),
                    }
                    for p in purchases
                ],
                "amount_paise": buy_cost,
            }
            feasible_plans.append(
                {
                    "sort_key": sort_key,
                    "tier": tier,
                    "tier_label": tier_label,
                    "utility_loss_score": tier * 10_000 + len(dropped_acts) * 1000 + star_drop * 500 + max(0, net_extra) // 100,
                    "actions": actions_list,
                    "sacrificed_items": sacrificed_names,
                    "cancellations": canonical_core["cancellations"],
                    "purchases": canonical_core["purchases"],
                    "amount_paise": buy_cost,
                    "total_penalties_paise": total_penalties,
                    "total_refund_paise": total_refunds,
                    "cash_returned_paise": total_cash_returned,
                    "pending_refund_paise": total_pending_refunds,
                    "net_budget_delta_paise": buy_cost - total_refunds,
                    "projected_available_paise": projected_avail,
                    "approval_summary": approval_summary,
                    "canonical_core": canonical_core,
                }
            )

    # Deduplicate by exact cancellation+purchase signature and stage top 3.
    feasible_plans.sort(key=lambda p: p["sort_key"])
    staged_views: list[dict[str, Any]] = []
    seen_sigs: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
    expires_at = db.expires_after(config.HOLD_TTL_SECONDS)
    now = db.utcnow()
    for p in feasible_plans:
        sig = (
            tuple(c["booking_id"] for c in p["cancellations"]),
            tuple(b["item_id"] for b in p["purchases"]),
        )
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        plan_id = db.new_id("pln")
        plan_hash = _plan_hash(p["canonical_core"])
        stored_payload = {k: v for k, v in p.items() if k != "sort_key"}
        conn.execute(
            "INSERT INTO staged_plans(id, trip_id, kind, plan_hash, payload, amount_paise, expires_at, created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (plan_id, trip_id, kind, plan_hash, _canonical_json(stored_payload), p["amount_paise"], expires_at, now),
        )
        staged_views.append(
            {
                "plan_id": plan_id,
                "plan_hash": plan_hash,
                "tier": p["tier"],
                "tier_label": p["tier_label"],
                "utility_loss_score": p["utility_loss_score"],
                "actions": p["actions"],
                "sacrificed_items": p["sacrificed_items"],
                "amount_paise": p["amount_paise"],
                "amount": format_inr_short(p["amount_paise"]),
                "total_penalties_paise": p["total_penalties_paise"],
                "total_refund_paise": p["total_refund_paise"],
                "projected_available_paise": p["projected_available_paise"],
                "projected_available": format_inr_short(p["projected_available_paise"]),
                "approval_summary": p["approval_summary"],
                "expires_at": expires_at,
            }
        )
        if len(staged_views) >= 3:
            break

    seal, _, _ = trust_voice.trip_voice_seal(conn, trip_id)
    if not staged_views:
        deferred_note = (
            " Pending refunds cannot fund immediate rebooking until settled."
            if not config.SETTLE_REFUNDS_IMMEDIATELY
            else ""
        )
        shortfall_note = (
            f" Short by {format_inr_short(min_shortfall)}."
            if min_shortfall is not None
            else ""
        )
        db.audit(
            "disruption.salvage_unfeasible",
            trip_id=trip_id,
            kind=kind,
            shortfall_paise=min_shortfall,
            reason=reason,
        )
        return {
            "trip_id": trip_id,
            "feasible": False,
            "plans": [],
            "recommended_plan": None,
            "shortfall_paise": min_shortfall,
            "voice_seal": seal,
            "spoken": (
                f"No joint salvage plan fits within your spendable budget right now.{shortfall_note}{deferred_note} "
                "Raise the budget or settle pending refunds first."
            ),
        }

    top = staged_views[0]
    db.audit(
        "disruption.salvage_staged",
        trip_id=trip_id,
        kind=kind,
        plan_id=top["plan_id"],
        tier=top["tier_label"],
        reason=reason,
    )
    traps = trust_voice.scan_traps(conn, trip_id, action="execute_salvage", target_id=top["plan_id"])
    fee_note = (
        f" after {format_inr_short(top['total_penalties_paise'])} fee"
        if top["total_penalties_paise"]
        else ""
    )
    body = (
        f"{top['approval_summary']} at {top['amount']}{fee_note}, leaving "
        f"{top['projected_available']} unallocated. Call request_approval with action "
        f"'execute_salvage' and target_id {top['plan_id']} to run this plan."
    )
    return {
        "trip_id": trip_id,
        "feasible": True,
        "plans": staged_views,
        "recommended_plan": top,
        "voice_seal": seal,
        "trap_flags": traps,
        "spoken": trust_voice.format_risk_first(traps, body),
    }


def execute_salvage_plan(
    conn: sqlite3.Connection,
    *,
    trip_id: str,
    plan_id: str,
) -> dict[str, Any]:
    """Atomically execute a staged multi-leg disruption salvage plan inside one transaction."""
    trips.get_row(conn, trip_id)
    bookings.expire_holds(conn, trip_id)
    _, plan = get_staged_plan(conn, trip_id, plan_id)
    saga_id = db.new_id("saga")

    # 1. Verify all cancellation targets are still active and unmodified.
    for c_spec in plan["cancellations"]:
        row = bookings.get_booking(conn, trip_id, c_spec["booking_id"])
        if row["status"] not in bookings.ACTIVE_STATUSES:
            raise InvalidState(
                f"booking {row['title']} is already {row['status']}; re-run solve_disruption_salvage",
                booking_id=c_spec["booking_id"],
            )
        if int(row["price_paise"]) != int(c_spec["price_paise"]):
            raise InvalidState(
                f"booking {row['title']} price changed; re-run solve_disruption_salvage",
                booking_id=c_spec["booking_id"],
            )

    # 2. Check replacement quote validity & physical capacity BEFORE cancelling anything.
    for p_spec in plan["purchases"]:
        item = inventory.resolve_quote(conn, trip_id, p_spec["quote_id"], p_spec["kind"], consume=False)
        avail = capacity.availability(conn, item)
        if avail["capacity_remaining"] <= 0:
            raise NotAvailable(
                f"no capacity left for {item.get('name') or item['item_id']} on {avail['service_date']}; "
                "no existing bookings were cancelled",
                item_id=item["item_id"],
                service_date=avail["service_date"],
                capacity_remaining=0,
            )

    conn.execute("UPDATE staged_plans SET consumed_at = ? WHERE id = ?", (db.utcnow(), plan_id))
    _log(conn, saga_id, trip_id, "salvage_plan", "ok", f"plan {plan_id}")

    executed_actions: list[dict[str, Any]] = []
    dropped_items: list[dict[str, Any]] = []
    new_bookings: list[dict[str, Any]] = []

    for c_spec in plan["cancellations"]:
        cancelled = bookings.cancel(
            conn, trip_id=trip_id, booking_id=c_spec["booking_id"], reason="disruption_salvage"
        )
        _log(conn, saga_id, trip_id, "salvage_cancel", "ok", f"cancelled {c_spec['booking_id']}")
        executed_actions.append({"op": "cancel", "booking_id": cancelled["booking_id"], "title": cancelled["title"]})
        dropped_items.append(
            {
                "booking_id": cancelled["booking_id"],
                "kind": cancelled["kind"],
                "title": cancelled["title"],
                "refund_paise": cancelled["refund_paise"],
                "penalty_paise": cancelled["penalty_paise"],
            }
        )

    for p_spec in plan["purchases"]:
        if p_spec["kind"] in ("flight", "hotel"):
            held = bookings.hold(
                conn,
                trip_id=trip_id,
                kind=p_spec["kind"],
                quote_id=p_spec["quote_id"],
                idempotency_key=None,
            )
            confirmed = bookings.confirm(conn, trip_id=trip_id, booking_id=held["booking_id"])
        else:
            confirmed = bookings.book_activity(conn, trip_id=trip_id, quote_id=p_spec["quote_id"])
        _log(conn, saga_id, trip_id, "salvage_book", "ok", f"booked {confirmed['booking_id']}")
        executed_actions.append({"op": "book", "booking_id": confirmed["booking_id"], "title": confirmed["title"]})
        new_bookings.append(confirmed)

    _log(conn, saga_id, trip_id, "done", "ok", f"salvage {plan_id} complete")
    db.audit("disruption.salvage_executed", trip_id=trip_id, plan_id=plan_id, saga_id=saga_id)

    itinerary = bookings.itinerary(conn, trip_id)
    money = itinerary["money"]
    seal, eq, footer = trust_voice.seal_footer(conn, trip_id, money)
    traps = trust_voice.scan_traps(conn, trip_id)
    booked_names = ", ".join(b["title"] for b in new_bookings)
    dropped_names = ", ".join(d["title"] for d in dropped_items)
    body = f"Salvage plan executed: replaced {dropped_names} with {booked_names}. {footer}"
    return {
        "saga_id": saga_id,
        "plan_id": plan_id,
        "trip_id": trip_id,
        "executed_actions": executed_actions,
        "dropped_items": dropped_items,
        "new_bookings": new_bookings,
        "itinerary": itinerary,
        "money": money,
        "voice_seal": seal,
        "spoken_equation": eq,
        "trap_flags": traps,
        "spoken": trust_voice.format_risk_first(traps, body),
    }
