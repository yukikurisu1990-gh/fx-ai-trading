"""Unit tests for scripts/run_volume_mode.py — Phase 9.X-F/V-1."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from fx_ai_trading.domain.broker import OrderResult
from fx_ai_trading.ops import entry_halt
from scripts.run_volume_mode import (
    Config,
    SessionState,
    VolumeRunner,
    _build_argparser,
    _config_from_args,
    _parse_hours_jst,
    _quote_volume_usd,
    _within_hours,
)

JST = ZoneInfo("Asia/Tokyo")


@pytest.fixture(autouse=True)
def halt_file(tmp_path, monkeypatch):
    """Keep every test away from the checkout's real halt file."""
    path = tmp_path / "entry_halt.json"
    monkeypatch.setattr("scripts.run_volume_mode.ENTRY_HALT_FILE", path)
    return path


def _cfg(**overrides):
    base = dict(
        instrument="USD_JPY",
        units_per_trade=5000,
        target_volume_usd=500_000.0,
        max_spread_pip=1.5,
        max_daily_loss_jpy=3000.0,
        hours_jst_start=15,
        hours_jst_end=21,
        max_hourly_trades=6,
        max_daily_trades=50,
        tp_pip=1.0,
        sl_pip=3.0,
        time_stop_sec=90.0,
        cooloff_min_sec=30.0,
        cooloff_max_sec=60.0,
    )
    base.update(overrides)
    return Config(**base)


# ---------------------------------------------------------------------------
# CLI / Config
# ---------------------------------------------------------------------------


class TestParseHoursJst:
    def test_valid(self):
        assert _parse_hours_jst("15-21") == (15, 21)

    def test_start_must_be_less_than_end(self):
        import argparse

        with pytest.raises(argparse.ArgumentTypeError):
            _parse_hours_jst("21-15")

    def test_out_of_range(self):
        import argparse

        with pytest.raises(argparse.ArgumentTypeError):
            _parse_hours_jst("0-24")

    def test_garbage(self):
        import argparse

        with pytest.raises(argparse.ArgumentTypeError):
            _parse_hours_jst("not-a-range")


class TestConfigFromArgs:
    def test_live_requires_confirmation(self):
        import argparse

        ns = argparse.Namespace(
            account="live",
            confirm_live_trading=False,
            instrument="USD_JPY",
            units_per_trade=5000,
            target_volume_usd=500_000.0,
            max_spread_pip=1.5,
            max_daily_loss_jpy=3000.0,
            hours_jst=(15, 21),
            max_hourly_trades=6,
            max_daily_trades=50,
            tp_pip=1.0,
            sl_pip=3.0,
            time_stop_sec=90.0,
            cooloff_min_sec=30.0,
            cooloff_max_sec=60.0,
            pip_size=0.01,
            poll_interval_sec=2.0,
            dry_run=False,
        )
        with pytest.raises(SystemExit, match="confirm-live-trading"):
            _config_from_args(ns)

    def test_demo_default(self):
        import argparse

        ns = argparse.Namespace(
            account="demo",
            confirm_live_trading=False,
            instrument="USD_JPY",
            units_per_trade=5000,
            target_volume_usd=500_000.0,
            max_spread_pip=1.5,
            max_daily_loss_jpy=3000.0,
            hours_jst=(15, 21),
            max_hourly_trades=6,
            max_daily_trades=50,
            tp_pip=1.0,
            sl_pip=3.0,
            time_stop_sec=90.0,
            cooloff_min_sec=30.0,
            cooloff_max_sec=60.0,
            pip_size=0.01,
            poll_interval_sec=2.0,
            dry_run=False,
        )
        cfg = _config_from_args(ns)
        assert cfg.account_type == "demo"
        assert cfg.environment == "practice"

    def test_live_with_confirmation(self):
        import argparse

        ns = argparse.Namespace(
            account="live",
            confirm_live_trading=True,
            instrument="USD_JPY",
            units_per_trade=5000,
            target_volume_usd=500_000.0,
            max_spread_pip=1.5,
            max_daily_loss_jpy=3000.0,
            hours_jst=(15, 21),
            max_hourly_trades=6,
            max_daily_trades=50,
            tp_pip=1.0,
            sl_pip=3.0,
            time_stop_sec=90.0,
            cooloff_min_sec=30.0,
            cooloff_max_sec=60.0,
            pip_size=0.01,
            poll_interval_sec=2.0,
            dry_run=False,
        )
        cfg = _config_from_args(ns)
        assert cfg.account_type == "live"
        assert cfg.environment == "live"

    def test_invalid_cooloff_ordering(self):
        import argparse

        ns = argparse.Namespace(
            account="demo",
            confirm_live_trading=False,
            instrument="USD_JPY",
            units_per_trade=5000,
            target_volume_usd=500_000.0,
            max_spread_pip=1.5,
            max_daily_loss_jpy=3000.0,
            hours_jst=(15, 21),
            max_hourly_trades=6,
            max_daily_trades=50,
            tp_pip=1.0,
            sl_pip=3.0,
            time_stop_sec=90.0,
            cooloff_min_sec=60.0,
            cooloff_max_sec=30.0,
            pip_size=0.01,
            poll_interval_sec=2.0,
            dry_run=False,
        )
        with pytest.raises(SystemExit, match="cooloff"):
            _config_from_args(ns)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestWithinHours:
    def test_inside(self):
        cfg = _cfg(hours_jst_start=15, hours_jst_end=21)
        assert _within_hours(datetime(2026, 4, 26, 18, 0, tzinfo=JST), cfg)

    def test_before_start(self):
        cfg = _cfg(hours_jst_start=15, hours_jst_end=21)
        assert not _within_hours(datetime(2026, 4, 26, 14, 59, tzinfo=JST), cfg)

    def test_at_end_excluded(self):
        cfg = _cfg(hours_jst_start=15, hours_jst_end=21)
        assert not _within_hours(datetime(2026, 4, 26, 21, 0, tzinfo=JST), cfg)


