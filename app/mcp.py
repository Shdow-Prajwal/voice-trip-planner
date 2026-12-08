"""MCP over JSON-RPC 2.0.

The same endpoint accepts two protocol eras:

- **Legacy handshake** — `initialize`, `notifications/initialized`, `ping`,
  versions 2024-11-05 through 2025-11-25. The client's requested version is
  echoed back when we support it.
- **Modern envelope** (2026-07-28) — clients may skip the handshake and probe
  `server/discover` for versions, capabilities and instructions.

Both eras share the same `tools/list` and `tools/call` shapes. Tool failures are
returned as `isError: true` results with a speakable message, per the MCP
convention; JSON-RPC errors are reserved for protocol problems. This is
deliberately a hand-written layer rather than an SDK server: the tool registry
is the product, and the wire format is small enough to keep explicit.
"""

from __future__ import annotations

import json
from typing import Any

from . import __version__, config, tools, xray
from .errors import InvalidInput, ToolError

# Versions we implement for the handshake era.
LEGACY_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
LATEST_LEGACY_VERSION = LEGACY_PROTOCOL_VERSIONS[-1]
# The revision where `server/discover` replaces the handshake.
MODERN_PROTOCOL_VERSION = "2026-07-28"
SUPPORTED_PROTOCOL_VERSIONS = LEGACY_PROTOCOL_VERSIONS + (MODERN_PROTOCOL_VERSION,)

# Kept for older clients/tests that imported the single-version constant.
PROTOCOL_VERSION = LATEST_LEGACY_VERSION
SERVER_NAME = "voice-trip-planner"

INSTRUCTIONS = (
    "Voice travel planner & financial firewall. You can discover options with search_* or "
    "recommend_trip_packages (with or without a trip_id), call create_trip to establish a "
    "budget ledger, search with trip_id to get bookable quote_ids, hold options, use "
    "preview_budget_impact to check fees/headroom, update_budget to raise/adjust limits, "
    "and ALWAYS call request_approval before confirm_*, cancel_*, change_*, or book_activity "
    "with the returned approval_token. Use verify_spoken_claim to verify spoken balance/quote "
    "claims, sync_mental_model to track diffs and comparison branches, and solve_disruption_salvage "
    "+ execute_salvage_plan to recover disrupted trips within budget. State prices cleanly in plain-speech "
    "rupees from tool results only. "
    "Time limits: holds expire after 300 s, quotes after 900 s, approval tokens after 180 s, "
    "and staged salvage plans after 300 s. "
    "Response fields `trap_flags` (advisory risk clauses), `pareto_ids`, `hdss_schedule`, and "
    "`stress_replay` are informational and never change the booking contract; `spoken` always "
    "carries the sentence to read to the traveler. "
    "reset_demo_data only works when the operator started the server with TRIP_ALLOW_DEMO_RESET=1; "
    "otherwise it returns Unauthorized and the demo cannot be wiped by a caller. "
    "This server is stateless: initialize issues an Mcp-Session-Id, calls without one are accepted, "
    "and a presented session id is validated and bound to the caller."
)


def _error(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _capabilities() -> dict[str, Any]:
    return {
        "tools": {"listChanged": False},
        "prompts": {"listChanged": False},
        "resources": {"subscribe": False, "listChanged": False},
    }


def _prompts() -> list[dict[str, Any]]:
    return [
        {
            "name": "plan_screenless_trip",
            "description": "End-to-end voice trip workflow using the financial firewall (search -> hold -> request_approval -> confirm -> verify ledger).",
            "arguments": [
                {"name": "origin", "description": "Departure city", "required": True},
                {"name": "destination", "description": "Arrival city", "required": True},
                {"name": "budget_rupees", "description": "Trip budget in INR", "required": True},
            ],
        },
        {
            "name": "financial_firewall_audit",
            "description": "Inspect double-entry ledger verification, saga logs, and RSA-2048 signed certificate integrity for a trip.",
            "arguments": [
                {"name": "trip_id", "description": "Trip ID to audit", "required": True},
            ],
        },
    ]


def _resources(principal: str | None) -> list[dict[str, Any]]:
    items = [
        {
            "uri": "trip://firewall/invariants",
            "name": "Financial Firewall Invariants",
            "description": "Exact integer-paise double-entry partition rules and single-use approval guarantees.",
            "mimeType": "application/json",
        }
    ]
    if principal is None or not config.is_auth_required():
        items.append(
            {
                "uri": "trip://xray/snapshot",
                "name": "Judge Audit X-Ray Snapshot",
                "description": (
                    "Live read-only snapshot of trips, ledger verification, rejected attacks, and "
                    "certificates; scoped to the caller when an identity is presented."
                ),
                "mimeType": "application/json",
            }
        )
    return items


def _initialize(params: dict[str, Any]) -> dict[str, Any]:
    requested = params.get("protocolVersion")
    version = requested if requested in LEGACY_PROTOCOL_VERSIONS else LATEST_LEGACY_VERSION
    result: dict[str, Any] = {
        "protocolVersion": version,
        "capabilities": _capabilities(),
        "serverInfo": {"name": SERVER_NAME, "version": __version__},
        "instructions": INSTRUCTIONS,
    }
    if requested and version != requested:
        # Never silently downgrade: say which revision was asked for, which one
        # was negotiated, and where the newer one is advertised.
        result["_meta"] = {
            "requestedProtocolVersion": requested,
            "negotiatedProtocolVersion": version,
            "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "note": (
                f"{requested!r} is not a handshake revision this server implements; "
                f"negotiated {version!r}. Call server/discover for the full list."
            ),
        }
    return result


