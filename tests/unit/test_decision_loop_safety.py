"""Unit tests: safety of ``scripts/run_paper_decision_loop.py`` with a real broker.

Covers orders whose reply was lost, the JPY daily loss brake, JPY sizing, the
entry block and halt, broker-side closes, and the exit pass that also runs on a
timer between bars.  Failures are injected at each write to check that a fill is
never lost and that no single failure stops the exits.
Everything runs on SQLite and fakes; nothing connects anywhere.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
from fx_ai_trading.ops import entry_halt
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
    """Broker double.  Each reply is a value or an exception to raise."""

    account_type = "demo"

    def __init__(
        self, *, reply: Any = None, found: Any = None, held: Any = (), close_price: Any = None
    ) -> None:
        self.reply = reply
        self.found = found
        self.held = held
        self.close_price = close_price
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

    def find_close_price(self, _client_order_id: str) -> float | None:
        return self._answer(self.close_price)


class _Account(_Broker):
    """Broker double that fills every order and keeps the resulting positions."""

    def __init__(self, held: Any = ()) -> None:
        super().__init__(held=list(held))
        self.fills: dict[str, OrderResult] = {}

    def place_order(self, request: OrderRequest) -> OrderResult:
        self.requests.append(request)
        price = _PRICES[request.instrument]
        if request.reduce_only:
            self.held = [p for p in self.held if p.instrument != request.instrument]
        else:
            self.held.append(
                BrokerPosition(request.instrument, request.side, request.size_units, price, 0.0)
            )
        fill = OrderResult(request.client_order_id, "bk", "filled", request.size_units, price)
        self.fills[request.client_order_id] = fill
        return fill

    def find_order(self, client_order_id: str) -> OrderResult | None:
        return self.fills.get(client_order_id)

    def entries(self) -> list[OrderRequest]:
        return [r for r in self.requests if not r.reduce_only]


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

    def resolve(self, broker: _Broker) -> bool:
        return loop._resolve_unknown_orders(broker=broker, **self.services())

    def restart(self) -> None:
        self.unresolved = loop._load_unresolved_orders(
            orders_repo=self.orders, account_id=_ACCOUNT, clock=self.clock
        )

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

    def add_order(
        self, order_id: str, status: str, account: str = _ACCOUNT, instrument: str = "EUR_USD"
    ) -> None:
        self.orders.create_order(
            order_id=order_id,
            account_id=account,
            instrument=instrument,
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

    def add_position(self, order_id: str = "p1", instrument: str = "EUR_USD") -> None:
        self.add_order(order_id, "FILLED", instrument=instrument)
        self.state.on_fill(
            order_id=order_id, instrument=instrument, units=1000, avg_price=_PRICES[instrument]
        )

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

    def closes(self) -> list[tuple[str, float]]:
        with self.engine.connect() as conn:
            rows = conn.execute(text("SELECT primary_reason_code, pnl_realized FROM close_events"))
            return [(row[0], row[1]) for row in rows]

    def opened(self) -> list[str]:
        """Order IDs of every opening row, so that a duplicate shows."""
        with self.engine.connect() as conn:
            return list(
                conn.execute(
                    text("SELECT order_id FROM positions WHERE event_type IN ('open', 'add')")
                ).scalars()
            )


@pytest.fixture(autouse=True)
def halt_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every test away from the checkout's real halt file."""
    path = tmp_path / "logs" / "entry_halt.json"
    monkeypatch.setattr(loop, "_ENTRY_HALT_PATH", path)
    return path


@pytest.fixture()
def world() -> _World:
    return _World()


class _FailsOnce:
    """Wrap a bound method: the first matching call raises, later ones go through."""

    def __init__(self, method: Any, *, status: str | None = None, after: bool = False) -> None:
        self.method = method
        self.status = status
        self.after = after
        self.failed = False

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self.failed or (self.status is not None and self.status not in args):
            return self.method(*args, **kwargs)
        self.failed = True
        if self.after:  # committed, but the caller never learns of it
            self.method(*args, **kwargs)
        raise RuntimeError("DB down")