class TestQuoteVolumeUsd:
    def test_usd_jpy(self):
        # USD on base side: notional in USD = units.
        assert _quote_volume_usd("USD_JPY", 5000, 150.0) == 5000.0

    def test_usd_cad(self):
        assert _quote_volume_usd("USD_CAD", 5000, 1.35) == 5000.0

    def test_eur_usd(self):
        # USD on quote side: notional in USD = units * mid.
        assert _quote_volume_usd("EUR_USD", 5000, 1.10) == pytest.approx(5500.0)

    def test_unsupported_cross(self):
        with pytest.raises(ValueError, match="USD"):
            _quote_volume_usd("EUR_GBP", 5000, 0.85)


# ---------------------------------------------------------------------------
# Gate logic — uses fakes so no HTTP is involved
# ---------------------------------------------------------------------------


class _FakeQuote:
    def __init__(self, bid: float, ask: float) -> None:
        self.bid = bid
        self.ask = ask


class _FakeQuoteFeed:
    def __init__(self, quote: _FakeQuote | Exception | None = None) -> None:
        self._quote = quote

    def get_quote(self, _instrument: str):
        if isinstance(self._quote, Exception):
            raise self._quote
        return self._quote


class _FakeBroker:
    account_id = "FAKE"


class _FakeLog:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit(self, event, **fields):
        self.events.append((event, fields))


def _runner_at_jst(hour: int, *, quote=None, **state_kw):
    cfg = _cfg()
    feed = _FakeQuoteFeed(quote if quote is not None else _FakeQuote(bid=150.000, ask=150.005))
    log = _FakeLog()
    runner = VolumeRunner(cfg, _FakeBroker(), feed, log)  # type: ignore[arg-type]
    for k, v in state_kw.items():
        setattr(runner.state, k, v)
    return runner, log


