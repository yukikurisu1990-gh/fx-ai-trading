"""Integration tests: ctl emergency-flat-all → SafeStop wiring (PR-α / U-9).

Verifies that ``_do_emergency_flat`` — once 2-factor confirmation passes
and the existing FileNotifier event has been written — additionally:

  1. appends an ``emergency_flat_initiated`` entry to the
     ``SafeStopJournal`` (durable, append-only), and
  2. requests Supervisor stop via ``ProcessManager.stop()`` so that the
     existing in-Supervisor signal handler fires
     ``trigger_safe_stop`` (per Designer Freeze U-9 spec).

Supervisor-未起動時 (``is_running() is False``) は journal append のみ
実行し stop は no-op。例外は出ない (fail-safe).

This PR is strictly additive: existing 2-factor gate behaviour and the
FileNotifier event are unchanged and covered by
``tests/contract/test_emergency_flat_two_factor.py``.

Also covers the flat itself: the entry halt set before the closes, and that
no other failure keeps a position from being closed.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fx_ai_trading.adapters.notifier.file import FileNotifier
from fx_ai_trading.common.clock import FixedClock
from fx_ai_trading.domain.broker import BrokerPosition, OrderRequest, OrderResult
from fx_ai_trading.ops import entry_halt
from fx_ai_trading.ops.two_factor import FixedTwoFactor
from fx_ai_trading.supervisor.safe_stop_journal import SafeStopJournal

_FIXED_AT = datetime(2026, 4, 22, 12, 0, 0, tzinfo=UTC)


# --- doubles -----------------------------------------------------------------


class _FakeProcessManager:
    """Minimal ProcessManager double — exposes is_running() / stop() only."""

    def __init__(self, *, running: bool, stop_returns: bool = True) -> None:
        self._running = running
        self._stop_returns = stop_returns
        self.is_running_calls = 0
        self.stop_calls = 0

    def is_running(self) -> bool:
        self.is_running_calls += 1
        return self._running

    def stop(self) -> bool:
        self.stop_calls += 1
        return self._stop_returns


class _FakeBroker:
    """Broker double holding real positions; *closes* scripts each close order.

    A scripted value is an exception to raise, or the number of units filled
    (default: all of them).  *lost* fills the order but loses the reply.
    """

    def __init__(self, held=(), *, closes=None, lost=False, unreadable=False) -> None:
        self.held = {(p.instrument, p.side): p for p in held}
        self.closes = closes or {}
        self.lost = lost
        self.unreadable = unreadable
        self.requests: list[OrderRequest] = []
        self.results: dict[str, OrderResult] = {}

    def get_positions(self, _account_id: str) -> list[BrokerPosition]:
        if self.unreadable:
            raise ConnectionError("broker down")
        return list(self.held.values())

    def place_order(self, request: OrderRequest) -> OrderResult:
        self.requests.append(request)
        scripted = self.closes.get(request.instrument, request.size_units)
        if isinstance(scripted, Exception):
            raise scripted
        key = (request.instrument, "long" if request.side == "short" else "short")
        left = self.held[key].units - scripted
        if left:
            self.held[key] = dataclasses.replace(self.held[key], units=left)
        else:
            del self.held[key]
        result = OrderResult(request.client_order_id, "bk", "filled", scripted, 1.20)
        self.results[request.client_order_id] = result
        if self.lost:
            raise TimeoutError("reply lost")
        return result

    def find_order(self, client_order_id: str) -> OrderResult | None:
        return self.results.get(client_order_id)


def _held(instrument: str, side: str = "long", units: int = 1000) -> BrokerPosition:
    return BrokerPosition(instrument, side, units, 1.10, 0.0)


# --- fixtures ----------------------------------------------------------------


@pytest.fixture(autouse=True)
def logs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep ctl away from the checkout's real logs and entry halt."""
    from scripts import ctl

    path = tmp_path / "logs"
    monkeypatch.setattr(ctl, "_LOGS_DIR", path)
    monkeypatch.setattr(ctl, "_ENTRY_HALT_FILE", path / "entry_halt.json")
    monkeypatch.setattr(ctl, "_PID_FILE", path / "supervisor.pid")
    return path


@pytest.fixture()
def journal(tmp_path: Path) -> tuple[SafeStopJournal, Path]:
    journal_path = tmp_path / "safe_stop.jsonl"
    return SafeStopJournal(journal_path=journal_path), journal_path