def _fail_write(world: _World, write: str, after: bool) -> None:
    if write == "position":
        world.state.on_fill = _FailsOnce(world.state.on_fill, after=after)
    else:
        world.orders.update_status = _FailsOnce(
            world.orders.update_status, status="FILLED", after=after
        )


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

    def test_the_brokers_fill_time_is_kept(self, world: _World) -> None:
        # Filled before NY 17:00 and adopted after it: still yesterday's trade.
        world.clock.at = datetime(2026, 6, 10, 22, 0, tzinfo=UTC)  # 18:00 EDT
        filled = replace(_result("filled"), filled_at=datetime(2026, 6, 10, 20, 50, tzinfo=UTC))
        broker = _Broker(found=filled, held=[_held()], reply=_result("filled"))
        world.exit_pass(broker, session_policy=SessionClosePolicy())
        assert world.close_reasons() == ["close.session_close"]

    def test_one_failure_does_not_hold_up_the_others(self, world: _World) -> None:
        world.add_order("bad", "SUBMITTED")
        world.restart()
        broker = _Broker()
        broker.find_order = lambda cid: (  # type: ignore[method-assign]
            _Broker._answer(ConnectionError("down")) if cid == "c-bad" else _result("filled")
        )
        assert world.resolve(broker) is False
        assert set(world.unresolved) == {"bad"}
        assert world.opened() == ["sent"]


@pytest.mark.parametrize("after", [False, True], ids=["not-written", "written"])
@pytest.mark.parametrize("write", ["position", "FILLED"])
class TestFillThatCouldNotBeRecorded:
    def test_is_recorded_once_on_the_next_pass(
        self, world: _World, write: str, after: bool
    ) -> None:
        _fail_write(world, write, after)
        broker = _Account()
        assert world.open_live(broker) is None
        assert [inst for inst, _ in world.unresolved.values()] == ["EUR_USD"]
        assert world.exit_pass(broker) is True
        self._assert_recorded(world, broker)

    def test_is_recorded_once_after_a_restart(self, world: _World, write: str, after: bool) -> None:
        _fail_write(world, write, after)
        broker = _Account()
        world.open_live(broker)
        world.restart()
        assert world.exit_pass(broker) is True
        self._assert_recorded(world, broker)

    @staticmethod
    def _assert_recorded(world: _World, broker: _Account) -> None:
        (order_id,) = world.opened()
        assert world.unresolved == {}
        assert world.only_status() == "FILLED"
        assert [p.order_id for p in world.state.open_position_details()] == [order_id]
        assert len(broker.requests) == 1


