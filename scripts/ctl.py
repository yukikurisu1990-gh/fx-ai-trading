#!/usr/bin/env python
"""ctl -- control CLI for FX-AI Trading system (M22 / Mi-CTL-1).

Commands:
  start                          Start Supervisor subprocess (records PID)
  stop                           Stop Supervisor gracefully (SIGTERM → SIGKILL)
  resume-from-safe-stop          Resume from safe_stop state and release the entry
                                 halt (requires --reason)
  run-reconciler                 Trigger manual reconciliation
  emergency-flat-all             Halt entries and flatten all positions (2-factor
                                 required)

Usage:
    python scripts/ctl.py start [--confirm-live-trading]
    python scripts/ctl.py stop
    python scripts/ctl.py resume-from-safe-stop --reason="..."
    python scripts/ctl.py run-reconciler
    python scripts/ctl.py emergency-flat-all
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

import click

# Ensure the src layout is importable when running as a script.
_repo_root = Path(__file__).resolve().parents[1]
_src_root = _repo_root / "src"
if str(_src_root) not in sys.path:
    sys.path.insert(0, str(_src_root))

from fx_ai_trading.adapters.notifier.file import FileNotifier  # noqa: E402
from fx_ai_trading.common.clock import Clock, WallClock  # noqa: E402
from fx_ai_trading.common.exceptions import ConfigError  # noqa: E402
from fx_ai_trading.domain.broker import Broker  # noqa: E402
from fx_ai_trading.domain.notifier import NotifyEvent  # noqa: E402
from fx_ai_trading.ops import entry_halt  # noqa: E402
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
_ENTRY_HALT_FILE = _LOGS_DIR / entry_halt.FILE_NAME

# ---------------------------------------------------------------------------
# Helpers — testable internal functions
# ---------------------------------------------------------------------------


def _echo(message: str, *, err: bool = False) -> None:
    """click.echo that never raises: a console problem must not stop a flat."""
    try:
        click.echo(message, err=err)
    except Exception:  # noqa: BLE001 — e.g. a character the console cannot encode
        with contextlib.suppress(Exception):
            click.echo(message.encode("ascii", "replace").decode("ascii"), err=err)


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
        _echo("DATABASE_URL not set: closes are not recorded in the DB.")

    report = flatten_account(broker=broker, account_id=account_id, state_manager=state_manager)
    if db_problem is not None:
        report.problems.append(db_problem)

    _echo(
        f"Emergency flat: {len(report.closed)} position(s) closed at the broker, "
        f"{report.db_closed} DB row(s) closed."
    )
    for problem in report.problems:
        _echo(f"PROBLEM: {problem}", err=True)
    if report.remaining is None:
        _echo("STILL OPEN: unknown. The broker could not be read. Check it now.", err=True)
    for position in report.remaining or []:
        _echo(f"STILL OPEN: {position.instrument} {position.side} {position.units}", err=True)
    if report.confirmed_flat:
        _echo("The broker reports no open positions.")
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

    Once 2-factor is confirmed, in this order:
      1. halt entries: runners that send real orders stop opening positions
         until ``resume-from-safe-stop`` (their exits keep running),
      2. append ``emergency_flat_initiated`` to ``SafeStopJournal`` and send
         the FileNotifier critical event,
      3. close every position the broker holds (*broker*, or one built from
         the OANDA_* variables),
      4. request Supervisor stop via ``ProcessManager.stop()``, whose signal
         handler fires ``trigger_safe_stop`` (PR-α / U-9).  No-op when no
         Supervisor is running.
    The closes come before the stop because the stop can take many seconds or
    fail, and the halt already keeps positions from being opened.  A loop
    closing at the same moment is harmless: every close is reduce-only.

    A failing step never prevents the ones after it; it is reported at the
    end and makes the result False.
    """
    _env = env if env is not None else os.environ
    account_id = _env.get("OANDA_ACCOUNT_ID", "").strip()
    environment = _env.get("OANDA_ENVIRONMENT", "").strip()

    _echo("=" * 60)
    _echo("EMERGENCY FLAT ALL: 2-factor confirmation required")
    _echo(f"OANDA account: {account_id or '(not set)'}")
    _echo(f"OANDA environment: {environment or '(not set)'}")
    _echo("=" * 60)

    if not two_factor.run_challenge():
        _log.warning("emergency-flat-all: 2-factor confirmation REJECTED — aborted")
        _echo("Operation aborted: confirmation failed.")
        return False

    _log.critical("emergency-flat-all: 2-factor CONFIRMED — executing emergency flat")

    _clock: Clock = clock or WallClock()
    occurred_at = _clock.now()
    failures: list[str] = []

    def attempt(what: str, step: Callable[[], None]) -> None:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 — the closes must still happen
            _log.exception("emergency-flat-all: %s failed", what)
            failures.append(f"{what} failed: {type(exc).__name__}: {exc}")

    def record() -> None:
        _ensure_logs_dir()
        _journal = journal or SafeStopJournal(journal_path=_LOGS_DIR / "safe_stop.jsonl")
        _journal.append(
            {
                "event_code": "emergency_flat_initiated",
                "occurred_at": occurred_at.isoformat(),
                "initiator": "ctl emergency-flat-all",
                "pid": os.getpid(),
            }
        )

    def notify() -> None:
        event = NotifyEvent(
            event_code="EMERGENCY_FLAT_ALL",
            severity="critical",
            payload={"initiator": "ctl", "pid": os.getpid()},
            occurred_at=occurred_at,
        )
        _notifier = notifier or FileNotifier(log_path=_LOGS_DIR / "notifications.jsonl")
        _notifier.send(event, severity="critical", payload=event.payload)

    def stop_supervisor() -> None:
        # is_running() == False covers both "PID file missing" and "stale PID".
        _pm = process_manager or ProcessManager(pid_file=_PID_FILE)
        if not _pm.is_running():
            _echo("Supervisor not running: stop skipped.")
        elif _pm.stop():
            _echo("Supervisor stop requested. safe_stop sequence delegated to its signal handler.")
        else:
            _echo("Supervisor stop requested but process was not running.")

    attempt(
        "ENTRY HALT (runners may open new positions; stop them by hand)",
        lambda: entry_halt.engage(
            _ENTRY_HALT_FILE, reason="ctl emergency-flat-all", occurred_at=occurred_at
        ),
    )
    attempt("journal entry", record)
    attempt("notification", notify)

    # Without a usable broker nothing is closed anywhere, so the DB must not
    # say otherwise.
    flat = False
    try:
        if broker is None:
            broker = _build_flat_broker(_env)
    except Exception as exc:  # noqa: BLE001 — whatever it is, the operator must act now
        _log.critical("emergency-flat: REFUSED, no usable broker: %s", exc)
        failures.append(
            f"REFUSED: no usable broker ({exc}). NO POSITION WAS CLOSED and the DB is "
            "unchanged. Close the positions on the broker's own screen now."
        )
    else:
        try:
            report = _do_emergency_flat_positions(
                broker=broker,
                account_id=account_id,
                db_url=_env.get("DATABASE_URL", "").strip(),
                clock=_clock,
            )
            flat = report.confirmed_flat and not report.problems
        except Exception as exc:  # noqa: BLE001
            _log.exception("emergency-flat-all: closing the positions failed")
            failures.append(
                f"closing the positions failed ({type(exc).__name__}: {exc}). "
                "Positions may still be open: check the broker's own screen now."
            )

    attempt("Supervisor stop", stop_supervisor)

    if entry_halt.active(_ENTRY_HALT_FILE) is not None:
        _echo("New entries are halted until `ctl resume-from-safe-stop`.")
    _echo("An order already on its way can still fill after this: check the broker again.")
    for failure in failures:
        _echo(f"PROBLEM: {failure}", err=True)
    return flat and not failures


