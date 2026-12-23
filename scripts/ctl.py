#!/usr/bin/env python
"""ctl -- control CLI for FX-AI Trading system (M22 / Mi-CTL-1).

Commands:
  start                          Start Supervisor subprocess (records PID)
  stop                           Stop Supervisor gracefully (SIGTERM → SIGKILL)
  resume-from-safe-stop          Resume from safe_stop state (requires --reason)
  run-reconciler                 Trigger manual reconciliation
  emergency-flat-all             Flatten all positions (2-factor required)

Usage:
    python scripts/ctl.py start [--confirm-live-trading]
    python scripts/ctl.py stop
    python scripts/ctl.py resume-from-safe-stop --reason="..."
    python scripts/ctl.py run-reconciler
    python scripts/ctl.py emergency-flat-all
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path

import click

# Ensure the src layout is importable when running as a script.
_repo_root = Path(__file__).resolve().parents[1]
_src_root = _repo_root / "src"
if str(_src_root) not in sys.path:
    sys.path.insert(0, str(_src_root))

from fx_ai_trading.adapters.notifier.file import FileNotifier  # noqa: E402
from fx_ai_trading.common.clock import Clock, WallClock  # noqa: E402
from fx_ai_trading.common.exceptions import AccountTypeMismatch, ConfigError  # noqa: E402
from fx_ai_trading.domain.broker import Broker  # noqa: E402
from fx_ai_trading.domain.notifier import NotifyEvent  # noqa: E402
from fx_ai_trading.ops.process_manager import ProcessManager  # noqa: E402
from fx_ai_trading.ops.two_factor import ConsoleTwoFactor, TwoFactorAuthenticator  # noqa: E402
from fx_ai_trading.services.emergency_flat import (  # noqa: E402
    EmergencyFlatReport,
    flatten_account,
)
from fx_ai_trading.supervisor.safe_stop_journal import SafeStopJournal  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [ctl] %(message)s",
)
_log = logging.getLogger(__name__)

_LOGS_DIR = _repo_root / "logs"
_PID_FILE = _LOGS_DIR / "supervisor.pid"

# ---------------------------------------------------------------------------
# Helpers — testable internal functions
# ---------------------------------------------------------------------------


def _ensure_logs_dir() -> None:
    _LOGS_DIR.mkdir(parents=True, exist_ok=True)


def _build_flat_broker(env: Mapping[str, str]) -> Broker:
    """Build the broker for the account named in *env*; raise if it cannot be used."""
    from fx_ai_trading.adapters.broker.oanda import OandaBroker

    names = ("OANDA_ACCESS_TOKEN", "OANDA_ACCOUNT_ID", "OANDA_ENVIRONMENT")
    missing = [n for n in names if not env.get(n, "").strip()]
    if missing:
        raise ConfigError(f"{', '.join(missing)} not set")
    environment = env["OANDA_ENVIRONMENT"].strip()
    return OandaBroker(
        account_id=env["OANDA_ACCOUNT_ID"].strip(),
        access_token=env["OANDA_ACCESS_TOKEN"].strip(),
        account_type="live" if environment == "live" else "demo",
        environment=environment,
    )


def _do_emergency_flat_positions(
    *,
    broker: Broker,
    account_id: str,
    db_url: str,
    clock: Clock,
) -> EmergencyFlatReport:
    """Close every position the broker holds and print what is still open.

    An empty *db_url* skips the bookkeeping only: real positions are closed
    whether or not the DB is configured.
    """
    from fx_ai_trading.services.state_manager import StateManager

    state_manager = None
    db_problem = None
    if db_url:
        from sqlalchemy import create_engine

        try:
            state_manager = StateManager(create_engine(db_url), account_id=account_id, clock=clock)
        except Exception as exc:  # noqa: BLE001 — must not block the broker-side flat
            db_problem = f"DB unusable ({type(exc).__name__}): closes were not recorded"
    else:
        click.echo("DATABASE_URL not set: closes are not recorded in the DB.")

    report = flatten_account(broker=broker, account_id=account_id, state_manager=state_manager)
    if db_problem is not None:
        report.problems.append(db_problem)

    click.echo(
        f"Emergency flat: {len(report.closed)} position(s) closed at the broker, "
        f"{report.db_closed} DB row(s) closed."
    )
    for problem in report.problems:
        click.echo(f"PROBLEM: {problem}", err=True)
    if report.remaining is None:
        click.echo("STILL OPEN: unknown — the broker could not be read. Check it now.", err=True)
    for position in report.remaining or []:
        click.echo(f"STILL OPEN: {position.instrument} {position.side} {position.units}", err=True)
    if report.confirmed_flat:
        click.echo("The broker reports no open positions.")
    return report


def _do_emergency_flat(
    two_factor: TwoFactorAuthenticator,
    notifier: FileNotifier | None = None,
    clock: Clock | None = None,
    journal: SafeStopJournal | None = None,
    process_manager: ProcessManager | None = None,
    env: Mapping[str, str] | None = None,
    broker: Broker | None = None,
) -> bool:
    """Execute emergency flat with 2-factor confirmation.

    Returns True only if the operation was authorised, the broker reports no
    open position afterwards and the DB (if configured) agrees.  Returns False if the
    2-factor challenge was rejected, if no broker is usable, or if anything
    is still open or unknown; what remains is printed.

    PR-α (U-9): once 2-factor is confirmed and the FileNotifier event has
    been written, this function additionally
      1. appends an ``emergency_flat_initiated`` entry to ``SafeStopJournal``
         (durable, append-only — survives DB failure),
      2. requests Supervisor stop via ``ProcessManager.stop()`` so that the
         existing in-Supervisor signal handler fires
         ``trigger_safe_stop`` and produces the canonical
         ``safe_stop.triggered`` journal entry, and
      3. calls ``_do_emergency_flat_positions()`` to close every position
         the broker holds (*broker*, or one built from the OANDA_* variables).
    Supervisor-未起動時 (PID file 不在 / 死プロセス) は journal append のみ
    実行し stop は no-op (fail-safe; cross-process magic は導入しない).
    DB 接続失敗時も broker 側の決済は行い、False を返す.
    """
    click.echo("=" * 60)
    click.echo("EMERGENCY FLAT ALL — 2-factor confirmation required")
    click.echo("=" * 60)

    if not two_factor.run_challenge():
        _log.warning("emergency-flat-all: 2-factor confirmation REJECTED — aborted")
        click.echo("Operation aborted: confirmation failed.")
        return False

    _log.critical("emergency-flat-all: 2-factor CONFIRMED — executing emergency flat")

    _ensure_logs_dir()
    _clock: Clock = clock or WallClock()
    occurred_at = _clock.now()

    event = NotifyEvent(
        event_code="EMERGENCY_FLAT_ALL",
        severity="critical",
        payload={"initiator": "ctl", "pid": os.getpid()},
        occurred_at=occurred_at,
    )

    _notifier = notifier or FileNotifier(log_path=_LOGS_DIR / "notifications.jsonl")
    _notifier.send(event, severity="critical", payload=event.payload)

    # PR-α (U-9): wire emergency-flat-all to the SafeStop sequence.
    # Step 1: durable journal append (independent of Supervisor liveness).
    _journal = journal or SafeStopJournal(journal_path=_LOGS_DIR / "safe_stop.jsonl")
    _journal.append(
        {
            "event_code": "emergency_flat_initiated",
            "occurred_at": occurred_at.isoformat(),
            "initiator": "ctl emergency-flat-all",
            "pid": os.getpid(),
        }
    )

    # Step 2: request Supervisor stop only when one is actually running.
    # is_running() == False covers both "PID file missing" and "stale PID";
    # in either case stop is a no-op (fail-safe).
    _pm = process_manager or ProcessManager(pid_file=_PID_FILE)
    if _pm.is_running():
        stopped = _pm.stop()
        if stopped:
            click.echo(
                "Supervisor stop requested. safe_stop sequence delegated to its signal handler."
            )
        else:
            click.echo("Supervisor stop requested but process was not running.")
    else:
        _log.info("emergency-flat-all: Supervisor not running — journal recorded, stop is no-op")
        click.echo("Supervisor not running — journal entry recorded; stop skipped (fail-safe).")

    click.echo("Emergency flat request recorded. Notifier critical event sent.")

    # Step 3: flatten the real account.  Without a usable broker nothing is
    # closed anywhere, so the DB must not say otherwise.
    _env = env if env is not None else os.environ
    if broker is None:
        try:
            broker = _build_flat_broker(_env)
        except (AccountTypeMismatch, ConfigError, ValueError) as exc:
            _log.critical("emergency-flat: REFUSED, no usable broker: %s", exc)
            click.echo(
                f"REFUSED: no usable broker ({exc}). NO POSITION WAS CLOSED and the DB is "
                "unchanged. Close the positions on the broker's own screen now.",
                err=True,
            )
            return False
    report = _do_emergency_flat_positions(
        broker=broker,
        account_id=_env.get("OANDA_ACCOUNT_ID", "").strip(),
        db_url=_env.get("DATABASE_URL", "").strip(),
        clock=_clock,
    )
    return report.confirmed_flat and not report.problems


def _do_resume(
    reason: str,
    journal: SafeStopJournal | None = None,
    clock: Clock | None = None,
) -> None:
    """Record a safe_stop resume event to the journal."""
    _ensure_logs_dir()
    _clock: Clock = clock or WallClock()
    entry = {
        "event_code": "SAFE_STOP_RESUME",
        "reason": reason,
        "occurred_at": _clock.now().isoformat(),
        "initiator": "ctl resume-from-safe-stop",
    }
    _journal = journal or SafeStopJournal(journal_path=_LOGS_DIR / "safe_stop.jsonl")
    _journal.append(entry)
    _log.info("resume-from-safe-stop: reason=%s", reason)
    click.echo(json.dumps(entry, ensure_ascii=False))


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


@click.group()
def cli() -> None:
    """FX-AI Trading control CLI."""


@cli.command()
@click.option(
    "--confirm-live-trading",
    is_flag=True,
    default=False,
    help="Pass this flag when starting with a live OANDA account.",
)
def start(confirm_live_trading: bool) -> None:
    """Start Supervisor subprocess (records PID in logs/supervisor.pid)."""
    _ensure_logs_dir()
    pm = ProcessManager(pid_file=_PID_FILE)
    try:
        pid = pm.start()
    except RuntimeError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    click.echo(f"Supervisor started (PID {pid}).")
    if confirm_live_trading:
        _log.info("ctl start --confirm-live-trading: operator_confirmed=True")
        click.echo("Live trading confirmation flag set.")


@cli.command()
def stop() -> None:
    """Stop Supervisor gracefully (SIGTERM → SIGKILL)."""
    pm = ProcessManager(pid_file=_PID_FILE)
    stopped = pm.stop()
    if stopped:
        click.echo("Supervisor stopped.")
    else:
        click.echo("No running Supervisor found.", err=True)
        sys.exit(1)


@cli.command("resume-from-safe-stop")
@click.option("--reason", required=True, help="Reason for resuming (audit log entry).")
def resume_from_safe_stop(reason: str) -> None:
    """Resume from safe_stop state. Records reason in safe_stop.jsonl."""
    _do_resume(reason)
    click.echo("Safe-stop resume recorded.")


@cli.command("run-reconciler")
def run_reconciler() -> None:
    """Trigger manual reconciliation (logs intent; real wiring in M15)."""
    _log.info("ctl run-reconciler: manual reconciliation requested")
    click.echo("Manual reconciliation triggered. Check logs for progress.")


@cli.command("emergency-flat-all")
def emergency_flat_all() -> None:
    """Flatten all positions — 2-factor confirmation required."""
    success = _do_emergency_flat(ConsoleTwoFactor())
    if not success:
        sys.exit(1)


if __name__ == "__main__":
    cli()