_REDACTED_DETAIL_KEYS = {
    "pin",
    "voice_pin",
    "current_pin",
    "old_pin",
    "token",
    "approval_token",
}


def _format_tool_error_text(exc: ToolError) -> str:
    parts = [f"{exc.code}: {exc.message}"]
    if exc.hint:
        parts.append(f"Hint: {exc.hint}")
    if exc.details:
        detail_bits: list[str] = []
        preferred = (
            "shortfall",
            "shortfall_paise",
            "available",
            "available_paise",
            "required",
            "required_paise",
            "capacity_remaining",
            "requires_pin",
            "requires_echo",
            "field",
        )
        seen: set[str] = set()
        for key in preferred:
            if key in exc.details and exc.details[key] is not None:
                detail_bits.append(f"{key}={exc.details[key]}")
                seen.add(key)
        if len(detail_bits) < 4:
            for key, val in exc.details.items():
                if len(detail_bits) >= 4:
                    break
                if key in seen or str(key).lower() in _REDACTED_DETAIL_KEYS:
                    continue
                if isinstance(val, (str, int, float, bool)):
                    detail_bits.append(f"{key}={val}")
        if detail_bits:
            parts.append("Details: " + ", ".join(detail_bits))
    return " | ".join(parts)


def _discover() -> dict[str, Any]:
    server_info = {"name": SERVER_NAME, "version": __version__}
    return {
        "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "capabilities": _capabilities(),
        "serverInfo": server_info,
        "instructions": INSTRUCTIONS,
        "_meta": {"io.modelcontextprotocol/serverInfo": server_info},
        "cacheScope": "private",
        "ttlMs": 0,
        "resultType": "complete",
    }


