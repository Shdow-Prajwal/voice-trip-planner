"""Durable record of rejected actions.

The financial ledger must never record money that did not move, so a refused
booking leaves no ledger entry — its transaction is rolled back. But "the agent
tried to book and the server said no" is exactly what an audit needs to retain.

That is why this log is append-only JSONL on disk instead of a table: it is
written *outside* the transaction that is about to roll back, so the record
survives the rollback that erases every database change.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config


def _path() -> Path:
    return config.DATA_DIR / "rejected_actions.jsonl"


# `current_pin` is the proof required to replace a PIN, so it is just as
# sensitive as the PIN itself and must never reach the rejected-action log.
_SENSITIVE_KEYS = {"voice_pin", "pin", "current_pin", "old_pin"}


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return _sanitize(value)
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_value(item) for item in value]
    return value


def _sanitize(args: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (
            "****"
            if str(k).lower() in _SENSITIVE_KEYS and v is not None
            else _sanitize_value(v)
        )
        for k, v in args.items()
    }


def record(
    *,
    tool: str,
    args: dict[str, Any],
    error: BaseException,
    principal: str | None = None,
) -> Path:
    """Append one rejection. Never raises: auditing must not mask the real error."""
    path = _path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        code = getattr(error, "code", type(error).__name__)
        entry = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tool": tool,
            "principal": principal,
            "code": code,
            "message": getattr(error, "message", str(error)),
            "details": getattr(error, "details", {}),
            "arguments": _sanitize(args),
        }
        line = json.dumps(entry, default=str, sort_keys=True) + "\n"
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:  # pragma: no cover - best-effort audit
        pass
    return path


def read(limit: int = 100) -> list[dict[str, Any]]:
    path = _path()
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    out: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