@pytest.fixture()
def notifier(tmp_path: Path) -> tuple[FileNotifier, Path]:
    log_path = tmp_path / "notifications.jsonl"
    return FileNotifier(log_path=log_path), log_path


def _invoke(
    *,
    two_factor,
    notifier_obj,
    journal_obj,
    process_manager,
) -> bool:
    from scripts.ctl import _do_emergency_flat  # type: ignore[import]

    return _do_emergency_flat(
        two_factor,
        notifier=notifier_obj,
        clock=FixedClock(_FIXED_AT),
        journal=journal_obj,
        process_manager=process_manager,
        env={},
        broker=_FakeBroker(),
    )


# --- tests -------------------------------------------------------------------


class TestSafeStopJournalAppend:
    def test_confirmed_two_factor_appends_emergency_flat_initiated(self, journal, notifier) -> None:
        j, journal_path = journal
        notifier_obj, _ = notifier
        pm = _FakeProcessManager(running=True)

        result = _invoke(
            two_factor=FixedTwoFactor(True),
            notifier_obj=notifier_obj,
            journal_obj=j,
            process_manager=pm,
        )

        assert result is True
        assert journal_path.exists()
        entries = [
            json.loads(ln)
            for ln in journal_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert len(entries) == 1
        entry = entries[0]
        assert entry["event_code"] == "emergency_flat_initiated"
        assert entry["initiator"] == "ctl emergency-flat-all"
        assert entry["occurred_at"].startswith("2026-04-22T12:00:00")
        assert "pid" in entry

    def test_rejected_two_factor_writes_no_journal_entry(self, journal, notifier) -> None:
        j, journal_path = journal
        notifier_obj, _ = notifier
        pm = _FakeProcessManager(running=True)

        result = _invoke(
            two_factor=FixedTwoFactor(False),
            notifier_obj=notifier_obj,
            journal_obj=j,
            process_manager=pm,
        )

        assert result is False
        assert not journal_path.exists()
        # Stop must NOT be requested when 2-factor rejected.
        assert pm.stop_calls == 0
        assert pm.is_running_calls == 0


class TestProcessManagerStopWiring:
    def test_supervisor_running_calls_stop(self, journal, notifier) -> None:
        j, _ = journal
        notifier_obj, _ = notifier
        pm = _FakeProcessManager(running=True)

        _invoke(
            two_factor=FixedTwoFactor(True),
            notifier_obj=notifier_obj,
            journal_obj=j,
            process_manager=pm,
        )

        assert pm.is_running_calls == 1
        assert pm.stop_calls == 1

    def test_supervisor_not_running_skips_stop_no_exception(self, journal, notifier) -> None:
        """U-9 fail-safe: PID file 不在 / 死プロセス → journal だけ書いて終了."""
        j, journal_path = journal
        notifier_obj, _ = notifier
        pm = _FakeProcessManager(running=False)

        try:
            result = _invoke(
                two_factor=FixedTwoFactor(True),
                notifier_obj=notifier_obj,
                journal_obj=j,
                process_manager=pm,
            )
        except Exception as exc:
            pytest.fail(f"Supervisor-未起動時に例外が発生してはならない: {exc}")

        assert result is True
        # is_running was checked, stop was NOT called.
        assert pm.is_running_calls == 1
        assert pm.stop_calls == 0
        # Journal entry was still written.
        assert journal_path.exists()
        entries = [
            json.loads(ln)
            for ln in journal_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert len(entries) == 1
        assert entries[0]["event_code"] == "emergency_flat_initiated"

    def test_supervisor_stop_returns_false_does_not_raise(self, journal, notifier) -> None:
        """is_running() == True だが stop() == False (race) でも例外を出さない."""
        j, _ = journal
        notifier_obj, _ = notifier
        pm = _FakeProcessManager(running=True, stop_returns=False)

        try:
            result = _invoke(
                two_factor=FixedTwoFactor(True),
                notifier_obj=notifier_obj,
                journal_obj=j,
                process_manager=pm,
            )
        except Exception as exc:
            pytest.fail(f"stop() == False でも例外を出してはならない: {exc}")

        assert result is True
        assert pm.stop_calls == 1


class TestExistingNotifierBehaviourPreserved:
    def test_filenotifier_event_still_written(self, journal, notifier) -> None:
        """The PR-α additions MUST NOT regress the existing FileNotifier path."""
        j, _ = journal
        notifier_obj, log_path = notifier
        pm = _FakeProcessManager(running=False)

        _invoke(
            two_factor=FixedTwoFactor(True),
            notifier_obj=notifier_obj,
            journal_obj=j,
            process_manager=pm,
        )

        assert log_path.exists()
        entry = json.loads(log_path.read_text(encoding="utf-8"))
        assert entry["event_code"] == "EMERGENCY_FLAT_ALL"
        assert entry["severity"] == "critical"


# --- the flat itself: broker positions are the truth, the DB follows fills ----

_DDL_POSITIONS = """
CREATE TABLE positions (
    position_snapshot_id TEXT PRIMARY KEY,
    order_id             TEXT,
    account_id           TEXT NOT NULL,
    instrument           TEXT NOT NULL,
    event_type           TEXT NOT NULL,
    units                NUMERIC(18,4) NOT NULL,
    avg_price            NUMERIC(18,8),
    unrealized_pl        NUMERIC(18,8),
    realized_pl          NUMERIC(18,8),
    event_time_utc       TEXT NOT NULL,
    correlation_id       TEXT
)
"""
_DDL_CLOSE_EVENTS = """
CREATE TABLE close_events (
    close_event_id       TEXT PRIMARY KEY,
    order_id             TEXT NOT NULL,
    position_snapshot_id TEXT,
    reasons              TEXT NOT NULL,
    primary_reason_code  TEXT NOT NULL,
    closed_at            TEXT NOT NULL,
    pnl_realized         NUMERIC(18,8),
    correlation_id       TEXT
)
"""
_DDL_OUTBOX = """
CREATE TABLE secondary_sync_outbox (
    outbox_id      TEXT PRIMARY KEY,
    table_name     TEXT NOT NULL,
    primary_key    TEXT NOT NULL,
    version_no     BIGINT NOT NULL DEFAULT 0,
    payload_json   TEXT NOT NULL,
    enqueued_at    TEXT NOT NULL,
    acked_at       TEXT,
    last_error     TEXT,
    attempt_count  INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    run_id         TEXT,
    environment    TEXT,
    code_version   TEXT,
    config_version TEXT
)
"""
_DDL_ORDERS = """
CREATE TABLE orders (order_id TEXT PRIMARY KEY, direction TEXT NOT NULL)
"""


def _make_db_engine(url: str = "sqlite:///:memory:"):
    from sqlalchemy import create_engine, text

    eng = create_engine(url)
    with eng.begin() as conn:
        conn.execute(text(_DDL_POSITIONS))
        conn.execute(text(_DDL_CLOSE_EVENTS))
        conn.execute(text(_DDL_OUTBOX))
        conn.execute(text(_DDL_ORDERS))
    return eng


def _seed_open_position(engine, *, order_id: str, instrument: str, account_id: str = "acc-1"):
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO orders (order_id, direction) VALUES (:oid, 'buy') "
                "ON CONFLICT DO NOTHING"
            ),
            {"oid": order_id},
        )
        conn.execute(
            text(
                "INSERT INTO positions "
                "(position_snapshot_id, order_id, account_id, instrument, "
                " event_type, units, avg_price, unrealized_pl, realized_pl, "
                " event_time_utc) "
                "VALUES (:psid, :oid, :aid, :inst, 'open', 1000, 1.10, NULL, NULL, "
                "        '2026-04-28T10:00:00+00:00')"
            ),
            {"psid": f"ps-{order_id}", "oid": order_id, "aid": account_id, "inst": instrument},
        )


