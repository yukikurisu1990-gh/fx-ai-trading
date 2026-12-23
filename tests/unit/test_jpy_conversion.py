"""Unit tests: quote currency -> JPY rate, with no fallback rate."""

from __future__ import annotations

import pytest

from fx_ai_trading.services.jpy_conversion import quote_to_jpy_rate

_PRICES = {
    "USD_JPY": 150.0,
    "AUD_JPY": 100.0,
    "CHF_JPY": 170.0,
    "GBP_USD": 1.25,
    "USD_CAD": 1.5,
}


@pytest.mark.parametrize(
    ("instrument", "expected"),
    [
        ("EUR_JPY", 1.0),
        ("EUR_USD", 150.0),
        ("EUR_AUD", 100.0),
        ("EUR_CHF", 170.0),
        ("EUR_GBP", 150.0 * 1.25),
        ("AUD_CAD", 150.0 / 1.5),
    ],
)
def test_rate_per_quote_currency(instrument: str, expected: float) -> None:
    assert quote_to_jpy_rate(instrument, _PRICES.get) == pytest.approx(expected)


@pytest.mark.parametrize(
    "prices",
    [
        {},
        {"USD_JPY": 150.0},  # no CAD leg
        {"USD_CAD": 1.5},  # no USD_JPY leg
        {"USD_JPY": 0.0, "USD_CAD": 1.5},
        {"USD_JPY": float("nan"), "USD_CAD": 1.5},
        {"USD_JPY": 150.0, "USD_CAD": float("inf")},
    ],
)
def test_missing_or_invalid_leg_gives_none(prices: dict[str, float]) -> None:
    assert quote_to_jpy_rate("AUD_CAD", prices.get) is None


def test_malformed_instrument_gives_none() -> None:
    assert quote_to_jpy_rate("EURUSD", _PRICES.get) is None
