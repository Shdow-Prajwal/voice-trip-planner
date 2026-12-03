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


def test_hotel_explanation_lists_up_to_three_options():
    hotels = [
        {
            "item_id": "H1",
            "name": "Cedar Inn",
            "area": "Midtown",
            "rating": 3.8,
            "nights": 3,
            "price_paise": 300_000,
            "price": "₹3,000",
            "price_per_night": "₹1,000",
            "cancellation_fee_paise": 0,
            "cancellation_fee": "₹0",
        },
        {
            "item_id": "H2",
            "name": "Maple Stay",
            "area": "Downtown",
            "rating": 4.2,
            "nights": 3,
            "price_paise": 450_000,
            "price": "₹4,500",
            "price_per_night": "₹1,500",
            "cancellation_fee_paise": 0,
            "cancellation_fee": "₹0",
        },
        {
            "item_id": "H3",
            "name": "Oak Grand",
            "area": "Center",
            "rating": 4.5,
            "nights": 3,
            "price_paise": 600_000,
            "price": "₹6,000",
            "price_per_night": "₹2,000",
            "cancellation_fee_paise": 0,
            "cancellation_fee": "₹0",
        },
    ]
    res = recommend.rank_hotels(hotels, {"hotel_tier": "mid"})
    exp = res["explanation"]
    assert "Cedar Inn" in exp
    assert "Maple Stay" in exp
    assert "Option 3 is Oak Grand" in exp
