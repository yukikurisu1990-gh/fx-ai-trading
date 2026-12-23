"""Unit tests: run_exit_gate when closing goes wrong, and the timed flat.

Covers E6-E9 (reduce-only closes, forced closes without a quote, failure
isolation, broker-side verification), the NY 17:00 rule applied per position,
and the ``OandaBarFeed`` idle callback that drives it between bars.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from fx_ai_trading.adapters.price_feed import oanda_bar_feed
from fx_ai_trading.common.clock import FixedClock
from fx_ai_trading.common.exceptions import AccountTypeMismatchRuntime
from fx_ai_trading.domain.broker import BrokerPosition, OrderRequest, OrderResult
from fx_ai_trading.domain.price_feed import Quote
from fx_ai_trading.services.exit_gate_runner import run_exit_gate
from fx_ai_trading.services.exit_policy import ExitPolicyService
from fx_ai_trading.services.session_close import SessionClosePolicy
from fx_ai_trading.services.state_manager import OpenPositionInfo
from fx_ai_trading.supervisor.supervisor import Supervisor

# Wednesday, 10 minutes before NY 17:00 EDT.
_BEFORE_CLOSE = datetime(2026, 6, 10, 20, 50, tzinfo=UTC)
_MIDDAY = datetime(2026, 6, 10, 15, 0, tzinfo=UTC)
_STOP = {"emergency_stop": True}


class _Broker:
    account_type = "demo"

    def __init__(self, *, held: Any = None, result: Any = None) -> None:
        self._held = held
        self._result = result
        self.requests: list[OrderRequest] = []

    def get_positions(self, _account_id: str) -> list[BrokerPosition]:
        if isinstance(self._held, Exception):
            raise self._held
        return self._held

    def place_order(self, request: OrderRequest) -> OrderResult:
        self.requests.append(request)
        if isinstance(self._result, Exception):
            raise self._result
        status, units = self._result or ("filled", request.size_units)
        return OrderResult(request.client_order_id, "bk", status, units, 150.0)


def _position(instrument: str = "USD_JPY", opened: datetime = _MIDDAY) -> OpenPositionInfo:
    return OpenPositionInfo(
        order_id=f"o-{instrument}",
        instrument=instrument,
        side="long",
        units=1000,
        avg_price=150.0,
        open_time_utc=opened,
    )


def _held(units: int = 1000, side: str = "long") -> BrokerPosition:
    return BrokerPosition("USD_JPY", side, units, 150.0, 0.0)


def _run(broker: _Broker, *, now: datetime = _MIDDAY, positions=None, feed=None, **kwargs: Any):
    sm = MagicMock()
    sm.open_position_details.return_value = positions or [_position()]
    clock = FixedClock(now)
    results = run_exit_gate(
        broker=broker,
        account_id="acc",
        clock=clock,
        state_manager=sm,
        exit_policy=ExitPolicyService(),
        quote_feed=feed or (lambda _i: 150.0),
        **kwargs,
    )
    return results, sm


class _BrokenFeed:
    def get_quote(self, _instrument: str) -> Quote:
        raise ConnectionError("no quote")


class TestCloseOrder:
    def test_close_is_reduce_only(self) -> None:
        broker = _Broker()
        results, sm = _run(broker, context=_STOP)
        assert results[0].outcome == "closed"
        assert broker.requests[0].reduce_only is True
        sm.on_close.assert_called_once()

    @pytest.mark.parametrize(
        ("result", "outcome"),
        [
            # The broker-side SL fired first, so there was nothing to reduce.
            (("cancelled", 0), "broker_rejected"),
            (("filled", 400), "partial_fill"),
            (TimeoutError("read timed out"), "broker_error"),
        ],
    )
    def test_unconfirmed_close_is_not_recorded(self, result: Any, outcome: str) -> None:
        results, sm = _run(_Broker(result=result), context=_STOP)
        assert results[0].outcome == outcome
        sm.on_close.assert_not_called()

    def test_one_failure_does_not_stop_the_other_positions(self) -> None:
        broker = _Broker(result=TimeoutError("read timed out"))
        results, _ = _run(
            broker, positions=[_position("USD_JPY"), _position("EUR_USD")], context=_STOP
        )
        assert [r.outcome for r in results] == ["broker_error", "broker_error"]
        assert len(broker.requests) == 2

    @pytest.mark.parametrize(
        ("broken", "outcome"), [("policy", "policy_error"), ("on_close", "close_unrecorded")]
    )
    def test_no_failure_stops_the_other_positions(self, broken: str, outcome: str) -> None:
        def fail_for_the_first(method: Any, key: str) -> Any:
            def call(**kwargs: Any) -> Any:
                if kwargs[key] == "o-USD_JPY":
                    raise RuntimeError("boom")
                return method(**kwargs)

            return call

        broker, sm, policy = _Broker(), MagicMock(), ExitPolicyService()
        sm.open_position_details.return_value = [_position("USD_JPY"), _position("EUR_USD")]
        if broken == "policy":
            policy.evaluate = fail_for_the_first(  # type: ignore[method-assign]
                policy.evaluate, "position_id"
            )
        else:
            sm.on_close.side_effect = fail_for_the_first(lambda **_kw: ("a", "b"), "order_id")
        results = run_exit_gate(
            broker=broker,
            account_id="acc",
            clock=FixedClock(_MIDDAY),
            state_manager=sm,
            exit_policy=policy,
            quote_feed=lambda _i: 150.0,
            context=_STOP,
        )
        assert [r.outcome for r in results] == [outcome, "closed"]

    def test_account_type_mismatch_still_aborts(self) -> None:
        with pytest.raises(AccountTypeMismatchRuntime):
            _run(_Broker(result=AccountTypeMismatchRuntime("drift")), context=_STOP)


class TestQuoteFailure:
    def test_ordinary_evaluation_is_skipped(self) -> None:
        broker = _Broker()
        results, _ = _run(broker, feed=_BrokenFeed())
        assert results[0].outcome == "quote_error"
        assert broker.requests == []

    def test_forced_close_does_not_need_a_quote(self) -> None:
        results, _ = _run(_Broker(), feed=_BrokenFeed(), context=_STOP)
        assert (results[0].outcome, results[0].primary_reason) == ("closed", "emergency_stop")


class TestVerifyBrokerPositions:
    @pytest.mark.parametrize(
        ("held", "outcome"),
        [
            (ConnectionError("down"), "broker_unreadable"),
            ([], "broker_flat"),
            ([_held(side="short")], "broker_flat"),
        ],
    )
    def test_no_order_without_a_confirmed_position(self, held: Any, outcome: str) -> None:
        broker = _Broker(held=held)
        results, sm = _run(broker, context=_STOP, verify_broker_positions=True)
        assert results[0].outcome == outcome
        assert broker.requests == []
        sm.on_close.assert_not_called()

    def test_never_sends_more_than_the_broker_holds(self) -> None:
        broker = _Broker(held=[_held(units=300)])
        results, sm = _run(broker, context=_STOP, verify_broker_positions=True)
        assert broker.requests[0].size_units == 300
        assert results[0].outcome == "partial_fill"
        sm.on_close.assert_not_called()

    def test_an_unreadable_size_does_not_prevent_the_close(self) -> None:
        broker = _Broker(held=[_held(units=math.inf)])
        results, _ = _run(broker, context=_STOP, verify_broker_positions=True)
        assert broker.requests[0].size_units == 1000
        assert results[0].outcome == "closed"


class TestSessionClose:
    def test_position_is_closed_before_new_york_close(self) -> None:
        results, _ = _run(_Broker(), now=_BEFORE_CLOSE, session_close_policy=SessionClosePolicy())
        assert (results[0].outcome, results[0].primary_reason) == ("closed", "close.session_close")

    def test_works_without_a_quote(self) -> None:
        results, _ = _run(
            _Broker(),
            now=_BEFORE_CLOSE,
            feed=_BrokenFeed(),
            session_close_policy=SessionClosePolicy(),
        )
        assert results[0].outcome == "closed"

    def test_position_is_held_earlier_in_the_day(self) -> None:
        results, _ = _run(_Broker(), session_close_policy=SessionClosePolicy())
        assert results[0].outcome == "noop"

    def test_only_the_overdue_position_is_closed_after_the_close(self) -> None:
        now = _BEFORE_CLOSE + timedelta(minutes=40)
        fresh = _position("EUR_USD", opened=now - timedelta(minutes=5))
        results, _ = _run(
            _Broker(),
            now=now,
            positions=[_position(), fresh],
            session_close_policy=SessionClosePolicy(),
        )
        assert [r.outcome for r in results] == ["closed", "noop"]

    def test_supervisor_tick_applies_the_rule(self) -> None:
        sm = MagicMock()
        sm.open_position_details.return_value = [_position()]
        broker = _Broker(held=[_held()])
        supervisor = Supervisor(clock=FixedClock(_BEFORE_CLOSE))
        supervisor.attach_exit_gate(
            broker=broker,
            account_id="acc",
            state_manager=sm,
            exit_policy=ExitPolicyService(),
            quote_feed=lambda _i: 150.0,
            session_close_policy=SessionClosePolicy(),
            verify_broker_positions=True,
        )
        assert supervisor.run_exit_gate_tick()[0].primary_reason == "close.session_close"


class _FakeTime:
    """Replaces ``time`` and the clock so that sleeping advances both."""

    def __init__(self, start: datetime) -> None:
        self._start = start
        self.elapsed = 0.0

    def now(self) -> datetime:
        return self._start + timedelta(seconds=self.elapsed)

    def monotonic(self) -> float:
        return 1000.0 + self.elapsed

    def sleep(self, seconds: float) -> None:
        self.elapsed += seconds


class TestBarFeedIdle:
    def _feed(self, monkeypatch, on_idle) -> tuple[oanda_bar_feed.OandaBarFeed, _FakeTime]:
        fake = _FakeTime(datetime(2026, 6, 10, 20, 40, 30, tzinfo=UTC))
        monkeypatch.setattr(oanda_bar_feed, "time", fake)
        client = MagicMock()
        client.get_candles.return_value = {
            "candles": [
                {
                    "time": "2026-06-10T20:30:00.000000000Z",
                    "complete": True,
                    "mid": {"o": "150", "h": "150", "l": "150", "c": "150"},
                }
            ]
        }
        feed = oanda_bar_feed.OandaBarFeed(
            client, "USD_JPY", "M15", max_bars=1, clock=fake, on_idle=on_idle
        )
        return feed, fake

    def test_callback_runs_between_bars(self, monkeypatch) -> None:
        calls: list[float] = []
        feed, fake = self._feed(monkeypatch, lambda: calls.append(fake.elapsed))
        assert len(list(feed)) == 1
        # 20:40:30 -> 20:45:00 is 270 s: about one call every 15 s.
        assert len(calls) >= 15
        assert max(b - a for a, b in zip(calls, calls[1:], strict=False)) <= 16

    def test_failing_callback_does_not_stop_the_feed(self, monkeypatch) -> None:
        def _boom() -> None:
            raise RuntimeError("tick failed")

        feed, _ = self._feed(monkeypatch, _boom)
        assert len(list(feed)) == 1


def test_supervisor_verifies_the_brokers_position_when_told_to() -> None:
    sm = MagicMock()
    sm.open_position_details.return_value = [_position()]
    broker = _Broker(held=[])  # the broker's own stop fired first
    supervisor = Supervisor(clock=FixedClock(_BEFORE_CLOSE))
    supervisor.attach_exit_gate(
        broker=broker,
        account_id="acc",
        state_manager=sm,
        exit_policy=ExitPolicyService(),
        quote_feed=lambda _i: 150.0,
        session_close_policy=SessionClosePolicy(),
        verify_broker_positions=True,
    )
    assert supervisor.run_exit_gate_tick()[0].outcome == "broker_flat"
    assert broker.requests == []
