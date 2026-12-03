"""SQLite access: schema, transactions, and whole-ledger verification.

Design notes:
- One connection per thread (`uvicorn` runs sync endpoints in a threadpool).
- Every mutation runs inside `BEGIN IMMEDIATE` so concurrent writers serialise
  instead of corrupting balances.
- `verify_ledger()` recomputes everything from raw postings and compares against
  the materialised account balances. Two independent computations must agree.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from . import config

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS trips (
    id              TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL,
    origin          TEXT NOT NULL,
    destination     TEXT NOT NULL,
    start_date      TEXT NOT NULL,
    end_date        TEXT NOT NULL,
    nights          INTEGER NOT NULL,
    budget_paise    INTEGER NOT NULL,
    preferences     TEXT NOT NULL DEFAULT '{}',
    status          TEXT NOT NULL DEFAULT 'planning',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    trip_id         TEXT NOT NULL,
    name            TEXT NOT NULL,
    balance_paise   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (trip_id, name)
);

CREATE TABLE IF NOT EXISTS entries (
    id              TEXT PRIMARY KEY,
    trip_id         TEXT NOT NULL,
    kind            TEXT NOT NULL,
    memo            TEXT NOT NULL DEFAULT '',
    ref             TEXT,
    idempotency_key TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS postings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id        TEXT NOT NULL,
    trip_id         TEXT NOT NULL,
    account         TEXT NOT NULL,
    amount_paise    INTEGER NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bookings (
    id              TEXT PRIMARY KEY,
    trip_id         TEXT NOT NULL,
    kind            TEXT NOT NULL,
    item_id         TEXT NOT NULL,
    title           TEXT NOT NULL,
    start_at        TEXT,
    end_at          TEXT,
    price_paise     INTEGER NOT NULL,
    status          TEXT NOT NULL,
    hold_expires_at TEXT,
    provider_ref    TEXT,
    details         TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quotes (
    id              TEXT PRIMARY KEY,
    trip_id         TEXT NOT NULL,
    kind            TEXT NOT NULL,
    item_id         TEXT NOT NULL,
    price_paise     INTEGER NOT NULL,
    payload         TEXT NOT NULL DEFAULT '{}',
    expires_at      TEXT NOT NULL,
    consumed_at     TEXT
);

CREATE TABLE IF NOT EXISTS refunds (
    id              TEXT PRIMARY KEY,
    trip_id         TEXT NOT NULL,
    booking_id      TEXT NOT NULL,
    amount_paise    INTEGER NOT NULL,
    penalty_paise   INTEGER NOT NULL,
    status          TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    settled_at      TEXT
);

CREATE TABLE IF NOT EXISTS idempotency (
    scope           TEXT PRIMARY KEY,
    request_hash    TEXT NOT NULL,
    response        TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS saga_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id         TEXT,
    saga_id         TEXT NOT NULL,
    step            TEXT NOT NULL,
    status          TEXT NOT NULL,
    detail          TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS certificates (
    id              TEXT PRIMARY KEY,
    trip_id         TEXT NOT NULL,
    payload         TEXT NOT NULL,
    digest          TEXT NOT NULL,
    signature       TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    at              TEXT NOT NULL,
    trip_id         TEXT,
    event           TEXT NOT NULL,
    detail          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS approvals (
    id              TEXT PRIMARY KEY,
    trip_id         TEXT NOT NULL,
    action          TEXT NOT NULL,
    target_id       TEXT NOT NULL,
    amount_paise    INTEGER NOT NULL,
    phrase          TEXT NOT NULL,
    requires_echo   INTEGER NOT NULL DEFAULT 0,
    echo_spec       TEXT,
    expires_at      TEXT NOT NULL,
    consumed_at     TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staged_plans (
    id              TEXT PRIMARY KEY,
    trip_id         TEXT NOT NULL,
    kind            TEXT NOT NULL,
    plan_hash       TEXT NOT NULL,
    payload         TEXT NOT NULL,
    amount_paise    INTEGER NOT NULL,
    expires_at      TEXT NOT NULL,
    consumed_at     TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capacity_reservations (
    booking_id      TEXT PRIMARY KEY,
    item_id         TEXT NOT NULL,
    service_date    TEXT NOT NULL,
    kind            TEXT NOT NULL,
    state           TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mental_models (
    trip_id         TEXT PRIMARY KEY,
    version         INTEGER NOT NULL DEFAULT 1,
    snapshot_json   TEXT NOT NULL DEFAULT '{}',
    branches_json   TEXT NOT NULL DEFAULT '{}',
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bookings_trip ON bookings(trip_id, kind, status);
CREATE INDEX IF NOT EXISTS idx_postings_entry ON postings(entry_id);
CREATE INDEX IF NOT EXISTS idx_postings_trip ON postings(trip_id);
CREATE INDEX IF NOT EXISTS idx_quotes_trip ON quotes(trip_id);
CREATE INDEX IF NOT EXISTS idx_capacity_item ON capacity_reservations(item_id, service_date, state);
CREATE INDEX IF NOT EXISTS idx_approvals_trip ON approvals(trip_id, action);
CREATE INDEX IF NOT EXISTS idx_staged_plans_trip ON staged_plans(trip_id);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def expires_after(seconds: int) -> str:
    return (datetime.now() + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def is_expired(stamp: str | None) -> bool:
    """Compare an ISO expiration timestamp cleanly whether naive or timezone-aware."""
    if not stamp:
        return False
    normalized = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is not None:
        return parsed < datetime.now(timezone.utc)
    return parsed < datetime.now()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def get_conn() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    path = str(config.DB_PATH)
    if conn is not None and getattr(_local, "path", None) == path:
        return conn
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=FULL")
    _local.conn = conn
    _local.path = path
    _local.depth = 0
    return conn


_INITIALIZED_PATHS: set[str] = set()
_INIT_LOCK = threading.Lock()


def reset_connection() -> None:
    """Drop this thread's connection (used by tests that swap TRIP_DB)."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    _local.conn = None
    _local.depth = 0
    with _INIT_LOCK:
        _INITIALIZED_PATHS.clear()


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Apply additive column migrations cleanly for pre-existing SQLite files."""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(approvals)").fetchall()}
    if "requires_echo" not in cols:
        conn.execute("ALTER TABLE approvals ADD COLUMN requires_echo INTEGER NOT NULL DEFAULT 0")
    if "echo_spec" not in cols:
        conn.execute("ALTER TABLE approvals ADD COLUMN echo_spec TEXT")


def init_db() -> None:
    conn = get_conn()
    conn.executescript(SCHEMA)
    _migrate_schema(conn)
    sweep_idempotency(conn)
    with _INIT_LOCK:
        _INITIALIZED_PATHS.add(str(config.DB_PATH))


def ensure_schema() -> None:
    """Read-only fast path for readers like `/xray` once the database schema exists."""
    path = str(config.DB_PATH)
    with _INIT_LOCK:
        known = path in _INITIALIZED_PATHS
    if known:
        row = get_conn().execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trips'"
        ).fetchone()
        if row is not None:
            return
    init_db()


def sweep_idempotency(conn: sqlite3.Connection, *, hours: int | None = None) -> int:
    """Retire old idempotency records so the table cannot grow without bound.

    Retention is deliberately longer than any plausible retry window: replay
    protection is only useful while a client could still repeat a request.
    """
    hours = config.IDEMPOTENCY_RETENTION_HOURS if hours is None else hours
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    cursor = conn.execute("DELETE FROM idempotency WHERE created_at < ?", (cutoff,))
    return cursor.rowcount or 0


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """Serialised write transaction. Re-entrant (inner call joins the outer one)."""
    conn = get_conn()
    depth = getattr(_local, "depth", 0)
    if depth > 0:
        _local.depth = depth + 1
        try:
            yield conn
        finally:
            _local.depth -= 1
        return
    conn.execute("BEGIN IMMEDIATE")
    _local.depth = 1
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        _local.depth = 0


def audit(event: str, *, trip_id: str | None = None, **detail: Any) -> None:
    """Append to the audit log inside the caller's transaction (or its own)."""
    with transaction() as conn:
        conn.execute(
            "INSERT INTO audit_log(at, trip_id, event, detail) VALUES(?,?,?,?)",
            (utcnow(), trip_id, event, json.dumps(detail, default=str)),
        )


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #

