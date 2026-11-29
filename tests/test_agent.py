"""The agent layer: does spoken input drive the right tool calls?

These tests run the same script the demo uses, so a change that breaks the
conversation fails here first. The agent talks to the tool handlers in-process;
`test_mcp_interop` separately proves the same calls work over the wire.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from agent.api import InProcessApi
from agent.brain import Brain
from app import db, tools

SCRIPT = Path(__file__).resolve().parent.parent / "demo" / "voice_finale.txt"


def _lines() -> list[str]:
    return [
        line.strip()
        for line in SCRIPT.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _money(trip_id: str) -> dict:
    return tools.call_tool("get_budget", {"trip_id": trip_id})["money"]


def test_agent_finale_reaches_the_pinned_figures(env):
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    replies = [brain.turn(line) for line in _lines()]

    assert brain.trip_id is not None
    money = _money(brain.trip_id)
    assert money["committed_paise"] == 2_650_000
    assert money["penalties_paise"] == 50_000
    assert money["spent_paise"] == 2_700_000
    assert money["unallocated_paise"] == 1_300_000
    assert money["refunds_settled_paise"] == 2_950_000
    assert money["reconciles"]
    # The last line must actually read the final numbers out loud.
    assert "27,000" in replies[-1]
    assert "13,000" in replies[-1]

    with db.transaction() as conn:
        assert db.verify_ledger(conn, brain.trip_id)["ok"]


def test_agent_asks_for_details_rather_than_guessing(env):
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    reply = brain.turn("I want a holiday.")
    assert brain.trip_id is None
    assert "budget" in reply.lower() or "where" in reply.lower()


def test_declining_an_approval_moves_no_money(env):
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain.turn("Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.")
    brain.turn("Book the nine AM flight.")
    assert brain.pending is not None

    reply = brain.turn("No, do not book it.")
    assert brain.pending is None
    assert "not booked" in reply.lower() or "nothing was charged" in reply.lower()

    money = _money(brain.trip_id)
    assert money["committed_paise"] == 0
    assert money["held_paise"] == 1_200_000
    assert money["reconciles"]


def test_agent_reports_a_refusal_instead_of_pretending(env):
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain.turn("Plan a three night trip from Delhi to Mumbai starting May 1, budget five thousand rupees.")
    reply = brain.turn("Book the nine AM flight.")
    assert "could not hold" in reply.lower()
    assert "5,000" in reply or "short" in reply.lower()


def test_agent_handles_a_change_of_mind_about_the_target(env):
    """Saying something else while a confirmation is pending replaces it."""
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain.turn("Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.")
    brain.turn("Book the nine AM flight.")
    first = brain.pending["token"]

    brain.turn("Actually, book the three PM flight instead.")
    assert brain.pending is not None
    assert brain.pending["token"] != first

    brain.turn("yes")
    money = _money(brain.trip_id)
    assert money["committed_paise"] == 1_150_000  # SG202 at 15:00


def test_agent_reports_an_unsupported_route_without_crashing(env):
    """The simulator knows the city name but has no inventory for that route."""
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    reply = brain.turn(
        "Plan a three night trip from Delhi to Bengaluru starting May 1, budget forty thousand rupees."
    )

    assert brain.trip_id is not None
    assert "could not search flights" in reply.lower()
    assert "bengaluru" in reply.lower()
    assert _money(brain.trip_id)["reconciles"]


def test_asking_for_the_budget_does_not_sign_a_certificate(env):
    """A read-only question must not issue a receipt or close the trip."""
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain.turn("Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.")

    reply = brain.turn("What is my budget?")

    assert "40,000" in reply
    with db.transaction() as conn:
        certificates = conn.execute("SELECT COUNT(*) AS n FROM certificates").fetchone()["n"]
        status = conn.execute(
            "SELECT status FROM trips WHERE id = ?", (brain.trip_id,)
        ).fetchone()["status"]
    assert certificates == 0
    assert status != "completed"


def test_asking_for_the_receipt_signs_and_exports_one(env):
    brain = Brain(InProcessApi(user="anna"), today=date(2026, 1, 1))
    brain.turn("Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.")

    reply = brain.turn("Sign the receipt.")

    assert "signed" in reply.lower()
    assert "no email" in reply.lower()
    with db.transaction() as conn:
        certificates = conn.execute("SELECT COUNT(*) AS n FROM certificates").fetchone()["n"]
    assert certificates == 1