class TestEmergencyFlatPositions:
    """The flat acts on the broker; a DB close needs a confirmed fill."""

    @pytest.fixture()
    def db(self, tmp_path: Path):
        url = f"sqlite:///{tmp_path / 'flat.db'}"
        engine = _make_db_engine(url)
        _seed_open_position(engine, order_id="o1", instrument="EUR_USD")
        _seed_open_position(engine, order_id="o2", instrument="USD_JPY")
        return engine, url

    def _flat(self, broker, url: str, tmp_path: Path, env=None) -> bool:
        from scripts.ctl import _do_emergency_flat  # type: ignore[import]

        return _do_emergency_flat(
            FixedTwoFactor(True),
            notifier=FileNotifier(log_path=tmp_path / "n.jsonl"),
            clock=FixedClock(_FIXED_AT),
            journal=SafeStopJournal(journal_path=tmp_path / "j.jsonl"),
            process_manager=_FakeProcessManager(running=False),
            env={"OANDA_ACCOUNT_ID": "acc-1", "DATABASE_URL": url, **(env or {})},
            broker=broker,
        )

    def _closed(self, engine) -> dict[str, tuple[str, float]]:
        from sqlalchemy import text

        with engine.connect() as conn:
            rows = conn.execute(text("SELECT * FROM close_events")).fetchall()
        return {r.order_id: (r.primary_reason_code, float(r.pnl_realized)) for r in rows}

    def test_closes_what_the_broker_holds_and_records_the_fill(self, db, tmp_path) -> None:
        engine, url = db
        # GBP_USD is unknown to the DB and must be closed all the same.
        broker = _FakeBroker([_held("EUR_USD"), _held("USD_JPY"), _held("GBP_USD", "short", 7)])
        assert self._flat(broker, url, tmp_path) is True
        assert [(r.instrument, r.side, r.size_units, r.reduce_only) for r in broker.requests] == [
            ("EUR_USD", "short", 1000, True),
            ("USD_JPY", "short", 1000, True),
            ("GBP_USD", "long", 7, True),
        ]
        closed = self._closed(engine)
        assert closed["o1"] == ("emergency_stop", pytest.approx(100.0))
        assert set(closed) == {"o1", "o2"}

    @pytest.mark.parametrize(
        "env",
        [
            {},
            {"OANDA_ACCESS_TOKEN": "tok"},
            {"OANDA_ACCESS_TOKEN": "tok", "OANDA_ENVIRONMENT": "sandbox"},
        ],
    )
    def test_without_a_usable_broker_it_refuses(self, db, tmp_path, capsys, env) -> None:
        engine, url = db
        assert self._flat(None, url, tmp_path, env) is False
        assert "NO POSITION WAS CLOSED" in capsys.readouterr().err
        assert self._closed(engine) == {}

    @pytest.mark.parametrize("failure", [ConnectionError("down"), 400])
    def test_unconfirmed_close_stays_open_and_is_reported(
        self, db, tmp_path, capsys, failure
    ) -> None:
        engine, url = db
        broker = _FakeBroker([_held("EUR_USD"), _held("USD_JPY")], closes={"EUR_USD": failure})
        assert self._flat(broker, url, tmp_path) is False
        assert "STILL OPEN: EUR_USD long" in capsys.readouterr().err
        assert set(self._closed(engine)) == {"o2"}

    def test_unreadable_after_the_closes_is_not_flat(self, db, tmp_path, capsys) -> None:
        _, url = db
        broker = _FakeBroker([_held("EUR_USD")])
        place_order = broker.place_order

        def then_unreadable(request):
            broker.unreadable = True
            return place_order(request)

        broker.place_order = then_unreadable
        assert self._flat(broker, url, tmp_path) is False
        printed = capsys.readouterr()
        assert "STILL OPEN: unknown" in printed.err
        assert "no open positions" not in printed.out

    def test_a_smaller_broker_position_does_not_close_the_db_row(
        self, db, tmp_path, capsys
    ) -> None:
        engine, url = db
        broker = _FakeBroker([_held("EUR_USD", units=400), _held("USD_JPY")])
        self._flat(broker, url, tmp_path)
        assert set(self._closed(engine)) == {"o2"}
        assert "EUR_USD long 1000: open in the DB" in capsys.readouterr().err

    def test_one_unwritable_row_does_not_stop_the_others(
        self, db, tmp_path, capsys, monkeypatch
    ) -> None:
        from fx_ai_trading.services.state_manager import StateManager

        engine, url = db
        on_close = StateManager.on_close

        def flaky(self, **kwargs):
            if kwargs["order_id"] == "o1":
                raise OSError("disk full")
            return on_close(self, **kwargs)

        monkeypatch.setattr(StateManager, "on_close", flaky)
        broker = _FakeBroker([_held("EUR_USD"), _held("USD_JPY")])
        assert self._flat(broker, url, tmp_path) is False
        assert broker.held == {}
        assert set(self._closed(engine)) == {"o2"}
        assert "the DB row of order o1 was not updated" in capsys.readouterr().err

    def test_unreadable_broker_sends_nothing(self, db, tmp_path, capsys) -> None:
        engine, url = db
        broker = _FakeBroker([_held("EUR_USD")], unreadable=True)
        assert self._flat(broker, url, tmp_path) is False
        assert broker.requests == []
        assert "STILL OPEN: unknown" in capsys.readouterr().err
        assert self._closed(engine) == {}

    def test_lost_reply_is_looked_up(self, db, tmp_path) -> None:
        engine, url = db
        broker = _FakeBroker([_held("EUR_USD"), _held("USD_JPY")], lost=True)
        assert self._flat(broker, url, tmp_path) is True
        assert set(self._closed(engine)) == {"o1", "o2"}

    def test_db_position_the_broker_does_not_hold_is_not_recorded_closed(
        self, db, tmp_path, capsys
    ) -> None:
        engine, url = db
        assert self._flat(_FakeBroker([_held("EUR_USD")]), url, tmp_path) is False
        assert "USD_JPY long 1000: open in the DB" in capsys.readouterr().err
        assert set(self._closed(engine)) == {"o1"}

    def test_broken_database_does_not_block_the_broker_side(self, tmp_path, capsys) -> None:
        broker = _FakeBroker([_held("EUR_USD")])
        assert self._flat(broker, "not a url", tmp_path) is False
        assert broker.held == {}
        assert "closes were not recorded" in capsys.readouterr().err

    def test_no_database_configured_is_said_but_is_not_a_failure(self, tmp_path, capsys) -> None:
        broker = _FakeBroker([_held("EUR_USD")])
        assert self._flat(broker, "", tmp_path) is True
        assert broker.held == {}
        assert "DATABASE_URL not set" in capsys.readouterr().out

    def test_rejected_2fa_sends_nothing(self, journal, notifier) -> None:
        from scripts.ctl import _do_emergency_flat  # type: ignore[import]

        broker = _FakeBroker([_held("EUR_USD")])
        result = _do_emergency_flat(
            FixedTwoFactor(False),
            notifier=notifier[0],
            clock=FixedClock(_FIXED_AT),
            journal=journal[0],
            process_manager=_FakeProcessManager(running=False),
            env={},
            broker=broker,
        )
        assert result is False
        assert broker.requests == []


