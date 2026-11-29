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


def _list_trips(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, user_id, origin, destination, start_date, end_date, nights, "
        "budget_paise, status, created_at FROM trips ORDER BY rowid DESC LIMIT ?",
        (limit,),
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


def _recent_audit(conn: sqlite3.Connection, trip_id: str | None, limit: int = 25) -> list[dict[str, Any]]:
    if trip_id:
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


def snapshot(trip_id: str | None = None) -> dict[str, Any]:
    """Build a complete read-only state snapshot for `/xray/state`."""
    db.ensure_schema()
    conn = db.get_conn()
    all_trips = _list_trips(conn)
    global_verification = db.verify_ledger(conn)

    selected_id = trip_id if trip_id and any(t["trip_id"] == trip_id for t in all_trips) else None
    if selected_id is None and all_trips:
        selected_id = all_trips[0]["trip_id"]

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

    rejected = list(reversed(audit_persist.read(limit=25)))
    audit_events = _recent_audit(conn, selected_id)
    all_audit = _recent_audit(conn, selected_id, limit=50)
    transcript = [
        {
            "id": ev["id"],
            "at": ev["at"],
            "speaker": ev["detail"].get("speaker", "System"),
            "text": ev["detail"].get("text", ""),
        }
        for ev in reversed(all_audit)
        if ev["event"] == "voice.turn"
    ][-20:]
    disruptions = [
        {"id": ev["id"], "at": ev["at"], **ev["detail"]}
        for ev in all_audit
        if ev["event"] == "disruption.detected"
    ][:5]
    return {
        "selected_trip_id": selected_id,
        "public_mcp": config.PUBLIC_MCP,
        "auth_required": config.is_auth_required(),
        "trips": all_trips,
        "global_verification": global_verification,
        "active": active,
        "rejected_actions": rejected,
        "audit_events": audit_events,
        "transcript": transcript,
        "disruptions": disruptions,
        "mcp_feed": _recent_wire(),
    }


def fingerprint(snap: dict[str, Any]) -> str:
    """Short hash of snapshot state so SSE pushes only on real changes."""
    encoded = json.dumps(snap, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
