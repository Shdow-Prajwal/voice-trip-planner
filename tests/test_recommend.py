"""Regression tests for deterministic recommendation explanations."""

from __future__ import annotations

from app import recommend


def test_flight_explanation_distinguishes_more_vs_less_expensive_runner_up():
    morning_pref = {"flight_preference": "morning"}
    items = [
        {
            "item_id": "DG101",
            "number": "DG101",
            "depart_at": "2026-05-01T09:00:00",
            "duration_minutes": 135,
            "duration_label": "2h 15m",
            "price_paise": 1_200_000,
            "price": "₹12,000",
        },
        {
            "item_id": "AI404",
            "number": "AI404",
            "depart_at": "2026-05-01T10:30:00",
            "duration_minutes": 130,
            "duration_label": "2h 10m",
            "price_paise": 1_250_000,
            "price": "₹12,500",
        },
    ]
    res_more = recommend.rank_flights(items, morning_pref)
    assert res_more["recommended"]["item_id"] == "DG101"
    assert "₹500 more" in res_more["explanation"]

    cheaper_runner = [
        items[0],
        {
            **items[1],
            "item_id": "SG909",
            "number": "SG909",
            "depart_at": "2026-05-01T21:00:00",
            "price_paise": 1_150_000,
            "price": "₹11,500",
        },
    ]
    res_less = recommend.rank_flights(cheaper_runner, morning_pref)
    assert res_less["recommended"]["item_id"] == "DG101"
    assert "₹500 less" in res_less["explanation"]
