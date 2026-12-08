"""Regressions for the two black-box QA passes.

Every test here corresponds to a defect that was observed against the live MCP
server: the 22 findings from the first evaluation, plus the three bypasses and
friction points from the independent second report. They are grouped by
behaviour rather than by report line so a failure names the contract that broke.
"""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from app import certificate, config, db, tools, trust_voice, xray
from app.errors import (
    InvalidInput,
    InvalidState,
    NotApproved,
    NotFound,
    OverBudget,
    ToolError,
)
from app.main import app
from app.money import rupees_to_paise

TRIP_START = "2030-05-01"
TRIP_END = "2030-05-04"
FLIGHT_ITEM = "DG101"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _call(name: str, **args):
    return tools.call_tool(name, args)


def _trip(
    user: str = "anna",
    *,
    origin: str = "Delhi",
    destination: str = "Mumbai",
    budget: int = 40_000,
    start: str = TRIP_START,
    end: str = TRIP_END,
    preferences: dict | None = None,
) -> str:
    args: dict = {
        "user_id": user,
        "origin": origin,
        "destination": destination,
        "start_date": start,
        "end_date": end,
        "budget_rupees": budget,
    }
    if preferences is not None:
        args["preferences"] = preferences
    return _call("create_trip", **args)["trip_id"]


def _hold_flight(trip_id: str) -> dict:
    flights = _call("search_flights", trip_id=trip_id)
    quote = next(i for i in flights["ranked"] if i["item_id"] == FLIGHT_ITEM)["quote_id"]
    return _call("hold_flight", trip_id=trip_id, quote_id=quote)


def _approve(trip_id: str, action: str, target_id: str, **extra) -> dict:
    return _call(
        "request_approval",
        trip_id=trip_id,
        action=action,
        target_id=target_id,
        **extra,
    )


def _token(trip_id: str, action: str, target_id: str, **extra) -> str:
    return _approve(trip_id, action, target_id, **extra)["approval_token"]


def _hold_hotel(trip_id: str, index: int = 0) -> dict:
    hotels = _call("search_hotels", trip_id=trip_id)
    return _call("hold_hotel", trip_id=trip_id, quote_id=hotels["ranked"][index]["quote_id"])


# --------------------------------------------------------------------------- #
# Money parsing, spoken amounts, and ledger field parity
# --------------------------------------------------------------------------- #

def test_budget_shorthand_parses_exactly(env):
    assert rupees_to_paise("75k") == 7_500_000
    assert rupees_to_paise("1.5 lakh") == 15_000_000
    assert rupees_to_paise("2 crore") == 2_000_000_000
    assert rupees_to_paise("40000.50") == 4_000_050

    with pytest.raises(Exception):
        rupees_to_paise("75k500")


def test_conflicting_budget_spellings_are_refused(env):
    with pytest.raises(InvalidInput) as exc:
        _call(
            "create_trip",
            user_id="conflict",
            origin="Delhi",
            destination="Mumbai",
            start_date=TRIP_START,
            end_date=TRIP_END,
            budget_rupees=40_000,
            budget_paise=9_999_999,
        )
    assert "conflicting budget" in exc.value.message

    # The same amount written twice is not a conflict.
    trip_id = _call(
        "create_trip",
        user_id="same",
        origin="Delhi",
        destination="Mumbai",
        start_date=TRIP_START,
        end_date=TRIP_END,
        budget_rupees=40_000,
        budget_paise=4_000_000,
    )["trip_id"]
    assert _call("get_trip", trip_id=trip_id)["budget_paise"] == 4_000_000


def test_phonetic_amount_uses_words_not_digit_soup(env):
    spoken = trust_voice.phonetic_amount(1_750_000)
    assert "seventeen thousand five hundred" in spoken
    assert "500" not in spoken.split("(", 1)[1]

    # Whole twin magnitudes are disambiguated with spoken words, not digits: a
    # TTS must read 17,000 back as seventeen thousand, and the contrast names
    # the magnitude it is not.
    twin = trust_voice.phonetic_amount(1_700_000)
    assert "seventeen thousand, not seventy thousand" in twin
    assert "one-seven" not in twin
    eighteens = trust_voice.phonetic_amount(1_800_000)
    assert "eighteen thousand, not eighty thousand" in eighteens
    small = trust_voice.phonetic_amount(150_000)
    assert "five hundred" in small and "1500" not in small.split("(", 1)[1]