def _do_resume(
    reason: str,
    journal: SafeStopJournal | None = None,
    clock: Clock | None = None,
) -> None:
    """Record a safe_stop resume event to the journal, then allow entries again.

    The entry halt is released only once the resume is on record.
    """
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
    _echo(json.dumps(entry, ensure_ascii=False))
    if entry_halt.release(_ENTRY_HALT_FILE):
        _echo("Entry halt released: runners may open positions again.")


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
        _echo(f"Error: {exc}", err=True)
        sys.exit(1)

    _echo(f"Supervisor started (PID {pid}).")
    if confirm_live_trading:
        _log.info("ctl start --confirm-live-trading: operator_confirmed=True")
        _echo("Live trading confirmation flag set.")


@cli.command()
def stop() -> None:
    """Stop Supervisor gracefully (SIGTERM → SIGKILL)."""
    pm = ProcessManager(pid_file=_PID_FILE)
    stopped = pm.stop()
    if stopped:
        _echo("Supervisor stopped.")
    else:
        _echo("No running Supervisor found.", err=True)
        sys.exit(1)


@cli.command("resume-from-safe-stop")
@click.option("--reason", required=True, help="Reason for resuming (audit log entry).")
def resume_from_safe_stop(reason: str) -> None:
    """Resume from safe_stop state: record the reason and release the entry halt."""
    _do_resume(reason)
    _echo("Safe-stop resume recorded.")


@cli.command("run-reconciler")
def run_reconciler() -> None:
    """Trigger manual reconciliation (logs intent; real wiring in M15)."""
    _log.info("ctl run-reconciler: manual reconciliation requested")
    _echo("Manual reconciliation triggered. Check logs for progress.")


@cli.command("emergency-flat-all")
def emergency_flat_all() -> None:
    """Flatten all positions — 2-factor confirmation required."""
    success = _do_emergency_flat(ConsoleTwoFactor())
    if not success:
        sys.exit(1)


if __name__ == "__main__":
    cli()
