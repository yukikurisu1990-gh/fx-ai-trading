"""Contract tests: OandaBroker account_type behavior (M13a, 6.18).

Verifies OANDA-specific aspects of account_type enforcement:
  1. _verify_account_type_or_raise is called before any HTTP request
     in place_order (mocked client must not be touched on mismatch).
  2. CI must never construct an OandaBroker that would talk to a live
     endpoint: an explicit live-account broker is allowed in code paths
     for M13b gate testing, but place_order using a real network must
     not be exercised in CI.
  3. account_type and environment must describe the same account
     (demo <-> practice, live <-> live); a contradictory pair is refused at
     construction, and place_order re-checks against the environment the
     API client really talks to.

These contracts complement test_broker_account_type_assertion.py which
covers the cross-broker invariant; this file is OANDA-only.
"""

from __future__ import annotations

from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from fx_ai_trading.adapters.broker.oanda import OandaBroker
from fx_ai_trading.adapters.broker.oanda_api_client import OandaAPIClient
from fx_ai_trading.common.exceptions import AccountTypeMismatch, AccountTypeMismatchRuntime
from fx_ai_trading.domain.broker import OrderRequest

_DEMO_REQUEST = OrderRequest(
    client_order_id="01TEST000000000000010",
    account_id="acc-demo",
    instrument="EUR_USD",
    side="long",
    size_units=1000,
)

_FAKE_FILL_RESPONSE: dict = {
    "orderCreateTransaction": {"id": "100"},
    "orderFillTransaction": {
        "orderID": "100",
        "units": "1000",
        "price": "1.10000",
    },
}


def _make_broker(
    account_type: str = "demo", environment: str = "practice"
) -> tuple[OandaBroker, MagicMock]:
    fake_api = MagicMock()
    fake_api.request.return_value = _FAKE_FILL_RESPONSE
    api_client = OandaAPIClient(access_token="tok", environment=environment, api=fake_api)
    broker = OandaBroker(
        account_id="acc-1",
        access_token="tok",
        account_type=account_type,
        environment=environment,
        api_client=api_client,
    )
    return broker, fake_api


# ---------------------------------------------------------------------------
# place_order — verify-before-HTTP contract
# ---------------------------------------------------------------------------


class TestPlaceOrderVerifyBeforeHTTP:
    def test_demo_broker_demo_request_succeeds(self) -> None:
        broker, fake_api = _make_broker(account_type="demo")
        result = broker.place_order(_DEMO_REQUEST)
        assert result.status == "filled"
        assert fake_api.request.call_count == 1

    def test_runtime_mismatch_blocks_http_call(self) -> None:
        broker, fake_api = _make_broker(account_type="demo")
        _patch = patch.object(
            OandaBroker, "account_type", new_callable=PropertyMock, return_value="live"
        )
        with _patch, pytest.raises(AccountTypeMismatchRuntime):
            broker.place_order(_DEMO_REQUEST)
        fake_api.request.assert_not_called()

    def test_live_broker_with_live_expected_passes_assertion(self) -> None:
        broker, fake_api = _make_broker(account_type="live", environment="live")
        result = broker.place_order(_DEMO_REQUEST)
        assert result.status == "filled"
        fake_api.request.assert_called_once()


# ---------------------------------------------------------------------------
# environment / account_type coupling
# ---------------------------------------------------------------------------