class _Raises:
    """Every method call raises."""

    def __getattr__(self, name: str):
        def call(*_args, **_kwargs):
            raise OSError(f"{name}: disk full")

        return call


class TestNothingPreventsTheCloses:
    def _flat(self, broker, **overrides) -> bool:
        from scripts.ctl import _do_emergency_flat  # type: ignore[import]

        arguments = {
            "clock": FixedClock(_FIXED_AT),
            "process_manager": _FakeProcessManager(running=False),
            "env": {"OANDA_ACCOUNT_ID": "acc-1", "OANDA_ENVIRONMENT": "practice"},
            "broker": broker,
        }
        return _do_emergency_flat(FixedTwoFactor(True), **{**arguments, **overrides})

    @pytest.mark.parametrize(
        ("argument", "said"),
        [
            ("journal", "journal entry failed"),
            ("notifier", "notification failed"),
            ("process_manager", "Supervisor stop failed"),
        ],
    )
    def test_a_failing_step_is_reported(self, capsys, argument, said) -> None:
        broker = _FakeBroker([_held("EUR_USD")])
        assert self._flat(broker, **{argument: _Raises()}) is False
        assert broker.held == {}
        assert said in capsys.readouterr().err

    def test_unwritable_logs(self, logs_dir: Path, capsys) -> None:
        logs_dir.write_text("a file where the directory should be")
        broker = _FakeBroker([_held("EUR_USD")])
        assert self._flat(broker) is False
        assert broker.held == {}
        err = capsys.readouterr().err
        assert "ENTRY HALT" in err
        assert "runners may open new positions" in err

    def test_a_console_that_cannot_print(self, monkeypatch) -> None:
        def broken(*_args, **_kwargs):
            raise UnicodeEncodeError("cp932", "x", 0, 1, "no such character")

        monkeypatch.setattr("scripts.ctl.click.echo", broken)
        broker = _FakeBroker([_held("EUR_USD")])
        assert self._flat(broker) is True
        assert broker.held == {}

    def test_a_database_that_fails_during_the_flat(self, tmp_path, capsys) -> None:
        # An empty SQLite file: every query fails, after the closes went out.
        broker = _FakeBroker([_held("EUR_USD")])
        env = {"OANDA_ACCOUNT_ID": "acc-1", "DATABASE_URL": f"sqlite:///{tmp_path / 'empty.db'}"}
        assert self._flat(broker, env=env) is False
        assert broker.held == {}
        assert "DB not fully updated" in capsys.readouterr().err

    def test_a_broker_that_cannot_be_built_still_stops_the_supervisor(
        self, monkeypatch, capsys
    ) -> None:
        def broken(_env):
            raise RuntimeError("unexpected")

        monkeypatch.setattr("scripts.ctl._build_flat_broker", broken)
        pm = _FakeProcessManager(running=True)
        assert self._flat(None, process_manager=pm) is False
        assert pm.stop_calls == 1
        assert "NO POSITION WAS CLOSED" in capsys.readouterr().err

    @pytest.mark.parametrize("units", [0.5, math.inf])
    def test_an_odd_position_does_not_stop_the_others(self, capsys, units) -> None:
        broker = _FakeBroker([_held("GBP_USD", units=units), _held("EUR_USD")])
        flat = self._flat(broker)
        assert ("EUR_USD", "long") not in broker.held
        assert flat is (units == 0.5)
        assert all(math.isfinite(r.size_units) for r in broker.requests)
        err = capsys.readouterr().err
        assert ("STILL OPEN: GBP_USD" in err) is (units == math.inf)