def handle(message: dict[str, Any], principal: str | None = None) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return _error(None, -32600, "invalid request")
    has_id = "id" in message
    request_id = message.get("id")
    method = message.get("method")
    if not isinstance(method, str) or not method:
        return _error(request_id if has_id else None, -32600, "invalid request: method must be a non-empty string")

    # Notifications carry no id (or use notifications/*) and get no response.
    if not has_id or method.startswith("notifications/") or (request_id is None and method == "initialized"):
        return None

    if "params" not in message or message["params"] is None:
        params: dict[str, Any] = {}
    else:
        raw_params = message["params"]
        if not isinstance(raw_params, dict):
            return _error(request_id, -32602, "params must be an object")
        params = raw_params

    if method == "initialize":
        return _result(request_id, _initialize(params))
    if method == "server/discover":
        return _result(request_id, _discover())
    if method == "ping":
        return _result(request_id, {})
    if method == "logging/setLevel":
        return _result(request_id, {})
    if method in ("prompts/list", "prompts.list"):
        return _result(
            request_id,
            {"prompts": _prompts(), "cacheScope": "private", "ttlMs": 0, "resultType": "complete"},
        )
    if method in ("prompts/get", "prompts.get"):
        pname = params.get("name")
        if not isinstance(pname, str) or not pname:
            return _error(request_id, -32602, "params.name is required")
        raw_pargs = params.get("arguments")
        if raw_pargs is None:
            pargs: dict[str, Any] = {}
        elif not isinstance(raw_pargs, dict):
            return _error(request_id, -32602, "params.arguments must be an object")
        else:
            pargs = raw_pargs
        if pname == "plan_screenless_trip":
            text = (
                f"Create a trip from {pargs.get('origin', 'Delhi')} to {pargs.get('destination', 'Goa')} "
                f"with budget ₹{pargs.get('budget_rupees', '30000')} using create_trip, call "
                f"recommend_trip_packages(trip_id=...), hold options, call request_approval before any "
                f"confirm_*/book_activity, then verify get_ledger and issue_certificate."
            )
            return _result(
                request_id,
                {
                    "description": "Guided No-Screens trip planning prompt",
                    "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
                    "resultType": "complete",
                },
            )
        if pname == "financial_firewall_audit":
            tid = pargs.get("trip_id", "<trip_id>")
            text = (
                f"Run get_ledger(trip_id={tid!r}), issue_certificate(trip_id={tid!r}), and "
                f"verify_certificate to verify every posting sums to zero, the hash chain intact, "
                f"and the RSA-2048 signature valid."
            )
            return _result(
                request_id,
                {
                    "description": "Financial audit walkthrough",
                    "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
                    "resultType": "complete",
                },
            )
        return _error(request_id, -32602, f"unknown prompt: {pname}")
    if method in ("resources/list", "resources.list"):
        return _result(
            request_id,
            {"resources": _resources(principal), "cacheScope": "private", "ttlMs": 0, "resultType": "complete"},
        )
    if method in ("resources/templates/list", "resources.templates.list"):
        return _result(
            request_id,
            {"resourceTemplates": [], "cacheScope": "private", "ttlMs": 0, "resultType": "complete"},
        )
    if method in ("resources/read", "resources.read"):
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            return _error(request_id, -32602, "params.uri is required")
        if uri == "trip://firewall/invariants":
            payload = {
                "currency": config.CURRENCY,
                "arithmetic": "integer paise only (no float ledger balances)",
                "partition_identity": "budget_available + held + committed + refunds_pending + penalties_spent == initial_budget",
                "reconciliation_identity": "spent + unallocated == initial_budget",
                "approval_gate": "single-use token bound to trip, action, target, price, and TTL (optional spoken voice_pin)",
                "signing": "RSA-2048 / SHA-256 canonical JSON certificate + hash-chained journal entries",
            }
            return _result(
                request_id,
                {
                    "contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(payload, indent=2)}],
                    "cacheScope": "private",
                    "ttlMs": 0,
                    "resultType": "complete",
                },
            )
        if uri == "trip://xray/snapshot":
            # MCP has no x-principal header. In public/no-auth mode this resource
            # is advertised and must therefore be readable by an ordinary MCP
            # client; with an identity it stays scoped to that traveller. Only
            # an auth-required deployment without a principal is refused.
            if principal is None and not config.XRAY_GLOBAL and config.is_auth_required():
                return _error(
                    request_id,
                    -32001,
                    "an identity is required to read the x-ray snapshot; authenticate "
                    "so the snapshot can be scoped to your trips",
                )
            return _result(
                request_id,
                {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(
                                xray.snapshot(principal=principal), indent=2, default=str
                            ),
                        }
                    ],
                    "cacheScope": "private",
                    "ttlMs": 0,
                    "resultType": "complete",
                },
            )
        return _error(request_id, -32602, f"resource not found: {uri}")
    if method in ("tools/list", "tools.list"):
        return _result(
            request_id,
            {"tools": tools.list_tools(), "cacheScope": "private", "ttlMs": 0, "resultType": "complete"},
        )
    if method in ("tools/call", "tools.call"):
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _error(request_id, -32602, "params.name is required")
        if name not in tools.TOOLS:
            # An unknown tool is a protocol-level miss, not a tool that ran and
            # failed: -32601 is what an MCP client can branch on.
            return _error(
                request_id,
                -32601,
                f"unknown tool: {name}",
                {"unknownTool": name, "knownTools": sorted(tools.TOOLS)},
            )
        raw_args = params.get("arguments")
        try:
            if raw_args is not None and not isinstance(raw_args, dict):
                raise InvalidInput("arguments must be an object")
            payload = tools.call_tool(
                name, {} if raw_args is None else raw_args, principal=principal
            )
        except ToolError as exc:
            return _result(
                request_id,
                {
                    "content": [{"type": "text", "text": _format_tool_error_text(exc)}],
                    "structuredContent": exc.to_payload(),
                    "isError": True,
                    "resultType": "complete",
                },
            )
        except Exception as exc:  # never leak a stack trace to the agent
            return _result(
                request_id,
                {
                    "content": [{"type": "text", "text": f"InternalError: {exc}"}],
                    "structuredContent": {"code": "InternalError", "message": str(exc)},
                    "isError": True,
                    "resultType": "complete",
                },
            )
        return _result(
            request_id,
            {
                "content": [{"type": "text", "text": json.dumps(payload, indent=2, default=str)}],
                "structuredContent": payload,
                "isError": False,
                "resultType": "complete",
            },
        )
    return _error(request_id, -32601, f"method not found: {method}")


def handle_payload(payload: Any, principal: str | None = None) -> Any:
    """Handle a single request or a JSON-RPC batch."""
    if isinstance(payload, list):
        if not payload:
            return _error(None, -32600, "invalid request")
        responses = [handle(item, principal=principal) for item in payload]
        return [r for r in responses if r is not None]
    return handle(payload, principal=principal)