class TestFilledOrderWithoutAPosition:
    def test_startup_adopts_it(self, world: _World) -> None:
        world.add_order("lost", "FILLED")
        world.add_order("other", "FILLED", account="acc-2")
        world.restart()
        assert set(world.unresolved) == {"lost"}
        world.resolve(_Broker(found=_result("filled")))
        assert world.opened() == ["lost"]

    def test_a_closed_position_is_not_reopened(self, world: _World) -> None:
        world.add_position()
        world.state.on_close(
            order_id="p1", instrument="EUR_USD", reasons=[], primary_reason_code="tp"
        )
        world.restart()
        assert world.unresolved == {}

    @pytest.mark.parametrize("found", [None, _result("cancelled", 0, None)])
    def test_the_broker_decides_when_it_disagrees(self, world: _World, found: Any) -> None:
        world.add_order("lost", "FILLED")
        world.restart()
        world.clock.at += timedelta(seconds=60)
        assert world.resolve(_Broker(found=found)) is True
        assert world.unresolved == {}
        assert world.opened() == []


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

    @pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
    def test_a_number_that_is_not_finite_is_unknown(self, world: _World, value: float) -> None:
        # Not "engaged" either: one unreadable reply must not sell everything.
        assert self._check(world, open_pnl=value) == "unknown"
        assert self._check(world, open_pnl=0.0) == "ok"
        world.add_close(-1.0, instrument="EUR_USD")
        assert self._check(world, price_of=lambda _i: value) == "unknown"

    @pytest.mark.parametrize("balance", [math.nan, math.inf])
    def test_a_threshold_that_is_not_finite_is_refused(self, balance: float) -> None:
        with pytest.raises(ValueError, match="threshold"):
            loop._DailyDrawdownBrake(balance, 3.0)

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
        world.clock.at += timedelta(days=1)  # past the time stop
        broker = _Broker(held=ConnectionError("down"), reply=_result("filled"))
        assert world.exit_pass(broker) is False
        assert broker.requests == []
        assert len(world.state.open_position_details()) == 1

    @pytest.mark.parametrize(
        "step",
        [
            "_resolve_unknown_orders",
            "_reconcile_broker_closes",
            "_DailyDrawdownBrake.check",
            "_open_pnl_jpy",
        ],
    )
    def test_a_failing_step_blocks_entries_but_not_exits(self, world: _World, step: str) -> None:
        world.add_position()
        world.clock.at += timedelta(days=1)  # past the time stop
        broker = None if step == "_open_pnl_jpy" else _Account([_held()])
        with patch(f"{loop.__name__}.{step}", side_effect=RuntimeError("boom")):
            assert world.exit_pass(broker) is False
        assert world.state.open_position_details() == []

    def test_an_unrecorded_close_blocks_entries_and_is_booked_next_time(
        self, world: _World
    ) -> None:
        world.add_position()
        world.clock.at += timedelta(days=1)
        world.state.on_close = _FailsOnce(world.state.on_close)
        broker = _Account([_held()])
        assert world.exit_pass(broker) is False
        assert len(world.state.open_position_details()) == 1
        broker.close_price = 1.09
        assert world.exit_pass(broker) is True
        assert world.closes() == [("closed_by_broker", pytest.approx(-10.0))]
        assert len(broker.requests) == 1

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

    @pytest.mark.parametrize(
        ("actual", "price", "reason", "booked"),
        [
            # The broker's own price is used as it is, slippage included.
            (1.11, 1.10, "tp_hit_broker", 1.11),
            (1.085, 1.10, "sl_hit_broker", 1.085),
            (1.095, 1.10, "closed_by_broker", 1.095),
            # Without it: never better than what may have happened.
            (None, 1.12, "tp_hit_broker", 1.11),
            (None, 1.10, "closed_by_broker", 1.09),
            (None, 1.08, "sl_hit_broker", 1.08),
        ],
    )
    def test_price_of_a_broker_side_close(
        self, world: _World, actual: float | None, price: float, reason: str, booked: float
    ) -> None:
        world.add_position()
        world.tpsl["p1"] = (1.11, 1.09)
        broker = _Broker(held=[], close_price=actual)
        world.exit_pass(broker, price_of={**_PRICES, "EUR_USD": price}.get)
        assert world.closes() == [(reason, pytest.approx((booked - 1.10) * 1000))]
        assert world.tpsl == {}
        with world.engine.connect() as conn:
            detail = conn.execute(text("SELECT reasons FROM close_events")).scalar_one()
        assert ("estimated" in detail) is (actual is None)

    def test_an_unknown_loss_blocks_entries(self, world: _World) -> None:
        world.add_close(None)
        assert world.exit_pass(_Broker()) is False

    def test_an_order_404_is_not_failed_while_its_position_exists(self, world: _World) -> None:
        world.add_order("o1", "SUBMITTED")
        world.restart()
        world.clock.at += timedelta(minutes=5)
        broker = _Broker(found=None, held=[_held()])
        world.resolve(broker)
        assert world.orders.get_by_order_id("o1")["status"] == "SUBMITTED"
        assert "o1" in world.unresolved
        broker.held = []
        world.resolve(broker)
        assert world.orders.get_by_order_id("o1")["status"] == "FAILED"
        assert world.unresolved == {}

    def test_a_failed_order_whose_write_seemed_to_fail_is_settled(self, world: _World) -> None:
        world.add_order("o1", "SUBMITTED")
        world.restart()
        world.orders.update_status("o1", "FAILED", MagicMock())
        world.clock.at += timedelta(minutes=5)
        assert world.resolve(_Broker(found=None)) is True
        assert world.unresolved == {}

    def test_one_unreadable_moment_blocks_this_pass(self, world: _World) -> None:
        world.add_position()
        broker = _Broker(held=[_held()])
        broker.get_positions = _FailsOnce(broker.get_positions)  # type: ignore[method-assign]
        assert world.exit_pass(broker) is False
        assert world.exit_pass(broker) is True

    def test_a_failed_close_price_lookup_is_retried_and_blocks(self, world: _World) -> None:
        world.add_position()
        world.add_position("p2", "USD_JPY")
        broker = _Broker(held=[])
        broker.find_close_price = lambda cid: (  # type: ignore[method-assign]
            _Broker._answer(ConnectionError("down")) if cid == "c-p1" else 150.0
        )
        assert world.exit_pass(broker) is False
        assert [p.order_id for p in world.state.open_position_details()] == ["p1"]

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
    def _run(
        self,
        world: _World,
        broker: _Broker,
        feed: Any,
        *,
        pairs: tuple[str, ...] = ("--instrument", "EUR_USD"),
        **overrides: Any,
    ) -> None:
        """Run the live-execution loop over *feed*, a generator function of on_idle."""
        with world.engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS accounts (account_id TEXT PRIMARY KEY,"
                    " broker_id TEXT, account_type TEXT, base_currency TEXT)"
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
            **overrides,
        }
        args = loop._parse_args(
            ["--account-id", _ACCOUNT, *pairs, "--live-execution", "--use-ta-strategies"]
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

    def test_timer_judges_the_stop_by_the_live_price(self, world: _World) -> None:
        broker = _Account()
        mid = {"EUR_USD": 1.10, "USD_JPY": 150.0}

        def feed(on_idle: Any) -> Any:
            yield SimpleNamespace(close=1.10, time_utc=_MIDDAY)
            on_idle()
            assert len(broker.held) == 1
            mid["EUR_USD"] = 1.00  # no new bar: the last close is still 1.10
            on_idle()

        self._run(world, broker, feed, _fetch_live_quote=lambda _c, _a, inst: (0.5, mid[inst]))
        assert broker.held == []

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

    def test_an_order_without_an_answer_is_not_sent_again(self, world: _World) -> None:
        broker = _Broker(reply=TimeoutError("lost"), found=None)

        def feed(_on_idle: Any) -> Any:
            for _ in range(2):
                yield SimpleNamespace(close=1.10, time_utc=_MIDDAY)

        self._run(world, broker, feed)
        assert len(broker.requests) == 1

    def test_order_left_unknown_by_an_earlier_run_blocks_its_pair(self, world: _World) -> None:
        world.add_order("sent", "SUBMITTED")
        broker = _Broker(reply=_result("filled"), found=ConnectionError("down"))
        self._run(world, broker, self._one_bar)
        assert broker.requests == []

    def test_a_halt_set_while_the_order_is_recorded_stops_it(self, world: _World) -> None:
        broker = _Broker(reply=_result("filled"))
        update_status = OrdersRepository.update_status

        def halting(repo: OrdersRepository, order_id: str, status: str, context: Any) -> None:
            entry_halt.engage(loop._ENTRY_HALT_PATH, reason="test", occurred_at=_MIDDAY)
            update_status(repo, order_id, status, context)

        with patch.object(OrdersRepository, "update_status", halting):
            self._run(world, broker, self._one_bar)
        assert broker.requests == []
        with world.engine.connect() as conn:
            assert conn.execute(text("SELECT status FROM orders")).scalars().all() == ["FAILED"]

    def test_engaged_brake_blocks_the_entry(self, world: _World) -> None:
        world.add_close(-9_001.0)
        broker = _Broker(reply=_result("filled"))
        self._run(world, broker, self._one_bar)
        assert broker.requests == []

    @staticmethod
    def _bar_then_session_end(world: _World) -> Any:
        """One bar, one timer pass, then the timer pass at 16:45 EDT."""

        def feed(on_idle: Any) -> Any:
            yield SimpleNamespace(close=1.10, time_utc=_MIDDAY)
            on_idle()
            world.clock.at = datetime(2026, 6, 10, 20, 45, tzinfo=UTC)
            on_idle()

        return feed

    @pytest.mark.parametrize("restart", [False, True], ids=["same-run", "restart"])
    @pytest.mark.parametrize("after", [False, True], ids=["not-written", "written"])
    @pytest.mark.parametrize(
        ("target", "method", "status"),
        [
            (StateManager, "on_fill", None),
            (OrdersRepository, "update_status", "FILLED"),
        ],
    )
    def test_fill_survives_a_failed_write(
        self,
        world: _World,
        target: Any,
        method: str,
        status: str | None,
        after: bool,
        restart: bool,
    ) -> None:
        world.add_position("other", "USD_JPY")
        broker = _Account([BrokerPosition("USD_JPY", "long", 1000, 150.0, 0.0)])
        failing = _FailsOnce(getattr(target, method), status=status, after=after)
        with patch.object(target, method, lambda *a, **kw: failing(*a, **kw)):
            if restart:
                self._run(world, broker, self._one_bar)
            else:
                self._run(world, broker, self._bar_then_session_end(world))
        assert failing.failed
        assert len(broker.entries()) == 1
        if restart:
            assert len(broker.held) == 2

            def session_end(on_idle: Any) -> Any:
                on_idle()
                world.clock.at = datetime(2026, 6, 10, 20, 45, tzinfo=UTC)
                on_idle()
                yield from ()

            self._run(world, broker, session_end)
        assert broker.held == []
        assert world.state.open_position_details() == []
        assert len(world.opened()) == 2
        assert set(world.statuses().values()) == {"FILLED"}
        assert world.close_reasons() == ["close.session_close"] * 2

    @pytest.mark.parametrize(
        "broken",
        ["_live_entry_block_reason", "_compute_position_size", "_open_live_position"],
    )
    def test_a_failing_entry_does_not_end_the_loop(self, world: _World, broken: str) -> None:
        world.add_position("other", "USD_JPY")
        broker = _Account([BrokerPosition("USD_JPY", "long", 1000, 150.0, 0.0)])
        self._run(
            world,
            broker,
            self._bar_then_session_end(world),
            **{broken: MagicMock(side_effect=RuntimeError("boom"))},
        )
        assert broker.held == []

    def test_a_failing_instrument_list_does_not_end_the_loop(self, world: _World) -> None:
        registry = MagicMock()
        registry.list_active.side_effect = [["EUR_USD"], ConnectionError("down")]
        broker = _Account()
        self._run(
            world,
            broker,
            self._bar_then_session_end(world),
            pairs=(),
            OandaInstrumentRegistry=lambda *_a: registry,
        )
        assert registry.list_active.call_count == 2
        assert len(broker.entries()) == 1
        assert broker.held == []

    def test_a_failing_exit_pass_blocks_entries_and_does_not_end_the_loop(
        self, world: _World
    ) -> None:
        broker = _Account()
        gate = MagicMock(side_effect=RuntimeError("boom"))
        self._run(world, broker, self._bar_then_session_end(world), run_exit_gate=gate)
        assert gate.call_count == 3
        assert broker.requests == []

    def test_halt_stops_entries_but_not_exits(self, world: _World, halt_file: Path) -> None:
        entry_halt.engage(halt_file, reason="test", occurred_at=_MIDDAY)
        world.add_position("other", "USD_JPY")
        broker = _Account([BrokerPosition("USD_JPY", "long", 1000, 150.0, 0.0)])
        self._run(world, broker, self._bar_then_session_end(world))
        assert broker.entries() == []
        assert broker.held == []
        entry_halt.release(halt_file)
        world.clock.at = _MIDDAY
        self._run(world, broker, self._one_bar)
        assert len(broker.entries()) == 1

    def test_unreadable_halt_stops_entries(self, world: _World, halt_file: Path) -> None:
        halt_file.mkdir(parents=True)
        broker = _Account()
        self._run(world, broker, self._one_bar)
        assert broker.requests == []
