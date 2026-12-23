"""Unit tests: safety of ``scripts/run_paper_decision_loop.py`` with a real broker.

Covers orders whose reply was lost, the JPY daily loss brake, JPY sizing, the
entry block, and the exit pass that also runs on a timer between bars.
Everything runs on SQLite and fakes; nothing connects anywhere.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text

from fx_ai_trading.adapters.broker.oanda_api_client import OandaAPIClient
from fx_ai_trading.common.clock import FixedClock
from fx_ai_trading.common.exceptions import AccountTypeMismatchRuntime
from fx_ai_trading.config.common_keys_context import CommonKeysContext
from fx_ai_trading.domain.broker import BrokerPosition, OrderRequest, OrderResult
from fx_ai_trading.repositories.orders import OrdersRepository
from fx_ai_trading.services.exit_policy import ExitPolicyService
from fx_ai_trading.services.session_close import SessionClosePolicy
from fx_ai_trading.services.state_manager import StateManager
from scripts import run_paper_decision_loop as loop

_ACCOUNT = "acc-1"
# Wednesday, NY 11:00 EDT.
_MIDDAY = datetime(2026, 6, 10, 15, 0, tzinfo=UTC)
_PRICES = {
    "USD_JPY": 150.0,
    "GBP_JPY": 200.0,
    "CHF_JPY": 180.0,
    "EUR_USD": 1.10,
    "EUR_GBP": 0.85,
}
_CONTEXT = CommonKeysContext(
    run_id="test", environment="demo", code_version="test", config_version="v1"
)

_DDL = (
    "CREATE TABLE orders (order_id TEXT PRIMARY KEY, client_order_id TEXT,"
    " trading_signal_id TEXT, account_id TEXT, instrument TEXT, account_type TEXT,"
    " order_type TEXT, direction TEXT, units TEXT, status TEXT DEFAULT 'PENDING',"
    " submitted_at TEXT, filled_at TEXT, canceled_at TEXT, correlation_id TEXT,"
    " created_at TEXT DEFAULT (datetime('now')))",
    "CREATE TABLE positions (position_snapshot_id TEXT PRIMARY KEY, order_id TEXT,"
    " account_id TEXT, instrument TEXT, event_type TEXT, units INTEGER, avg_price REAL,"
    " unrealized_pl REAL, realized_pl REAL, event_time_utc TEXT, correlation_id TEXT)",
    "CREATE TABLE close_events (close_event_id TEXT PRIMARY KEY, order_id TEXT,"
    " position_snapshot_id TEXT, reasons TEXT, primary_reason_code TEXT, closed_at TEXT,"
    " pnl_realized REAL, correlation_id TEXT)",
    "CREATE TABLE secondary_sync_outbox (outbox_id TEXT PRIMARY KEY, table_name TEXT,"
    " primary_key TEXT, version_no INTEGER, payload_json TEXT, enqueued_at TEXT,"
    " acked_at TEXT, last_error TEXT, attempt_count INTEGER DEFAULT 0,"
    " next_attempt_at TEXT, run_id TEXT, environment TEXT, code_version TEXT,"
    " config_version TEXT)",
)


class _Clock:
    def __init__(self, now: datetime = _MIDDAY) -> None:
        self.at = now

    def now(self) -> datetime:
        return self.at


class _Broker:
    """Broker double.  *reply* and *found* are a value or an exception to raise."""

    account_type = "demo"

    def __init__(self, *, reply: Any = None, found: Any = None, held: Any = ()) -> None:
        self.reply = reply
        self.found = found
        self.held = held
        self.requests: list[OrderRequest] = []

    @staticmethod
    def _answer(value: Any) -> Any:
        if isinstance(value, Exception):
            raise value
        return value

    def place_order(self, request: OrderRequest) -> OrderResult:
        self.requests.append(request)
        return self._answer(self.reply)

    def find_order(self, _client_order_id: str) -> OrderResult | None:
        return self._answer(self.found)

    def get_positions(self, _account_id: str) -> list[BrokerPosition]:
        return list(self._answer(self.held))


def _result(status: str, units: int = 1000, price: float | None = 1.10) -> OrderResult:
    return OrderResult("cid", "bk", status, units, price)


def _held(instrument: str = "EUR_USD", pl: float = 0.0) -> BrokerPosition:
    return BrokerPosition(instrument, "long", 1000, 1.10, pl)


class _World:
    """The DB and services one decision loop works with."""

    def __init__(self, now: datetime = _MIDDAY) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        with self.engine.begin() as conn:
            for ddl in _DDL:
                conn.execute(text(ddl))
        self.clock = _Clock(now)
        self.state = StateManager(self.engine, account_id=_ACCOUNT, clock=self.clock)
        self.orders = OrdersRepository(self.engine)
        self.unresolved: dict[str, tuple[str, datetime]] = {}
        self.tpsl: dict[str, tuple[float | None, float | None]] = {}
        self.brake = loop._DailyDrawdownBrake(300_000.0, 3.0)  # threshold 9,000 JPY

    def services(self) -> dict[str, Any]:
        return {
            "clock": self.clock,
            "state_manager": self.state,
            "orders_repo": self.orders,
            "orders_context": _CONTEXT,
            "unresolved": self.unresolved,
        }

    def open_live(self, broker: _Broker) -> str | None:
        return loop._open_live_position(
            account_id=_ACCOUNT,
            instrument="EUR_USD",
            direction="buy",
            size_units=1000,
            broker=broker,
            **self.services(),
        )

    def resolve(self, broker: _Broker) -> None:
        loop._resolve_unknown_orders(broker=broker, **self.services())

    def exit_pass(self, broker: _Broker | None = None, price_of=_PRICES.get, **kwargs: Any) -> bool:
        return loop._run_exit_pass(
            engine=self.engine,
            account_id=_ACCOUNT,
            now=self.clock.now(),
            exit_policy=ExitPolicyService(max_holding_seconds=86_400),
            price_of=price_of,
            tpsl_map=self.tpsl,
            dd_brake=self.brake,
            broker=broker,
            session_policy=kwargs.get("session_policy"),
            **self.services(),
        )

    def add_order(self, order_id: str, status: str, account: str = _ACCOUNT) -> None:
        self.orders.create_order(
            order_id=order_id,
            account_id=account,
            instrument="EUR_USD",
            account_type="demo",
            order_type="market",
            direction="buy",
            units="1000",
            context=_CONTEXT,
            client_order_id=f"c-{order_id}",
        )
        if status != "PENDING":
            self.orders.update_status(order_id, "SUBMITTED", _CONTEXT)
        if status not in ("PENDING", "SUBMITTED"):
            self.orders.update_status(order_id, status, _CONTEXT)

    def add_position(self, order_id: str = "p1") -> None:
        self.add_order(order_id, "FILLED")
        self.state.on_fill(order_id=order_id, instrument="EUR_USD", units=1000, avg_price=1.10)

    def add_close(
        self,
        pnl: float | None,
        *,
        instrument: str = "USD_JPY",
        account: str = _ACCOUNT,
        at: datetime = _MIDDAY,
    ) -> None:
        with self.engine.begin() as conn:
            key = conn.execute(text("SELECT COUNT(*) FROM orders")).scalar_one()
            conn.execute(
                text("INSERT INTO orders (order_id, account_id, instrument) VALUES (:o, :a, :i)"),
                {"o": f"x{key}", "a": account, "i": instrument},
            )
            conn.execute(
                text(
                    "INSERT INTO close_events (close_event_id, order_id, closed_at, pnl_realized)"
                    " VALUES (:c, :o, :t, :p)"
                ),
                {"c": f"ce{key}", "o": f"x{key}", "t": at.isoformat(), "p": pnl},
            )

    def statuses(self) -> dict[str, str]:
        with self.engine.connect() as conn:
            return dict(conn.execute(text("SELECT order_id, status FROM orders")).fetchall())

    def only_status(self) -> str:
        (status,) = self.statuses().values()
        return status

    def close_reasons(self) -> list[str]:
        with self.engine.connect() as conn:
            return list(
                conn.execute(text("SELECT primary_reason_code FROM close_events")).scalars()
            )


@pytest.fixture()
def world() -> _World:
    return _World()


# ---------------------------------------------------------------------------
# Orders whose reply was lost
# ---------------------------------------------------------------------------


class TestLostReply:
    @pytest.mark.parametrize(
        "reply",
        [TimeoutError("read timed out"), ValueError("bad json"), _result("pending", 0, None)],
    )
    def test_a_filled_order_is_adopted(self, world: _World, reply: Any) -> None:
        order_id = world.open_live(_Broker(reply=reply, found=_result("filled", units=700)))
        assert order_id is not None
        assert world.only_status() == "FILLED"
        (position,) = world.state.open_position_details()
        assert position.units == 700  # what was filled, not what was asked for
        assert world.unresolved == {}

    @pytest.mark.parametrize("status", ["cancelled", "rejected"])
    def test_a_dead_order_is_failed(self, world: _World, status: str) -> None:
        broker = _Broker(reply=TimeoutError("lost"), found=_result(status, 0, None))
        assert world.open_live(broker) is None
        assert world.only_status() == "FAILED"
        assert world.unresolved == {}

    @pytest.mark.parametrize("found", [None, ConnectionError("down"), _result("pending", 0, None)])
    def test_an_unknown_outcome_is_not_called_failed(self, world: _World, found: Any) -> None:
        broker = _Broker(reply=TimeoutError("lost"), found=found)
        assert world.open_live(broker) is None
        assert world.only_status() == "SUBMITTED"
        assert [inst for inst, _ in world.unresolved.values()] == ["EUR_USD"]
        assert self._blocked(world, _Broker()) == "unknown_order_outcome"
        assert self._blocked(world, _Broker(), "USD_JPY") is None

    def test_account_type_mismatch_is_definitive(self, world: _World) -> None:
        # Raised before sending, so no lookup is needed (it would raise here).
        broker = _Broker(reply=AccountTypeMismatchRuntime("drift"), found=RuntimeError("no"))
        assert world.open_live(broker) is None
        assert world.only_status() == "FAILED"

    @staticmethod
    def _blocked(world: _World, broker: _Broker, instrument: str = "EUR_USD") -> str | None:
        return loop._live_entry_block_reason(
            broker=broker,
            account_id=_ACCOUNT,
            instrument=instrument,
            state_manager=world.state,
            unresolved=world.unresolved,
        )

    def test_entry_block_on_the_broker_side(self, world: _World) -> None:
        assert self._blocked(world, _Broker(held=ConnectionError("x"))) == (
            "broker_positions_unreadable"
        )
        assert self._blocked(world, _Broker(held=[_held()])) == "position_unknown_to_db"
        world.add_position()
        assert self._blocked(world, _Broker(held=[_held()])) is None


class TestResolveUnknownOrders:
    @pytest.fixture(autouse=True)
    def _left_by_an_earlier_run(self, world: _World) -> None:
        world.add_order("sent", "SUBMITTED")
        world.add_order("never-sent", "PENDING")
        world.add_order("other", "SUBMITTED", account="acc-2")
        world.unresolved = loop._load_unresolved_orders(
            orders_repo=world.orders, account_id=_ACCOUNT, clock=world.clock
        )

    def test_startup_finds_the_sent_orders_of_this_account(self, world: _World) -> None:
        assert set(world.unresolved) == {"sent"}

    def test_late_fill_is_adopted(self, world: _World) -> None:
        world.resolve(_Broker(found=_result("filled")))
        assert world.unresolved == {}
        assert world.statuses()["sent"] == "FILLED"
        assert world.state.open_instruments() == frozenset({"EUR_USD"})

    def test_absent_order_fails_only_after_the_grace_period(self, world: _World) -> None:
        world.resolve(_Broker(found=None))
        assert set(world.unresolved) == {"sent"}
        world.clock.at += timedelta(seconds=60)
        world.resolve(_Broker(found=None))
        assert world.unresolved == {}
        assert world.statuses()["sent"] == "FAILED"

    def test_failed_lookup_never_expires(self, world: _World) -> None:
        world.clock.at += timedelta(days=1)
        world.resolve(_Broker(found=ConnectionError("down")))
        assert set(world.unresolved) == {"sent"}
        assert world.statuses()["sent"] == "SUBMITTED"


def test_http_requests_have_a_timeout() -> None:
    # Without one a hung request never raises and the lookup never happens.
    with patch("oandapyV20.API") as api:
        OandaAPIClient(access_token="tok", environment="practice")
    assert api.call_args.kwargs["request_params"]["timeout"] > 0


# ---------------------------------------------------------------------------
# Daily loss brake
# ---------------------------------------------------------------------------


class TestDailyLossBrake:
    def _check(self, world: _World, open_pnl: float | None = 0.0, price_of=_PRICES.get) -> str:
        return world.brake.check(
            engine=world.engine,
            account_id=_ACCOUNT,
            now=world.clock.now(),
            open_pnl_jpy=open_pnl,
            price_of=price_of,
        )

    def test_quote_currency_is_converted_to_jpy(self, world: _World) -> None:
        world.add_close(-61.0, instrument="EUR_USD")  # USD: 9,150 JPY
        assert self._check(world) == "engaged"

    def test_each_quote_currency_uses_its_own_rate(self, world: _World) -> None:
        world.add_close(-46.0, instrument="EUR_GBP")  # GBP: 9,200 JPY, 6,900 at USD/JPY
        assert self._check(world) == "engaged"

    def test_threshold_itself_does_not_engage(self, world: _World) -> None:
        world.add_close(-9_000.0)
        assert self._check(world) == "ok"
        assert self._check(world, open_pnl=-0.01) == "engaged"

    def test_open_loss_counts_and_open_profit_does_not(self, world: _World) -> None:
        world.add_close(-5_000.0)
        assert self._check(world, open_pnl=-4_001.0) == "engaged"
        other = _World()
        other.add_close(-9_001.0)
        assert self._check(other, open_pnl=50_000.0) == "engaged"

    def test_other_accounts_and_days_are_ignored(self, world: _World) -> None:
        world.add_close(-50_000.0, account="acc-2")
        world.add_close(-50_000.0, at=_MIDDAY - timedelta(days=1))
        world.add_close(-50_000.0, at=_MIDDAY + timedelta(days=1))
        assert self._check(world) == "ok"

    def test_unknown_is_not_ok(self, world: _World) -> None:
        assert self._check(world, open_pnl=None) == "unknown"
        world.add_close(-1.0, instrument="EUR_USD")
        assert self._check(world, price_of=lambda _i: None) == "unknown"

    def test_close_without_pnl_is_unknown(self, world: _World) -> None:
        world.add_close(None)
        assert self._check(world) == "unknown"

    def test_database_error_is_unknown(self, world: _World) -> None:
        world.engine = MagicMock()
        world.engine.connect.side_effect = RuntimeError("DB down")
        assert self._check(world) == "unknown"

    def test_stays_engaged_until_the_next_utc_day(self, world: _World) -> None:
        assert self._check(world, open_pnl=-9_001.0) == "engaged"
        assert self._check(world, open_pnl=0.0) == "engaged"
        world.clock.at += timedelta(days=1)
        assert self._check(world, open_pnl=0.0) == "ok"


# ---------------------------------------------------------------------------
# The exit pass
# ---------------------------------------------------------------------------


class TestExitPass:
    def test_brake_flattens_and_blocks(self, world: _World) -> None:
        world.add_position()
        world.add_close(-9_001.0)
        broker = _Broker(reply=_result("filled"), held=[_held()])
        assert world.exit_pass(broker) is False
        assert [(r.side, r.size_units, r.reduce_only) for r in broker.requests] == [
            ("short", 1000, True)
        ]
        assert world.state.open_position_details() == []
        assert "emergency_stop" in world.close_reasons()

    def test_broker_reported_open_loss_engages_the_brake(self, world: _World) -> None:
        world.add_position()
        broker = _Broker(reply=_result("filled"), held=[_held(pl=-9_001.0)])
        assert world.exit_pass(broker) is False
        assert len(broker.requests) == 1

    def test_paper_open_loss_is_in_jpy(self, world: _World) -> None:
        world.add_position()  # 1000 EUR_USD at 1.10
        assert world.exit_pass(price_of={**_PRICES, "EUR_USD": 1.05}.get) is True  # -7,500 JPY
        assert world.exit_pass(price_of={**_PRICES, "EUR_USD": 1.03}.get) is False  # -10,500
        assert world.state.open_position_details() == []

    def test_unreadable_broker_blocks_entries_without_sending(self, world: _World) -> None:
        world.add_position()
        broker = _Broker(held=ConnectionError("down"))
        # The reconcile step cannot run either; run() turns that into "blocked".
        try:
            permitted = world.exit_pass(broker)
        except ConnectionError:
            permitted = False
        assert permitted is False
        assert broker.requests == []
        assert len(world.state.open_position_details()) == 1

    def test_nothing_is_sent_while_the_market_is_closed(self) -> None:
        world = _World(datetime(2026, 6, 13, 12, 0, tzinfo=UTC))  # Saturday
        world.add_position()
        broker = _Broker(reply=_result("filled"), held=[_held(pl=-9_001.0)])
        assert world.exit_pass(broker, session_policy=SessionClosePolicy()) is False
        assert broker.requests == []

    @pytest.mark.parametrize(
        ("opened", "minutes", "closed"),
        [
            (datetime(2026, 6, 10, 15, 0, tzinfo=UTC), 344, False),  # Wed 16:44 EDT
            (datetime(2026, 6, 10, 15, 0, tzinfo=UTC), 345, True),  # Wed 16:45 EDT
            (datetime(2026, 6, 12, 15, 0, tzinfo=UTC), 345, True),  # Fri 16:45 EDT
            (datetime(2026, 1, 9, 16, 0, tzinfo=UTC), 344, False),  # Fri 16:44 EST
            (datetime(2026, 1, 9, 16, 0, tzinfo=UTC), 345, True),  # Fri 16:45 EST
        ],
    )
    def test_session_close_without_a_new_bar(
        self, opened: datetime, minutes: int, closed: bool
    ) -> None:
        world = _World(opened)
        world.add_position()
        world.clock.at += timedelta(minutes=minutes)
        broker = _Broker(reply=_result("filled"), held=[_held()])
        world.exit_pass(broker, session_policy=SessionClosePolicy())
        assert (world.state.open_position_details() == []) is closed
        assert (world.close_reasons() == ["close.session_close"]) is closed

    def test_broker_stop_that_fired_first_is_recorded_not_closed_again(self, world: _World) -> None:
        world.add_position()
        broker = _Broker(held=[])
        world.exit_pass(broker)
        assert broker.requests == []
        assert world.state.open_position_details() == []

    def test_broker_close_without_a_price_is_retried(self, world: _World) -> None:
        # Booking it at the entry price would tell the brake "no loss".
        world.add_position()
        world.exit_pass(_Broker(held=[]), price_of=lambda _i: None)
        assert world.close_reasons() == []

    def test_unknown_order_is_settled_by_the_timer(self, world: _World) -> None:
        world.add_order("sent", "SUBMITTED")
        world.unresolved["sent"] = ("EUR_USD", world.clock.now())
        assert world.exit_pass(_Broker(found=_result("filled"), held=[_held()])) is True
        assert world.unresolved == {}
        assert world.state.open_instruments() == frozenset({"EUR_USD"})


# ---------------------------------------------------------------------------
# Prices and sizing
# ---------------------------------------------------------------------------


class TestPriceLookup:
    def test_replay_uses_the_instruments_own_bars_only(self) -> None:
        history = {"EUR_USD": deque([SimpleNamespace(close=1.1)]), "USD_JPY": deque()}
        price_of = loop._price_lookup(history, None, _ACCOUNT)
        assert price_of("EUR_USD") == 1.1
        assert price_of("USD_JPY") is None
        assert price_of("GBP_USD") is None

    def test_live_asks_once_per_pass(self) -> None:
        with patch.object(loop, "_fetch_live_quote", return_value=(1.0, 1.2)) as fetch:
            price_of = loop._price_lookup({}, MagicMock(), _ACCOUNT)
            assert (price_of("EUR_USD"), price_of("EUR_USD")) == (1.2, 1.2)
        assert fetch.call_count == 1


class TestSizing:
    def _size(self, instrument: str, *, atr: float, price: float, leverage: float = 25.0, **kw):
        feature = SimpleNamespace(sampled_features={"atr_14": atr, "last_close": price})
        return loop._compute_position_size(
            inst=instrument,
            features={instrument: feature},
            initial_balance=300_000.0,
            risk_pct=1.0,
            max_units=10_000_000,
            max_leverage=leverage,
            bar_close=price,
            **kw,
        )

    @pytest.mark.parametrize(
        ("instrument", "rate"), [("EUR_USD", 150.0), ("EUR_GBP", 200.0), ("EUR_CHF", 180.0)]
    )
    def test_risk_in_jpy_uses_the_right_rate(self, instrument: str, rate: float) -> None:
        units, reason = self._size(instrument, atr=0.01, price=1.0, price_of=_PRICES.get)
        assert reason is None
        # The stop is one ATR away; 1% of 300,000 JPY is at risk.
        assert units * 0.01 * rate == pytest.approx(3_000.0, rel=0.01)

    def test_leverage_cap_is_in_jpy(self) -> None:
        units, _ = self._size("EUR_USD", atr=0.0001, price=1.10, leverage=2.0, price_of=_PRICES.get)
        assert units == int(300_000 * 0.5 * 2.0 / (1.10 * 150.0))

    def test_missing_rate_means_no_trade(self) -> None:
        assert self._size("EUR_GBP", atr=0.01, price=0.85, price_of={"USD_JPY": 150.0}.get) == (
            0,
            "NoJpyRate",
        )

    def test_jpy_pair_needs_no_rate(self) -> None:
        units, reason = self._size("USD_JPY", atr=0.5, price=150.0)
        assert units > 0
        assert reason is None


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------


class TestArguments:
    def test_session_defaults(self) -> None:
        policy = loop._parse_args([]).session_policy
        clock = FixedClock(datetime(2026, 6, 10, 19, 59, tzinfo=UTC))
        assert policy.entries_allowed(clock.now())
        assert not policy.entries_allowed(clock.now() + timedelta(minutes=1))

    @pytest.mark.parametrize(
        "argv",
        [
            ["--session-flat-lead-minutes", "0"],
            ["--session-flat-lead-minutes", "nan"],
            ["--session-flat-lead-minutes", "30", "--session-entry-cutoff-minutes", "20"],
            ["--live-execution", "--allow-unverified-model"],
        ],
    )
    def test_refused(self, argv: list[str]) -> None:
        with pytest.raises(SystemExit):
            loop._parse_args(argv)


# ---------------------------------------------------------------------------
# run(): the pieces above are actually wired in
# ---------------------------------------------------------------------------


class TestRunWiring:
    def _run(self, world: _World, broker: _Broker, feed: Any) -> None:
        """Run the live-execution loop over *feed*, a generator function of on_idle."""
        with world.engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE accounts (account_id TEXT PRIMARY KEY, broker_id TEXT,"
                    " account_type TEXT, base_currency TEXT)"
                )
            )
        features = MagicMock()
        features.build.return_value = SimpleNamespace(
            sampled_features={"atr_14": 0.001, "last_close": 1.10}
        )
        signal = SimpleNamespace(
            adopted=True,
            adopted_instrument="EUR_USD",
            adopted_direction="buy",
            adopted_ev_after_cost=5.0,
            trading_signal_id=None,
        )
        replaced = {
            "_build_oanda_client": MagicMock(),
            "_build_engine": lambda _src: world.engine,
            "_ensure_reference_data": MagicMock(),
            "_insert_system_job": MagicMock(),
            "_finish_system_job": MagicMock(),
            "_warmup_history": MagicMock(),
            "_persist_candle": MagicMock(),
            "_query_live_balance": lambda _client, _account: 300_000.0,
            "_fetch_live_quote": lambda _client, _account, inst: (0.5, _PRICES[inst]),
            "_make_feature_service": lambda *_a, **_kw: features,
            "WallClock": lambda: world.clock,
            "OandaBarFeed": lambda *_a, on_idle, **_kw: feed(on_idle),
            "run_strategy_cycle": MagicMock(),
            "run_meta_cycle": lambda *_a, **_kw: signal,
        }
        args = loop._parse_args(
            ["--account-id", _ACCOUNT, "--instrument", "EUR_USD"]
            + ["--live-execution", "--use-ta-strategies"]
        )
        with (
            patch.multiple(loop, **replaced),
            patch("fx_ai_trading.adapters.broker.oanda.OandaBroker", return_value=broker),
        ):
            assert loop.run(args, env={}) == 0

    @staticmethod
    def _one_bar(_on_idle: Any) -> Any:
        yield SimpleNamespace(close=1.10, time_utc=_MIDDAY)

    def test_timer_closes_at_the_session_end_without_a_bar(self, world: _World) -> None:
        world.add_position()
        broker = _Broker(reply=_result("filled"), held=[_held()])

        def feed(on_idle: Any) -> Any:
            on_idle()
            assert broker.requests == []
            world.clock.at = datetime(2026, 6, 10, 20, 45, tzinfo=UTC)  # 16:45 EDT
            on_idle()
            yield from ()

        self._run(world, broker, feed)
        assert [r.reduce_only for r in broker.requests] == [True]

    @pytest.mark.parametrize(
        ("now", "sent"),
        [
            (datetime(2026, 6, 10, 19, 59, tzinfo=UTC), 1),  # 15:59 EDT
            (datetime(2026, 6, 10, 20, 0, tzinfo=UTC), 0),  # 16:00 EDT, the cut-off
        ],
    )
    def test_entry_cutoff(self, now: datetime, sent: int) -> None:
        broker = _Broker(reply=_result("filled"))
        self._run(_World(now), broker, self._one_bar)
        assert len(broker.requests) == sent

    def test_entry_is_protected_and_sized_in_jpy(self, world: _World) -> None:
        broker = _Broker(reply=_result("filled"))
        self._run(world, broker, self._one_bar)
        (request,) = broker.requests
        assert request.sl is not None
        assert request.sl < 1.10
        assert request.reduce_only is False
        assert 0 < request.size_units <= 300_000 * 0.5 * 25 / (1.10 * 150.0)

    def test_order_left_unknown_by_an_earlier_run_blocks_its_pair(self, world: _World) -> None:
        world.add_order("sent", "SUBMITTED")
        broker = _Broker(reply=_result("filled"), found=ConnectionError("down"))
        self._run(world, broker, self._one_bar)
        assert broker.requests == []

    def test_engaged_brake_blocks_the_entry(self, world: _World) -> None:
        world.add_close(-9_001.0)
        broker = _Broker(reply=_result("filled"))
        self._run(world, broker, self._one_bar)
        assert broker.requests == []
