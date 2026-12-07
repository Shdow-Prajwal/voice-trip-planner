"""A conversational trip planner that decides from tool results.

This is deliberately rule-based rather than an LLM: every decision is traceable
to a tool result, the finale is reproducible, and there is no way for the model to
invent a price. The same class works over HTTP MCP or in-process.

The policy:
- plan     -> create_trip, then search and read out real options
- choose   -> hold, ask for approval with the server's own sentence, confirm on yes
- change   -> search again, pick by the traveler's stated constraint, swap via saga
- cancel   -> find the booking, ask for approval, cancel
- budget   -> read the ledger only, no side effects
- receipt  -> read the ledger, sign the certificate, export it
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from app.inventory import CITY_TO_CODE, CODE_TO_CITY

from .api import AgentToolError

CITIES = {alias: CODE_TO_CITY[code] for alias, code in CITY_TO_CODE.items()}
MONTHS = {
    name: index
    for index, name in enumerate(
        [
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ],
        start=1,
    )
}
UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
YES = {"yes", "yeah", "yep", "sure", "confirm", "confirmed", "do it", "go ahead", "book it"}
NO = {"no", "nope", "cancel that", "don't", "do not", "stop", "not now"}


def _words_to_number(tokens: list[str]) -> int:
    total = 0
    current = 0
    for raw in tokens:
        token = raw.strip(",.").lower()
        if token in UNITS:
            current += UNITS[token]
        elif token in TENS:
            current += TENS[token]
        elif token == "hundred":
            current = (current or 1) * 100
        elif token in ("thousand", "k"):
            total += (current or 1) * 1000
            current = 0
        elif token in ("lakh", "lakhs"):
            total += (current or 1) * 100_000
            current = 0
        elif token.isdigit():
            current += int(token)
    return total + current


_DATE_OR_NIGHT_NOISE = re.compile(
    r"\b\d{4}-\d{1,2}-\d{1,2}\b"
    r"|\b\d{1,4}[/-]\d{1,2}[/-]\d{1,4}\b"
    r"|\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s*(?:-|\s)?nights?\b"
    r"|\b(?:" + "|".join(MONTHS) + r")\s+\d{1,2}(?:,?\s*\d{4})?\b"
)

_PIN_STOPWORDS = YES | NO | {
    "ahead", "book", "booking", "cancel", "change", "confirm", "flight", "hotel",
    "itinerary", "option", "please", "stop", "sure", "switch", "swap", "thanks",
    "thank", "that", "this", "tour", "trip", "voice", "pin", "code", "mine",
}


def _extract_pin(utterance: str, *, allow_bare_alnum: bool = False) -> str | None:
    ctx = re.search(
        r"\b(?:pin|code)\b(?:\s+(?:is|to|as))?\s*[:=]?\s*([A-Za-z0-9]{4,8})\b",
        utterance,
        flags=re.IGNORECASE,
    )
    if ctx and ctx.group(1).lower() not in _PIN_STOPWORDS:
        return ctx.group(1)
    digits = re.search(r"\b(\d{4,8})\b", utterance)
    if digits:
        return digits.group(1)
    if not allow_bare_alnum:
        return None
    mixed = re.search(
        r"\b(?=[A-Za-z0-9]{4,8}\b)(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{4,8}\b",
        utterance,
    )
    if mixed:
        return mixed.group(0)
    stripped = re.sub(
        r"^(?:yes|yeah|yep|ok|okay|sure)[,\s]+", "", utterance.strip(), flags=re.IGNORECASE
    ).strip(" .,!?")
    if re.fullmatch(r"[A-Za-z0-9]{4,8}", stripped) and stripped.lower() not in _PIN_STOPWORDS:
        return stripped
    return None


def parse_budget(text: str) -> int | None:
    lower = text.lower()
    # Speech recognisers and humans both write "40 000" with a space. Treat the
    # space as a thousands separator, or the regex stops at "40" and the trip
    # is created with a ₹40 budget.
    lower = re.sub(r"(?<=\d)[\s\u00a0]+(?=\d{3}\b)", "", lower)
    scrubbed = _DATE_OR_NIGHT_NOISE.sub(" ", lower)

    explicit = re.search(
        r"(?:₹|\u20b9|rs\.?|inr|budget(?:\s*(?:is|of|:))?|under|for)\s*([1-9][\d,]*)(?:\s*(k|thousand|lakh|lakhs))?\b",
        scrubbed,
    )
    if explicit:
        prefix = explicit.group(0)
        value = int(explicit.group(1).replace(",", ""))
        unit = explicit.group(2)
        if unit in ("k", "thousand"):
            return value * 1000
        if unit in ("lakh", "lakhs"):
            return value * 100_000
        if value >= 1000 or any(tag in prefix for tag in ("budget", "₹", "\u20b9", "rs", "inr")):
            return value

    suffixed = re.search(
        r"\b([1-9][\d,]*)\s*(?:₹|\u20b9|rs\.?|inr|rupees?|k|thousand|lakh|lakhs)\b",
        scrubbed,
    )
    if suffixed:
        value = int(suffixed.group(1).replace(",", ""))
        tail_unit = suffixed.group(0).split()[-1]
        if tail_unit in ("k", "thousand") or suffixed.group(0).endswith("k"):
            return value * 1000
        if tail_unit in ("lakh", "lakhs"):
            return value * 100_000
        return value

    large = re.search(r"\b([1-9][\d,]{3,})\b", scrubbed)
    if large:
        value = int(large.group(1).replace(",", ""))
        if value >= 1000:
            return value

    if any(cue in scrubbed for cue in ("budget", "rupee", "thousand", "lakh")):
        tail = scrubbed.split("budget", 1)[1] if "budget" in scrubbed else scrubbed
        value = _words_to_number(tail.split()[:8])
        return value or None
    return None


def parse_nights(text: str) -> int | None:
    match = re.search(
        r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s*(?:-|\s)?night", text
    )
    if not match:
        return None
    token = match.group(1)
    return int(token) if token.isdigit() else UNITS.get(token)


def parse_start(text: str, today: date) -> date:
    months = "|".join(MONTHS)
    lower = text.lower()
    # "December 15" and "15th of December" are the same date to a traveller.
    match = re.search(rf"({months})\s+(\d{{1,2}})", lower)
    if match:
        month = MONTHS[match.group(1)]
        day = int(match.group(2))
    else:
        day_first = re.search(rf"(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({months})", lower)
        if not day_first:
            return today + timedelta(days=30)
        day = int(day_first.group(1))
        month = MONTHS[day_first.group(2)]
    try:
        candidate = date(today.year, month, day)
    except ValueError:
        if month == 2 and day == 29:
            for offset in range(1, 5):
                try:
                    return date(today.year + offset, 2, 29)
                except ValueError:
                    continue
        return today + timedelta(days=30)
    if candidate >= today:
        return candidate
    for offset in range(1, 5):
        try:
            return date(today.year + offset, month, day)
        except ValueError:
            continue
    return today + timedelta(days=30)


def parse_hour(text: str) -> int | None:
    match = re.search(r"(\d{1,2})\s*(?::\d{2})?\s*(am|pm|a\.m\.|p\.m\.)", text)
    if match:
        hour = int(match.group(1)) % 12
        return hour + (12 if match.group(2).startswith("p") else 0)
    match = re.search(r"\b(" + "|".join(UNITS) + r")\s*(am|pm)", text)
    if match:
        hour = UNITS[match.group(1)] % 12
        return hour + (12 if match.group(2).startswith("p") else 0)
    return None


def _cities(text: str) -> list[str]:
    """Cities in the order they were spoken, so "A to B" keeps its direction."""
    hits: list[tuple[int, int, str]] = []
    for word, city in CITIES.items():
        match = re.search(rf"\b{re.escape(word)}\b", text)
        if match:
            # Longer aliases first at the same position ("new delhi" over "delhi").
            hits.append((match.start(), -len(word), city))
    hits.sort()
    ordered: list[str] = []
    for _, _, city in hits:
        if city not in ordered:
            ordered.append(city)
    return ordered


def _match_title(options: list[dict[str, Any]], text: str) -> dict[str, Any] | None:
    best: tuple[int, dict[str, Any]] | None = None
    for option in options:
        title = str(option.get("name") or option.get("title") or "").lower()
        words = [word for word in re.split(r"\W+", title) if len(word) >= 4]
        hits = sum(1 for word in words if word in text)
        if hits and (best is None or hits > best[0]):
            best = (hits, option)
    return best[1] if best else None


def _hour_of(stamp: str | None) -> int | None:
    if not stamp or len(stamp) < 13:
        return None
    try:
        return int(stamp[11:13])
    except ValueError:
        return None


class Brain:
    def __init__(self, api: Any, *, today: date | None = None) -> None:
        self.api = api
        self.today = today or date.today()
        self.user = getattr(api, "user", "traveler")
        self.trip_id: str | None = None
        self.flights: dict[str, Any] | None = None
        self.hotels: dict[str, Any] | None = None
        self.activities: dict[str, Any] | None = None
        self.pending: dict[str, Any] | None = None
        self.pending_pin: str | None = None
        self.last_refusal: str | None = None

    # ------------------------------------------------------------------ #
    # Conversation entry point
    # ------------------------------------------------------------------ #
    def turn(self, utterance: str) -> str:
        text = utterance.strip().lower()
        if not text:
            return "I'm listening."

        # Refusal is checked first: "no, do not book it" also contains "book it".
        if self.pending and self._is_no(text):
            self.pending = None
            return "Understood, I have not booked it. Nothing was charged."
        if self.pending:
            pin_val = _extract_pin(utterance, allow_bare_alnum=bool(self.pending.get("requires_pin")))
            if self._is_yes(text) or (self.pending.get("requires_pin") and pin_val):
                return self._execute_pending(voice_pin=pin_val)
            # A new instruction replaces the pending confirmation.
            self.pending = None

        if re.search(r"\bpin\b", text):
            return self._set_pin(utterance)

        if self.trip_id is None:
            if "plan" in text or "trip" in text or "holiday" in text:
                return self._plan(utterance)
            return "Tell me the trip you want: where from, where to, the dates, and your budget."

        if any(word in text for word in ("disrupt", "delay", "delayed")):
            return self._disrupt(text)
        if "cancel" in text:
            return self._cancel(text)
        if any(word in text for word in ("change", "swap", "switch", "instead")):
            return self._change(text)
        # Signing is an explicit ask, not a side effect of asking for a number.
        if any(word in text for word in ("receipt", "sign", "certificate")):
            return self._receipt()
        if "budget" in text or "spent" in text or "reconcil" in text:
            return self._summary()
        if "itinerary" in text or "what do i have" in text:
            try:
                itinerary = self.api.call("get_itinerary", trip_id=self.trip_id)
                return itinerary["spoken"]
            except AgentToolError as exc:
                return f"I could not read your itinerary: {exc.message}"
        if "hotel" in text:
            return self._book_hotel(text)
        if "flight" in text or "option" in text:
            return self._book_flight(text)
        if any(word in text for word in ("add", "tour", "activity")):
            return self._book_activity(text)
        return (
            "I can search flights or hotels, book an activity, change a booking, "
            "cancel one, or read your budget and certificate."
        )

    def _search(self, name: str, **arguments: Any) -> dict[str, Any] | None:
        """Run a search tool. A refusal is spoken, never raised at the caller.

        The simulator knows city names it has no inventory for, and a real provider
        can time out. Neither should end the conversation with a stack trace, so a
        failed search returns None and `last_refusal` says what to tell the traveler.
        """
        try:
            return self.api.call(name, **arguments)
        except AgentToolError as exc:
            self.last_refusal = exc.message + (f" {exc.hint}" if exc.hint else "")
            return None

    # ------------------------------------------------------------------ #
    # Planned actions
    # ------------------------------------------------------------------ #
    def _plan(self, utterance: str) -> str:
        text = utterance.lower()
        places = _cities(text)
        if len(places) < 2:
            return (
                "Where from, and where to? For example: Delhi to Mumbai, May 1, "
                "three nights, forty thousand rupees."
            )
        budget = parse_budget(text)
        if not budget:
            return "What is your total budget in rupees?"
        nights = parse_nights(text) or 3
        start = parse_start(text, self.today)
        end = start + timedelta(days=nights)
        try:
            prefs: dict[str, Any] = {"flight_preference": "morning"}
            if self.pending_pin:
                prefs["voice_pin"] = self.pending_pin
                self.pending_pin = None
            trip = self.api.call(
                "create_trip",
                user_id=self.user,
                origin=places[0],
                destination=places[1],
                start_date=str(start),
                end_date=str(end),
                budget_rupees=budget,
                preferences=prefs,
            )
        except AgentToolError as exc:
            return f"I could not set that up: {exc.message}"
        self.trip_id = trip["trip_id"]
        return trip["spoken"] + " " + self._present_flights()

    def _present_flights(self) -> str:
        found = self._search("search_flights", trip_id=self.trip_id)
        if found is None:
            return f"I could not search flights: {self.last_refusal}"
        self.flights = found
        ranked = self.flights["ranked"]
        if not ranked:
            return "There are no flights in the simulator for that route."
        top = ranked[:2]
        lines = [
            f"Option {index + 1}: {self._flight_label(item)} at {item['price']}."
            for index, item in enumerate(top)
        ]
        return " ".join(lines) + " " + self.flights["spoken"]

    def _flight_label(self, item: dict[str, Any]) -> str:
        return f"{item.get('airline', 'Flight')} {item['item_id']}, departing {str(item.get('depart_at'))[11:16]}"

    def _book_flight(self, text: str) -> str:
        if self.flights is None:
            found = self._search("search_flights", trip_id=self.trip_id)
            if found is None:
                return f"I could not search flights: {self.last_refusal}"
            self.flights = found
        ranked = self.flights["ranked"]
        if not ranked:
            return "There are no flights in the simulator for that route."
        option = None
        index = re.search(r"option\s*(\d+)", text)
        if index:
            position = int(index.group(1)) - 1
            if 0 <= position < len(ranked):
                option = ranked[position]
        hour = parse_hour(text)
        if option is None and hour is not None:
            option = min(ranked, key=lambda item: abs((_hour_of(item.get("depart_at")) or 0) - hour))
        if option is None and "morning" in text:
            option = min(ranked, key=lambda item: item["depart_at"])
        if option is None:
            option = self.flights.get("recommended") or ranked[0]
        try:
            held = self.api.call("hold_flight", trip_id=self.trip_id, quote_id=option["quote_id"])
        except AgentToolError as exc:
            return f"I could not hold that flight: {exc.message}"
        return self._ask_approval("confirm_flight", held["booking_id"], held["spoken"])

    def _present_hotels(self) -> str:
        found = self._search("search_hotels", trip_id=self.trip_id)
        if found is None:
            return f"I could not search hotels: {self.last_refusal}"
        self.hotels = found
        ranked = self.hotels["ranked"]
        if not ranked:
            return "There are no hotels in the simulator for those dates."
        lines = [
            f"Option {index + 1}: {item['name']}, {item['nights']} nights at {item['price']}."
            for index, item in enumerate(ranked[:2])
        ]
        return " ".join(lines) + f" You have {self.hotels['unallocated_budget']} unallocated."

    def _book_hotel(self, text: str) -> str:
        if self.hotels is None:
            found = self._search("search_hotels", trip_id=self.trip_id)
            if found is None:
                return f"I could not search hotels: {self.last_refusal}"
            self.hotels = found
        option = _match_title(self.hotels["ranked"], text)
        if option is None:
            index = re.search(r"option\s*(\d+)", text)
            if index and 0 <= int(index.group(1)) - 1 < len(self.hotels["ranked"]):
                option = self.hotels["ranked"][int(index.group(1)) - 1]
        if option is None:
            return "Which hotel? " + self._present_hotels()
        try:
            held = self.api.call("hold_hotel", trip_id=self.trip_id, quote_id=option["quote_id"])
        except AgentToolError as exc:
            return f"I could not hold that hotel: {exc.message}"
        return self._ask_approval("confirm_hotel", held["booking_id"], held["spoken"])

    def _book_activity(self, text: str) -> str:
        if self.activities is None:
            found = self._search("search_activities", trip_id=self.trip_id)
            if found is None:
                return f"I could not search activities: {self.last_refusal}"
            self.activities = found
        option = _match_title(self.activities["ranked"], text)
        if option is None:
            return "Which activity? " + self.activities["spoken"]
        return self._ask_approval("book_activity", option["quote_id"], "")

    def _change(self, text: str) -> str:
        if "hotel" in text:
            return self._change_hotel(text)
        if "flight" in text:
            return self._change_flight(text)
        return "Was that the flight or the hotel?"

    def _active(self, kind: str) -> dict[str, Any] | None:
        try:
            itinerary = self.api.call("get_itinerary", trip_id=self.trip_id)
        except AgentToolError as exc:
            self.last_refusal = exc.message
            return None
        for booking in itinerary["bookings"]:
            if booking["kind"] == kind and booking["status"] in ("held", "confirmed"):
                return booking
        return None

    def _change_flight(self, text: str) -> str:
        current = self._active("flight")
        found = self._search("search_flights", trip_id=self.trip_id)
        if found is None:
            return f"I could not search flights: {self.last_refusal}"
        self.flights = found
        candidates = [
            item for item in found["ranked"] if item["item_id"] != (current or {}).get("item_id")
        ]
        if not candidates:
            return "There is no other flight in the simulator for that day."
        hour = parse_hour(text)
        if hour is not None:
            option = min(
                candidates,
                key=lambda item: abs((_hour_of(item.get("depart_at")) or 0) - hour),
            )
        elif "earlier" in text or "morning" in text:
            option = min(candidates, key=lambda item: item["depart_at"])
        elif "cheaper" in text:
            option = min(candidates, key=lambda item: item["price_paise"])
        else:
            option = candidates[0]
        return self._ask_approval(
            "change_flight", option["quote_id"], f"{self._flight_label(option)} at {option['price']}."
        )

    def _change_hotel(self, text: str) -> str:
        current = self._active("hotel")
        found = self._search("search_hotels", trip_id=self.trip_id)
        if found is None:
            return f"I could not search hotels: {self.last_refusal}"
        self.hotels = found
        candidates = [
            item for item in found["ranked"] if item["item_id"] != (current or {}).get("item_id")
        ]
        if not candidates:
            return "There is no other hotel in the simulator for those dates."
        option = _match_title(candidates, text)
        if option is None and "cheaper" in text:
            option = min(candidates, key=lambda item: item["price_paise"])
        if option is None:
            option = candidates[0]
        return self._ask_approval(
            "change_hotel", option["quote_id"], f"{option['name']} at {option['price']}."
        )

    def _cancel(self, text: str) -> str:
        kind = "activity" if any(word in text for word in ("tour", "activity")) else (
            "hotel" if "hotel" in text else ("flight" if "flight" in text else None)
        )
        try:
            itinerary = self.api.call("get_itinerary", trip_id=self.trip_id)
        except AgentToolError as exc:
            return f"I could not check your bookings: {exc.message}"
        active = [b for b in itinerary["bookings"] if b["status"] in ("held", "confirmed")]
        if not active:
            return "There is nothing active to cancel."
        booking = _match_title(active, text)
        if booking is None:
            booking = next((b for b in active if b["kind"] == kind), None) if kind else None
        if booking is None:
            titles = "; ".join(f"{b['title']} ({b['kind']})" for b in active)
            return f"Which one? You have {titles}."
        return self._ask_approval(
            f"cancel_{booking['kind']}", booking["booking_id"], f"Cancelling {booking['title']}."
        )

    def _set_pin(self, text: str) -> str:
        pin = _extract_pin(text, allow_bare_alnum=False)
        if not pin:
            return "Say a 4 to 8 character PIN, for example: set my voice PIN to 4821."
        if self.trip_id is None:
            self.pending_pin = pin
            return f"Got it. I will protect your trip with voice PIN {pin} once created."
        try:
            res = self.api.call("set_voice_pin", trip_id=self.trip_id, voice_pin=pin)
            return res["spoken"]
        except AgentToolError as exc:
            return f"I could not set the PIN: {exc.message}"

    def _disrupt(self, text: str) -> str:
        kind = "hotel" if "hotel" in text else "flight"
        cancelled = "cancel" in text
        try:
            report = self.api.call(
                "simulate_disruption",
                trip_id=self.trip_id,
                kind=kind,
                delay_minutes=240,
                cancelled=cancelled,
                reason="Weather disruption",
            )
        except AgentToolError as exc:
            return f"I could not check disruptions: {exc.message}"
        rec = report.get("recommended_replacement")
        if not rec:
            return report["spoken"]
        ctx = report["spoken"].replace(" Shall I ask approval to switch?", "")
        return self._ask_approval(f"change_{kind}", rec["quote_id"], ctx)

    # ------------------------------------------------------------------ #
    # Approval and summary
    # ------------------------------------------------------------------ #
    def _ask_approval(self, action: str, target_id: str, context: str) -> str:
        try:
            approval = self.api.call(
                "request_approval", trip_id=self.trip_id, action=action, target_id=target_id
            )
        except AgentToolError as exc:
            return f"I could not prepare that: {exc.message}"
        self.pending = {
            "action": action,
            "target": target_id,
            "token": approval["approval_token"],
            "context": context,
            "requires_pin": bool(approval.get("requires_pin")),
        }
        prefix = f"{context} " if context else ""
        return f"{prefix}{approval['phrase']}"

    def _execute_pending(self, *, voice_pin: str | None = None) -> str:
        pending = self.pending or {}
        if pending.get("requires_pin") and not voice_pin:
            return "Please say your voice PIN along with yes to confirm."
        action = pending["action"]
        target = pending["target"]
        arguments: dict[str, Any] = {"trip_id": self.trip_id, "approval_token": pending["token"]}
        if voice_pin:
            arguments["voice_pin"] = voice_pin
        if action.startswith("confirm_") or action.startswith("cancel_"):
            arguments["booking_id"] = target
        else:
            arguments["quote_id"] = target
        try:
            result = self.api.call(action, **arguments)
        except AgentToolError as exc:
            # Server preserves the unconsumed token on wrong-PIN refusals; keep pending intact for retry.
            if not (exc.code == "NotApproved" and exc.details.get("requires_pin")):
                self.pending = None
            return f"I could not do that: {exc.message}"
        self.pending = None
        spoken = result.get("spoken") or "Done."
        if action == "confirm_flight":
            return spoken + " " + self._present_hotels()
        if action == "confirm_hotel":
            return spoken + " " + self._present_activity_hint()
        return spoken

    def _present_activity_hint(self) -> str:
        if self.activities is None:
            found = self._search("search_activities", trip_id=self.trip_id)
            if found is None:
                return ""
            self.activities = found
        ranked = self.activities["ranked"]
        if not ranked:
            return ""
        cheapest = ranked[0]
        return f"Want an activity? {cheapest['name']} is {cheapest['price']}."

    def _summary(self) -> str:
        """Answer a budget question. Read-only: signing is a separate, explicit ask."""
        try:
            return self.api.call("get_budget", trip_id=self.trip_id)["spoken"]
        except AgentToolError as exc:
            return f"I could not read your budget: {exc.message}"

    def _receipt(self) -> str:
        try:
            budget = self.api.call("get_budget", trip_id=self.trip_id)
            cert = self.api.call("issue_certificate", trip_id=self.trip_id)
            exported = self.api.call("export_certificate", trip_id=self.trip_id)
            return f"{budget['spoken']} {cert['spoken']} {exported['spoken']}"
        except AgentToolError as exc:
            return f"I could not prepare your receipt: {exc.message}"

    # ------------------------------------------------------------------ #
    @staticmethod
    def _is_yes(text: str) -> bool:
        return any(re.search(rf"\b{re.escape(word)}\b", text) for word in YES)

    @staticmethod
    def _is_no(text: str) -> bool:
        return any(re.search(rf"\b{re.escape(word)}\b", text) for word in NO)