class TestEntryHalt:
    def test_is_set_before_the_first_close_and_stays(self, logs_dir: Path, journal) -> None:
        from scripts.ctl import _do_emergency_flat  # type: ignore[import]

        halt = logs_dir / "entry_halt.json"
        seen: list[bool] = []

        class _Watching(_FakeBroker):
            def get_positions(self, account_id: str) -> list[BrokerPosition]:
                seen.append(entry_halt.active(halt) is not None)
                return super().get_positions(account_id)

        _do_emergency_flat(
            FixedTwoFactor(True),
            clock=FixedClock(_FIXED_AT),
            journal=journal[0],
            process_manager=_FakeProcessManager(running=False),
            env={},
            broker=_Watching([_held("EUR_USD")]),
        )
        assert seen == [True, True]
        assert entry_halt.active(halt) is not None

    def test_rejected_2fa_does_not_halt(self, logs_dir: Path, journal, notifier) -> None:
        _invoke(
            two_factor=FixedTwoFactor(False),
            notifier_obj=notifier[0],
            journal_obj=journal[0],
            process_manager=_FakeProcessManager(running=False),
        )
        assert entry_halt.active(logs_dir / "entry_halt.json") is None

    def test_every_real_order_runner_watches_the_file_ctl_writes(self) -> None:
        # In a fresh interpreter: the fixtures here redirect ctl's paths.
        code = (
            "from scripts import ctl, run_paper_decision_loop as loop, run_volume_mode as vol;"
            "assert ctl._ENTRY_HALT_FILE == loop._ENTRY_HALT_PATH == vol.ENTRY_HALT_FILE;"
            "assert ctl._ENTRY_HALT_FILE.is_absolute()"
        )
        root = Path(__file__).resolve().parents[2]
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root / "src"), str(root)])}
        subprocess.run([sys.executable, "-c", code], cwd=root, env=env, check=True)


def test_account_and_environment_are_shown_before_the_challenge(capsys, journal) -> None:
    from scripts.ctl import _do_emergency_flat  # type: ignore[import]

    shown: list[str] = []

    class _Challenge:
        def run_challenge(self) -> bool:
            shown.append(capsys.readouterr().out)
            return False

    _do_emergency_flat(
        _Challenge(),  # type: ignore[arg-type]
        journal=journal[0],
        env={"OANDA_ACCOUNT_ID": "acc-1", "OANDA_ENVIRONMENT": "live"},
        broker=_FakeBroker(),
    )
    assert "OANDA account: acc-1" in shown[0]
    assert "OANDA environment: live" in shown[0]