def test_update_budget_refuses_conflicting_totals(env):
    trip_id = _trip()
    with pytest.raises(InvalidInput):
        _call("update_budget", trip_id=trip_id, budget_rupees=60_000, delta_rupees=5_000)


def test_money_keys_have_formatted_mirrors_and_spendable_alias(env):
    trip_id = _trip()
    _hold_flight(trip_id)
    money = _call("get_budget", trip_id=trip_id)["money"]

    for key in ("held", "committed", "penalties", "refunds_pending", "refunds_settled"):
        assert key in money, f"{key} exists only as _paise"
    assert money["spendable_paise"] == money["available_paise"]
    assert money["unallocated_paise"] >= money["spendable_paise"] + money["held_paise"]
    assert "cumulative" in money["refunds_settled_note"]

    spoken = _call("get_budget", trip_id=trip_id)["spoken"]
    assert "spendable" in spoken.lower()
    assert "on hold" in spoken.lower()


# --------------------------------------------------------------------------- #
# Dates and search-shape consistency
# --------------------------------------------------------------------------- #

def test_past_dates_and_defaults_are_reported_not_hidden(env):
    past = _call(
        "create_trip",
        user_id="past",
        origin="Delhi",
        destination="Mumbai",
        start_date="2020-01-01",
        end_date="2020-01-04",
        budget_rupees=40_000,
    )
    assert any("in the past" in warning for warning in past["date_warnings"])
    assert "Note:" in past["spoken"]

    defaulted = _call("create_trip", user_id="default", origin="Delhi", destination="Mumbai")
    assert defaulted["start_date_defaulted"] is True
    assert any("defaulted" in warning for warning in defaulted["date_warnings"])

    past_search = _call(
        "search_flights", origin="Delhi", destination="Mumbai", depart_date="2020-01-01"
    )
    assert past_search["date_warnings"]


def test_search_results_flag_affordability_and_resolved_codes(env):
    trip_id = _trip(budget=40_000)
    flights = _call("search_flights", trip_id=trip_id)
    assert all(isinstance(item["affordable"], bool) for item in flights["ranked"])
    assert all("affordable" in item for item in flights["ranked"])

    hotels = _call("search_hotels", trip_id=trip_id)
    assert hotels["matched_count"] == len(hotels["ranked"])

    activities = _call("search_activities", trip_id=trip_id)
    assert {"affordable_item_ids", "unallocated_budget", "unallocated_budget_paise"} <= set(activities)
    assert all("affordable" in item for item in activities["ranked"])

    stateless = _call(
        "search_flights", origin="Bombay", destination="Goa", depart_date=TRIP_START
    )
    assert stateless["query"]["origin_code"] == "BOM"
    assert stateless["query"]["destination_code"] == "GOI"


def test_hotel_preference_filter_explains_count(env):
    trip_id = _trip(
        destination="Goa",
        budget=60_000,
        preferences={"min_hotel_rating": 5},
    )
    hotels = _call("search_hotels", trip_id=trip_id)
    assert hotels["matched_count"] == len(hotels["ranked"])
    assert hotels["count"] >= hotels["matched_count"]


# --------------------------------------------------------------------------- #
# Booking lifecycle: no-op swaps, final targets, status, held cancellation
# --------------------------------------------------------------------------- #

def test_same_item_change_is_refused_and_charges_no_fee(env):
    trip_id = _trip()
    held = _hold_hotel(trip_id)
    _call(
        "confirm_hotel",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_token(trip_id, "confirm_hotel", held["booking_id"]),
    )
    same_quote = next(
        h["quote_id"]
        for h in _call("search_hotels", trip_id=trip_id)["ranked"]
        if h["item_id"] == held["item_id"]
    )

    with pytest.raises(InvalidInput) as exc:
        _approve(trip_id, "change_hotel", same_quote)
    assert "same hotel" in exc.value.message

    money = _call("get_budget", trip_id=trip_id)["money"]
    assert money["penalties_paise"] == 0