class TestGate:
    def _at_hour(self, runner, hour: int):
        # Monkey-patch datetime.now within the module under test.
        import scripts.run_volume_mode as mod

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 4, 26, hour, 0, tzinfo=tz or JST)

        orig = mod.datetime
        mod.datetime = _FrozenDT  # type: ignore[assignment]
        try:
            return runner._gate()
        finally:
            mod.datetime = orig  # type: ignore[assignment]

    def test_outside_hours(self):
        runner, _ = _runner_at_jst(10)
        assert self._at_hour(runner, 10) == "outside_hours"

    def test_volume_target_hit(self):
        runner, _ = _runner_at_jst(18, cumulative_volume_usd=500_001.0)
        assert self._at_hour(runner, 18) == "volume_target_hit"

    def test_daily_limit(self):
        runner, _ = _runner_at_jst(18, daily_trades=50)
        assert self._at_hour(runner, 18) == "daily_limit"

    def test_loss_cap(self):
        runner, _ = _runner_at_jst(18, daily_pnl_jpy=-3000.0)
        assert self._at_hour(runner, 18) == "loss_cap"

    def test_hourly_limit(self):
        import time as _time

        now = _time.time()
        runner, _ = _runner_at_jst(18, hourly_window=[now] * 6)
        assert self._at_hour(runner, 18) == "hourly_limit"

    def test_cooldown_after_losses(self):
        runner, _ = _runner_at_jst(18, consecutive_losses=3)
        assert self._at_hour(runner, 18) == "cooldown_after_losses"

    def test_spread_too_wide(self):
        runner, _ = _runner_at_jst(
            18,
            quote=_FakeQuote(bid=150.000, ask=150.020),  # 2.0 pip spread
        )
        assert self._at_hour(runner, 18) == "spread_too_wide"

    def test_quote_error(self):
        runner, log = _runner_at_jst(18, quote=RuntimeError("api down"))
        assert self._at_hour(runner, 18) == "quote_error"
        # An error event was logged.
        assert any(e == "cycle.error" for e, _ in log.events)

    def test_proceed_when_all_clear(self):
        runner, _ = _runner_at_jst(18)
        assert self._at_hour(runner, 18) is None

    def test_operator_halt(self, halt_file):
        runner, _ = _runner_at_jst(18)
        entry_halt.engage(halt_file, reason="flat", occurred_at=datetime(2026, 6, 10, tzinfo=UTC))
        assert self._at_hour(runner, 18) == "entry_halt"
        entry_halt.release(halt_file)
        assert self._at_hour(runner, 18) is None

    def test_halt_reason_short_circuits(self):
        runner, _ = _runner_at_jst(18)
        runner.state.halt_reason = "close_failed"
        assert self._at_hour(runner, 18) == "close_failed"


# ---------------------------------------------------------------------------
# SessionState helpers
# ---------------------------------------------------------------------------


class TestSessionState:
    def test_record_hourly_trims_old_entries(self):
        s = SessionState()
        # 4000 sec ago should be evicted; 100 sec ago kept.
        s.hourly_window = [1000.0, 5000.0]
        s.record_hourly(5500.0)
        # Cutoff = 5500 - 3600 = 1900 → only 5000 and 5500 survive.
        assert s.hourly_window == [5000.0, 5500.0]


# ---------------------------------------------------------------------------
# One round trip — protection and recovery
# ---------------------------------------------------------------------------


def _filled(price: float | None = 150.005) -> OrderResult:
    return OrderResult("cid", "bk", "filled", 5000, price)


class _CycleBroker:
    """Each argument is a value to return or an exception to raise."""

    account_id = "FAKE"

    def __init__(self, *, reply=None, found=None, held=(), closed=(150.1, 50.0, "tx")) -> None:
        self.reply = reply if reply is not None else _filled()
        self.found = found
        self.held = held
        self.closed = closed
        self.requests = []
        self.closes = []

    @staticmethod
    def _answer(value):
        if isinstance(value, Exception):
            raise value
        return value

    def place_order(self, request):
        self.requests.append(request)
        return self._answer(self.reply)

    def find_order(self, _cid):
        return self._answer(self.found)

    def get_positions(self, _account_id):
        return list(self._answer(self.held))

    def close_position(self, instrument, side):
        self.closes.append((instrument, side))
        return self._answer(self.closed)


_HELD = SimpleNamespace(instrument="USD_JPY", side="long", units=5000)


