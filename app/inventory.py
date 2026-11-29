"""Seeded provider simulator: flights, hotels, activities, and price quotes.

This is deliberately not a real provider integration (plan D5). It is
deterministic, offline, and instant, so a ten-minute demo cannot fail on a
network call and two runs on the same inputs produce identical money.

Quotes (plan D4) are the anti-drift mechanism: prices are locked when a search
result is shown, and a hold must present a live quote. The committed price is
therefore always the price the judge heard.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from . import config, db
from .errors import InvalidInput, NoResults, NotFound, QuoteExpired
from .money import format_inr, format_inr_short

CITY_TO_CODE = {
    "delhi": "DEL",
    "new delhi": "DEL",
    "mumbai": "BOM",
    "bombay": "BOM",
    "goa": "GOI",
    "panaji": "GOI",
    "panjim": "GOI",
    "dabolim": "GOI",
    "bengaluru": "BLR",
    "bangalore": "BLR",
    "jaipur": "JAI",
    "udaipur": "UDR",
    "kochi": "COK",
    "cochin": "COK",
    "chennai": "MAA",
    "madras": "MAA",
    "kolkata": "CCU",
    "calcutta": "CCU",
    "hyderabad": "HYD",
    "pune": "PNQ",
    "ahmedabad": "AMD",
    "varanasi": "VNS",
    "benaras": "VNS",
    "banaras": "VNS",
    "kashi": "VNS",
    "amritsar": "ATQ",
    "chandigarh": "IXC",
    "srinagar": "SXR",
    "kashmir": "SXR",
    "leh": "IXL",
    "ladakh": "IXL",
    "manali": "KUU",
    "kullu": "KUU",
    "shimla": "SLV",
    "darjeeling": "IXB",
    "bagdogra": "IXB",
    "port blair": "IXZ",
    "andaman": "IXZ",
    "guwahati": "GAU",
    "lucknow": "LKO",
    "agra": "AGR",
    "indore": "IDR",
    "jodhpur": "JDH",
    "jaisalmer": "JSA",
    "trivandrum": "TRV",
    "thiruvananthapuram": "TRV",
    "coimbatore": "CJB",
    "ooty": "CJB",
    "madurai": "IXM",
    "dehradun": "DED",
    "rishikesh": "DED",
    "mussoorie": "DED",
    "patna": "PAT",
    "bhopal": "BHO",
    "bhubaneswar": "BBI",
    "puri": "BBI",
    "konark": "BBI",
    "puducherry": "PNY",
    "pondicherry": "PNY",
    "pondi": "PNY",
    "visakhapatnam": "VTZ",
    "vizag": "VTZ",
    "mysore": "MYQ",
    "mysuru": "MYQ",
    "shillong": "SHL",
    "gangtok": "PYG",
    "ayodhya": "AYJ",
    "tirupati": "TIR",
    "vadodara": "BDQ",
    "surat": "STV",
    "nagpur": "NAG",
    "jammu": "IXJ",
    "dubai": "DXB",
    "abu dhabi": "AUH",
    "doha": "DOH",
    "singapore": "SIN",
    "bangkok": "BKK",
    "bali": "DPS",
    "denpasar": "DPS",
    "phuket": "HKT",
    "kathmandu": "KTM",
    "colombo": "CMB",
    "maldives": "MLE",
    "male": "MLE",
    "tokyo": "HND",
    "london": "LHR",
    "paris": "CDG",
    "new york": "JFK",
    "nyc": "JFK",
}
CODE_TO_CITY = {
    "DEL": "Delhi",
    "BOM": "Mumbai",
    "GOI": "Goa",
    "BLR": "Bengaluru",
    "JAI": "Jaipur",
    "UDR": "Udaipur",
    "COK": "Kochi",
    "MAA": "Chennai",
    "CCU": "Kolkata",
    "HYD": "Hyderabad",
    "PNQ": "Pune",
    "AMD": "Ahmedabad",
    "VNS": "Varanasi",
    "ATQ": "Amritsar",
    "IXC": "Chandigarh",
    "SXR": "Srinagar",
    "IXL": "Leh",
    "KUU": "Manali",
    "SLV": "Shimla",
    "IXB": "Darjeeling",
    "IXZ": "Port Blair",
    "GAU": "Guwahati",
    "LKO": "Lucknow",
    "AGR": "Agra",
    "IDR": "Indore",
    "JDH": "Jodhpur",
    "JSA": "Jaisalmer",
    "TRV": "Thiruvananthapuram",
    "CJB": "Coimbatore",
    "IXM": "Madurai",
    "DED": "Dehradun",
    "PAT": "Patna",
    "BHO": "Bhopal",
    "BBI": "Bhubaneswar",
    "PNY": "Puducherry",
    "VTZ": "Visakhapatnam",
    "MYQ": "Mysuru",
    "SHL": "Shillong",
    "PYG": "Gangtok",
    "AYJ": "Ayodhya",
    "TIR": "Tirupati",
    "BDQ": "Vadodara",
    "STV": "Surat",
    "NAG": "Nagpur",
    "IXJ": "Jammu",
    "DXB": "Dubai",
    "AUH": "Abu Dhabi",
    "DOH": "Doha",
    "SIN": "Singapore",
    "BKK": "Bangkok",
    "DPS": "Bali",
    "HKT": "Phuket",
    "KTM": "Kathmandu",
    "CMB": "Colombo",
    "MLE": "Maldives",
    "HND": "Tokyo",
    "LHR": "London",
    "CDG": "Paris",
    "JFK": "New York",
}
INTERNATIONAL_CODES = {"DXB", "AUH", "DOH", "SIN", "BKK", "DPS", "HKT", "KTM", "CMB", "MLE", "HND", "LHR", "CDG", "JFK"}
NO_DIRECT_FLIGHTS = {("DEL", "BLR")}

# (flight number, airline, depart HH:MM, arrive HH:MM, price in paise)
FLIGHTS: dict[tuple[str, str], list[tuple[str, str, str, str, int]]] = {
    ("DEL", "BOM"): [
        ("XT303", "Xtreme Air", "07:00", "09:10", 1_300_000),
        ("DG101", "Druk Airways", "09:00", "11:15", 1_200_000),
        ("AI404", "Air India", "10:30", "12:40", 1_250_000),
        ("SG202", "SpiceJet", "15:00", "17:20", 1_150_000),
        ("UK505", "Vistara", "18:00", "20:15", 1_390_000),
    ],
    ("DEL", "GOI"): [
        ("VK303", "Vistara Connect", "07:00", "09:20", 1_300_000),
        ("AI101", "Air India", "08:00", "10:20", 1_250_000),
        ("KI202", "Kingfisher Lite", "14:00", "16:25", 1_100_000),
        ("SG606", "SpiceJet", "19:00", "21:20", 1_050_000),
    ],
    ("BOM", "GOI"): [
        ("SG310", "SpiceJet", "08:30", "09:45", 450_000),
        ("AI320", "Air India", "16:00", "17:15", 520_000),
    ],
}

# (hotel id, name, rating, price per night in paise, area)
HOTELS: dict[str, list[tuple[str, str, int, int, str]]] = {
    "BOM": [
        ("Hotel OceanView", "Hotel OceanView", 3, 450_000, "Colaba"),
        ("Hotel Sunshine", "Hotel Sunshine", 4, 500_000, "Andheri East, near airport"),
        ("Grand Central Mumbai", "Grand Central Mumbai", 5, 650_000, "Lower Parel"),
    ],
    "GOI": [
        ("Hotel SunStay", "Hotel SunStay", 3, 600_000, "Calangute"),
        ("SeaView Resort", "SeaView Resort", 5, 900_000, "Candolim beachfront"),
        ("Palm Bay Inn", "Palm Bay Inn", 3, 450_000, "Panaji"),
    ],
    "BLR": [
        ("Indiranagar Comfort", "Indiranagar Comfort", 3, 420_000, "Indiranagar"),
        ("MG Road Grand", "MG Road Grand", 5, 780_000, "MG Road"),
    ],
}

# (activity id, title, price in paise, start HH:MM, duration minutes)
ACTIVITIES: dict[str, list[tuple[str, str, int, str, int]]] = {
    "BOM": [
        ("Mumbai City Tour", "Mumbai City Tour", 300_000, "10:00", 240),
        ("Elephanta Caves Ferry", "Elephanta Caves Ferry", 180_000, "09:00", 300),
        ("Bollywood Studio Tour", "Bollywood Studio Tour", 250_000, "14:00", 180),
    ],
    "GOI": [
        ("Beach Hopping Tour", "Beach Hopping Tour", 250_000, "09:30", 300),
        ("Dudhsagar Falls Day Trip", "Dudhsagar Falls Day Trip", 350_000, "07:00", 480),
        ("Sunset Cruise", "Sunset Cruise", 120_000, "17:30", 120),
    ],
    "BLR": [
        ("Bangalore Palace Tour", "Bangalore Palace Tour", 200_000, "10:00", 180),
    ],
}


# --------------------------------------------------------------------------- #
# Input parsing
# --------------------------------------------------------------------------- #

def parse_date(value: str | None, field: str) -> date:
    if not value or not str(value).strip():
        raise InvalidInput(f"{field} is required", field=field)
    raw = str(value).strip()
    lower = raw.lower()
    if lower == "today":
        return date.today()
    if lower == "tomorrow":
        return date.today() + timedelta(days=1)
    if len(raw) == 10 or (len(raw) > 10 and raw[10] in ("T", "t", " ")):
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            pass
    for fmt in (
        "%Y/%m/%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%m/%d/%Y",
        "%m-%d-%Y",
        "%d %B %Y",
        "%d %b %Y",
        "%B %d, %Y",
        "%b %d, %Y",
        "%B %d %Y",
        "%b %d %Y",
    ):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise InvalidInput(
        f"{field} must be an ISO date like 2026-05-01, got {value!r}", field=field
    )


def _lookup_city_fragment(fragment: str) -> str | None:
    if not fragment:
        return None
    if fragment.upper() in CODE_TO_CITY:
        return fragment.upper()
    if fragment in CITY_TO_CODE:
        return CITY_TO_CODE[fragment]
    cleaned = re.sub(r"\b(airport|international|intl|city)\b", "", fragment).strip(" ,-")
    if cleaned.upper() in CODE_TO_CITY:
        return cleaned.upper()
    if cleaned in CITY_TO_CODE:
        return CITY_TO_CODE[cleaned]
    return None


def city_code(value: str, field: str = "city") -> str:
    if not value or not str(value).strip():
        raise InvalidInput(f"{field} is required", field=field)
    raw = str(value).strip()
    text = raw.lower()
    if found := _lookup_city_fragment(text):
        return found
    # Handle "Mumbai (BOM)" or "BOM - Mumbai" or "New Delhi Airport"
    for pattern in (r"\(([A-Za-z]{3})\)", r"^([A-Za-z]{3})\s*[-:,/]\s*"):
        match = re.search(pattern, raw)
        if match and match.group(1).upper() in CODE_TO_CITY:
            return match.group(1).upper()
    # Handle "Delhi, India", "Mumbai, Maharashtra", "Bangalore, KA", "Dabolim Airport, Goa"
    if "," in text:
        head = text.split(",", 1)[0].strip()
        if found := _lookup_city_fragment(head):
            return found
    known_sample = "Delhi, Mumbai, Goa, Bengaluru, Jaipur, Udaipur, Jodhpur, Kochi, Hyderabad, Chennai, Kolkata, Varanasi, Dubai, Singapore, Bali, London"
    raise InvalidInput(
        f"unknown {field} {value!r}; try {known_sample} ({len(CODE_TO_CITY)} cities supported)",
        field=field,
        known_cities=sorted(CODE_TO_CITY.values()),
    )


def _seed_int(key: str) -> int:
    return int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big")


def _synthetic_flights(origin: str, dest: str) -> list[tuple[str, str, str, str, int]]:
    seed = _seed_int(f"flight:{origin}:{dest}")
    intl = origin in INTERNATIONAL_CODES or dest in INTERNATIONAL_CODES
    carriers = (
        [("6E", "IndiGo"), ("AI", "Air India"), ("EK", "Emirates"), ("SQ", "Singapore Air")]
        if intl
        else [("6E", "IndiGo"), ("AI", "Air India"), ("QP", "Akasa Air"), ("UK", "Vistara")]
    )
    slots = [
        ("07:15", 130 if not intl else 260),
        ("09:30", 125 if not intl else 255),
        ("14:15", 135 if not intl else 270),
        ("19:00", 140 if not intl else 265),
    ]
    base_rupees = 18500 if intl else 4600
    spread = 9000 if intl else 4500
    rows: list[tuple[str, str, str, str, int]] = []
    for idx, ((prefix, airline), (dep, base_dur)) in enumerate(zip(carriers, slots)):
        h_part = (_seed_int(f"{seed}:{idx}") % spread) // 100 * 100
        dur_min = base_dur + ((_seed_int(f"dur:{seed}:{idx}") % 4) * 10)
        dep_h, dep_m = (int(x) for x in dep.split(":"))
        arr_total = (dep_h * 60 + dep_m + dur_min) % (24 * 60)
        arr = f"{arr_total // 60:02d}:{arr_total % 60:02d}"
        num = f"{prefix}{100 + (_seed_int(f'num:{origin}:{dest}:{idx}') % 899)}"
        price_paise = (base_rupees + h_part) * 100
        rows.append((num, airline, dep, arr, price_paise))
    return rows


def _synthetic_hotels(code: str) -> list[tuple[str, str, int, int, str]]:
    city = CODE_TO_CITY.get(code, code)
    seed = _seed_int(f"hotel:{code}")
    intl = code in INTERNATIONAL_CODES
    tiers = [
        (f"{city} Comfort Inn", 3, (9500 if intl else 3600) + ((seed % 10) * 100), "City Center"),
        (f"{city} Heritage Residency", 4, (13500 if intl else 5200) + (((seed >> 4) % 12) * 100), "Central District"),
        (f"The Grand {city} Palace", 5, (21000 if intl else 8200) + (((seed >> 8) % 15) * 100), "Old Quarter"),
    ]
    return [(name, name, stars, rupees * 100, area) for name, stars, rupees, area in tiers]


def _synthetic_activities(code: str) -> list[tuple[str, str, int, str, int]]:
    city = CODE_TO_CITY.get(code, code)
    seed = _seed_int(f"act:{code}")
    intl = code in INTERNATIONAL_CODES
    mult = 2 if intl else 1
    return [
        (f"{city} Heritage & Old Town Walk", f"{city} Heritage & Old Town Walk", (1500 + (seed % 5) * 100) * 100 * mult, "09:30", 180),
        (f"{city} Food & Bazaar Trail", f"{city} Food & Bazaar Trail", (1800 + ((seed >> 3) % 6) * 100) * 100 * mult, "16:30", 180),
        (f"{city} Signature Day Excursion", f"{city} Signature Day Excursion", (2800 + ((seed >> 6) % 7) * 100) * 100 * mult, "08:30", 300),
    ]


def _iso(day: date, hhmm: str) -> str:
    hour, minute = (int(x) for x in hhmm.split(":"))
    return datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute).isoformat()


def _minutes(duration: int) -> str:
    return f"{duration // 60}h {duration % 60:02d}m"


# --------------------------------------------------------------------------- #
# Searches — each returns plain dicts with a quoted price attached
# --------------------------------------------------------------------------- #

def search_flights(origin: str, destination: str, depart_date: str) -> list[dict[str, Any]]:
    o = city_code(origin, "origin")
    d = city_code(destination, "destination")
    day = parse_date(depart_date, "depart_date")
    if o == d:
        raise InvalidInput("origin and destination must differ")
    if (o, d) in NO_DIRECT_FLIGHTS:
        raise NoResults(
            f"no flights from {CODE_TO_CITY.get(o, o)} to {CODE_TO_CITY.get(d, d)} in the simulator",
            hint="try Delhi to Mumbai, Delhi to Goa, or Jaipur to Mumbai",
        )
    templates = FLIGHTS.get((o, d)) or _synthetic_flights(o, d)
    results = []
    for number, airline, dep, arr, price in templates:
        depart_at = _iso(day, dep)
        arrive_at = _iso(day, arr)
        if arrive_at <= depart_at:
            arrive_at = (datetime.fromisoformat(arrive_at) + timedelta(days=1)).isoformat()
        duration = int(
            (datetime.fromisoformat(arrive_at) - datetime.fromisoformat(depart_at)).total_seconds() // 60
        )
        results.append(
            {
                "item_id": number,
                "kind": "flight",
                "airline": airline,
                "number": number,
                "origin": o,
                "destination": d,
                "depart_at": depart_at,
                "arrive_at": arrive_at,
                "duration_minutes": duration,
                "duration_label": _minutes(duration),
                "stops": 0,
                "price_paise": price,
                "price": format_inr_short(price),
                "provider": config.PROVIDER_MODE,
            }
        )
    return sorted(results, key=lambda item: item["depart_at"])


def search_hotels(city: str, checkin: str, checkout: str) -> list[dict[str, Any]]:
    code = city_code(city)
    start = parse_date(checkin, "checkin")
    end = parse_date(checkout, "checkout")
    nights = (end - start).days
    if nights <= 0:
        raise InvalidInput("checkout must be after checkin", checkin=str(start), checkout=str(end))
    templates = HOTELS.get(code) or _synthetic_hotels(code)
    results = []
    for hotel_id, name, rating, per_night, area in templates:
        total = per_night * nights
        results.append(
            {
                "item_id": hotel_id,
                "kind": "hotel",
                "name": name,
                "rating": rating,
                "area": area,
                "city": code,
                "start_at": _iso(start, "15:00"),
                "end_at": _iso(end, "11:00"),
                "checkin": str(start),
                "checkout": str(end),
                "nights": nights,
                "price_per_night_paise": per_night,
                "price_per_night": format_inr_short(per_night),
                "price_paise": total,
                "price": format_inr_short(total),
                "cancellation_fee_paise": config.PENALTY_FLAT_PAISE["hotel"],
                "provider": config.PROVIDER_MODE,
            }
        )
    return sorted(results, key=lambda item: item["price_paise"])


def search_activities(city: str, day_str: str) -> list[dict[str, Any]]:
    code = city_code(city)
    day = parse_date(day_str, "date")
    templates = ACTIVITIES.get(code) or _synthetic_activities(code)
    results = []
    for activity_id, title, price, start_hhmm, duration in templates:
        start_at = _iso(day, start_hhmm)
        end_at = (datetime.fromisoformat(start_at) + timedelta(minutes=duration)).isoformat()
        results.append(
            {
                "item_id": activity_id,
                "kind": "activity",
                "name": title,
                "city": code,
                "start_at": start_at,
                "end_at": end_at,
                "duration_minutes": duration,
                "price_paise": price,
                "price": format_inr_short(price),
                "provider": config.PROVIDER_MODE,
            }
        )
    return sorted(results, key=lambda item: item["price_paise"])


def item_exists(kind: str, item_id: str) -> bool:
    if kind == "flight":
        if any(item_id == row[0] for rows in FLIGHTS.values() for row in rows):
            return True
        return bool(re.fullmatch(r"(6E|AI|QP|UK|EK|SQ)\d{3}", item_id or ""))
    if kind == "hotel":
        if any(item_id == row[0] for rows in HOTELS.values() for row in rows):
            return True
        return any(item_id == row[0] for code in CODE_TO_CITY for row in _synthetic_hotels(code))
    if any(item_id == row[0] for rows in ACTIVITIES.values() for row in rows):
        return True
    return any(item_id == row[0] for code in CODE_TO_CITY for row in _synthetic_activities(code))


# --------------------------------------------------------------------------- #
# Quotes
# --------------------------------------------------------------------------- #

def issue_quote(conn: sqlite3.Connection, trip_id: str, item: dict[str, Any]) -> dict[str, Any]:
    quote_id = db.new_id("qte")
    expires_at = db.expires_after(config.QUOTE_TTL_SECONDS)
    conn.execute(
        "INSERT INTO quotes(id, trip_id, kind, item_id, price_paise, payload, expires_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (
            quote_id,
            trip_id,
            item["kind"],
            item["item_id"],
            int(item["price_paise"]),
            json.dumps(item),
            expires_at,
        ),
    )
    return {
        "quote_id": quote_id,
        "price_paise": int(item["price_paise"]),
        "price": format_inr_short(int(item["price_paise"])),
        "expires_at": expires_at,
    }


def resolve_quote(
    conn: sqlite3.Connection,
    trip_id: str,
    quote_id: str,
    expected_kind: str,
    *,
    consume: bool = True,
) -> dict[str, Any]:
    """Validate a quote and return the locked item payload.

    Quotes are reusable until they expire (a judge may re-pick the same option),
    but the price never changes within a quote, which is what prevents drift.
    """
    row = conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
    if row is None:
        hint = (
            "pass a quote_id (starts with 'qte_') from a trip-scoped search, not a booking_id"
            if str(quote_id).startswith("bkg_")
            else "call search_flights/search_hotels/search_activities(trip_id=...) first and pass its 'quote_id' (starts with 'qte_')"
        )
        raise NotFound(f"unknown quote {quote_id}", quote_id=quote_id, hint=hint)
    if row["trip_id"] != trip_id:
        raise InvalidInput("that quote belongs to a different trip", quote_id=quote_id)
    if row["kind"] != expected_kind:
        raise InvalidInput(
            f"that quote is for a {row['kind']}, not a {expected_kind}", quote_id=quote_id
        )
    if db.is_expired(row["expires_at"]):
        raise QuoteExpired(
            "that price has expired; search again to get a fresh quote",
            quote_id=quote_id,
            expired_at=row["expires_at"],
        )
    if consume and row["consumed_at"] is None:
        conn.execute("UPDATE quotes SET consumed_at = ? WHERE id = ?", (db.utcnow(), quote_id))
    item = json.loads(row["payload"])
    if int(item["price_paise"]) != int(row["price_paise"]):
        raise QuoteExpired("quote payload price mismatch", quote_id=quote_id)
    return item


def attach_quotes(conn: sqlite3.Connection, trip_id: str, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for item in results:
        item.update(issue_quote(conn, trip_id, item))
    return results