BUCKETS = (
    "budget_available",
    "held",
    "committed",
    "refunds_pending",
    "penalties_spent",
    "opening_equity",
)
# Buckets that must partition the initial budget exactly.
PARTITION_BUCKETS = ("budget_available", "held", "committed", "refunds_pending", "penalties_spent")


def compute_entry_chain(
    prev_hash: str,
    *,
    entry_id: str,
    kind: str,
    memo: str,
    ref: str | None,
    at: str,
    postings: list[dict[str, Any]],
) -> str:
    """Canonical SHA-256 link binding each ledger entry to its predecessor."""
    body = json.dumps(
        {
            "prev": prev_hash,
            "entry_id": entry_id,
            "kind": kind,
            "memo": memo,
            "ref": ref,
            "at": at,
            "postings": postings,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def ledger_chain_head(conn: sqlite3.Connection, trip_id: str) -> tuple[str, int]:
    """Compute the SHA-256 chain head over all entries and postings of a trip."""
    rows = conn.execute(
        "SELECT id, kind, memo, ref, created_at FROM entries WHERE trip_id = ? ORDER BY created_at, rowid",
        (trip_id,),
    ).fetchall()
    prev = "GENESIS"
    for row in rows:
        postings = [
            {"account": p["account"], "amount_paise": int(p["amount_paise"])}
            for p in conn.execute(
                "SELECT account, amount_paise FROM postings WHERE entry_id = ? ORDER BY id",
                (row["id"],),
            ).fetchall()
        ]
        prev = compute_entry_chain(
            prev,
            entry_id=row["id"],
            kind=row["kind"],
            memo=row["memo"],
            ref=row["ref"],
            at=row["created_at"],
            postings=postings,
        )
    return prev, len(rows)


def _verify_single_trip(conn: sqlite3.Connection, trip_id: str) -> dict[str, Any]:
    problems: list[str] = []
    unbalanced = conn.execute(
        "SELECT entry_id, SUM(amount_paise) AS total FROM postings WHERE trip_id = ? "
        "GROUP BY entry_id HAVING total != 0",
        (trip_id,),
    ).fetchall()
    for row in unbalanced:
        problems.append(f"entry {row['entry_id']} does not sum to zero ({row['total']})")

    computed = {
        row["account"]: int(row["total"])
        for row in conn.execute(
            "SELECT account, SUM(amount_paise) AS total FROM postings WHERE trip_id = ? GROUP BY account",
            (trip_id,),
        ).fetchall()
    }
    materialised = {
        row["name"]: int(row["balance_paise"])
        for row in conn.execute(
            "SELECT name, balance_paise FROM accounts WHERE trip_id = ?", (trip_id,)
        ).fetchall()
    }
    for account in BUCKETS:
        expected = computed.get(account, 0)
        actual = materialised.get(account, 0)
        if expected != actual:
            problems.append(f"account {account}: postings say {expected}, stored balance says {actual}")

    budget_row = conn.execute("SELECT budget_paise FROM trips WHERE id = ?", (trip_id,)).fetchone()
    budget = int(budget_row["budget_paise"]) if budget_row else 0
    partition = sum(materialised.get(b, 0) for b in PARTITION_BUCKETS)
    if partition != budget:
        problems.append(f"partition {partition} != initial budget {budget} (off by {partition - budget})")
    for non_neg in ("budget_available", "held", "refunds_pending"):
        if materialised.get(non_neg, 0) < 0:
            problems.append(f"{non_neg} went negative ({materialised[non_neg]})")

    head, length = ledger_chain_head(conn, trip_id)
    return {
        "ok": not problems,
        "problems": problems,
        "initial_budget_paise": budget,
        "balances": {b: materialised.get(b, 0) for b in BUCKETS},
        "partition_paise": partition,
        "chain_head_sha256": head,
        "chain_length": length,
    }


def verify_ledger(conn: sqlite3.Connection | None = None, trip_id: str | None = None) -> dict[str, Any]:
    """Recompute the ledger from raw postings and check it per trip.

    1. Every entry's postings sum to zero (nothing was created or destroyed).
    2. Materialised account balances equal raw postings *per trip* (never masked globally).
    3. The partition identity and non-negative bucket bounds hold for every trip.
    """
    conn = conn or get_conn()
    if trip_id:
        return _verify_single_trip(conn, trip_id)

    problems: list[str] = []
    unbalanced = conn.execute(
        "SELECT entry_id, SUM(amount_paise) AS total FROM postings GROUP BY entry_id HAVING total != 0"
    ).fetchall()
    for row in unbalanced:
        problems.append(f"entry {row['entry_id']} does not sum to zero ({row['total']})")

    orphan_accounts = conn.execute(
        "SELECT DISTINCT trip_id FROM accounts WHERE trip_id NOT IN (SELECT id FROM trips)"
    ).fetchall()
    for row in orphan_accounts:
        problems.append(f"orphan account rows for unknown trip {row['trip_id']}")
    orphan_postings = conn.execute(
        "SELECT DISTINCT trip_id FROM postings WHERE trip_id NOT IN (SELECT id FROM trips)"
    ).fetchall()
    for row in orphan_postings:
        problems.append(f"orphan postings for unknown trip {row['trip_id']}")

    total_budget = 0
    agg_balances = {b: 0 for b in BUCKETS}
    total_partition = 0
    for row in conn.execute("SELECT id FROM trips ORDER BY rowid").fetchall():
        tid = row["id"]
        sub = _verify_single_trip(conn, tid)
        total_budget += sub["initial_budget_paise"]
        total_partition += sub["partition_paise"]
        for b in BUCKETS:
            agg_balances[b] += sub["balances"][b]
        for prob in sub["problems"]:
            if "does not sum to zero" not in prob:
                problems.append(f"[{tid}] {prob}")

    return {
        "ok": not problems,
        "problems": problems,
        "initial_budget_paise": total_budget,
        "balances": agg_balances,
        "partition_paise": total_partition,
    }