class TestRunCycle:
    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        monkeypatch.setattr("scripts.run_volume_mode.time.sleep", lambda _s: None)

    @staticmethod
    def _run(broker, **state):
        cfg = _cfg(time_stop_sec=0.0, cooloff_min_sec=0.0)
        log = _FakeLog()
        feed = _FakeQuoteFeed(_FakeQuote(bid=150.000, ask=150.005))
        runner = VolumeRunner(cfg, broker, feed, log)  # type: ignore[arg-type]
        for k, v in state.items():
            setattr(runner.state, k, v)
        runner._run_cycle()
        return runner, log

    @pytest.mark.parametrize(("side", "stop"), [("long", 149.975), ("short", 150.030)])
    def test_entry_carries_a_broker_side_stop(self, side, stop):
        broker = _CycleBroker()
        runner, _ = self._run(broker, next_side=side)
        assert broker.requests[0].sl == pytest.approx(stop)
        assert broker.closes == [("USD_JPY", side)]
        assert runner.state.daily_trades == 1

    def test_halt_set_after_the_gate_still_stops_the_order(self, halt_file):
        entry_halt.engage(halt_file, reason="flat", occurred_at=datetime(2026, 6, 10, tzinfo=UTC))
        broker = _CycleBroker()
        _, log = self._run(broker)
        assert broker.requests == []
        assert ("cycle.skipped", {"reason": "entry_halt"}) in log.events

    def test_no_quote_no_entry(self):
        broker = _CycleBroker()
        runner = VolumeRunner(
            _cfg(),
            broker,
            _FakeQuoteFeed(RuntimeError("no quote")),
            _FakeLog(),  # type: ignore[arg-type]
        )
        runner._run_cycle()
        assert broker.requests == []

    @pytest.mark.parametrize("reply", [TimeoutError("lost"), _filled(None)])
    def test_lost_reply_of_a_filled_open_is_adopted(self, reply):
        broker = _CycleBroker(reply=reply, found=_filled(150.010))
        runner, log = self._run(broker)
        assert len(broker.requests) == 1
        assert broker.closes == [("USD_JPY", "long")]
        assert runner.state.halt_reason is None
        opened = [f for e, f in log.events if e == "cycle.opened"]
        assert opened[0]["fill_price"] == 150.010

    def test_failed_open_on_a_flat_account_goes_on(self):
        broker = _CycleBroker(reply=RuntimeError("rejected"), found=None)
        runner, _ = self._run(broker)
        assert runner.state.halt_reason is None
        assert runner.state.daily_trades == 0
        assert broker.closes == []

    def test_flat_is_trusted_only_after_waiting(self, monkeypatch):
        broker = _CycleBroker(reply=TimeoutError("lost"), found=None)
        waits = []

        def fill_arrives(seconds):
            waits.append(seconds)
            broker.held = [_HELD]

        monkeypatch.setattr("scripts.run_volume_mode.time.sleep", fill_arrives)
        runner, _ = self._run(broker)
        assert waits[0] == 60.0
        assert runner.state.halt_reason == "open_unconfirmed"

    def test_does_not_start_on_an_existing_position(self):
        broker = _CycleBroker(held=[_HELD])
        log = _FakeLog()
        feed = _FakeQuoteFeed(_FakeQuote(bid=150.000, ask=150.005))
        runner = VolumeRunner(_cfg(dry_run=False), broker, feed, log)  # type: ignore[arg-type]
        assert runner.run() == 2
        assert broker.requests == []

    def test_failed_open_that_left_a_position_is_closed_and_halts(self):
        broker = _CycleBroker(reply=TimeoutError("lost"), found=None, held=[_HELD])
        runner, _ = self._run(broker)
        assert broker.closes == [("USD_JPY", "long")]
        assert runner.state.halt_reason == "open_unconfirmed"

    @pytest.mark.parametrize(
        "answers",
        [
            {"found": ConnectionError("down")},
            {"held": ConnectionError("down")},
            {"held": [_HELD], "closed": RuntimeError("refused")},
        ],
    )
    def test_unclear_state_after_a_failed_open_halts(self, answers):
        runner, _ = self._run(_CycleBroker(reply=TimeoutError("lost"), **answers))
        assert runner.state.halt_reason == "open_unconfirmed"
        assert runner._gate() == "open_unconfirmed"

    def test_stop_that_fired_before_the_close_is_booked_as_a_loss(self):
        broker = _CycleBroker(closed=RuntimeError("no position to close"), held=[])
        runner, log = self._run(broker)
        assert runner.state.halt_reason is None
        assert runner.state.daily_pnl_jpy == pytest.approx(-150.0)  # 3 pips x 5000
        closed = [f for e, f in log.events if e == "cycle.closed"]
        assert closed[0]["stop_reason"] == "broker_sl"

    @pytest.mark.parametrize("held", [[_HELD], ConnectionError("down")])
    def test_close_failure_that_is_not_verified_flat_halts(self, held):
        runner, _ = self._run(_CycleBroker(closed=RuntimeError("timeout"), held=held))
        assert runner.state.halt_reason == "close_failed"
        assert runner.state.daily_trades == 0


@pytest.mark.parametrize("value", ["0", "-1", "nan"])
def test_sl_pip_must_be_positive(value):
    with pytest.raises(SystemExit, match="sl-pip"):
        _config_from_args(_build_argparser().parse_args([f"--sl-pip={value}"]))
