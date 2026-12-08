"""Deterministic ranking, Pareto front, and code-generated explanations.

The LLM never invents a reason. Every sentence in `explanation` is assembled
from the actual numbers in the candidate set, so a judge can check it against
the options on screen (if there were a screen).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

from .money import format_inr_short

_PREF_ALIASES = {
    "cheapest": "cheapest",
    "cheap": "cheapest",
    "budget": "cheapest",
    "fastest": "fastest",
    "quick": "fastest",
    "quickest": "fastest",
    "morning": "morning",
    "early": "morning",
    "balanced": "balanced",
}


PREFERENCE_CHOICES = tuple(sorted(set(_PREF_ALIASES.values())))


def is_known_preference(value: Any) -> bool:
    return str(value).strip().lower() in _PREF_ALIASES


def preference(prefs: dict[str, Any] | None) -> str:
    prefs = prefs if isinstance(prefs, dict) else {}
    raw = str(prefs.get("flight_preference") or prefs.get("preference") or "").strip().lower()
    return _PREF_ALIASES.get(raw, "balanced")


def _pareto(items: list[dict[str, Any]], fields: Iterable[tuple[str, str]]) -> list[dict[str, Any]]:
    fields = list(fields)
    front = []
    for candidate in items:
        dominated = False
        for other in items:
            if other is candidate:
                continue
            no_worse = all(
                (other[f] <= candidate[f]) if direction == "min" else (other[f] >= candidate[f])
                for f, direction in fields
            )
            strictly_better = any(
                (other[f] < candidate[f]) if direction == "min" else (other[f] > candidate[f])
                for f, direction in fields
            )
            if no_worse and strictly_better:
                dominated = True
                break
        if not dominated:
            front.append(candidate)
    return front


def _norm(value: int, lo: int, hi: int) -> float:
    if hi <= lo:
        return 0.0
    return (value - lo) / (hi - lo)


def _estimated_tts_seconds(item: dict[str, Any]) -> float:
    kind = str(item.get("kind") or "flight")
    if kind == "flight":
        label = (
            f"{item.get('airline', '')} {item.get('number', item.get('item_id', ''))} "
            f"departing {str(item.get('depart_at', ''))[11:16]} at {item.get('price', '')} "
            f"{item.get('duration_label', '')}"
        )
    elif kind == "hotel":
        label = (
            f"{item.get('name', item.get('item_id', ''))} {item.get('rating', 3)} star "
            f"in {item.get('area', '')} at {item.get('price', '')} for {item.get('nights', 1)} nights"
        )
    else:
        label = f"{item.get('name', item.get('item_id', ''))} at {item.get('price', '')}"
    words = max(4, len(label.split()))
    return round(words / (140.0 / 60.0), 2)


def _closure_cost_paise(item: dict[str, Any]) -> int:
    kind = str(item.get("kind") or "flight")
    price = int(item.get("price_paise") or 0)
    induced = 0
    if kind == "flight":
        depart_s = str(item.get("depart_at") or "")
        arrive_s = str(item.get("arrive_at") or "")
        try:
            dep_h = datetime.fromisoformat(depart_s).hour if depart_s else None
            arr_h = datetime.fromisoformat(arrive_s).hour if arrive_s else None
        except ValueError:
            dep_h, arr_h = None, None
        if arr_h is not None and (arr_h >= 22 or arr_h < 5):
            induced += 150_000
        elif dep_h is not None and dep_h < 6:
            induced += 150_000
    return price + induced


def _scarcity_lambda(item: dict[str, Any]) -> float:
    rem = item.get("capacity_remaining")
    if rem is None:
        return 0.04
    try:
        rem_int = int(rem)
    except (TypeError, ValueError):
        return 0.04
    if rem_int <= 1:
        return 0.30
    if rem_int == 2:
        return 0.16
    if rem_int <= 4:
        return 0.08
    return 0.02


def rank_flights(items: list[dict[str, Any]], prefs: dict[str, Any] | None = None) -> dict[str, Any]:
    if not items:
        return {"recommended": None, "ranked": [], "pareto_ids": [], "hdss_schedule": [], "explanation": "No flights found."}
    pref = preference(prefs)
    prices = [i["price_paise"] for i in items]
    durations = [i["duration_minutes"] for i in items]
    p_lo, p_hi = min(prices), max(prices)
    d_lo, d_hi = min(durations), max(durations)

    if pref == "cheapest":
        weights = (1.0, 0.0)
    elif pref == "fastest":
        weights = (0.0, 1.0)
    elif pref == "morning":
        weights = (0.45, 0.55)
    else:
        weights = (0.6, 0.4)

    scored = []
    for item in items:
        cost = _norm(item["price_paise"], p_lo, p_hi)
        if pref == "morning":
            hour = datetime.fromisoformat(item["depart_at"]).hour
            # A morning request is a constraint on the departure window, not a
            # soft nudge: 05:00-11:59 is morning, everything else loses to any
            # morning option (the time weight exceeds the maximum price weight).
            time_cost = 0.0 if 5 <= hour < 12 else 1.0
        else:
            time_cost = _norm(item["duration_minutes"], d_lo, d_hi)
        score = weights[0] * cost + weights[1] * time_cost
        scored.append((round(score, 6), item))
    scored.sort(key=lambda pair: (pair[0], pair[1]["depart_at"]))
    ranked = [item for _, item in scored]

    # Smith-rule Hazard-Decay Spoken Sequencing (HDSS): schedule by R_dot / T_tts
    utilities = [round(1.0 - s, 6) for s, _ in scored]
    top_u = utilities[0] if utilities else 0.0
    second_u = utilities[1] if len(utilities) > 1 else top_u
    hdss_rows: list[dict[str, Any]] = []
    for idx, (score_val, item) in enumerate(scored):
        u_i = 1.0 - score_val
        best_other = second_u if idx == 0 else top_u
        gap = max(0.05, abs(u_i - best_other))
        lam = _scarcity_lambda(item)
        tts_sec = _estimated_tts_seconds(item)
        regret_rate = round(lam * gap, 5)
        hdss_priority = round(regret_rate / max(tts_sec, 0.5), 5)
        true_cost = _closure_cost_paise(item)
        hdss_rows.append(
            {
                "item_id": item["item_id"],
                "capacity_remaining": item.get("capacity_remaining"),
                "estimated_tts_seconds": tts_sec,
                "scarcity_lambda": lam,
                "regret_decay_rate": regret_rate,
                "hdss_priority": hdss_priority,
                "true_cost_paise": true_cost,
                "true_cost": format_inr_short(true_cost),
            }
        )
    hdss_schedule = sorted(hdss_rows, key=lambda r: r["hdss_priority"], reverse=True)
    spoken_window = sum(r["estimated_tts_seconds"] for r in hdss_schedule[:3])
    dynamic_ttl = max(60, min(300, int(round(spoken_window + 45))))

    preference_satisfied = True
    if pref == "morning":
        preference_satisfied = any(
            5 <= datetime.fromisoformat(item["depart_at"]).hour < 12 for item in items
        )
    explanation = _flight_explanation(ranked, pref)
    if not preference_satisfied:
        explanation += " No flight on this date departs in the morning, so these are the closest options."
    return {
        "preference_applied": pref,
        "preference_satisfied": preference_satisfied,
        "recommended": ranked[0],
        "ranked": ranked,
        "alternatives": ranked[1:4],
        "pareto_ids": [i["item_id"] for i in _pareto(items, [("price_paise", "min"), ("duration_minutes", "min")])],
        "hdss_schedule": hdss_schedule,
        "recommended_hold_ttl_seconds": dynamic_ttl,
        "explanation": explanation,
        "spoken": explanation,
    }


def _flight_explanation(ranked: list[dict[str, Any]], pref: str) -> str:
    best = ranked[0]
    label = f"{best['number']} at {best['depart_at'][11:16]}"
    parts = [f"I recommend {label} for {best['price']}, {best['duration_label']} non-stop."]
    if len(ranked) > 1:
        runner = ranked[1]
        diff = runner["price_paise"] - best["price_paise"]
        if diff > 0:
            parts.append(
                f"{runner['number']} costs {format_inr_short(diff)} more at {runner['price']} "
                f"and leaves at {runner['depart_at'][11:16]}."
            )
        elif diff < 0:
            parts.append(
                f"{runner['number']} costs {format_inr_short(-diff)} less at {runner['price']}, "
                f"but leaves at {runner['depart_at'][11:16]} and takes {runner['duration_label']}."
            )
        else:
            parts.append(
                f"{runner['number']} costs the same but leaves at {runner['depart_at'][11:16]}."
            )
    if pref == "morning":
        parts.append("You asked for a morning departure, so departure time outweighs price here.")
    elif pref == "cheapest":
        parts.append("You asked for the cheapest option, so price outweighs timing here.")
    elif pref == "fastest":
        parts.append("You asked for the shortest journey, so duration outweighs price here.")
    return " ".join(parts)


def rank_hotels(items: list[dict[str, Any]], prefs: dict[str, Any] | None = None) -> dict[str, Any]:
    if not items:
        return {"recommended": None, "ranked": [], "pareto_ids": [], "explanation": "No hotels found."}
    prefs = prefs if isinstance(prefs, dict) else {}
    raw_min = prefs.get("min_hotel_rating")
    min_rating: int | None = None
    if isinstance(raw_min, int) and not isinstance(raw_min, bool):
        min_rating = raw_min
    elif isinstance(raw_min, str) and raw_min.strip().isdigit():
        min_rating = int(raw_min.strip())
    candidates = items
    filtered_note = ""
    if min_rating is not None:
        filtered = [i for i in items if i.get("rating", 0) >= min_rating]
        if filtered:
            candidates = filtered
        else:
            filtered_note = f"No hotel meets your {min_rating}-star minimum, so I am showing all of them. "

    prices = [i["price_paise"] for i in candidates]
    p_lo, p_hi = min(prices), max(prices)
    scored = []
    for item in candidates:
        cost = _norm(item["price_paise"], p_lo, p_hi)
        quality = 1 - _norm(item.get("rating", 3), 1, 5)
        scored.append((round(0.7 * cost + 0.3 * quality, 6), item))
    scored.sort(key=lambda pair: (pair[0], pair[1]["item_id"]))
    ranked = [item for _, item in scored]

    best = ranked[0]
    parts = [
        filtered_note
        + f"I recommend {best['name']}, {best['rating']}-star in {best['area']}, "
        f"at {best['price']} for {best['nights']} nights ({best['price_per_night']} a night)."
    ]
    if len(ranked) > 1:
        runner = ranked[1]
        diff = runner["price_paise"] - best["price_paise"]
        rate_cmp = (
            "it rates higher"
            if runner["rating"] > best["rating"]
            else ("it rates lower" if runner["rating"] < best["rating"] else "it rates the same")
        )
        if diff > 0:
            parts.append(
                f"{runner['name']} is {format_inr_short(diff)} more in total; {rate_cmp}."
            )
        elif diff < 0:
            parts.append(f"{runner['name']} is cheaper at {runner['price']}, so say the word and I will switch.")
        else:
            parts.append(
                f"{runner['name']} costs the same at {runner['price']}; {rate_cmp}."
            )
    if len(ranked) > 2:
        third = ranked[2]
        parts.append(f"Option 3 is {third['name']}, {third['rating']}-star at {third['price']}.")
    if best.get("cancellation_fee_paise"):
        parts.append(
            f"Note the cancellation fee on hotels is {format_inr_short(best['cancellation_fee_paise'])}."
        )
    explanation = " ".join(p for p in parts if p)
    return {
        "recommended": best,
        "ranked": ranked,
        "alternatives": ranked[1:4],
        "pareto_ids": [i["item_id"] for i in _pareto(candidates, [("price_paise", "min"), ("rating", "max")])],
        "explanation": explanation,
        "spoken": explanation,
    }


def rank_activities(items: list[dict[str, Any]]) -> dict[str, Any]:
    if not items:
        return {"recommended": None, "ranked": [], "pareto_ids": [], "explanation": "No activities found."}
    ranked = sorted(items, key=lambda i: (i["price_paise"], i["item_id"], i.get("start_at", "")))
    best = ranked[0]
    others = ", ".join(f"{i['name']} at {i['price']}" for i in ranked[1:])
    explanation = f"Activities nearby start at {best['price']} for {best['name']}."
    if others:
        explanation += f" Also available: {others}."
    return {
        "recommended": best,
        "ranked": ranked,
        "alternatives": ranked[1:4],
        "pareto_ids": [i["item_id"] for i in _pareto(items, [("price_paise", "min")])],
        "explanation": explanation,
        "spoken": explanation,
    }


def _compact_item(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    out: dict[str, Any] = {
        "item_id": item["item_id"],
        "kind": item["kind"],
        "price_paise": int(item["price_paise"]),
        "price": item["price"],
    }
    if item.get("quote_id"):
        out["quote_id"] = item["quote_id"]
    if item["kind"] == "flight":
        out.update(
            {
                "airline": item.get("airline"),
                "depart_at": item.get("depart_at"),
                "arrive_at": item.get("arrive_at"),
                "duration_label": item.get("duration_label"),
            }
        )
    elif item["kind"] == "hotel":
        out.update(
            {
                "name": item.get("name"),
                "rating": item.get("rating"),
                "area": item.get("area"),
                "nights": item.get("nights"),
                "cancellation_fee_paise": item.get("cancellation_fee_paise", 0),
            }
        )
    else:
        out.update(
            {
                "name": item.get("name"),
                "start_at": item.get("start_at"),
                "duration_minutes": item.get("duration_minutes"),
            }
        )
    return out


def build_packages(
    flights: list[dict[str, Any]],
    hotels: list[dict[str, Any]],
    activities: list[dict[str, Any]],
    *,
    budget_paise: int,
    prefs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically solve budget-feasible Flight + Hotel (+ Activity) trip bundles."""
    f_ranked = rank_flights(flights, prefs)["ranked"]
    h_ranked = rank_hotels(hotels, prefs)["ranked"]
    a_ranked = rank_activities(activities)["ranked"]

    avail_f = [(idx, f) for idx, f in enumerate(f_ranked) if f.get("capacity_remaining", 1) > 0]
    avail_h = [(idx, h) for idx, h in enumerate(h_ranked) if h.get("capacity_remaining", 1) > 0]
    avail_a = [a for a in a_ranked if a.get("capacity_remaining", 1) > 0]

    min_pair_paise: int | None = None
    candidates: list[dict[str, Any]] = []
    for f_idx, f in avail_f:
        for h_idx, h in avail_h:
            if h.get("end_at") and f["arrive_at"] > h["end_at"]:
                continue
            pair_cost = int(f["price_paise"]) + int(h["price_paise"])
            if min_pair_paise is None or pair_cost < min_pair_paise:
                min_pair_paise = pair_cost
            if pair_cost > budget_paise:
                continue

            fitting_acts = [
                a
                for a in avail_a
                if pair_cost + int(a["price_paise"]) <= budget_paise
                and (a["start_at"] >= f["arrive_at"] or a["start_at"][:10] > f["arrive_at"][:10])
            ]
            # Consider both best-value included activity and lean flight+hotel option.
            act_choices: list[dict[str, Any] | None] = ([fitting_acts[0]] if fitting_acts else []) + [None]
            for act in act_choices:
                total = pair_cost + (int(act["price_paise"]) if act else 0)
                penalty_cushion = int(h.get("cancellation_fee_paise", 0))
                remaining = budget_paise - total
                candidates.append(
                    {
                        "flight": f,
                        "hotel": h,
                        "activity": act,
                        "flight_rank": f_idx,
                        "hotel_rank": h_idx,
                        "total_paise": total,
                        "remaining_paise": remaining,
                        "swap_safe": remaining >= penalty_cushion,
                        "rating": int(h.get("rating", 3)),
                    }
                )

    if not candidates:
        min_str = format_inr_short(min_pair_paise) if min_pair_paise is not None else "unknown"
        shortfall = max((min_pair_paise or 0) - budget_paise, 0)
        return {
            "budget_paise": budget_paise,
            "budget": format_inr_short(budget_paise),
            "feasible_count": 0,
            "minimum_flight_hotel_paise": min_pair_paise,
            "minimum_flight_hotel": min_str,
            "shortfall_paise": shortfall,
            "packages": [],
            "spoken": (
                f"No flight and hotel combination fits within {format_inr_short(budget_paise)}. "
                f"The lowest feasible pair costs {min_str} (short by {format_inr_short(shortfall)})."
                if min_pair_paise is not None
                else "No compatible flight and hotel combinations were found."
            ),
        }

    chosen: list[tuple[str, dict[str, Any]]] = []
    seen_sigs: set[tuple[str, str, str | None]] = set()

    def _pick(label: str, key_fn: Any) -> None:
        ordered = sorted(candidates, key=key_fn)
        for cand in ordered:
            sig = (
                cand["flight"]["item_id"],
                cand["hotel"]["item_id"],
                cand["activity"]["item_id"] if cand["activity"] else None,
            )
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                chosen.append((label, cand))
                return

    _pick(
        "Best Balanced",
        lambda c: (0 if c["activity"] else 1, c["flight_rank"] + c["hotel_rank"], 0 if c["swap_safe"] else 1, c["total_paise"]),
    )
    _pick(
        "Max Savings",
        lambda c: (c["total_paise"], 0 if c["activity"] else 1, c["flight_rank"] + c["hotel_rank"]),
    )
    _pick(
        "Comfort Upgrade",
        lambda c: (-c["rating"], 0 if c["activity"] else 1, c["flight_rank"], c["total_paise"]),
    )

    packages = []
    for label, c in chosen:
        used_pct = round((c["total_paise"] / max(budget_paise, 1)) * 100.0, 1)
        pkg: dict[str, Any] = {
            "label": label,
            "total_paise": c["total_paise"],
            "total": format_inr_short(c["total_paise"]),
            "remaining_budget_paise": c["remaining_paise"],
            "remaining_budget": format_inr_short(c["remaining_paise"]),
            "budget_used_pct": used_pct,
            "hotel_swap_cushion_safe": c["swap_safe"],
            "flight": _compact_item(c["flight"]),
            "hotel": _compact_item(c["hotel"]),
            "activity": _compact_item(c["activity"]),
        }
        quote_ids: dict[str, str] = {}
        if c["flight"].get("quote_id"):
            quote_ids["flight_quote_id"] = c["flight"]["quote_id"]
        if c["hotel"].get("quote_id"):
            quote_ids["hotel_quote_id"] = c["hotel"]["quote_id"]
        if c["activity"] and c["activity"].get("quote_id"):
            quote_ids["activity_quote_id"] = c["activity"]["quote_id"]
        if quote_ids:
            pkg["quote_ids"] = quote_ids
        packages.append(pkg)

    top = packages[0]
    act_part = f" plus {top['activity']['name']}" if top["activity"] else ""
    summary_parts = [
        f"Found {len(packages)} budget-safe trip packages under {format_inr_short(budget_paise)}.",
        f"Best Balanced: {top['flight']['airline']} {top['flight']['item_id']} + {top['hotel']['name']}{act_part} "
        f"for {top['total']} ({top['budget_used_pct']}% of budget), leaving {top['remaining_budget']} spare.",
    ]
    if len(packages) > 1:
        alt = packages[1]
        summary_parts.append(
            f"{alt['label']}: {alt['flight']['item_id']} + {alt['hotel']['name']} at {alt['total']} "
            f"(leaving {alt['remaining_budget']})."
        )
    return {
        "budget_paise": budget_paise,
        "budget": format_inr_short(budget_paise),
        "feasible_count": len(candidates),
        "packages": packages,
        "spoken": " ".join(summary_parts),
    }
