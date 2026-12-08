"""Adversarial "Break My System" Chaos Demo for the hackathon finals.

Demonstrates every invariant under deliberate attack, while feeding the live
Judge Audit X-Ray dashboard if pointed at a running server (`--url`):

  1. Skipping spoken approval (`NotApproved`, ₹0 moved)
  2. Exceeding budget (`OverBudget` with exact rupee shortfall, ₹0 moved)
  3. Unaffordable saga swap (`OverBudget` BEFORE cancelling old flight)
  4. Concurrent capacity race for the last seat (`NotAvailable` for loser)
  5. RSA-2048 certificate signing + live ₹1 tamper rejection

Usage:
    .venv/Scripts/python.exe demo/chaos_demo.py
    .venv/Scripts/python.exe demo/chaos_demo.py --url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.api import AgentToolError, HttpApi, InProcessApi  # noqa: E402
from agent.voice import configure_console  # noqa: E402
from app import config, db  # noqa: E402


def run_chaos(api: HttpApi | InProcessApi) -> bool:
    user = getattr(api, "user", "traveler")
    passed: list[tuple[str, bool]] = []

    print("=== 1. Setup: ₹20,000 trip (DEL -> BOM) ===", flush=True)
    trip = api.call(
        "create_trip",
        user_id=user,
        origin="Delhi",
        destination="Mumbai",
        start_date="2027-06-01",
        end_date="2027-06-04",
        budget_rupees="20000",
        preferences={"flight_preference": "morning"},
    )
    trip_id = trip["trip_id"]
    print(f"  Created {trip_id}: {trip['spoken']}", flush=True)

    flights = api.call("search_flights", trip_id=trip_id)
    dg101 = next(f for f in flights["ranked"] if f["item_id"] == "DG101")
    held = api.call("hold_flight", trip_id=trip_id, quote_id=dg101["quote_id"])
    print(f"  Held DG101 for {held['price']}.", flush=True)

    print("\n=== 2. Attack A: Confirm flight WITHOUT spoken approval ===", flush=True)
    try:
        api.call("confirm_flight", trip_id=trip_id, booking_id=held["booking_id"])
        passed.append(("block unapproved confirm", False))
    except AgentToolError as exc:
        print(f"  BLOCKED [{exc.code}]: {exc.message}", flush=True)
        passed.append(("block unapproved confirm", exc.code == "NotApproved"))

    # Confirm legitimately with approval token.
    apr = api.call(
        "request_approval", trip_id=trip_id, action="confirm_flight", target_id=held["booking_id"]
    )
    api.call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=apr["approval_token"],
    )
    print("  Approved & confirmed DG101 (₹12,000). Remaining: ₹8,000.", flush=True)

    print("\n=== 3. Attack B: Hold ₹15,000 hotel with ₹8,000 left ===", flush=True)
    hotels = api.call("search_hotels", trip_id=trip_id)
    sunshine = next(h for h in hotels["ranked"] if h["item_id"] == "Hotel Sunshine")
    try:
        api.call("hold_hotel", trip_id=trip_id, quote_id=sunshine["quote_id"])
        passed.append(("block over-budget hotel", False))
    except AgentToolError as exc:
        print(f"  BLOCKED [{exc.code}]: {exc.message}", flush=True)
        passed.append(("block over-budget hotel", exc.code == "OverBudget"))

    print("\n=== 4. Attack C: Saga swap to flight beyond total ₹20,000 ceiling ===", flush=True)
    # Create a smaller ₹13,000 trip for XT303/UK505 ceiling test? Or test UK505?
    # On ₹20,000 trip, UK505 is ₹13,900 which fits. So test a ₹13,000 mini-trip!
    mini = api.call(
        "create_trip",
        user_id=user,
        origin="Delhi",
        destination="Mumbai",
        start_date="2027-07-01",
        end_date="2027-07-04",
        budget_rupees="13000",
    )
    mini_id = mini["trip_id"]
    f2 = api.call("search_flights", trip_id=mini_id)
    sg202 = next(f for f in f2["ranked"] if f["item_id"] == "SG202")
    uk505 = next(f for f in f2["ranked"] if f["item_id"] == "UK505")
    h2 = api.call("hold_flight", trip_id=mini_id, quote_id=sg202["quote_id"])
    a2 = api.call("request_approval", trip_id=mini_id, action="confirm_flight", target_id=h2["booking_id"])
    api.call("confirm_flight", trip_id=mini_id, booking_id=h2["booking_id"], approval_token=a2["approval_token"])
    try:
        a_swap = api.call("request_approval", trip_id=mini_id, action="change_flight", target_id=uk505["quote_id"])
        api.call(
            "change_flight",
            trip_id=mini_id,
            quote_id=uk505["quote_id"],
            approval_token=a_swap["approval_token"],
        )
        passed.append(("block unaffordable saga", False))
    except AgentToolError as exc:
        print(f"  BLOCKED [{exc.code}]: {exc.message}", flush=True)
        still_there = api.call("get_itinerary", trip_id=mini_id)
        kept = any(b["item_id"] == "SG202" and b["status"] == "confirmed" for b in still_there["bookings"])
        print(f"  Original SG202 still confirmed: {kept}", flush=True)
        passed.append(("block unaffordable saga", exc.code == "OverBudget" and kept))

    print("\n=== 5. Attack D: Two travelers race for remaining seats ===", flush=True)
    # Probe live capacity_remaining (4 in standard mode, 50 in TRIP_PUBLIC_MCP=1) and race slots + 1 threads.
    base_race_day = date(2027, 8, 15)
    race_date = base_race_day.isoformat()
    slots = 4
    for offset in range(30):
        candidate = (base_race_day + timedelta(days=offset)).isoformat()
        acts = api.call("search_activities", city="Goa", date=candidate)["ranked"]
        sunset = next(a for a in acts if a["item_id"] == "Sunset Cruise")
        rem = int(sunset.get("capacity_remaining", 0))
        if rem > 0:
            race_date = candidate
            slots = rem
            break
    race_end = (date.fromisoformat(race_date) + timedelta(days=3)).isoformat()

    def _make_worker_api() -> HttpApi | InProcessApi:
        if isinstance(api, HttpApi):
            auth_hdr = api.headers.get("Authorization", "")
            token = auth_hdr.split(" ", 1)[1] if " " in auth_hdr else "dev-token"
            return HttpApi(base_url=api.endpoint.removesuffix("/mcp"), token=token, user=user)
        return InProcessApi(user=user)

    def _prep_racer(idx: int) -> tuple[str, str, str]:
        w_api = _make_worker_api() if (idx >= 0 and slots > 4) else api
        tid = w_api.call(
            "create_trip",
            user_id=user,
            origin="Delhi",
            destination="Goa",
            start_date=race_date,
            end_date=race_end,
            budget_rupees="25000",
        )["trip_id"]
        qid = next(
            a
            for a in w_api.call("search_activities", trip_id=tid, date=race_date)["ranked"]
            if a["item_id"] == "Sunset Cruise"
        )["quote_id"]
        tok = w_api.call("request_approval", trip_id=tid, action="book_activity", target_id=qid)["approval_token"]
        return tid, qid, tok

    if slots > 60:
        # Trim very large custom capacities down to 10 remaining slots before racing.
        for _ in range(slots - 10):
            tid, qid, tok = _prep_racer(-1)
            api.call("book_activity", trip_id=tid, quote_id=qid, approval_token=tok)
        slots = 10

    n_threads = slots + 1
    if n_threads > 5:
        with ThreadPoolExecutor(max_workers=min(n_threads, 10)) as setup_pool:
            racers = list(setup_pool.map(_prep_racer, range(n_threads)))
    else:
        racers = [_prep_racer(i) for i in range(n_threads)]

    def _race(idx: int) -> str:
        tid, qid, tok = racers[idx]
        worker_api = _make_worker_api()
        try:
            worker_api.call(
                "book_activity",
                trip_id=tid,
                quote_id=qid,
                approval_token=tok,
            )
            return "OK"
        except AgentToolError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=n_threads) as pool:
        outcomes = list(pool.map(_race, range(n_threads)))
    ok_count = outcomes.count("OK")
    blocked_count = outcomes.count("NotAvailable")
    preview = outcomes if len(outcomes) <= 8 else outcomes[:8] + ["..."]
    print(
        f"  {n_threads} threads raced for {slots} slots -> {ok_count} booked, {blocked_count} cleanly rejected ({preview})",
        flush=True,
    )
    passed.append(("capacity race atomic", ok_count <= slots and ok_count + blocked_count == n_threads and blocked_count >= 1))

    print("\n=== 6. Attack E: Tamper ₹1 in RSA-2048 Certificate ===", flush=True)
    cert = api.call("issue_certificate", trip_id=trip_id)
    good = api.call(
        "verify_certificate",
        payload=cert["payload"],
        signature_b64=cert["signature_b64"],
        public_key_pem=cert["public_key_pem"],
    )
    tampered = json.loads(json.dumps(cert["payload"]))
    tampered["money"]["remaining_budget_paise"] += 100
    bad = api.call(
        "verify_certificate",
        payload=tampered,
        signature_b64=cert["signature_b64"],
        public_key_pem=cert["public_key_pem"],
    )
    print(f"  Authentic RSA verify : valid={good['valid']}", flush=True)
    print(f"  Tampered +₹1 verify  : valid={bad['valid']} ({bad.get('reason')})", flush=True)
    passed.append(("tamper detected", good["valid"] is True and bad["valid"] is False))

    ledger_ok = api.call("get_ledger", trip_id=trip_id)["verification"]["ok"]
    passed.append(("ledger invariant intact", ledger_ok))

    print("\n=== 7. Attack F: Spoken Voice PIN Firewall ===", flush=True)
    pin_trip = api.call(
        "create_trip",
        user_id=user,
        origin="Jaipur",
        destination="Udaipur",
        start_date="2027-09-01",
        end_date="2027-09-04",
        budget_rupees="25000",
        preferences={"voice_pin": "4821"},
    )["trip_id"]
    j_flights = api.call("search_flights", trip_id=pin_trip)
    j_hold = api.call("hold_flight", trip_id=pin_trip, quote_id=j_flights["ranked"][0]["quote_id"])
    j_apr = api.call("request_approval", trip_id=pin_trip, action="confirm_flight", target_id=j_hold["booking_id"])
    blocked_no_pin = False
    blocked_bad_pin = False
    try:
        api.call("confirm_flight", trip_id=pin_trip, booking_id=j_hold["booking_id"], approval_token=j_apr["approval_token"])
    except AgentToolError as exc:
        print(f"  BLOCKED missing PIN [{exc.code}]: {exc.message}", flush=True)
        blocked_no_pin = exc.code == "NotApproved"
    try:
        api.call(
            "confirm_flight",
            trip_id=pin_trip,
            booking_id=j_hold["booking_id"],
            approval_token=j_apr["approval_token"],
            voice_pin="0000",
        )
    except AgentToolError as exc:
        print(f"  BLOCKED wrong PIN   [{exc.code}]: {exc.message}", flush=True)
        blocked_bad_pin = exc.code == "NotApproved"
    api.call(
        "confirm_flight",
        trip_id=pin_trip,
        booking_id=j_hold["booking_id"],
        approval_token=j_apr["approval_token"],
        voice_pin="4821",
    )
    print("  Confirmed Jaipur->Udaipur flight after valid PIN 4821.", flush=True)
    passed.append(("voice PIN firewall", blocked_no_pin and blocked_bad_pin))

    print("\n=== 8. Attack G: Proactive Disruption Auto-Recovery ===", flush=True)
    disrupt = api.call(
        "simulate_disruption",
        trip_id=pin_trip,
        kind="flight",
        delay_minutes=300,
        cancelled=True,
        reason="Cyclone diversion",
    )
    print(f"  {disrupt['spoken']}", flush=True)
    rep = disrupt["recommended_replacement"]
    swap_apr = api.call("request_approval", trip_id=pin_trip, action="change_flight", target_id=rep["quote_id"])
    swapped = api.call(
        "change_flight",
        trip_id=pin_trip,
        quote_id=rep["quote_id"],
        approval_token=swap_apr["approval_token"],
        voice_pin="4821",
    )
    print(f"  Recovered via atomic saga -> {swapped['new_booking']['title']}", flush=True)
    passed.append(("disruption recovery", swapped["money"]["reconciles"]))

    print("\n" + "=" * 56)
    for label, ok in passed:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    return all(ok for _, ok in passed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Adversarial Break-My-System Chaos Demo")
    parser.add_argument("--url", help="Target a live MCP server (feeds its /xray dashboard)")
    parser.add_argument("--token", default="dev-token")
    parser.add_argument("--user", default="traveler")
    args = parser.parse_args(argv)

    configure_console()
    if args.url:
        api: HttpApi | InProcessApi = HttpApi(base_url=args.url, token=args.token, user=args.user)
        api.initialize()
    else:
        workdir = Path(tempfile.mkdtemp(prefix="trip-chaos-"))
        config.DB_PATH = workdir / "trip.db"
        config.DATA_DIR = workdir / "data"
        config.KEYS_DIR = workdir / "keys"
        config.ensure_dirs()
        db.reset_connection()
        db.init_db()
        api = InProcessApi(user=args.user)

    return 0 if run_chaos(api) else 1


if __name__ == "__main__":
    raise SystemExit(main())
