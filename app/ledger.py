"""Double-entry posting engine over budget buckets.

Each money move is one *entry* containing postings that sum to exactly zero.
Buckets partition the trip budget at all times:

    budget_available + held + committed + refunds_pending + penalties_spent == initial_budget

`penalties_spent` and `refunds_settled` are monotonic counters (money genuinely
gone / genuinely returned). They are reported but are not part of the partition,
so a refund settling into `budget_available` cannot double-count.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable

from . import db
from .errors import LedgerError, NotFound
from .money import format_inr

BUCKETS = db.BUCKETS
PARTITION_BUCKETS = db.PARTITION_BUCKETS


def _apply(conn: sqlite3.Connection, trip_id: str, account: str, delta: int) -> None:
    conn.execute(
        "INSERT INTO accounts(trip_id, name, balance_paise) VALUES(?,?,?) "
        "ON CONFLICT(trip_id, name) DO UPDATE SET balance_paise = balance_paise + excluded.balance_paise",
        (trip_id, account, delta),
    )


def post(
    conn: sqlite3.Connection,
    *,
    trip_id: str,
    kind: str,
    moves: Iterable[tuple[str, int]],
    memo: str = "",
    ref: str | None = None,
    idempotency_key: str | None = None,
) -> str:
    """Write one balanced entry. Raises LedgerError if it would not balance."""
    moves = [(account, int(delta)) for account, delta in moves if int(delta) != 0]
    for account, _ in moves:
        if account not in BUCKETS:
            raise LedgerError(f"unknown bucket {account!r}", account=account)
    total = sum(delta for _, delta in moves)
    if total != 0:
        raise LedgerError(
            f"refusing to post an unbalanced entry ({kind}): moves sum to {total} paise",
            kind=kind,
            moves=moves,
        )

    entry_id = db.new_id("ent")
    now = db.utcnow()
    conn.execute(
        "INSERT INTO entries(id, trip_id, kind, memo, ref, idempotency_key, created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (entry_id, trip_id, kind, memo, ref, idempotency_key, now),
    )
    for account, delta in moves:
        conn.execute(
            "INSERT INTO postings(entry_id, trip_id, account, amount_paise, created_at) VALUES(?,?,?,?,?)",
            (entry_id, trip_id, account, delta, now),
        )
        _apply(conn, trip_id, account, delta)

    check = verify_invariant(conn, trip_id)
    if not check["ok"]:
        raise LedgerError(
            "posting would break the budget invariant",
            kind=kind,
            problems=check["problems"],
        )
    return entry_id


def balances(conn: sqlite3.Connection, trip_id: str) -> dict[str, int]:
    rows = conn.execute("SELECT name, balance_paise FROM accounts WHERE trip_id = ?", (trip_id,)).fetchall()
    found = {row["name"]: int(row["balance_paise"]) for row in rows}
    return {bucket: found.get(bucket, 0) for bucket in BUCKETS}


def verify_invariant(conn: sqlite3.Connection, trip_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT budget_paise FROM trips WHERE id = ?", (trip_id,)).fetchone()
    if row is None:
        raise NotFound(f"trip {trip_id} does not exist", trip_id=trip_id)
    budget = int(row["budget_paise"])
    current = balances(conn, trip_id)
    partition = sum(current[b] for b in PARTITION_BUCKETS)
    problems: list[str] = []
    if partition != budget:
        problems.append(f"partition {partition} != budget {budget} (off by {partition - budget})")
    if current["budget_available"] < 0:
        problems.append(f"budget_available went negative ({current['budget_available']})")
    if current["held"] < 0:
        problems.append(f"held went negative ({current['held']})")
    if current["refunds_pending"] < 0:
        problems.append(f"refunds_pending went negative ({current['refunds_pending']})")
    return {"ok": not problems, "problems": problems, "initial_budget_paise": budget, "balances": current}


def headroom(conn: sqlite3.Connection, trip_id: str) -> int:
    """Spendable money right now.

    Only settled money counts. `refunds_pending` is deliberately excluded: an
    authorised refund is not cash until it settles, and promising it earlier is
    exactly the bug this bucket exists to prevent.
    """
    return balances(conn, trip_id)["budget_available"]


def refunds_settled(conn: sqlite3.Connection, trip_id: str) -> int:
    """Money actually returned to the budget. Derived, never posted, so the
    partition identity cannot be polluted by a reporting counter."""
    row = conn.execute(
        "SELECT COALESCE(SUM(amount_paise), 0) AS total FROM refunds WHERE trip_id = ? AND status = 'settled'",
        (trip_id,),
    ).fetchone()
    return int(row["total"])


def describe(conn: sqlite3.Connection, trip_id: str) -> dict[str, Any]:
    """Human-facing money summary, every field derived from the ledger."""
    row = conn.execute("SELECT budget_paise FROM trips WHERE id = ?", (trip_id,)).fetchone()
    if row is None:
        raise NotFound(f"trip {trip_id} does not exist", trip_id=trip_id)
    budget = int(row["budget_paise"])
    current = balances(conn, trip_id)
    available = current["budget_available"]
    pending = current["refunds_pending"]
    spent = current["committed"] + current["penalties_spent"]
    settled_refunds = refunds_settled(conn, trip_id)
    summary = {
        "currency": "INR",
        "initial_budget_paise": budget,
        "initial_budget": format_inr(budget),
        "held_paise": current["held"],
        "held": format_inr(current["held"]),
        "committed_paise": current["committed"],
        "committed": format_inr(current["committed"]),
        "penalties_paise": current["penalties_spent"],
        "penalties": format_inr(current["penalties_spent"]),
        "refunds_pending_paise": pending,
        "refunds_pending": format_inr(pending),
        "refunds_settled_paise": settled_refunds,
        "refunds_settled": format_inr(settled_refunds),
        # Deliberately cumulative: it counts money returned by every change and
        # cancellation, so it can legitimately exceed the trip budget. Spoken as a
        # running total, never as a balance.
        "refunds_settled_note": (
            "cumulative refunds across all changes; not a balance and may exceed the budget"
        ),
        "available_paise": available,
        "available": format_inr(available),
        # Explicit alias for the number a hold/booking will actually be checked
        # against, so an agent never has to know that "unallocated" counts held
        # money and "available" does not.
        "spendable_paise": available,
        "spendable": format_inr(available),
        # Spendable now. Pending refunds are deliberately excluded.
        "remaining_budget_paise": available,
        "remaining_budget": format_inr(available),
        # Not yet spent: spendable plus held plus refunds still in flight. This is
        # the figure that reconciles against spent, because a hold has not been
        # spent yet but is certainly no longer available.
        "unallocated_paise": available + current["held"] + pending,
        "unallocated": format_inr(available + current["held"] + pending),
        "unallocated_includes_paise": current["held"] + pending,
        "unallocated_includes": (
            "held money and pending refunds; use spendable_paise for what a new hold can use"
        ),
        "spent_paise": spent,
        "spent": format_inr(spent),
        "identity_ok": sum(current[b] for b in PARTITION_BUCKETS) == budget,
    }
    summary["reconciles"] = (
        summary["identity_ok"]
        and summary["spent_paise"] + summary["unallocated_paise"] == budget
    )
    return summary


def entries(conn: sqlite3.Connection, trip_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, kind, memo, ref, created_at FROM entries WHERE trip_id = ? ORDER BY created_at, rowid",
        (trip_id,),
    ).fetchall()
    out = []
    prev_hash = "GENESIS"
    for row in rows:
        postings = [
            {"account": p["account"], "amount_paise": int(p["amount_paise"])}
            for p in conn.execute(
                "SELECT account, amount_paise FROM postings WHERE entry_id = ? ORDER BY id", (row["id"],)
            ).fetchall()
        ]
        chain_hash = db.compute_entry_chain(
            prev_hash,
            entry_id=row["id"],
            kind=row["kind"],
            memo=row["memo"],
            ref=row["ref"],
            at=row["created_at"],
            postings=postings,
        )
        out.append(
            {
                "entry_id": row["id"],
                "kind": row["kind"],
                "memo": row["memo"],
                "ref": row["ref"],
                "at": row["created_at"],
                "prev_hash": prev_hash,
                "chain_hash": chain_hash,
                "postings": postings,
            }
        )
        prev_hash = chain_hash
    return out