def test_over_budget_change_is_refused_before_a_token_is_issued(env):
    trip_id = _trip(budget=19_000)
    hotels = _call("search_hotels", trip_id=trip_id)["ranked"]
    cheap = min(hotels, key=lambda h: h["price_paise"])
    pricey = max(hotels, key=lambda h: h["price_paise"])

    held = _call("hold_hotel", trip_id=trip_id, quote_id=cheap["quote_id"])
    _call(
        "confirm_hotel",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_token(trip_id, "confirm_hotel", held["booking_id"]),
    )

    # The saga would refuse this swap, so request_approval must refuse it too
    # instead of reading out a price the traveler cannot approve.
    with pytest.raises(OverBudget) as exc:
        _approve(trip_id, "change_hotel", pricey["quote_id"])
    assert exc.value.details.get("shortfall_paise", 0) > 0

    with db.transaction() as conn:
        minted = conn.execute(
            "SELECT COUNT(*) AS n FROM approvals WHERE trip_id = ? AND action = 'change_hotel'",
            (trip_id,),
        ).fetchone()["n"]
    assert minted == 0

    # Raising the budget makes the same swap approvable, and it still executes.
    _call("update_budget", trip_id=trip_id, budget_rupees=80_000)
    token = _token(trip_id, "change_hotel", pricey["quote_id"])
    changed = _call(
        "change_hotel", trip_id=trip_id, quote_id=pricey["quote_id"], approval_token=token
    )
    assert changed["new_booking"]["item_id"] == pricey["item_id"]


def test_approval_on_a_final_target_is_refused(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    _call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_token(trip_id, "confirm_flight", held["booking_id"]),
    )

    with pytest.raises(InvalidState):
        _approve(trip_id, "confirm_flight", held["booking_id"])

    cancelled = _call(
        "hold_hotel", trip_id=trip_id, quote_id=_call("search_hotels", trip_id=trip_id)["ranked"][0]["quote_id"]
    )
    _call(
        "cancel_hotel",
        trip_id=trip_id,
        booking_id=cancelled["booking_id"],
        approval_token=_token(trip_id, "cancel_hotel", cancelled["booking_id"]),
    )
    with pytest.raises(Exception) as exc:
        _approve(trip_id, "cancel_hotel", cancelled["booking_id"])
    assert getattr(exc.value, "code", "") == "AlreadyFinal"


def test_held_booking_cancel_speaks_about_release(env):
    trip_id = _trip()
    held = _hold_hotel(trip_id)
    result = _call(
        "cancel_hotel",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_token(trip_id, "cancel_hotel", held["booking_id"]),
    )

    spoken = result["spoken"].lower()
    assert "released the hold" in spoken
    assert "0 refunded" not in spoken


def test_trip_status_tracks_bookings(env):
    trip_id = _trip()
    assert _call("get_trip", trip_id=trip_id)["status"] == "planning"

    held = _hold_flight(trip_id)
    assert _call("get_trip", trip_id=trip_id)["status"] == "booked"

    _call(
        "cancel_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_token(trip_id, "cancel_flight", held["booking_id"]),
    )
    assert _call("get_trip", trip_id=trip_id)["status"] == "planning"


# --------------------------------------------------------------------------- #
# Certificates and mental-model diff
# --------------------------------------------------------------------------- #

def test_certificate_export_is_inline_and_verifiable(env):
    trip_id = _trip()
    issued = _call("issue_certificate", trip_id=trip_id)
    exported = _call("export_certificate", trip_id=trip_id)

    assert exported["delivery"] == "inline"
    assert exported["certificate"]["signature_b64"] == issued["signature_b64"]
    assert exported["certificate"]["payload"]["money"]["initial_budget_paise"] == 4_000_000
    assert exported["verified_locally"] is True

    good = _call(
        "verify_certificate",
        payload=issued["payload"],
        signature_b64=issued["signature_b64"],
    )
    assert good["valid"] is True and good["ok"] is True and good["status"] == "valid"

    tampered = json.loads(json.dumps(issued["payload"]))
    tampered["statement"] = "edited"
    bad = _call(
        "verify_certificate",
        payload=tampered,
        signature_b64=issued["signature_b64"],
    )
    assert bad["valid"] is False and bad["ok"] is False and bad["status"] == "invalid"


