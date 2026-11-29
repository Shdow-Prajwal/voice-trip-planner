"""GlassEar & EchoSeal: screenless voice trust, TrapRadar, VoiceSeal, and acoustic echo verification.

All checks here are read-only with respect to the ledger. `voice_seal` derives a
human-audible word-number checksum from the SHA-256 ledger hash chain head,
`scan_traps` front-loads risk disclosures before voice barge-in, and
`verify_spoken_echo` catches magnitude-twin (15k vs 50k), city-homophone
(Goa vs Guwahati), and LLM-parroting failures before any money moves.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any

from . import config, db, inventory, ledger, trips
from .errors import InvalidInput, NotApproved, ToolError
from .money import format_inr_short

_SEAL_WORDS = (
    "Amber", "Atlas", "Cedar", "Cobalt", "Coral", "Delta", "Falcon", "Flint",
    "Garnet", "Harbor", "Indigo", "Ivory", "Jade", "Jasper", "Lotus", "Maple",
    "Onyx", "Opal", "Orion", "Pearl", "Pine", "Quartz", "River", "Ruby",
    "Saffron", "Sage", "Sierra", "Silver", "Slate", "Summit", "Terra", "Topaz",
)

# Acoustic magnitude twins in Indian English TTS/STT: 13..19 <-> 30..90.
_TWIN_MAP: dict[int, int] = {
    13: 30, 30: 13,
    14: 40, 40: 14,
    15: 50, 50: 15,
    16: 60, 60: 16,
    17: 70, 70: 17,
    18: 80, 80: 18,
    19: 90, 90: 19,
}
_TWIN_STEMS = set(_TWIN_MAP)

_DIGIT_WORDS = {
    0: "zero", 1: "one", 2: "two", 3: "three", 4: "four",
    5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine",
}

# Confusable Indian & nearby hubs: code -> (spoken label, spelled IATA, confusable partner codes)
CITY_PHONETIC: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "GOI": ("Goa, West Coast", "G-O-I", ("GAU",)),
    "GAU": ("Guwahati, Assam", "G-A-U", ("GOI",)),
    "PNQ": ("Pune", "P-N-Q", ("PAT",)),
    "PAT": ("Patna", "P-A-T", ("PNQ",)),
    "COK": ("Kochi", "C-O-K", ("CCU",)),
    "CCU": ("Kolkata", "C-C-U", ("COK",)),
    "JAI": ("Jaipur", "J-A-I", ("JDH", "JSA")),
    "JDH": ("Jodhpur", "J-D-H", ("JAI", "JSA")),
    "JSA": ("Jaisalmer", "J-S-A", ("JAI", "JDH")),
    "IXL": ("Leh", "I-X-L", ("IXB", "IXC", "IXM", "IXJ", "IXZ")),
    "IXB": ("Darjeeling / Bagdogra", "I-X-B", ("IXL", "IXC", "IXM", "IXJ", "IXZ")),
    "IXC": ("Chandigarh", "I-X-C", ("IXL", "IXB", "IXM", "IXJ", "IXZ")),
    "IXM": ("Madurai", "I-X-M", ("IXL", "IXB", "IXC", "IXJ", "IXZ")),
    "IXJ": ("Jammu", "I-X-J", ("IXL", "IXB", "IXC", "IXM", "IXZ")),
    "IXZ": ("Port Blair", "I-X-Z", ("IXL", "IXB", "IXC", "IXM", "IXJ")),
    "MLE": ("Maldives / Male", "M-L-E", ("KUU",)),
    "KUU": ("Manali / Kullu", "K-U-U", ("MLE",)),
}

_UNITS = {
    "zero": 0, "oh": 0, "o": 0,
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_SCALES = {
    "hundred": 100,
    "thousand": 1000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "crore": 10_000_000,
}
_SINGLE_DIGITS = {
    "zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
}
_STOPWORDS = {"hotel", "the", "and", "for", "with", "inn", "resort", "grand", "palace", "city", "tour", "day"}


def echo_seal_env_enabled() -> bool:
    return os.environ.get("TRIP_ECHO_SEAL", "").strip().lower() in ("1", "true", "yes")


# --------------------------------------------------------------------------- #
# VoiceSeal & Canonical Budget Equation
# --------------------------------------------------------------------------- #

def voice_seal(chain_head_sha256: str | None) -> str:
    """Derive a deterministic, human-speakable checksum from the hash chain head."""
    head = (chain_head_sha256 or "GENESIS").strip()
    if len(head) >= 4 and all(ch in "0123456789abcdefABCDEF" for ch in head[:4]):
        raw = bytes.fromhex(head[:4])
    else:
        raw = hashlib.sha256(head.encode("utf-8")).digest()[:2]
    word = _SEAL_WORDS[raw[0] % len(_SEAL_WORDS)]
    num = 10 + (raw[1] % 90)
    return f"{word}-{num}"


def trip_voice_seal(conn: sqlite3.Connection, trip_id: str) -> tuple[str, str, int]:
    head, length = db.ledger_chain_head(conn, trip_id)
    return voice_seal(head), head, length


def canonical_equation(money: dict[str, Any]) -> str:
    """Exact spoken ledger partition equation omitting zero middle terms."""
    budget = int(money["initial_budget_paise"])
    committed = int(money["committed_paise"])
    held = int(money["held_paise"])
    penalties = int(money["penalties_paise"])
    pending = int(money["refunds_pending_paise"])
    available = int(money["available_paise"])

    terms: list[str] = []
    if committed:
        terms.append(f"minus booked {format_inr_short(committed)}")
    if held:
        terms.append(f"minus held {format_inr_short(held)}")
    if penalties:
        terms.append(f"minus fees {format_inr_short(penalties)}")
    if pending:
        terms.append(f"minus pending refunds {format_inr_short(pending)}")
    middle = (" " + " ".join(terms)) if terms else ""
    return f"Budget {format_inr_short(budget)}{middle} equals {format_inr_short(available)} left."


def seal_footer(
    conn: sqlite3.Connection, trip_id: str, money: dict[str, Any] | None = None
) -> tuple[str, str, str]:
    money = money or ledger.describe(conn, trip_id)
    seal, _, _ = trip_voice_seal(conn, trip_id)
    eq = canonical_equation(money)
    return seal, eq, f"{eq} Seal {seal}."


# --------------------------------------------------------------------------- #
# Phonetic Disambiguation Helpers
# --------------------------------------------------------------------------- #

def phonetic_city(code: str) -> str:
    upper = str(code or "").strip().upper()
    if upper in CITY_PHONETIC:
        label, spelled, _ = CITY_PHONETIC[upper]
        return f"{label} ({spelled})"
    city_name = inventory.CODE_TO_CITY.get(upper, upper)
    return f"{city_name} ({upper})" if upper in inventory.CODE_TO_CITY else city_name


def phonetic_flight_code(code: str) -> str:
    text = str(code or "").strip()
    if text.upper().startswith("6E") and len(text) > 2:
        return f"{text} (6-Echo-{text[2:]})"
    return text


def phonetic_amount(paise: int) -> str:
    base = format_inr_short(paise)
    if paise <= 0 or paise % 100 != 0:
        return base
    rupees = paise // 100
    if rupees >= 1000:
        th = rupees // 1000
        rem = rupees % 1000
        if th in _TWIN_STEMS:
            d0, d1 = _DIGIT_WORDS[th // 10], _DIGIT_WORDS[th % 10]
            if rem == 0:
                return f"{base} ({d0}-{d1} thousand)"
            return f"{base} ({d0}-{d1} thousand {rem})"
    elif 1300 <= rupees <= 1900 and rupees % 100 == 0:
        h = rupees // 100
        d0, d1 = _DIGIT_WORDS[h // 10], _DIGIT_WORDS[h % 10]
        return f"{base} ({d0}-{d1} hundred)"
    return base


def phonetic_time(stamp: str | None) -> str:
    if not stamp:
        return "the scheduled time"
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return "the scheduled time"
    hour12 = parsed.hour % 12 or 12
    ampm = "AM" if parsed.hour < 12 else "PM"
    period = "morning" if parsed.hour < 12 else ("afternoon" if parsed.hour < 17 else "evening")
    return f"{parsed.strftime('%d %B')} at {hour12}:{parsed.minute:02d} {ampm} {period}"


def twin_paise_variants(paise: int) -> list[int]:
    if paise <= 0 or paise % 100 != 0:
        return []
    rupees = paise // 100
    variants: list[int] = []
    if rupees >= 1000:
        th = rupees // 1000
        rem = rupees % 1000
        if th in _TWIN_MAP:
            variants.append((_TWIN_MAP[th] * 1000 + rem) * 100)
            if rem != 0:
                variants.append(_TWIN_MAP[th] * 1000 * 100)
    if 1300 <= rupees <= 1900 and rupees % 100 == 0:
        h = rupees // 100
        if h in _TWIN_MAP:
            variants.append(_TWIN_MAP[h] * 100 * 100)
    if 3000 <= rupees <= 9000 and rupees % 1000 == 0:
        h = rupees // 100
        if h in _TWIN_MAP:
            variants.append(_TWIN_MAP[h] * 100 * 100)
    return list(dict.fromkeys(variants))


# --------------------------------------------------------------------------- #
# TrapRadar (Pure Read-Only Risk-First Scanner)
# --------------------------------------------------------------------------- #

def _effective_status(row: sqlite3.Row) -> str:
    if row["status"] == "held" and row["hold_expires_at"] and db.is_expired(row["hold_expires_at"]):
        return "expired"
    return str(row["status"])


def _seconds_until(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        normalized = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
        parsed = datetime.fromisoformat(normalized)
        now = datetime.now(parsed.tzinfo) if parsed.tzinfo is not None else datetime.now()
        return (parsed - now).total_seconds()
    except ValueError:
        return None


def _penalty_paise(kind: str, price_paise: int) -> int:
    flat = config.PENALTY_FLAT_PAISE.get(kind, 0)
    basis = config.PENALTY_BASIS_POINTS.get(kind, 0)
    return min(flat + (price_paise * basis) // 10_000, price_paise)


def scan_traps(
    conn: sqlite3.Connection,
    trip_id: str,
    *,
    action: str | None = None,
    target_id: str | None = None,
    budget_defaulted: bool = False,
) -> list[dict[str, Any]]:
    """Read-only scan across 6 voice-booking trap classes."""
    trip = trips.get_trip(conn, trip_id)
    money = trip["money"]
    prefs = trip["preferences"] if isinstance(trip.get("preferences"), dict) else {}

    rows = conn.execute(
        "SELECT * FROM bookings WHERE trip_id = ? AND status IN ('held','confirmed') ORDER BY created_at",
        (trip_id,),
    ).fetchall()
    active = [r for r in rows if _effective_status(r) in ("held", "confirmed")]

    flights: list[dict[str, Any]] = []
    hotels: list[dict[str, Any]] = []
    activities: list[dict[str, Any]] = []
    excluded_ids: set[str] = set()
    plan_payload: dict[str, Any] | None = None
    target_row: sqlite3.Row | None = None

    if action == "execute_salvage" and target_id:
        prow = conn.execute(
            "SELECT payload FROM staged_plans WHERE id = ? AND trip_id = ?", (target_id, trip_id)
        ).fetchone()
        if prow is not None:
            try:
                plan_payload = json.loads(prow["payload"])
                excluded_ids = {c["booking_id"] for c in plan_payload.get("cancellations", [])}
            except Exception:
                plan_payload = None

    for r in active:
        if r["id"] in excluded_ids:
            continue
        details = json.loads(r["details"] or "{}")
        entry = {
            "booking_id": r["id"],
            "kind": r["kind"],
            "item_id": r["item_id"],
            "title": r["title"],
            "start_at": r["start_at"],
            "end_at": r["end_at"],
            "price_paise": int(r["price_paise"]),
            "status": _effective_status(r),
            "hold_expires_at": r["hold_expires_at"],
            "details": details,
        }
        if target_id and r["id"] == target_id:
            target_row = r
        if r["kind"] == "flight":
            flights.append(entry)
        elif r["kind"] == "hotel":
            hotels.append(entry)
        elif r["kind"] == "activity":
            activities.append(entry)

    # Include candidate items for the proposed action (read-only).
    if action in ("hold_flight", "change_flight") and target_id:
        try:
            cand = inventory.resolve_quote(conn, trip_id, target_id, "flight", consume=False)
            if action == "change_flight":
                flights = []
            flights.append({
                "kind": "flight",
                "item_id": cand["item_id"],
                "title": cand["item_id"],
                "start_at": cand.get("depart_at"),
                "end_at": cand.get("arrive_at"),
                "price_paise": int(cand["price_paise"]),
                "details": cand,
                "candidate": True,
            })
        except ToolError:
            pass
    elif action in ("hold_hotel", "change_hotel") and target_id:
        try:
            cand = inventory.resolve_quote(conn, trip_id, target_id, "hotel", consume=False)
            if action == "change_hotel":
                hotels = []
            hotels.append({
                "kind": "hotel",
                "item_id": cand["item_id"],
                "title": cand.get("name", cand["item_id"]),
                "start_at": cand.get("start_at"),
                "end_at": cand.get("end_at"),
                "price_paise": int(cand["price_paise"]),
                "details": cand,
                "candidate": True,
            })
        except ToolError:
            pass
    elif action == "book_activity" and target_id:
        try:
            cand = inventory.resolve_quote(conn, trip_id, target_id, "activity", consume=False)
            activities.append({
                "kind": "activity",
                "item_id": cand["item_id"],
                "title": cand.get("name", cand["item_id"]),
                "start_at": cand.get("start_at"),
                "end_at": cand.get("end_at"),
                "price_paise": int(cand["price_paise"]),
                "details": cand,
                "candidate": True,
            })
        except ToolError:
            pass
    elif action == "execute_salvage" and plan_payload:
        for pur in plan_payload.get("purchases", []):
            try:
                cand = inventory.resolve_quote(conn, trip_id, pur["quote_id"], pur["kind"], consume=False)
                entry = {
                    "kind": pur["kind"],
                    "item_id": cand["item_id"],
                    "title": cand.get("name") or cand["item_id"],
                    "start_at": cand.get("depart_at") or cand.get("start_at"),
                    "end_at": cand.get("arrive_at") or cand.get("end_at"),
                    "price_paise": int(cand["price_paise"]),
                    "details": cand,
                    "candidate": True,
                }
                if pur["kind"] == "flight":
                    flights.append(entry)
                elif pur["kind"] == "hotel":
                    hotels.append(entry)
                else:
                    activities.append(entry)
            except ToolError:
                pass

    if action and action.startswith("cancel_") and target_id:
        if target_row is None:
            target_row = conn.execute(
                "SELECT * FROM bookings WHERE id = ? AND trip_id = ?", (target_id, trip_id)
            ).fetchone()
        if action == "cancel_flight":
            flights = [f for f in flights if f.get("booking_id") != target_id]
        elif action == "cancel_hotel":
            hotels = [h for h in hotels if h.get("booking_id") != target_id]
        elif action == "cancel_activity":
            activities = [a for a in activities if a.get("booking_id") != target_id]

    traps: list[dict[str, Any]] = []

    def _add(code: str, severity: str, clause: str) -> None:
        traps.append({"code": code, "severity": severity, "clause": clause})

    # 1. ITINERARY_COLLISION & TIGHT_BUFFER (< 90 min is warning-only).
    for fl in flights:
        arrive_s = fl.get("end_at") or fl.get("details", {}).get("arrive_at")
        depart_s = fl.get("start_at") or fl.get("details", {}).get("depart_at")
        if not arrive_s:
            continue
        for ht in hotels:
            h_end = ht.get("end_at")
            if h_end and arrive_s > h_end:
                _add("ITINERARY_COLLISION", "high", f"Flight lands after {ht['title']} checkout")
        try:
            arrive_dt = datetime.fromisoformat(arrive_s)
        except ValueError:
            arrive_dt = None
        for act in activities:
            act_start = act.get("start_at")
            if not act_start:
                continue
            if depart_s and act_start[:10] < depart_s[:10]:
                continue
            if arrive_s > act_start:
                _add("ITINERARY_COLLISION", "high", f"Flight lands after {act['title']} starts")
            elif arrive_dt is not None:
                try:
                    act_dt = datetime.fromisoformat(act_start)
                    gap_mins = int((act_dt - arrive_dt).total_seconds() // 60)
                    if 0 <= gap_mins < 90:
                        _add("TIGHT_BUFFER", "warn", f"Only {gap_mins}m buffer before {act['title']}")
                except ValueError:
                    pass

    # 2. PENALTY_TRAP
    if action in ("hold_hotel", "confirm_hotel") and hotels:
        ht = hotels[-1]
        fee = _penalty_paise("hotel", int(ht["price_paise"]))
        if fee > 0:
            _add("PENALTY_TRAP", "warn", f"Hotel carries {format_inr_short(fee)} cancellation fee")
    elif action and action.startswith("cancel_") and target_row is not None:
        if _effective_status(target_row) == "confirmed":
            fee = _penalty_paise(target_row["kind"], int(target_row["price_paise"]))
            if fee > 0:
                _add("PENALTY_TRAP", "high", f"{format_inr_short(fee)} cancellation fee applies")
    elif action and action.startswith("change_"):
        kind = action.split("_", 1)[1]
        active_old = next((r for r in active if r["kind"] == kind), None)
        if active_old is not None and _effective_status(active_old) == "confirmed":
            fee = _penalty_paise(kind, int(active_old["price_paise"]))
            if fee > 0:
                _add("PENALTY_TRAP", "high", f"{format_inr_short(fee)} cancellation fee applies")
    elif action == "execute_salvage" and plan_payload:
        pen = int(plan_payload.get("total_penalties_paise", 0))
        if pen > 0:
            _add("PENALTY_TRAP", "high", f"{format_inr_short(pen)} cancellation fee applies")
    elif action is None:
        if int(money["penalties_paise"]) > 0:
            _add("PENALTY_TRAP", "warn", f"{format_inr_short(money['penalties_paise'])} in cancellation fees paid")
        elif hotels:
            fee = _penalty_paise("hotel", int(hotels[0]["price_paise"]))
            if fee > 0:
                _add("PENALTY_TRAP", "warn", f"Hotel carries {format_inr_short(fee)} cancellation fee")

    # 3. REFUND_LOCKUP
    if not config.SETTLE_REFUNDS_IMMEDIATELY:
        pending_paise = int(money["refunds_pending_paise"])
        if pending_paise > 0:
            _add("REFUND_LOCKUP", "high", f"{format_inr_short(pending_paise)} refund pending settlement")
        elif action and (action.startswith("cancel_") or action.startswith("change_")):
            kind = action.split("_", 1)[1]
            check_row = target_row if action.startswith("cancel_") else next((r for r in active if r["kind"] == kind), None)
            if check_row is not None and _effective_status(check_row) == "confirmed":
                _add("REFUND_LOCKUP", "high", "Refund locks in pending until settled")

    # 4. PREFERENCE_DRIFT
    min_rating = prefs.get("min_hotel_rating")
    if min_rating is not None and not isinstance(min_rating, bool):
        try:
            min_r = int(min_rating)
        except (TypeError, ValueError):
            min_r = None
        if min_r is not None:
            for ht in hotels:
                rating = ht.get("details", {}).get("rating")
                if isinstance(rating, int) and rating < min_r:
                    _add("PREFERENCE_DRIFT", "warn", f"Hotel is {rating}-star, below {min_r}-star preference")
    flight_pref = str(prefs.get("flight_preference") or prefs.get("preference") or "").strip().lower()
    if flight_pref in ("morning", "early"):
        for fl in flights:
            dep = fl.get("start_at") or ""
            if len(dep) >= 13:
                try:
                    hour = datetime.fromisoformat(dep).hour
                    if hour >= 12:
                        _add("PREFERENCE_DRIFT", "warn", f"Flight departs {dep[11:16]}, not morning")
                except ValueError:
                    pass

    # 5. SILENT_DEFAULT
    has_default_audit = False
    if not budget_defaulted:
        row_def = conn.execute(
            "SELECT 1 FROM audit_log WHERE trip_id = ? AND event = 'trip.silent_default' LIMIT 1",
            (trip_id,),
        ).fetchone()
        has_default_audit = row_def is not None
    if budget_defaulted or has_default_audit:
        _add("SILENT_DEFAULT", "warn", "Default ₹50,000 budget applied (not specified)")

    # 6. EXPIRY_CLIFF (< 90s remaining on any active held booking)
    for r in active:
        if r["status"] == "held" and r["hold_expires_at"]:
            secs = _seconds_until(r["hold_expires_at"])
            if secs is not None and 0 < secs < 90:
                _add("EXPIRY_CLIFF", "warn", f"Hold expires in {int(secs)}s")

    # Deduplicate preserving order, highest severity first.
    seen: set[tuple[str, str]] = set()
    unique: list[dict[str, Any]] = []
    for item in sorted(traps, key=lambda t: 0 if t["severity"] == "high" else 1):
        key = (item["code"], item["clause"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def format_risk_first(traps: list[dict[str, Any]], body: str) -> str:
    """Front-load up to 2 atomic trap disclosures at position 0 before barge-in."""
    if not traps:
        return body
    clauses = [t["clause"] for t in traps[:2]]
    return f"Warning: {'; '.join(clauses)}. {body}"


# --------------------------------------------------------------------------- #
# EchoSeal: Spoken Amount Parser & Verifier
# --------------------------------------------------------------------------- #

def _strip_non_money_tokens(text: str) -> str:
    cleaned = text.lower()
    # Strip flight/item codes (DG101, 6E412, XT303, 6-echo-412) and clock times (9:00 am)
    cleaned = re.sub(r"\b\d+-echo-\d+\b", " ", cleaned)
    cleaned = re.sub(r"\b6\s+echo\s+\d+\b", " ", cleaned)
    cleaned = re.sub(r"\b(?!rs\d|inr\d)[a-z]{1,2}\d{2,4}\b", " ", cleaned)
    cleaned = re.sub(r"\b\d[a-z]\d{2,4}\b", " ", cleaned)
    cleaned = re.sub(r"\b\d{1,2}:\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?\b", " ", cleaned)
    cleaned = re.sub(
        r"\b\d{1,2}\s+(?:jan|january|feb|february|mar|march|apr|april|may|jun|june|jul|july|aug|august|sep|sept|september|oct|october|nov|november|dec|december)\b",
        " ",
        cleaned,
    )
    return cleaned


def _words_sequence_to_int(tokens: list[str]) -> int | None:
    if not tokens:
        return None
    # Digit-pair + scale pattern, e.g. ["one", "five", "thousand"] -> 15000, ["five", "zero", "thousand", "500"] -> 50500
    if (
        len(tokens) >= 3
        and tokens[0] in _SINGLE_DIGITS
        and tokens[1] in _SINGLE_DIGITS
        and tokens[2] in ("thousand", "hundred", "lakh", "lakhs", "lac", "lacs")
    ):
        stem = _SINGLE_DIGITS[tokens[0]] * 10 + _SINGLE_DIGITS[tokens[1]]
        scale = _SCALES[tokens[2]]
        base = stem * scale
        tail = _words_sequence_to_int(tokens[3:]) if len(tokens) > 3 else 0
        return base + (tail or 0)

    total = 0
    current = 0
    matched = False
    for tok in tokens:
        if tok in _UNITS:
            current += _UNITS[tok]
            matched = True
        elif tok in _TENS:
            current += _TENS[tok]
            matched = True
        elif tok == "hundred":
            current = (current or 1) * 100
            matched = True
        elif tok in _SCALES:
            scale = _SCALES[tok]
            total += (current or 1) * scale
            current = 0
            matched = True
        elif tok.isdigit():
            current += int(tok)
            matched = True
        elif tok == "and":
            continue
        else:
            break
    if not matched:
        return None
    return total + current


def extract_rupee_amounts_paise(text: str) -> list[int]:
    """Extract numeric rupee amounts (digits, commas, k/lakh, digit-pairs, number words) in paise."""
    cleaned = _strip_non_money_tokens(text)
    found: list[int] = []

    # 1. Explicit numbers with optional commas, decimal paise, and k/lakh suffix.
    for match in re.finditer(
        r"(?:₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d{1,2})?)\s*(k|thousand|lakh|lakhs|lac|lacs)?\b",
        cleaned,
    ):
        num_str = match.group(1).replace(",", "")
        suffix = (match.group(2) or "").lower()
        try:
            val = float(num_str)
        except ValueError:
            continue
        mult = 1
        if suffix == "k" or suffix == "thousand":
            mult = 1000
        elif suffix in ("lakh", "lakhs", "lac", "lacs"):
            mult = 100_000
        paise = int(round(val * mult * 100))
        if paise >= 0:
            found.append(paise)

    # 2. Spoken word-number spans ("fifteen thousand", "one-five thousand", "twelve thousand five hundred")
    word_tokens = re.findall(r"[a-z]+|\d+", cleaned.replace("-", " "))
    num_vocab = set(_UNITS) | set(_TENS) | set(_SCALES) | {"and"}
    idx = 0
    while idx < len(word_tokens):
        tok = word_tokens[idx]
        if tok in _UNITS or tok in _TENS:
            end = idx + 1
            while end < len(word_tokens) and (word_tokens[end] in num_vocab or word_tokens[end].isdigit()):
                end += 1
            span = word_tokens[idx:end]
            val = _words_sequence_to_int(span)
            if val is not None and val > 0:
                found.append(val * 100)
            idx = end
        else:
            idx += 1

    # Deduplicate preserving order
    return list(dict.fromkeys(found))


def _normalize_echo_text(text: str) -> str:
    lowered = text.lower()
    lowered = re.sub(r"\b6\s*[-\s]?echo[-\s]?(\d+)\b", r"6e\1", lowered)
    # Collapse spaced/hyphenated 3-letter IATA codes like "g-o-i" or "g o i" -> "goi"
    lowered = re.sub(r"\b([a-z])[-\s]+([a-z])[-\s]+([a-z])\b", r"\1\2\3", lowered)
    return re.sub(r"[^a-z0-9]+", " ", lowered).strip()


def build_echo_spec(
    *,
    amount_paise: int,
    penalty_paise: int,
    accepted_amounts_paise: list[int] | None,
    entity_tokens: list[str],
    forbidden_near_tokens: list[str],
    phrase_norm: str,
    disambiguations: list[str],
    prompt: str,
    example_reply: str,
) -> dict[str, Any]:
    accepted = accepted_amounts_paise or [amount_paise]
    twins: list[int] = []
    for amt in accepted:
        twins.extend(twin_paise_variants(amt))
    twins = [t for t in dict.fromkeys(twins) if t not in accepted]
    return {
        "amount_paise": int(amount_paise),
        "penalty_paise": int(penalty_paise),
        "accepted_amounts_paise": [int(a) for a in accepted],
        "forbidden_twin_paise": twins,
        "expected_entity_tokens": [t.lower() for t in dict.fromkeys(entity_tokens) if t],
        "forbidden_near_tokens": [t.lower() for t in dict.fromkeys(forbidden_near_tokens) if t],
        "phrase_norm": phrase_norm,
        "disambiguations": disambiguations,
        "prompt": prompt,
        "example_reply": example_reply,
    }


def verify_spoken_echo(
    spoken_echo: str | None,
    *,
    echo_spec: dict[str, Any],
    action: str,
    requires_echo: bool,
) -> None:
    """Validate traveler readback against DB truth, rejecting twin collisions & parroted prompts."""
    raw = (spoken_echo or "").strip()
    if not raw:
        if requires_echo:
            raise NotApproved(
                f"EchoSeal active: read back the exact price and destination before {action}",
                hint="ask the traveler to confirm the price and city/item in spoken_echo",
                code="EchoRequired",
                requires_echo=True,
                echo_challenge={
                    "prompt": echo_spec.get("prompt"),
                    "example_reply": echo_spec.get("example_reply"),
                },
            )
        return

    norm_echo = _normalize_echo_text(raw)
    echo_words = norm_echo.split()
    phrase_norm = str(echo_spec.get("phrase_norm") or "")
    phrase_words = phrase_norm.split()

    # 1. Anti-parrot check: block verbatim or near-verbatim copying of the agent prompt.
    boilerplate = (
        "shall i go ahead" in norm_echo
        or "say yes and your voice pin" in norm_echo
        or "if yes say yes" in norm_echo
    )
    if len(echo_words) >= 6 and phrase_words:
        echo_set = set(echo_words)
        phrase_set = set(phrase_words)
        overlap = len(echo_set & phrase_set) / max(len(phrase_set), 1)
        seq_ratio = SequenceMatcher(None, norm_echo, phrase_norm).ratio()
        if boilerplate or overlap >= 0.72 or seq_ratio >= 0.80:
            raise NotApproved(
                "that sounds like the booking prompt repeated verbatim; ask the traveler to speak the price and destination in their own words",
                hint="pass only the traveler's brief spoken readback (price + city/item), not the full prompt",
                code="ParrotEcho",
                requires_echo=True,
            )

    # 2. Numeric amount check & twin-digit collision guard.
    parsed = extract_rupee_amounts_paise(raw)
    accepted = [int(a) for a in echo_spec.get("accepted_amounts_paise") or [echo_spec["amount_paise"]]]
    expected = int(echo_spec["amount_paise"])
    twins = set(int(t) for t in echo_spec.get("forbidden_twin_paise") or [])

    twin_hit = next((p for p in parsed if p in twins and p not in accepted), None)
    if twin_hit is not None:
        raise NotApproved(
            f"Hold on: you said {phonetic_amount(twin_hit)}, but this booking is "
            f"{phonetic_amount(expected)}. Nothing moved.",
            hint="confirm the exact rupee figure with the traveler before retrying",
            code="AcousticMismatch",
            requires_echo=True,
            heard_paise=twin_hit,
            expected_paise=expected,
        )
    if not any(p in accepted for p in parsed):
        if parsed:
            raise NotApproved(
                f"Hold on: you said {phonetic_amount(parsed[0])}, but this booking is "
                f"{phonetic_amount(expected)}. Nothing moved.",
                hint="ask the traveler to repeat the exact price",
                code="AcousticMismatch",
                requires_echo=True,
                heard_paise=parsed[0],
                expected_paise=expected,
            )
        raise NotApproved(
            f"I did not hear the amount ({phonetic_amount(expected)}) in your confirmation. Nothing moved.",
            hint="include the rupee amount and city/item in spoken_echo",
            code="AcousticMismatch",
            requires_echo=True,
            expected_paise=expected,
        )

    # 3. Forbidden near-homophone city check first (e.g. Guwahati when Goa expected).
    padded = f" {norm_echo} "
    for bad_tok in echo_spec.get("forbidden_near_tokens") or []:
        if re.search(rf"\b{re.escape(bad_tok)}\b", padded):
            expected_label = ", ".join((echo_spec.get("expected_entity_tokens") or ["target"])[:2])
            raise NotApproved(
                f"Hold on: you said {bad_tok.title()}, but this booking is for {expected_label}. Nothing moved.",
                hint="clarify the city or airport code phonetically with the traveler",
                code="AcousticMismatch",
                requires_echo=True,
                heard_entity=bad_tok,
            )

    # 4. Expected entity / destination token check.
    expected_tokens = echo_spec.get("expected_entity_tokens") or []
    if expected_tokens and not any(re.search(rf"\b{re.escape(tok)}\b", padded) for tok in expected_tokens):
        raise NotApproved(
            f"Please also confirm the destination or booking name ({expected_tokens[0]}) along with the price. Nothing moved.",
            hint="include the city or flight/hotel name in spoken_echo",
            code="AcousticMismatch",
            requires_echo=True,
        )


# --------------------------------------------------------------------------- #
# Read-Only Spoken Claim Auditor (`verify_spoken_claim`)
# --------------------------------------------------------------------------- #

def verify_spoken_claim(
    conn: sqlite3.Connection,
    *,
    trip_id: str,
    claimed_spent_paise: int | None = None,
    claimed_remaining_paise: int | None = None,
    claimed_destination: str | None = None,
    claimed_seal: str | None = None,
    claimed_fee_free: bool | None = None,
) -> dict[str, Any]:
    """Audit spoken claims against true SQLite ledger balances, TrapRadar, and VoiceSeal."""
    trip = trips.get_trip(conn, trip_id)
    money = trip["money"]
    seal, head, _ = trip_voice_seal(conn, trip_id)
    eq = canonical_equation(money)
    traps = scan_traps(conn, trip_id)

    discrepancies: list[str] = []

    if claimed_spent_paise is not None and claimed_spent_paise != int(money["spent_paise"]):
        discrepancies.append(
            f"Claimed spent {format_inr_short(claimed_spent_paise)}, actual spent is {money['spent']}."
        )

    if claimed_remaining_paise is not None and claimed_remaining_paise != int(money["remaining_budget_paise"]):
        pending = int(money["refunds_pending_paise"])
        held = int(money["held_paise"])
        if pending > 0 and claimed_remaining_paise == int(money["unallocated_paise"]):
            discrepancies.append(
                f"Claimed {format_inr_short(claimed_remaining_paise)} remaining includes "
                f"{format_inr_short(pending)} in pending refunds that cannot be spent until settled; "
                f"actual spendable remaining is {money['remaining_budget']}."
            )
        elif held > 0 and claimed_remaining_paise == int(money["unallocated_paise"]):
            discrepancies.append(
                f"Claimed {format_inr_short(claimed_remaining_paise)} omits "
                f"{format_inr_short(held)} held in escrow; actual spendable remaining is {money['remaining_budget']}."
            )
        else:
            discrepancies.append(
                f"Claimed remaining {format_inr_short(claimed_remaining_paise)}, "
                f"actual spendable remaining is {money['remaining_budget']}."
            )

    if claimed_destination is not None and claimed_destination.strip():
        try:
            claimed_code = inventory.city_code(claimed_destination, "claimed_destination")
            if claimed_code != trip["destination"]:
                discrepancies.append(
                    f"Claimed destination {claimed_destination.strip()} ({claimed_code}), "
                    f"actual destination is {phonetic_city(trip['destination'])}."
                )
        except InvalidInput:
            discrepancies.append(
                f"Claimed destination {claimed_destination.strip()!r} does not match "
                f"{phonetic_city(trip['destination'])}."
            )

    if claimed_seal is not None and claimed_seal.strip():
        if claimed_seal.strip().lower() != seal.lower():
            discrepancies.append(
                f"Claimed VoiceSeal {claimed_seal.strip()}, actual VoiceSeal is {seal}."
            )

    if claimed_fee_free is True:
        paid_pen = int(money["penalties_paise"])
        hotel_rows = conn.execute(
            "SELECT price_paise, status, hold_expires_at FROM bookings "
            "WHERE trip_id = ? AND kind = 'hotel' AND status IN ('held','confirmed')",
            (trip_id,),
        ).fetchall()
        active_hotel_fees = sum(
            _penalty_paise("hotel", int(r["price_paise"]))
            for r in hotel_rows
            if _effective_status(r) in ("held", "confirmed")
        )
        if paid_pen > 0 or active_hotel_fees > 0:
            discrepancies.append(
                f"Claimed fee-free, but cancellation fees total {format_inr_short(paid_pen)} paid "
                f"and {format_inr_short(active_hotel_fees)} on active hotel."
            )

    verified = len(discrepancies) == 0
    if verified:
        body = f"Verified against the ledger. {eq} Seal {seal}."
    else:
        body = f"Mismatch detected: {' '.join(discrepancies)} {eq} Seal {seal}."
    return {
        "trip_id": trip_id,
        "verified": verified,
        "discrepancies": discrepancies,
        "voice_seal": seal,
        "chain_head_sha256": head,
        "spoken_equation": eq,
        "trap_flags": traps,
        "money": money,
        "spoken": format_risk_first(traps, body),
    }
