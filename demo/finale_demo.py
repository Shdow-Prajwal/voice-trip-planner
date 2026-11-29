"""Replay the finale through the agent, in-process.

Every line the judge says is answered by `agent.brain.Brain`, which chooses tool
calls from the results it gets back. The final figures are asserted, so a wrong
spoken number fails the demo instead of looking fine on stage.

    python demo/finale_demo.py
"""

from __future__ import annotations

import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.api import InProcessApi  # noqa: E402
from agent.brain import Brain  # noqa: E402
from agent.voice import configure_console  # noqa: E402
from app import config, db, ledger  # noqa: E402

SCRIPT = ROOT / "demo" / "voice_finale.txt"


def main() -> int:
    configure_console()
    # Throwaway state per run. Capacity is global and cumulative, so rehearsing
    # against a persistent database would eventually sell out the demo's own
    # hotel and make the finale refuse a swap that should succeed.
    workdir = Path(tempfile.mkdtemp(prefix="trip-finale-"))
    config.DB_PATH = workdir / "trip.db"
    config.DATA_DIR = workdir / "data"
    config.KEYS_DIR = workdir / "keys"
    config.ensure_dirs()
    db.reset_connection()
    db.init_db()

    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    for line in SCRIPT.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        print(f"Traveler: {line}")
        print(f"Agent: {brain.turn(line)}\n")

    with db.transaction() as conn:
        money = ledger.describe(conn, brain.trip_id)
        verification = db.verify_ledger(conn, brain.trip_id)

    checks = {
        "committed is Rs 26,500": money["committed_paise"] == 2_650_000,
        "cancellation fee is Rs 500": money["penalties_paise"] == 50_000,
        "spent is Rs 27,000": money["spent_paise"] == 2_700_000,
        "unallocated is Rs 13,000": money["unallocated_paise"] == 1_300_000,
        "spent + unallocated = budget": money["reconciles"],
        "every entry balances": verification["ok"],
        "refunds settled is Rs 29,500": money["refunds_settled_paise"] == 2_950_000,
    }

    print("=" * 62)
    print(f"Budget      {money['initial_budget']}")
    print(f"Live        {money['committed_paise'] / 100:>10,.2f} booked")
    print(f"Fees        {money['penalties_paise'] / 100:>10,.2f} forfeited")
    print(f"Refunded    {money['refunds_settled_paise'] / 100:>10,.2f} settled")
    print(f"Unallocated {money['unallocated_paise'] / 100:>10,.2f}")
    print("=" * 62)
    for label, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {label}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