def test_second_certificate_tracks_the_new_chain_state(env):
    trip_id = _trip()
    first = _call("issue_certificate", trip_id=trip_id)
    assert first["payload"]["line_items"] == []

    _hold_flight(trip_id)
    second = _call("issue_certificate", trip_id=trip_id)

    assert second["certificate_id"] != first["certificate_id"]
    assert len(second["payload"]["line_items"]) == 1
    assert second["payload"]["ledger"]["chain_length"] > first["payload"]["ledger"]["chain_length"]
    assert second["public_key_pem"] == first["public_key_pem"]

    # Both signatures are valid against the same pinned server key, so a second
    # certificate cannot silently replace the trust root.
    for issued in (first, second):
        checked = _call(
            "verify_certificate",
            payload=issued["payload"],
            signature_b64=issued["signature_b64"],
        )
        assert checked["valid"] is True and checked["trusted_key"] is True

    assert first["payload"]["ledger"]["chain_head_sha256"] != second["payload"]["ledger"]["chain_head_sha256"]


def test_rogue_public_key_cannot_validate_a_forged_certificate(env):
    trip_id = _trip()
    issued = _call("issue_certificate", trip_id=trip_id)

    rogue = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rogue_pem = rogue.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    forged = {**issued["payload"], "forged": "rogue"}
    signature = base64.b64encode(
        rogue.sign(certificate.canonical(forged).encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    ).decode("ascii")

    result = _call(
        "verify_certificate",
        payload=forged,
        signature_b64=signature,
        public_key_pem=rogue_pem.decode("ascii"),
    )
    assert result["valid"] is False
    assert result["trusted_key"] is False
    assert "trusted signing key" in result["reason"]


def test_mental_model_snapshot_speaks_the_equation(env):
    trip_id = _trip()
    _hold_flight(trip_id)
    model = _call("sync_mental_model", trip_id=trip_id)

    equation = model["snapshot"]["spoken_equation"]
    assert equation.startswith("Budget ₹")
    assert "equals" in equation
    assert len(equation) < 200  # a chain hash used to leak in here

    with pytest.raises(NotFound):
        _call("sync_mental_model", trip_id=trip_id, switch_branch="NeverSaved")


# --------------------------------------------------------------------------- #
# PIN, PROCL and lockout
# --------------------------------------------------------------------------- #

def test_pin_replacement_requires_the_current_pin(env):
    trip_id = _trip()
    _call("set_voice_pin", trip_id=trip_id, voice_pin="4821")

    with pytest.raises(NotApproved):
        _call("set_voice_pin", trip_id=trip_id, voice_pin="8888")

    _call("set_voice_pin", trip_id=trip_id, voice_pin="8888", current_pin="4821")
    assert _call("get_trip", trip_id=trip_id)["voice_pin_enabled"] is True


def test_pin_and_its_proof_are_redacted_from_the_reject_log(env):
    trip_id = _trip()
    _call("set_voice_pin", trip_id=trip_id, voice_pin="4821")

    with pytest.raises(NotApproved):
        _call("set_voice_pin", trip_id=trip_id, voice_pin="8888", current_pin="0000")

    rejected = (env / "data" / "rejected_actions.jsonl").read_text(encoding="utf-8")
    assert "0000" not in rejected
    assert "8888" not in rejected
    assert "****" in rejected


def test_pin_cannot_be_changed_during_a_lockout(env):
    trip_id = _trip()
    _call("set_voice_pin", trip_id=trip_id, voice_pin="4821")
    held = _hold_flight(trip_id)
    token = _token(trip_id, "confirm_flight", held["booking_id"])

    for _ in range(config.APPROVAL_MAX_FAILURES):
        with pytest.raises(NotApproved):
            _call(
                "confirm_flight",
                trip_id=trip_id,
                booking_id=held["booking_id"],
                approval_token=token,
                voice_pin="9999",
            )

    with pytest.raises(NotApproved) as exc:
        _call("set_voice_pin", trip_id=trip_id, voice_pin="0000", current_pin="4821")
    assert exc.value.details.get("retry_after_seconds")


def test_echo_failures_void_only_that_approval(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    token = _token(trip_id, "confirm_flight", held["booking_id"], require_echo=True)

    for _ in range(config.APPROVAL_MAX_FAILURES):
        with pytest.raises(ToolError):
            _call(
                "confirm_flight",
                trip_id=trip_id,
                booking_id=held["booking_id"],
                approval_token=token,
                spoken_echo="wrong words",
            )

    # The trip is not money-locked: a fresh approval is still issued.
    assert _approve(trip_id, "confirm_flight", held["booking_id"])["approval_token"]


def test_procl_cue_is_required_even_with_echoseal(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    approval = _approve(
        trip_id,
        "confirm_flight",
        held["booking_id"],
        require_echo=True,
        require_procl=True,
    )
    rupees = int(approval["amount_paise"]) // 100
    cue = (approval.get("procl_lock") or {}).get("challenge_words") or "west coast"

    with pytest.raises(NotApproved) as exc:
        _call(
            "confirm_flight",
            trip_id=trip_id,
            booking_id=held["booking_id"],
            approval_token=approval["approval_token"],
            spoken_echo=f"{rupees} Mumbai",
        )
    assert exc.value.details.get("code") == "ProclRequired"

    confirmed = _call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=approval["approval_token"],
        spoken_echo=f"{rupees} Mumbai {cue}",
    )
    assert confirmed["status"] == "confirmed"


def test_spoken_self_correction_uses_the_last_amount(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    approval = _approve(trip_id, "confirm_flight", held["booking_id"], require_echo=True)
    rupees = int(approval["amount_paise"]) // 100

    confirmed = _call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=approval["approval_token"],
        spoken_echo=f"not 500, {rupees} Mumbai",
    )
    assert confirmed["status"] == "confirmed"


# --------------------------------------------------------------------------- #
# Tenant scoping, MCP sessions and protocol honesty
# --------------------------------------------------------------------------- #

def test_xray_snapshot_is_scoped_to_one_principal(env):
    _trip("anna")
    _trip("bob")

    mine = xray.snapshot(principal="anna")
    assert mine["viewer"] == "anna"
    assert mine["trips"]
    assert all(trip["user_id"] == "anna" for trip in mine["trips"])
    assert all(mine["selected_trip_id"] != trip["trip_id"] for trip in xray.snapshot(principal="bob")["trips"] if trip["user_id"] == "bob")


def test_http_reads_require_an_identity_and_scope_the_answer(env, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    trip_id = _trip("Asha")

    with TestClient(app) as client:
        assert client.get(f"/money/{trip_id}").status_code == 401
        assert (
            client.get(f"/money/{trip_id}", headers={"x-principal": "Bob"}).status_code == 403
        )
        assert (
            client.get(f"/money/{trip_id}", headers={"x-principal": "Asha"}).status_code == 200
        )
        assert client.get("/xray/state").status_code == 401


def test_mcp_session_id_is_bound_to_its_principal(env, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    with TestClient(app) as client:
        init = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            headers={"x-principal": "anna"},
        )
        session_id = init.headers.get("mcp-session-id")
        assert session_id

        stolen = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={"x-principal": "bob", "Mcp-Session-Id": session_id},
        )
        assert stolen.status_code == 403

        unknown = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            headers={"Mcp-Session-Id": "mcp_deadbeef"},
        )
        assert unknown.status_code == 404


def test_protocol_downgrade_is_explained(env):
    with TestClient(app) as client:
        init = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2026-07-28"},
            },
            headers={"Authorization": "Bearer dev-token"},
        ).json()["result"]

    assert init["protocolVersion"] == "2025-11-25"
    assert init["_meta"]["requestedProtocolVersion"] == "2026-07-28"
    assert init["_meta"]["negotiatedProtocolVersion"] == "2025-11-25"
    assert "2026-07-28" in init["_meta"]["supportedVersions"]


# --------------------------------------------------------------------------- #
# Tool descriptions must state the limits the server enforces
# --------------------------------------------------------------------------- #

def test_tool_descriptions_document_ttls_and_guards(env):
    descriptions = {tool["name"]: tool["description"] for tool in tools.list_tools()}

    assert f"{config.HOLD_TTL_SECONDS} seconds" in descriptions["hold_flight"]
    assert f"{config.APPROVAL_TTL_SECONDS} seconds" in descriptions["request_approval"]
    assert f"{config.QUOTE_TTL_SECONDS} seconds" in descriptions["search_flights"]
    assert "TRIP_ALLOW_DEMO_RESET=1" in descriptions["reset_demo_data"]
    assert "AlreadyFinal" in descriptions["settle_refund"]
    assert "current_pin" in descriptions["set_voice_pin"]
    schema = next(t["inputSchema"] for t in tools.list_tools() if t["name"] == "set_voice_pin")
    assert "current_pin" in schema["properties"]