class TestEnvironmentCoupling:
    @pytest.mark.parametrize(
        ("account_type", "environment"), [("demo", "live"), ("live", "practice")]
    )
    def test_contradictory_pair_is_refused(self, account_type: str, environment: str) -> None:
        with pytest.raises(AccountTypeMismatch):
            _make_broker(account_type=account_type, environment=environment)

    def test_injected_client_environment_is_checked(self) -> None:
        # The declared environment says practice, but the client that would
        # carry the order talks to live.
        live_client = OandaAPIClient(access_token="tok", environment="live", api=MagicMock())
        with pytest.raises(AccountTypeMismatch):
            OandaBroker(
                account_id="acc-1",
                access_token="tok",
                account_type="demo",
                environment="practice",
                api_client=live_client,
            )

    def test_client_switched_to_live_after_construction_blocks_orders(self) -> None:
        broker, _ = _make_broker()
        live_api = MagicMock()
        broker._api_client = OandaAPIClient(access_token="tok", environment="live", api=live_api)
        with pytest.raises(AccountTypeMismatchRuntime):
            broker.place_order(_DEMO_REQUEST)
        with pytest.raises(AccountTypeMismatchRuntime):
            broker.close_position("EUR_USD", "long")
        live_api.request.assert_not_called()

    def test_invalid_environment_rejected(self) -> None:
        with pytest.raises(ValueError, match="environment must be"):
            OandaAPIClient(access_token="tok", environment="staging")


# ---------------------------------------------------------------------------
# CI guard — live API key must not be exercised
# ---------------------------------------------------------------------------


class TestNoLiveCallsInCI:
    def test_default_init_does_not_make_http_request(self) -> None:
        # Constructing the broker (and underlying API) must not perform
        # any network I/O. We assert that no HTTP request happens just by
        # building the broker.
        fake_api = MagicMock()
        api_client = OandaAPIClient(access_token="tok", environment="practice", api=fake_api)
        OandaBroker(
            account_id="acc-1",
            access_token="tok",
            account_type="demo",
            environment="practice",
            api_client=api_client,
        )
        fake_api.request.assert_not_called()


# ---------------------------------------------------------------------------
# close_position — PositionClose primitive (hedging-mode safe)
# ---------------------------------------------------------------------------


_FAKE_LONG_CLOSE_RESPONSE: dict = {
    "longOrderFillTransaction": {
        "id": "200",
        "price": "159.500",
        "pl": "-355.0000",
    },
}

_FAKE_SHORT_CLOSE_RESPONSE: dict = {
    "shortOrderFillTransaction": {
        "id": "201",
        "price": "159.480",
        "pl": "12.0000",
    },
}


class TestClosePosition:
    def test_close_long_returns_price_pl_tx_id(self) -> None:
        broker, fake_api = _make_broker(account_type="demo")
        fake_api.request.return_value = _FAKE_LONG_CLOSE_RESPONSE
        price, pl, tx_id = broker.close_position("USD_JPY", "long")
        assert price == 159.500
        assert pl == -355.0
        assert tx_id == "200"
        fake_api.request.assert_called_once()

    def test_close_short_returns_price_pl_tx_id(self) -> None:
        broker, fake_api = _make_broker(account_type="demo")
        fake_api.request.return_value = _FAKE_SHORT_CLOSE_RESPONSE
        price, pl, tx_id = broker.close_position("USD_JPY", "short")
        assert price == 159.480
        assert pl == 12.0
        assert tx_id == "201"
        fake_api.request.assert_called_once()

    def test_close_invalid_side_raises(self) -> None:
        broker, fake_api = _make_broker(account_type="demo")
        with pytest.raises(ValueError, match="side must be 'long' or 'short'"):
            broker.close_position("USD_JPY", "flat")
        fake_api.request.assert_not_called()

    def test_close_missing_fill_raises(self) -> None:
        broker, fake_api = _make_broker(account_type="demo")
        fake_api.request.return_value = {}  # No longOrderFillTransaction
        with pytest.raises(RuntimeError, match="no fill transaction"):
            broker.close_position("USD_JPY", "long")

    def test_close_runtime_mismatch_blocks_http(self) -> None:
        broker, fake_api = _make_broker(account_type="demo")
        _patch = patch.object(
            OandaBroker, "account_type", new_callable=PropertyMock, return_value="live"
        )
        with _patch, pytest.raises(AccountTypeMismatchRuntime):
            broker.close_position("USD_JPY", "long")
        fake_api.request.assert_not_called()
