"""Unit tests: OandaBroker order payloads and order lookup (fakes only).

Covers the parts of the adapter that decide whether an order can hurt:
reduce-only closes, SL/TP price precision, a FOK order OANDA cancelled, and
the client-ID lookup used when a submission's outcome is unknown.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from oandapyV20.exceptions import V20Error

from fx_ai_trading.adapters.broker.oanda import OandaBroker, format_price
from fx_ai_trading.adapters.broker.oanda_api_client import OandaAPIClient
from fx_ai_trading.adapters.broker.paper import PaperBroker
from fx_ai_trading.domain.broker import OrderRequest

_FILL: dict[str, Any] = {
    "orderCreateTransaction": {"id": "100"},
    "orderFillTransaction": {"orderID": "100", "units": "1000", "price": "1.1"},
}


def _broker(*responses: Any) -> tuple[OandaBroker, MagicMock]:
    api = MagicMock()
    api.request.side_effect = list(responses)
    client = OandaAPIClient(access_token="tok", environment="practice", api=api)
    return OandaBroker(account_id="acc", access_token="tok", api_client=client), api


def _request(**overrides: Any) -> OrderRequest:
    base: dict[str, Any] = {
        "client_order_id": "CID1",
        "account_id": "acc",
        "instrument": "USD_JPY",
        "side": "long",
        "size_units": 1000,
    }
    return OrderRequest(**{**base, **overrides})


def _sent_order(api: MagicMock) -> dict[str, Any]:
    return api.request.call_args_list[0].args[0].data["order"]


class TestPositionFill:
    def test_reduce_only_request_cannot_open(self) -> None:
        broker, api = _broker(_FILL)
        broker.place_order(_request(reduce_only=True))
        assert _sent_order(api)["positionFill"] == "REDUCE_ONLY"

    def test_entry_keeps_default(self) -> None:
        broker, api = _broker(_FILL)
        broker.place_order(_request())
        assert _sent_order(api)["positionFill"] == "DEFAULT"


class TestPricePrecision:
    def test_jpy_pair_uses_three_decimals(self) -> None:
        broker, api = _broker(_FILL)
        broker.place_order(_request(sl=149.123456, tp=151.98765))
        order = _sent_order(api)
        assert order["stopLossOnFill"]["price"] == "149.123"
        assert order["takeProfitOnFill"]["price"] == "151.988"

    def test_other_pairs_use_five_decimals(self) -> None:
        assert format_price("EUR_USD", 1.1234567) == "1.12346"


def test_order_cancelled_by_broker_is_not_a_fill() -> None:
    """The broker SL fired first: nothing left to reduce, so OANDA cancels."""
    broker, _ = _broker(
        {
            "orderCreateTransaction": {"id": "7"},
            "orderCancelTransaction": {"orderID": "7", "reason": "POSITION_CLOSEOUT_FAILED"},
        }
    )
    result = broker.place_order(_request(reduce_only=True))
    assert (result.status, result.filled_units) == ("cancelled", 0)
    assert result.message == "POSITION_CLOSEOUT_FAILED"


class TestFindOrder:
    def test_filled_order_reports_units_and_price_from_the_fill(self) -> None:
        broker, api = _broker(
            {"order": {"id": "7", "state": "FILLED", "fillingTransactionID": "8"}},
            {"transaction": {"id": "8", "units": "-900", "price": "150.250"}},
        )
        result = broker.find_order("CID1")
        assert result is not None
        assert (result.status, result.filled_units, result.fill_price) == ("filled", 900, 150.25)
        assert "@CID1" in str(api.request.call_args_list[0].args[0])

    def test_cancelled_order(self) -> None:
        broker, _ = _broker({"order": {"id": "7", "state": "CANCELLED"}})
        result = broker.find_order("CID1")
        assert result is not None and result.status == "cancelled"

    def test_unknown_order_is_none(self) -> None:
        broker, _ = _broker(V20Error(404, '{"errorMessage": "not found"}'))
        assert broker.find_order("CID1") is None

    def test_other_errors_are_not_reported_as_absent(self) -> None:
        broker, _ = _broker(V20Error(503, '{"errorMessage": "unavailable"}'))
        with pytest.raises(V20Error):
            broker.find_order("CID1")

    def test_unrecognised_state_raises(self) -> None:
        broker, _ = _broker({"order": {"id": "7", "state": "???"}})
        with pytest.raises(RuntimeError):
            broker.find_order("CID1")


class TestPaperReduceOnly:
    def test_never_opens_a_position(self) -> None:
        broker = PaperBroker(nominal_price=150.0)
        broker.place_order(_request(side="short", reduce_only=True))
        assert broker.get_positions("acc") == []

    def test_reduces_without_flipping(self) -> None:
        broker = PaperBroker(nominal_price=150.0)
        broker.place_order(_request())
        broker.place_order(_request(side="short", size_units=400, reduce_only=True))
        (left,) = broker.get_positions("acc")
        assert (left.side, left.units) == ("long", 600)
        broker.place_order(_request(side="short", size_units=5000, reduce_only=True))
        assert broker.get_positions("acc") == []
