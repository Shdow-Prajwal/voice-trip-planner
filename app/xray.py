"""Read-only judge audit snapshot for the live X-Ray dashboard.

The traveler uses voice only (no screen). This module powers `/xray`, a
read-only financial telemetry view so judges can watch the double-entry ledger,
approval tokens, saga compensations, blocked attacks, and RSA signature
verification in real time without adding any user-facing UI.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections import deque
from typing import Any

from . import audit_persist, bookings, certificate, config, db, ledger, saga, trips, trust_voice
from .money import format_inr_short

_WIRE_LOCK = threading.Lock()
_MCP_WIRE: deque[dict[str, Any]] = deque(maxlen=50)
_WIRE_SEQ = 0
_SENSITIVE_ARGS = {"voice_pin", "pin"}


def _brief_args(args: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in args.items():
        if str(key).lower() in _SENSITIVE_ARGS:
            out[key] = "****"
        elif isinstance(val, dict):
            out[key] = "{...}"
        else:
            s = str(val)
            out[key] = s if len(s) <= 40 else s[:37] + "..."
    return out


def record_mcp_call(
    *,
    tool: str,
    trip_id: str | None,
    args: dict[str, Any],
    duration_ms: float,
    ok: bool,
    error_code: str | None = None,
    spoken_preview: str | None = None,
) -> None:
    """Capture live MCP tool invocations in memory for real-time X-Ray streaming."""
    global _WIRE_SEQ
    preview = (spoken_preview or "").strip()
    if len(preview) > 140:
        preview = preview[:137] + "..."
    with _WIRE_LOCK:
        _WIRE_SEQ += 1
        _MCP_WIRE.append(
            {
                "seq": _WIRE_SEQ,
                "at": db.utcnow(),
                "tool": tool,
                "trip_id": trip_id,
                "args": _brief_args(args),
                "duration_ms": round(duration_ms, 2),
                "ok": ok,
                "error_code": error_code,
                "spoken_preview": preview,
            }
        )


def clear_mcp_feed() -> None:
    """Reset the in-memory live wire ring buffer."""
    global _WIRE_SEQ
    with _WIRE_LOCK:
        _MCP_WIRE.clear()
        _WIRE_SEQ = 0


def _recent_wire() -> list[dict[str, Any]]:
    with _WIRE_LOCK:
        return list(reversed(_MCP_WIRE))


def _list_trips(
    conn: sqlite3.Connection, limit: int = 20, principal: str | None = None
) -> list[dict[str, Any]]:
    if principal is None:
        rows = conn.execute(
            "SELECT id, user_id, origin, destination, start_date, end_date, nights, "
            "budget_paise, status, created_at FROM trips ORDER BY rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        # A viewer sees only their own trips; the public dashboard used to list
        # every traveller's trip, budget and transcript.
        rows = conn.execute(
            "SELECT id, user_id, origin, destination, start_date, end_date, nights, "
            "budget_paise, status, created_at FROM trips WHERE user_id = ? "
            "ORDER BY rowid DESC LIMIT ?",
            (principal, limit),
        ).fetchall()
    return [
        {
            "trip_id": row["id"],
            "user_id": row["user_id"],
            "origin": row["origin"],
            "destination": row["destination"],
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "nights": int(row["nights"]),
            "budget_paise": int(row["budget_paise"]),
            "budget": format_inr_short(int(row["budget_paise"])),
            "status": row["status"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def _trip_approvals(conn: sqlite3.Connection, trip_id: str, limit: int = 15) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, action, target_id, amount_paise, phrase, requires_echo, expires_at, consumed_at, created_at "
        "FROM approvals WHERE trip_id = ? ORDER BY rowid DESC LIMIT ?",
        (trip_id, limit),
    ).fetchall()
    return [
        {
            "approval_token": row["id"],
            "action": row["action"],
            "target_id": row["target_id"],
            "amount_paise": int(row["amount_paise"]),
            "amount": format_inr_short(int(row["amount_paise"])),
            "phrase": row["phrase"],
            "requires_echo": bool(row["requires_echo"]),
            "expires_at": row["expires_at"],
            "consumed_at": row["consumed_at"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def _latest_certificate(conn: sqlite3.Connection, trip_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, payload, digest, signature, created_at FROM certificates "
        "WHERE trip_id = ? ORDER BY rowid DESC LIMIT 1",
        (trip_id,),
    ).fetchone()
    if row is None:
        return None
    public_pem = certificate.public_key_pem()
    return {
        "certificate_id": row["id"],
        "digest_sha256": row["digest"],
        "signature_b64": row["signature"],
        "public_key_pem": public_pem,
        "payload": json.loads(row["payload"]),
        "created_at": row["created_at"],
    }


def _recent_audit(
    conn: sqlite3.Connection,
    trip_id: str | None,
    limit: int = 25,
    owned_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    if owned_ids is not None:
        ids = sorted(owned_ids)
        if not ids:
            rows = conn.execute(
                "SELECT id, at, trip_id, event, detail FROM audit_log "
                "WHERE trip_id IS NULL ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                "SELECT id, at, trip_id, event, detail FROM audit_log "
                f"WHERE trip_id IS NULL OR trip_id IN ({placeholders}) "
                "ORDER BY id DESC LIMIT ?",
                (*ids, limit),
            ).fetchall()
    elif trip_id:
        rows = conn.execute(
            "SELECT id, at, trip_id, event, detail FROM audit_log "
            "WHERE trip_id = ? OR trip_id IS NULL ORDER BY id DESC LIMIT ?",
            (trip_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, at, trip_id, event, detail FROM audit_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except json.JSONDecodeError:
            detail = {"raw": row["detail"]}
        out.append(
            {
                "id": int(row["id"]),
                "at": row["at"],
                "trip_id": row["trip_id"],
                "event": row["event"],
                "detail": detail,
            }
        )
    return out


def _recent_voice_turns(
    conn: sqlite3.Connection, owned_ids: set[str] | None, limit: int = 400
) -> list[dict[str, Any]]:
    """Newest-first voice turns, independent of the small mixed audit window.

    The transcript panel used to share `_recent_audit`'s 50-row window and then
    keep only 20 turns, so any longer conversation silently lost its beginning.
    """
    sql = "SELECT id, at, trip_id, event, detail FROM audit_log WHERE event = 'voice.turn'"
    params: list[Any] = []
    if owned_ids is not None:
        ids = sorted(owned_ids)
        if ids:
            placeholders = ",".join("?" for _ in ids)
            sql += f" AND (trip_id IS NULL OR trip_id IN ({placeholders}))"
            params.extend(ids)
        else:
            sql += " AND trip_id IS NULL"
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except json.JSONDecodeError:
            detail = {"raw": row["detail"]}
        out.append(
            {
                "id": int(row["id"]),
                "at": row["at"],
                "trip_id": row["trip_id"],
                "event": row["event"],
                "detail": detail,
            }
        )
    return out


def snapshot(trip_id: str | None = None, principal: str | None = None) -> dict[str, Any]:
    """Build a complete read-only state snapshot for `/xray/state`.

    With a `principal`, the snapshot contains only that traveller's trips,
    audit rows, transcript and wire feed. `principal=None` is the operator view
    used by local tools, tests, and the public no-auth MCP resource (where MCP
    has no identity header to scope by); the authenticated HTTP layer never
    reaches it without an identity unless TRIP_XRAY_GLOBAL=1.
    """
    db.ensure_schema()
    conn = db.get_conn()
    scoped = principal is not None and not config.XRAY_GLOBAL
    all_trips = _list_trips(conn, principal=principal if scoped else None)
    owned_ids = {t["trip_id"] for t in all_trips} if scoped else None
    global_verification = db.verify_ledger(conn)

    selected_id = None
    if trip_id and (owned_ids is None or trip_id in owned_ids):
        selected_id = trip_id
    if selected_id is None and all_trips:
        selected_id = all_trips[0]["trip_id"]
    requested_but_hidden = trip_id if (trip_id and selected_id != trip_id) else None

    active: dict[str, Any] | None = None
    if selected_id is not None:
        trip_data = trips.get_trip(conn, selected_id)
        trip_verification = db.verify_ledger(conn, selected_id)
        entries = list(reversed(ledger.entries(conn, selected_id)))
        chain_head = trip_verification.get("chain_head_sha256")
        active = {
            "trip": trip_data,
            "money": trip_data["money"],
            "verification": trip_verification,
            "chain_head_sha256": chain_head,
            "voice_seal": trust_voice.voice_seal(chain_head),
            "spoken_equation": trust_voice.canonical_equation(trip_data["money"]),
            "traps": trust_voice.scan_traps(conn, selected_id),
            "bookings": bookings.list_bookings(conn, selected_id),
            "approvals": _trip_approvals(conn, selected_id),
            "journal": entries,
            "sagas": list(reversed(saga.history(conn, selected_id))),
            "certificate": _latest_certificate(conn, selected_id),
        }

    def _rejected_trip_id(row: dict[str, Any]) -> str | None:
        # The JSONL record carries the trip id inside `arguments` (plus the
        # caller's principal), not as a top-level field.
        return row.get("trip_id") or (row.get("arguments") or {}).get("trip_id")

    rejected = [
        row for row in reversed(audit_persist.read(limit=25))
        if owned_ids is None or _rejected_trip_id(row) in owned_ids
    ]
    audit_events = _recent_audit(conn, selected_id, owned_ids=owned_ids)
    all_audit = _recent_audit(conn, selected_id, limit=50, owned_ids=owned_ids)
    transcript = [
        {
            "id": ev["id"],
            "at": ev["at"],
            "speaker": ev["detail"].get("speaker", "System"),
            "text": ev["detail"].get("text", ""),
        }
        for ev in reversed(_recent_voice_turns(conn, owned_ids))
    ]
    disruptions = [
        {"id": ev["id"], "at": ev["at"], **ev["detail"]}
        for ev in all_audit
        if ev["event"] == "disruption.detected"
    ][:5]
    feed = [
        row for row in _recent_wire()
        if owned_ids is None or row.get("trip_id") in owned_ids
    ]
    return {
        "selected_trip_id": selected_id,
        "requested_trip_id_hidden": requested_but_hidden,
        "viewer": principal if scoped else None,
        "public_mcp": config.PUBLIC_MCP,
        "auth_required": config.is_auth_required(),
        "trips": all_trips,
        "global_verification": global_verification,
        "active": active,
        "rejected_actions": rejected,
        "audit_events": audit_events,
        "transcript": transcript,
        "disruptions": disruptions,
        "mcp_feed": feed,
    }


def fingerprint(snap: dict[str, Any]) -> str:
    """Short hash of snapshot state so SSE pushes only on real changes."""
    encoded = json.dumps(snap, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
