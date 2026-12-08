"""Regressions for the third live QA pass.

The first two suites cover the earlier reports. This one pins the defects from
the 8 Dec 2026 pass: the spoken price, a preference that reported as applied
but was not, the unusable xray resource, silent defaults, unvalidated
preferences, certificate verification shapes, stale capacity, date format
honesty, disruption prose, polymorphic approval targets, undocumented response
fields, and MCP protocol errors.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import config, recommend, tools
from app.errors import InvalidInput
from app.main import app

TRIP_START = "2030-05-01"
TRIP_END = "2030-05-04"
FLIGHT_ITEM = "DG101"


def _call(name: str, **args):
    return tools.call_tool(name, args)


def _trip(
    user: str = "anna",
    *,
    origin: str = "Delhi",
    destination: str = "Mumbai",
    budget: int | None = 40_000,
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
    }
    if budget is not None:
        args["budget_rupees"] = budget
    if preferences is not None:
        args["preferences"] = preferences
    return _call("create_trip", **args)["trip_id"]


def _hold_flight(trip_id: str) -> dict:
    flights = _call("search_flights", trip_id=trip_id)
    quote = next(i for i in flights["ranked"] if i["item_id"] == FLIGHT_ITEM)["quote_id"]
    return _call("hold_flight", trip_id=trip_id, quote_id=quote)


def _token(trip_id: str, action: str, target_id: str) -> str:
    return _call(
        "request_approval", trip_id=trip_id, action=action, target_id=target_id
    )["approval_token"]


def test_morning_preference_actually_wins_on_delhi_goa(env):
    trip_id = _trip(
        destination="Goa",
        budget=60_000,
        preferences={"flight_preference": "morning"},
    )
    flights = _call("search_flights", trip_id=trip_id)
    assert flights["preference_applied"] == "morning"
    assert flights["preference_satisfied"] is True

    recommended_hour = int(flights["recommended"]["depart_at"][11:13])
    assert recommended_hour < 12, "a morning request recommended an afternoon flight"

    # Every morning option must outrank every afternoon/evening option.
    morning_flags = [
        int(item["depart_at"][11:13]) < 12 for item in flights["ranked"]
    ]
    assert morning_flags == sorted(morning_flags, reverse=True)


def test_morning_preference_says_so_when_no_morning_flight_exists():
    items = [
        {
            "item_id": "AFTER1",
            "number": "AFTER1",
            "depart_at": "2030-05-01T14:00:00",
            "duration_minutes": 120,
            "duration_label": "2h 00m",
            "price_paise": 1_000_000,
            "price": "₹10,000",
        },
        {
            "item_id": "AFTER2",
            "number": "AFTER2",
            "depart_at": "2030-05-01T19:00:00",
            "duration_minutes": 130,
            "duration_label": "2h 10m",
            "price_paise": 1_100_000,
            "price": "₹11,000",
        },
    ]
    ranked = recommend.rank_flights(items, {"flight_preference": "morning"})
    assert ranked["preference_satisfied"] is False
    assert "no flight on this date departs in the morning" in ranked["explanation"].lower()


def test_xray_resource_is_readable_and_stable_from_a_plain_mcp_client(env, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    trip_id = _trip("anna")

    with TestClient(app) as client:
        listed = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "resources/list"},
        ).json()["result"]
        assert "trip://xray/snapshot" in {r["uri"] for r in listed["resources"]}

        body = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "resources/read",
            "params": {"uri": "trip://xray/snapshot"},
        }
        first = client.post("/mcp", json=body)
        second = client.post("/mcp", json=body)

    assert first.status_code == 200 and second.status_code == 200
    first_payload = json.loads(first.json()["result"]["contents"][0]["text"])
    second_payload = json.loads(second.json()["result"]["contents"][0]["text"])
    assert first_payload["selected_trip_id"] == trip_id
    assert first_payload["selected_trip_id"] == second_payload["selected_trip_id"]


def test_defaulted_budget_is_reported_like_defaulted_dates(env):
    defaulted = _call("create_trip", origin="Delhi", destination="Goa")
    assert defaulted["budget_defaulted"] is True
    assert defaulted["budget_warnings"] == [
        "no budget was given, so it defaulted to ₹50,000"
    ]
    assert "budget" in defaulted["spoken"].lower()


def test_impossible_preferences_are_refused_with_the_valid_range(env):
    with pytest.raises(InvalidInput) as rating:
        _call(
            "create_trip",
            origin="Delhi",
            destination="Goa",
            budget_rupees=50_000,
            preferences={"min_hotel_rating": 9},
        )
    assert rating.value.details.get("max_allowed") == 5

    with pytest.raises(InvalidInput):
        _call(
            "create_trip",
            origin="Delhi",
            destination="Goa",
            budget_rupees=50_000,
            preferences={"flight_preference": "midnight"},
        )

    with pytest.raises(InvalidInput):
        _call(
            "create_trip",
            origin="Delhi",
            destination="Goa",
            budget_rupees=50_000,
            preferences={"wifi": True},
        )

    with pytest.raises(InvalidInput):
        _call(
            "recommend_trip_packages",
            origin="Delhi",
            destination="Goa",
            budget_rupees=50_000,
            preferences={"min_hotel_rating": 0},
        )


def test_certificate_verification_accepts_the_exported_shapes(env):
    trip_id = _trip()
    _call("issue_certificate", trip_id=trip_id)
    exported = _call("export_certificate", trip_id=trip_id)

    from_certificate = _call("verify_certificate", certificate=exported["certificate"])
    assert from_certificate["valid"] is True
    assert from_certificate["accepted_as"] == "certificate_object"

    from_export = _call("verify_certificate", payload=exported)
    assert from_export["valid"] is True
    assert from_export["accepted_as"] == "export_result"

    tampered = json.loads(json.dumps(exported["certificate"]))
    tampered["payload"]["statement"] = "edited"
    bad = _call("verify_certificate", certificate=tampered)
    assert bad["valid"] is False and bad["status"] == "invalid"


def test_confirm_reports_live_capacity_not_the_pre_hold_snapshot(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    assert held["capacity_used"] == 1

    confirmed = _call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_token(trip_id, "confirm_flight", held["booking_id"]),
    )
    assert confirmed["capacity_used"] == 1
    assert confirmed["capacity_remaining"] == held["capacity_remaining"]

    searched = next(
        item
        for item in _call("search_flights", trip_id=trip_id)["ranked"]
        if item["item_id"] == FLIGHT_ITEM
    )
    assert searched["capacity_used"] == 1


def test_non_iso_dates_are_accepted_but_never_silent(env):
    slashed = _call(
        "create_trip",
        user_id="slashed",
        origin="Delhi",
        destination="Goa",
        start_date="20/12/2026",
        end_date="24/12/2026",
        budget_rupees=50_000,
    )
    assert slashed["start_date"] == "2026-12-20"
    assert any("not ISO" in warning for warning in slashed["date_warnings"])

    iso = _call(
        "create_trip",
        user_id="iso",
        origin="Delhi",
        destination="Goa",
        start_date="2026-12-20",
        end_date="2026-12-24",
        budget_rupees=50_000,
    )
    assert not any("not ISO" in warning for warning in iso.get("date_warnings", []))


def test_disruption_prose_and_enum_agree(env):
    trip_id = _trip(destination="Mumbai", budget=40_000)
    held = _hold_flight(trip_id)
    _call(
        "confirm_flight",
        trip_id=trip_id,
        booking_id=held["booking_id"],
        approval_token=_token(trip_id, "confirm_flight", held["booking_id"]),
    )

    # Prose says "flight delay or cancellation"; kind:'delay' is the flight kind.
    result = _call("simulate_disruption", trip_id=trip_id, kind="delay", delay_minutes=60)
    assert result["disruption"]["kind"] == "flight"
    assert result["disruption"]["delay_minutes"] == 60

    cancelled = _call("simulate_disruption", trip_id=trip_id, kind="cancellation")
    assert cancelled["disruption"]["kind"] == "flight"
    assert cancelled["disruption"]["cancelled"] is True

    descriptions = {tool["name"]: tool["description"] for tool in tools.list_tools()}
    assert "kind` selects which booking" in descriptions["simulate_disruption"]
    assert "not the disruption type" in descriptions["simulate_disruption"]


def test_approval_names_the_target_id_type(env):
    trip_id = _trip()
    held = _hold_flight(trip_id)
    approval = _call(
        "request_approval",
        trip_id=trip_id,
        action="confirm_flight",
        target_id=held["booking_id"],
    )
    assert approval["target_id_kind"] == "booking_id"
    assert "confirm_flight" in approval["target_id_help"]

    quote = _call("search_activities", trip_id=trip_id)["ranked"][0]["quote_id"]
    quote_approval = _call(
        "request_approval",
        trip_id=trip_id,
        action="book_activity",
        target_id=quote,
    )
    assert quote_approval["target_id_kind"] == "quote_id"


def test_undocumented_response_fields_are_described(env):
    descriptions = {tool["name"]: tool["description"] for tool in tools.list_tools()}
    for field in (
        "pareto_ids",
        "hdss_schedule",
        "stress_replay",
        "trap_flags",
        "date_warnings",
    ):
        assert field in descriptions["search_flights"]
    for field in (
        "procl_lock",
        "echo_challenge",
        "mandatory_disclosures",
        "target_id_kind",
    ):
        assert field in descriptions["request_approval"]
    assert "accepted_as" in descriptions["verify_certificate"]


def test_unknown_tool_and_protocol_version_are_protocol_errors(env):
    with TestClient(app) as client:
        unknown = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "teleport_trip", "arguments": {}},
            },
            headers={"Authorization": "Bearer dev-token"},
        ).json()
        assert unknown["error"]["code"] == -32601
        assert "teleport_trip" in unknown["error"]["message"]

        bad_version = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={
                "Authorization": "Bearer dev-token",
                "Mcp-Protocol-Version": "1999-01-01",
            },
        )
        assert bad_version.status_code == 400
        assert bad_version.json()["error"]["code"] == -32000
        assert "2025-11-25" in bad_version.json()["error"]["data"]["supportedVersions"]

        init = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}},
            headers={"Authorization": "Bearer dev-token"},
        ).json()["result"]
        assert "stateless" in init["instructions"]
