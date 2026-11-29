"""Static configuration: paths, TTLs, cancellation policy, limits, auth.

Everything a judge could ask "where does that number come from?" about lives here,
so the answer is one file away instead of buried in a service.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
# All three paths are overridable so a demo or a rehearsal can run against
# throwaway state without writing keys or certificates into the repository.
DATA_DIR = Path(os.environ.get("TRIP_DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = Path(os.environ.get("TRIP_DB", str(DATA_DIR / "trip.db")))
KEYS_DIR = Path(os.environ.get("TRIP_KEYS_DIR", str(BASE_DIR / "keys")))

CURRENCY = "INR"
PROVIDER_MODE = "simulator"

# How long a held booking stays reserved before the funds are auto-released.
HOLD_TTL_SECONDS = int(os.environ.get("HOLD_TTL_SECONDS", "300"))
# How long a quoted price is honoured. A hold must present a live quote.
QUOTE_TTL_SECONDS = int(os.environ.get("QUOTE_TTL_SECONDS", "900"))
# How long a spoken-confirmation token stays usable. Deliberately short: a "yes"
# from four minutes ago must not authorise a booking now.
APPROVAL_TTL_SECONDS = int(os.environ.get("APPROVAL_TTL_SECONDS", "180"))
# How long a stored idempotency response is kept for replay protection.
IDEMPOTENCY_RETENTION_HOURS = int(os.environ.get("IDEMPOTENCY_RETENTION_HOURS", "24"))

# Cancellation policy in basis points of the booked price (1 bp = 0.01%).
# Basis points keep the whole money path in integers.
PENALTY_BASIS_POINTS: dict[str, int] = {
    "flight": 0,        # PRD: flights cancel free
    "hotel": 0,         # hotels use the flat fee below
    "activity": 0,
}
# Flat cancellation fee in paise, by kind. Hotels: Rs 500, matching the PRD script.
PENALTY_FLAT_PAISE: dict[str, int] = {
    "flight": 0,
    "hotel": 50_000,
    "activity": 0,
}

def _env_flag(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if not normalized:
        return default
    if default:
        return normalized not in ("0", "false", "no", "off")
    return normalized in ("1", "true", "yes", "on")


# Refund settlement. The simulator can settle instantly (default) so a ten-minute
# demo reconciles immediately; switching to manual exercises the refunds_pending
# path that the ledger models but that instant settlement would otherwise hide.
SETTLE_REFUNDS_IMMEDIATELY = _env_flag("SETTLE_REFUNDS_IMMEDIATELY", default=True)

# Simulated inventory capacity, per item per service date. This is what makes
# "the last seat" a real state the server can lose a race over.
_CAPACITY_OVERRIDES = {
    kind: (env_name in os.environ)
    for kind, env_name in (
        ("flight", "CAPACITY_FLIGHT"),
        ("hotel", "CAPACITY_HOTEL"),
        ("activity", "CAPACITY_ACTIVITY"),
    )
}
CAPACITY_BY_KIND: dict[str, int] = {
    "flight": int(os.environ.get("CAPACITY_FLIGHT", "6")),
    "hotel": int(os.environ.get("CAPACITY_HOTEL", "3")),
    "activity": int(os.environ.get("CAPACITY_ACTIVITY", "4")),
}

# --------------------------------------------------------------------------- #
# Edge security & public hackathon mode
# --------------------------------------------------------------------------- #
# Bearer tokens, as "token:user_id" pairs. Override in production; the default
# is a development token so a local demo runs without setup.
def _parse_tokens(raw: str) -> dict[str, str]:
    tokens: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        token, _, user = part.partition(":")
        if token and user:
            tokens[token.strip()] = user.strip()
    return tokens


API_TOKENS: dict[str, str] = _parse_tokens(os.environ.get("TRIP_API_TOKENS", "dev-token:traveler"))
PUBLIC_MCP = _env_flag("TRIP_PUBLIC_MCP", default=False)
AUTH_REQUIRED = (not PUBLIC_MCP) and _env_flag("TRIP_AUTH_REQUIRED", default=True)
XRAY_ENABLED = _env_flag("TRIP_XRAY_ENABLED", default=True)

# Exact origins allowed to call the HTTP surface. The MCP transport spec calls
# for Origin validation to blunt DNS-rebinding attacks on local servers.
# Setting TRIP_PUBLIC_MCP=1 or TRIP_ALLOWED_ORIGINS=* allows external clients
# such as MCP Inspector or hosted AI assistants.
ALLOWED_ORIGINS = {
    origin.strip()
    for origin in os.environ.get(
        "TRIP_ALLOWED_ORIGINS",
        "http://localhost,http://localhost:8000,http://127.0.0.1,http://127.0.0.1:8000",
    ).split(",")
    if origin.strip()
}


def is_auth_required() -> bool:
    return bool(AUTH_REQUIRED and not PUBLIC_MCP)


def is_allowed_origin(origin: str | None) -> bool:
    """No Origin header is fine (non-browser clients); allow * in public mode."""
    if PUBLIC_MCP or "*" in ALLOWED_ORIGINS:
        return True
    if not origin:
        return True
    if origin in ALLOWED_ORIGINS:
        return True
    try:
        parsed = urlparse(origin)
        _ = parsed.port  # trigger ValueError on malformed port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    KEYS_DIR.mkdir(parents=True, exist_ok=True)
