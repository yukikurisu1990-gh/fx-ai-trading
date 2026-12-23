"""``run_paper_decision_loop`` — D3 bar-cadence decision runner (Phase 9.1/9.2).

Wires the full D3 pipeline for paper trading:

  BarFeed  →  FeatureService  →  run_strategy_cycle  →  run_meta_cycle
                                                              ↓
                                                    MetaDecision (logged)
                                                              ↓
                                               (if trade + not --dry-run)
                                          Phase 9.X-K pre-trade gate:
                                            1. Clip cap (--max-units)
                                            2. Margin-aware sizing (--max-leverage)
                                            3. Daily DD brake (--daily-dd-pct)
                                            → position opened (paper)

Phase 1 invariants enforced:
  I-1  : decisions at bar cadence (1m/5m Candle), not tick cadence.
  I-5  : MetaDeciderService scores by ev_after_cost.
  I-6  : run_strategy_cycle writes ALL candidate signals (enabled/disabled).
  I-7  : FeatureService is deterministic (same bars → same FeatureSet).
  I-8  : Instrument list fetched dynamically from OANDA (live mode).

Modes:
  replay  --replay-candles <path> --instrument <sym>
            Reads a fetch_oanda_candles JSONL. Single instrument. No OANDA creds needed.
  live    (no --replay-candles)
            Polls OANDA for bar closes. Instruments from OandaInstrumentRegistry
            unless --instrument overrides to a single pair.

Usage:
  # Replay
  python -m scripts.run_paper_decision_loop \\
    --account-id <id> --instrument EUR_USD \\
    --replay-candles data/eurusd_m5.jsonl [--dry-run]

  # Live (dynamic all-pair)
  python -m scripts.run_paper_decision_loop \\
    --account-id <id> [--dry-run]

Environment variables:
  DATABASE_URL        — required.
  OANDA_ACCOUNT_ID    — used if --account-id omitted.
  OANDA_ACCESS_TOKEN  — required in live mode.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import platform
import sys
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from fx_ai_trading.adapters.broker.paper import PaperBroker
from fx_ai_trading.adapters.instrument_registry import OandaInstrumentRegistry
from fx_ai_trading.adapters.price_feed.candle_file_bar_feed import CandleFileBarFeed
from fx_ai_trading.adapters.price_feed.oanda_bar_feed import OandaBarFeed
from fx_ai_trading.common.clock import Clock, WallClock
from fx_ai_trading.common.exceptions import AccountTypeMismatchRuntime, ConfigError
from fx_ai_trading.common.ulid import generate_ulid
from fx_ai_trading.config.common_keys_context import CommonKeysContext
from fx_ai_trading.domain.broker import Broker, OrderRequest, OrderResult
from fx_ai_trading.domain.price_feed import Candle, callable_to_quote_feed
from fx_ai_trading.domain.risk import Instrument
from fx_ai_trading.ops import entry_halt
from fx_ai_trading.ops.logging_config import apply_logging_config
from fx_ai_trading.repositories.orders import OrdersRepository
from fx_ai_trading.services.exit_gate_runner import run_exit_gate
from fx_ai_trading.services.exit_policy import ExitPolicyService
from fx_ai_trading.services.feature_service import FeatureService
from fx_ai_trading.services.jpy_conversion import PriceLookup, quote_to_jpy_rate
from fx_ai_trading.services.meta_cycle_runner import MetaCycleConfig, run_meta_cycle
from fx_ai_trading.services.position_sizer import PositionSizerService
from fx_ai_trading.services.risk_manager import RiskManagerService
from fx_ai_trading.services.session_close import SessionClosePolicy
from fx_ai_trading.services.startup_position_check import check_position_integrity
from fx_ai_trading.services.state_manager import OpenPositionInfo, StateManager
from fx_ai_trading.services.strategies.atr import ATRStrategy
from fx_ai_trading.services.strategies.bollinger import BollingerStrategy
from fx_ai_trading.services.strategies.lgbm_strategy import LGBMStrategy
from fx_ai_trading.services.strategies.ma import MAStrategy
from fx_ai_trading.services.strategies.macd import MACDStrategy
from fx_ai_trading.services.strategies.rsi import RSIStrategy
from fx_ai_trading.services.strategy_runner import run_strategy_cycle

if TYPE_CHECKING:
    from fx_ai_trading.adapters.broker.oanda_api_client import OandaAPIClient
    from fx_ai_trading.domain.feature import FeatureSet

_log = logging.getLogger(__name__)

_T = TypeVar("_T")

# Set by `ctl emergency-flat-all`; no real entry is sent while it exists.
_ENTRY_HALT_PATH = Path(__file__).resolve().parents[1] / "logs" / entry_halt.FILE_NAME

_ENV_DATABASE_URL = "DATABASE_URL"
_ENV_OANDA_ACCOUNT_ID = "OANDA_ACCOUNT_ID"
_ENV_OANDA_ACCESS_TOKEN = "OANDA_ACCESS_TOKEN"

# Rolling bar history depth for FeatureService.
# Default 100 bars covers Phase 9.16 baseline (SMA_50 needs ≥50 bars).
# When --feature-groups mtf is active, weekly stats need ≥7 days of m5
# bars (~2,016) — depth is auto-expanded in run() based on enabled groups.
# When --feature-groups vol is active, ewma_var_60 needs ~7 half-lives
# (~420 bars) for the EWMA to converge cleanly.
_HISTORY_DEPTH_BASELINE = 100
_HISTORY_DEPTH_VOL = 500  # halflife=60 EWMA × ~7 half-lives + safety margin
_HISTORY_DEPTH_MTF = 2100  # 7d × 24h × 12 bars/h + safety margin
_HISTORY_DEPTH = _HISTORY_DEPTH_BASELINE  # back-compat module-level alias

# Phase 9.X-O clip cap: 0 = no cap (rely on leverage cap only).
_DEFAULT_MAX_UNITS = 0

# Phase 9.X-N margin-aware: Japan FX leverage limit (25:1).
_DEFAULT_MAX_LEVERAGE = 25.0

# Phase 9.X-J daily DD brake: halt if daily loss exceeds 3% of opening balance.
_DEFAULT_DAILY_DD_PCT = 3.0

# Phase 9.X-O recommended initial balance (¥300k) and risk per trade (1%).
_DEFAULT_INITIAL_BALANCE = 300_000.0
_DEFAULT_RISK_PCT = 1.0

# How long an order the broker does not know may still be in flight.
_UNKNOWN_ORDER_GRACE = timedelta(seconds=60)

# NY 17:00 flat rule (live bar-feed mode).
_DEFAULT_SESSION_FLAT_LEAD_MIN = 15
_DEFAULT_SESSION_ENTRY_CUTOFF_MIN = 60

# MetaDecision adopted_direction → PaperBroker side mapping.
_DIRECTION_TO_BROKER_SIDE: dict[str, str] = {"buy": "long", "sell": "short"}

# B-2 triple-barrier TP/SL ATR multipliers (matching train_lgbm_models.py).
# Used to compute absolute price TP/SL levels stored in _tpsl_map at open time.
_TP_MULT = 1.5
_SL_MULT = 1.0

# Reference data required before any FK-dependent table can be written.
_BROKER_SEED = ("OANDA", "OANDA", "https://api-fxpractice.oanda.com")
_INSTRUMENT_SEED: list[tuple[str, str, str, int]] = [
    ("AUD_CAD", "AUD", "CAD", -4),
    ("AUD_JPY", "AUD", "JPY", -2),
    ("AUD_NZD", "AUD", "NZD", -4),
    ("AUD_USD", "AUD", "USD", -4),
    ("CHF_JPY", "CHF", "JPY", -2),
    ("EUR_AUD", "EUR", "AUD", -4),
    ("EUR_CAD", "EUR", "CAD", -4),
    ("EUR_CHF", "EUR", "CHF", -4),
    ("EUR_GBP", "EUR", "GBP", -4),
    ("EUR_JPY", "EUR", "JPY", -2),
    ("EUR_USD", "EUR", "USD", -4),
    ("GBP_AUD", "GBP", "AUD", -4),
    ("GBP_CHF", "GBP", "CHF", -4),
    ("GBP_JPY", "GBP", "JPY", -2),
    ("GBP_USD", "GBP", "USD", -4),
    ("NZD_JPY", "NZD", "JPY", -2),
    ("NZD_USD", "NZD", "USD", -4),
    ("USD_CAD", "USD", "CAD", -4),
    ("USD_CHF", "USD", "CHF", -4),
    ("USD_JPY", "USD", "JPY", -2),
]


def _ensure_reference_data(engine) -> None:
    """Seed brokers + instruments on every startup (idempotent, ON CONFLICT DO NOTHING).

    Prevents FK cascading failures when these reference tables are accidentally
    wiped (migration re-run, restore from backup, etc.).
    """
    from sqlalchemy import text as _text

    broker_id, broker_name, broker_url = _BROKER_SEED
    with engine.begin() as conn:
        conn.execute(
            _text(
                "INSERT INTO brokers (broker_id, name, api_base_url)"
                " VALUES (:id, :name, :url) ON CONFLICT (broker_id) DO NOTHING"
            ),
            {"id": broker_id, "name": broker_name, "url": broker_url},
        )
        for inst, base, quote, pip_loc in _INSTRUMENT_SEED:
            conn.execute(
                _text(
                    "INSERT INTO instruments"
                    " (instrument, base_currency, quote_currency, pip_location, min_trade_units)"
                    " VALUES (:inst, :base, :quote, :pip, :min_units)"
                    " ON CONFLICT (instrument) DO NOTHING"
                ),
                {"inst": inst, "base": base, "quote": quote, "pip": pip_loc, "min_units": 1000},
            )
    _log.info("reference data: brokers + %d instruments ensured", len(_INSTRUMENT_SEED))


# ---------------------------------------------------------------------------
# Granularity helper
# ---------------------------------------------------------------------------


def _granularity_minutes(granularity: str) -> int:
    """Return the number of minutes per bar for an OANDA granularity string.

    Examples: "M1" → 1, "M5" → 5, "H1" → 60, "H4" → 240.
    Falls back to 5 (M5) for unrecognised strings.
    """
    gran = granularity.upper()
    if gran.startswith("M"):
        try:
            return int(gran[1:])
        except ValueError:
            pass
    if gran.startswith("H"):
        try:
            return int(gran[1:]) * 60
        except ValueError:
            pass
    return 5


def _feature_as_of_time(bar_open_utc: datetime, granularity: str) -> datetime:
    """Feature as-of = decision-bar CLOSE time (F8_FEATURE_ASOF_CONTRACT_ALIGNED).

    BarFeed emits *completed* bars stamped with their OPEN timestamp
    (OandaBarFeed polls completed candles only; CandleFileBarFeed replays
    completed candles).  FeatureService.build() filters candle history
    strictly ``timestamp < as_of_time`` (feature_service.py), so passing the
    bar OPEN time excluded the just-completed decision bar and made serve-time
    features one full bar staler than training/backtest, which include the
    completed decision bar's close (audit F-8, F8-D).

    Passing open + bar duration (derived from the runner granularity via
    ``_granularity_minutes``) includes the completed decision bar, while
    in-progress/future bars remain excluded by the feed layer — only completed
    bars ever enter the history buffer, so the strict ``<`` filter at bar
    close time cannot admit an unfinished bar.

    This intentionally shifts paper/replay and live equally: the equal shift
    IS the train/serve contract alignment, not a live-only patch.
    """
    return bar_open_utc + timedelta(minutes=_granularity_minutes(granularity))


# ---------------------------------------------------------------------------
# F8-C barrier anchor helpers
# ---------------------------------------------------------------------------


def _barrier_prices(
    fill_price: float | None,
    atr: float | None,
    price_dp: int,
    direction: str,
    tp_mult: float = _TP_MULT,
    sl_mult: float = _SL_MULT,
) -> tuple[float, float] | None:
    """TP/SL price barriers anchored at the ACTUAL entry fill price.

    F8_LIVE_BARRIER_ANCHOR_ALIGNED: the training/backtest label contract
    anchors triple-barrier levels at the trade's entry fill price, not at the
    decision-bar mid close (audit F-8, F8-C).  Callers must pass the fill
    price that ``StateManager.on_fill`` recorded for the just-opened position
    (PaperBroker nominal fill in paper mode; real OANDA fill in live mode).

    Fail-closed: returns None — meaning NO price barriers; the exit gate's
    time stop then governs the position — when fill_price or atr is missing,
    non-finite, or non-positive, or when direction is not 'buy'/'sell'.
    Callers must NOT substitute the decision-bar mid close on None.
    """
    if fill_price is None or atr is None:
        return None
    try:
        fill = float(fill_price)
        atr_f = float(atr)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fill) or not math.isfinite(atr_f) or fill <= 0.0 or atr_f <= 0.0:
        return None
    if direction == "buy":
        return (
            round(fill + tp_mult * atr_f, price_dp),
            round(fill - sl_mult * atr_f, price_dp),
        )
    if direction == "sell":
        return (
            round(fill - tp_mult * atr_f, price_dp),
            round(fill + sl_mult * atr_f, price_dp),
        )
    return None


def _recorded_fill_price(state_manager: StateManager, order_id: str) -> float | None:
    """Fill price (positions.avg_price) recorded by on_fill for *order_id*.

    Reads back exactly what ``StateManager.on_fill`` persisted for the
    just-opened position: the PaperBroker nominal fill in paper mode, the
    real OANDA fill in live mode.  Returns None when the position row cannot
    be found or the read fails; callers fail closed (no price barriers set —
    F8_LIVE_BARRIER_ANCHOR_ALIGNED).
    """
    try:
        for pos in state_manager.open_position_details():
            if pos.order_id == order_id:
                return float(pos.avg_price)
    except Exception:
        _log.exception("fill-price lookup failed for order=%s", order_id)
    return None


# ---------------------------------------------------------------------------
# Live (OandaBroker) open helper (5-step FSM sequence)
# ---------------------------------------------------------------------------


def _open_live_position(
    *,
    account_id: str,
    instrument: str,
    direction: str,
    size_units: int,
    clock: Clock,
    state_manager: StateManager,
    orders_repo: OrdersRepository,
    orders_context: CommonKeysContext,
    broker: Broker,
    trading_signal_id: str | None = None,
    tp: float | None = None,
    sl: float | None = None,
    unresolved: dict[str, tuple[str, datetime]] | None = None,
) -> str | None:
    """Execute the 5-step live open sequence using OandaBroker.

    Same FSM as _open_paper_position; fill price and broker_order_id
    come from the real OANDA REST response instead of PaperBroker.

    When the reply is lost or inconclusive the order is looked up by client
    order ID.  The order is in *unresolved* (order_id -> instrument, first
    seen) from before it is sent until its outcome is recorded in the DB, so
    a failure anywhere in between is picked up by _resolve_unknown_orders.

    Returns the order_id (str) on success.  Returns None when:
      - direction is unknown
      - instrument is already open (no pyramiding)
      - the operator halted entries (the order is not sent)
      - OANDA did not fill the order, or the outcome is unknown
      - the fill could not be recorded (retried on the next exit pass)
    """
    if unresolved is None:
        unresolved = {}
    side = _DIRECTION_TO_BROKER_SIDE.get(direction)
    if side is None:
        _log.error("live_open: unknown direction %r — skipped (%s)", direction, instrument)
        return None

    if instrument in state_manager.open_instruments():
        _log.info("live_open: %s already open for %s — skipped", instrument, account_id)
        return None

    order_id = generate_ulid()
    client_order_id = f"dl:{order_id}:{instrument}"

    # Step 1: PENDING
    orders_repo.create_order(
        order_id=order_id,
        account_id=account_id,
        instrument=instrument,
        account_type=broker.account_type,
        order_type="market",
        direction=direction,
        units=str(size_units),
        context=orders_context,
        client_order_id=client_order_id,
        trading_signal_id=trading_signal_id,
    )

    # Step 2: SUBMITTED
    orders_repo.update_status(order_id, "SUBMITTED", orders_context)

    # Step 3: OandaBroker fill (real OANDA REST call)
    request = OrderRequest(
        client_order_id=client_order_id,
        account_id=account_id,
        instrument=instrument,
        side=side,
        size_units=size_units,
        tp=tp,
        sl=sl,
    )
    # Again after the DB writes above, which can be slow.
    if entry_halt.active(_ENTRY_HALT_PATH) is not None:
        _log.warning("live_open: halted by the operator — order_id=%s not sent", order_id)
        orders_repo.update_status(order_id, "FAILED", orders_context)
        return None
    result: OrderResult | None
    unknown_reason = ""
    unresolved[order_id] = (instrument, clock.now())
    try:
        result = broker.place_order(request)
    except AccountTypeMismatchRuntime:
        # Raised before anything is sent: the order definitely does not exist.
        _log.exception("live_open: account type mismatch — order_id=%s", order_id)
        orders_repo.update_status(order_id, "FAILED", orders_context)
        del unresolved[order_id]
        return None
    except Exception as exc:  # noqa: BLE001 — a lost reply is not a failed order
        _log.exception("live_open: place_order raised — order_id=%s", order_id)
        result, unknown_reason = None, f"place_order raised {type(exc).__name__}"
    else:
        if result.status == "pending" or (result.status == "filled" and result.fill_price is None):
            result, unknown_reason = None, f"broker answered {result.status!r} without a fill price"

    if result is None:
        try:
            result = broker.find_order(client_order_id)
        except Exception:  # noqa: BLE001
            _log.exception("live_open: order lookup failed — order_id=%s", order_id)
        if result is not None and not _is_final(result):
            result = None
        if result is None:
            _log.error(
                "live_open: outcome unknown (%s) — order_id=%s left SUBMITTED, "
                "no new entry in %s until it is resolved",
                unknown_reason,
                order_id,
                instrument,
            )
            return None

    if result.status != "filled" or result.fill_price is None:
        _log.error(
            "live_open: broker did not fill — order_id=%s status=%r message=%r",
            order_id,
            result.status,
            result.message,
        )
        orders_repo.update_status(order_id, "FAILED", orders_context)
        del unresolved[order_id]
        return None

    # Steps 4-5: positions(open) + secondary_sync_outbox, then FILLED
    try:
        _record_live_fill(
            order_id=order_id,
            instrument=instrument,
            direction=direction,
            result=result,
            state_manager=state_manager,
            orders_repo=orders_repo,
            orders_context=orders_context,
        )
    except Exception:  # noqa: BLE001 — the position is real; keep it in *unresolved*
        _log.exception("live_open: fill not recorded — order_id=%s, retried", order_id)
        return None
    del unresolved[order_id]
    return order_id


def _is_final(result: OrderResult) -> bool:
    """True when *result* settles the order: filled at a known price, or dead."""
    if result.status == "filled":
        return result.fill_price is not None
    return result.status in ("cancelled", "rejected")


def _record_live_fill(
    *,
    order_id: str,
    instrument: str,
    direction: str,
    result: OrderResult,
    state_manager: StateManager,
    orders_repo: OrdersRepository,
    orders_context: CommonKeysContext,
) -> None:
    """Record a confirmed broker fill, with the units actually filled.

    Safe to repeat after a failure at any point.  The position comes first:
    without it no exit rule would ever see the trade.
    """
    state_manager.on_fill(
        order_id=order_id,
        instrument=instrument,
        units=result.filled_units,
        avg_price=float(result.fill_price),
        filled_at=result.filled_at,
    )
    order = orders_repo.get_by_order_id(order_id)
    if order is None or order["status"] != "FILLED":
        orders_repo.update_status(order_id, "FILLED", orders_context)
    _log.info(
        "live_open: position opened",
        extra={
            "instrument": instrument,
            "direction": direction,
            "size_units": result.filled_units,
            "fill_price": result.fill_price,
            "broker_order_id": result.broker_order_id,
            "order_id": order_id,
        },
    )


def _load_unresolved_orders(
    *, orders_repo: OrdersRepository, account_id: str, clock: Clock
) -> dict[str, tuple[str, datetime]]:
    """Orders an earlier run sent without recording how they ended.

    SUBMITTED: the outcome was never learned.  FILLED without a positions
    row: the run died between the two writes, and no exit rule sees the trade.
    """
    unresolved: dict[str, tuple[str, datetime]] = {}
    for row in orders_repo.list_open_orders():
        if row["status"] != "SUBMITTED":
            continue  # PENDING was never sent
        order = orders_repo.get_by_order_id(row["order_id"])
        if order is not None and order["account_id"] == account_id:
            unresolved[row["order_id"]] = (order["instrument"], clock.now())
            _log.warning(
                "startup: order %s (%s) has an unknown outcome — entries blocked until resolved",
                row["order_id"],
                order["instrument"],
            )
    for row in orders_repo.list_unrecorded_fills(account_id):
        unresolved[row["order_id"]] = (row["instrument"], clock.now())
        _log.warning(
            "startup: order %s (%s) is filled but has no position — entries blocked",
            row["order_id"],
            row["instrument"],
        )
    return unresolved


def _resolve_unknown_orders(
    *,
    broker: Broker,
    clock: Clock,
    state_manager: StateManager,
    orders_repo: OrdersRepository,
    orders_context: CommonKeysContext,
    unresolved: dict[str, tuple[str, datetime]],
) -> bool:
    """Look up every order whose outcome is unknown and settle those now known.

    One order's failure leaves it in *unresolved* and does not affect the
    others.  Returns False when any lookup or write failed.
    """
    ok = True
    for order_id, (instrument, first_seen) in list(unresolved.items()):
        try:
            settled = _resolve_unknown_order(
                order_id=order_id,
                instrument=instrument,
                first_seen=first_seen,
                broker=broker,
                clock=clock,
                state_manager=state_manager,
                orders_repo=orders_repo,
                orders_context=orders_context,
            )
        except Exception:  # noqa: BLE001 — unknown stays unknown
            _log.exception("unknown order %s (%s) not settled — retried", order_id, instrument)
            ok = False
            continue
        if settled:
            del unresolved[order_id]
    return ok


def _resolve_unknown_order(
    *,
    order_id: str,
    instrument: str,
    first_seen: datetime,
    broker: Broker,
    clock: Clock,
    state_manager: StateManager,
    orders_repo: OrdersRepository,
    orders_context: CommonKeysContext,
) -> bool:
    """Settle one order; False when its outcome is still unknown.

    An order the broker does not know is FAILED only after a grace period: the
    request may still have been on its way when it was first looked up.  It
    stays unknown while the broker holds a position the DB cannot explain.
    A position adopted here has no entry in the TP/SL map; the TP/SL attached
    at the broker and the time stop govern it.
    """
    order = orders_repo.get_by_order_id(order_id)
    client_order_id = order["client_order_id"] if order else None
    if not client_order_id:
        _log.error("unknown order %s has no client order id — entries stay blocked", order_id)
        return False
    result = broker.find_order(client_order_id)
    if result is None:
        if clock.now() - first_seen < _UNKNOWN_ORDER_GRACE:
            return False
        held = {p.instrument for p in broker.get_positions(order["account_id"])}
        if instrument in held - set(state_manager.open_instruments()):
            _log.error(
                "unknown order %s: the broker does not know it but holds %s, which the DB does "
                "not — close or explain that position; entries stay blocked",
                order_id,
                instrument,
            )
            return False
        ended = "never reached the broker"
    elif not _is_final(result):
        return False
    elif result.status == "filled":
        _record_live_fill(
            order_id=order_id,
            instrument=instrument,
            direction=order["direction"],
            result=result,
            state_manager=state_manager,
            orders_repo=orders_repo,
            orders_context=orders_context,
        )
        return True
    else:
        ended = f"ended {result.status}"

    if order["status"] == "FILLED":
        # The DB contradicts the broker, and the broker decides what is held.
        _log.error("order %s is FILLED in the DB but %s at the broker", order_id, ended)
        return True
    if order["status"] == "FAILED":
        return True  # written earlier, although the write appeared to fail
    _log.warning("unknown order %s %s — FAILED", order_id, ended)
    orders_repo.update_status(order_id, "FAILED", orders_context)
    return True


def _live_entry_block_reason(
    *,
    broker: Broker,
    account_id: str,
    instrument: str,
    state_manager: StateManager,
    unresolved: dict[str, tuple[str, datetime]],
) -> str | None:
    """Why no real order may be sent for *instrument* now, or None."""
    if any(inst == instrument for inst, _ in unresolved.values()):
        return "unknown_order_outcome"
    try:
        held = {p.instrument for p in broker.get_positions(account_id)}
    except Exception:  # noqa: BLE001 — unreadable is not flat
        _log.exception("live entry: broker positions unreadable")
        return "broker_positions_unreadable"
    if instrument in held - set(state_manager.open_instruments()):
        return "position_unknown_to_db"
    # Checked once more right before the order is sent.
    halt = entry_halt.active(_ENTRY_HALT_PATH)
    if halt is not None:
        _log.warning("live entry: halted by the operator: %s", halt)
        return "entry_halt"
    return None


# ---------------------------------------------------------------------------
# Paper open helper (5-step FSM sequence)
# ---------------------------------------------------------------------------


def _open_paper_position(
    *,
    engine: Engine,
    account_id: str,
    instrument: str,
    direction: str,
    size_units: int,
    fill_price: float,
    clock: Clock,
    state_manager: StateManager,
    orders_repo: OrdersRepository,
    orders_context: CommonKeysContext,
    trading_signal_id: str | None = None,
) -> str | None:
    """Execute the 5-step paper open sequence (D1 §6.6 FSM).

    Steps:
      1. OrdersRepository.create_order    → status=PENDING
      2. OrdersRepository.update_status   → SUBMITTED
      3. PaperBroker.place_order          → fills synchronously at fill_price
      4. StateManager.on_fill             → positions(open) + secondary_sync_outbox
      5. OrdersRepository.update_status   → FILLED

    Returns the order_id (str) on success. Returns None (without raising) when:
      - direction is unknown (neither 'buy' nor 'sell')
      - instrument is already open for this account (no pyramiding in paper mode)
      - PaperBroker unexpectedly does not fill (should not happen in paper mode)
    """
    side = _DIRECTION_TO_BROKER_SIDE.get(direction)
    if side is None:
        _log.error("paper_open: unknown direction %r — skipped (%s)", direction, instrument)
        return None

    if instrument in state_manager.open_instruments():
        _log.info("paper_open: %s already open for %s — skipped", instrument, account_id)
        return None

    order_id = generate_ulid()
    client_order_id = f"dl:{order_id}:{instrument}"

    # Step 1: PENDING
    orders_repo.create_order(
        order_id=order_id,
        account_id=account_id,
        instrument=instrument,
        account_type="demo",
        order_type="market",
        direction=direction,
        units=str(size_units),
        context=orders_context,
        client_order_id=client_order_id,
        trading_signal_id=trading_signal_id,
    )

    # Step 2: SUBMITTED
    orders_repo.update_status(order_id, "SUBMITTED", orders_context)

    # Step 3: PaperBroker fill (synchronous; nominal_price = current bar close)
    broker = PaperBroker(account_type="demo", nominal_price=fill_price)
    request = OrderRequest(
        client_order_id=client_order_id,
        account_id=account_id,
        instrument=instrument,
        side=side,
        size_units=size_units,
    )
    result = broker.place_order(request)
    if result.status != "filled" or result.fill_price is None:
        _log.error(
            "paper_open: broker did not fill — order_id=%s status=%r",
            order_id,
            result.status,
        )
        return None

    # Step 4: positions(open) + secondary_sync_outbox
    state_manager.on_fill(
        order_id=order_id,
        instrument=instrument,
        units=size_units,
        avg_price=float(result.fill_price),
    )

    # Step 5: FILLED
    orders_repo.update_status(order_id, "FILLED", orders_context)

    _log.info(
        "paper_open: position opened",
        extra={
            "instrument": instrument,
            "direction": direction,
            "size_units": size_units,
            "fill_price": result.fill_price,
            "order_id": order_id,
        },
    )
    return order_id


# ---------------------------------------------------------------------------
# Args
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="D3 bar-cadence paper decision loop (Phase 9.1/9.2)",
    )
    p.add_argument("--account-id", default=os.environ.get(_ENV_OANDA_ACCOUNT_ID, ""))
    p.add_argument(
        "--instrument",
        default=None,
        help=(
            "Single instrument override (e.g. EUR_USD). "
            "In live mode, omit to use all active instruments from OandaInstrumentRegistry (I-8). "
            "Required in replay mode."
        ),
    )
    p.add_argument(
        "--replay-candles",
        default=None,
        metavar="PATH",
        help="Path to fetch_oanda_candles JSONL (replay mode). Omit for live OANDA polling.",
    )
    p.add_argument(
        "--granularity",
        default="M1",
        choices=["M1"],
        help="Candle granularity. Only M1 is supported (must match LGBM training granularity).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Run full D3 pipeline but skip position opening.",
    )
    p.add_argument("--log-level", default="INFO")
    p.add_argument(
        "--log-dir",
        dest="log_dir",
        type=Path,
        default=Path("logs"),
        help="Directory for the JSONL log file (default: logs/).",
    )
    p.add_argument(
        "--log-filename",
        dest="log_filename",
        type=str,
        default="paper_decision_loop.jsonl",
        help="JSONL filename inside --log-dir (default: paper_decision_loop.jsonl).",
    )
    p.add_argument(
        "--top-k",
        type=int,
        default=1,
        help=(
            "Phase 9.19/J-3 config plumbing only. "
            "Intended SELECTOR rule: adopt the K highest-EV candidates "
            "per cycle (backtest verified K=2 naive lifts PnL +25%%; "
            "see docs/design/phase9_19_closure_memo.md). "
            "Currently honours top_k in the F-16 sort but ADOPTS ONLY "
            "rank-1 (multi-trade adoption deferred — requires changes "
            "to MetaCycleRunResult, execution gateway, position-mgmt). "
            "Default 1 reproduces Phase 9.16 production behaviour."
        ),
    )
    p.add_argument(
        "--use-ta-strategies",
        action="store_true",
        default=False,
        help=(
            "Use unvalidated TA strategies (MA/ATR/RSI/MACD/Bollinger) instead "
            "of the default LGBM classifier. Intended for A/B testing only."
        ),
    )
    p.add_argument(
        "--max-slippage-pip",
        type=float,
        default=2.0,
        metavar="PIPS",
        help=(
            "Pre-trade sudden-move (急変) gate: skip trade if the live mid-price "
            "deviates from the latest bar close by more than this many pips. "
            "Applied in live mode only via the same get_pricing call as the "
            "spread gate (single round-trip). Default 2.0 pips."
        ),
    )
    p.add_argument(
        "--no-compound",
        dest="compound",
        action="store_false",
        help=(
            "Disable J-1 compounding: always size positions from --initial-balance "
            "regardless of accumulated realized PnL. Default is compounding=True "
            "(current_balance = initial_balance + SUM(pnl_realized))."
        ),
    )
    p.set_defaults(compound=True)
    p.add_argument(
        "--feature-groups",
        default="mtf",
        help=(
            "Comma-separated feature groups to activate. Valid: vol, mtf. "
            "Default 'mtf' enables the H4/D1/W1 multi-timeframe features "
            "(6 features) that are part of the v4 45-feature production set. "
            "M5/M15/H1 upper-TF features (24 features) are always computed "
            "regardless of this flag. Passing 'mtf' also auto-expands the "
            "rolling bar history to 2100 bars for weekly stats. "
            "Pass '' to disable the MTF group (reverts to 39 features)."
        ),
    )
    # -----------------------------------------------------------------------
    # Phase 9.X-K: production levers (clip cap + margin-aware + daily DD brake)
    # -----------------------------------------------------------------------
    p.add_argument(
        "--initial-balance",
        type=float,
        default=_DEFAULT_INITIAL_BALANCE,
        metavar="AMOUNT",
        help=(
            "Starting account balance in account currency (JPY). "
            "Used by PositionSizerService (risk-% sizing) and daily DD brake "
            "(threshold = initial_balance × daily_dd_pct / 100). "
            "Default ¥300,000 per Phase 9.X-O production recommendation."
        ),
    )
    p.add_argument(
        "--risk-pct",
        type=float,
        default=_DEFAULT_RISK_PCT,
        help=(
            "Risk percentage per trade passed to PositionSizerService "
            "(risk_amount = balance × risk_pct / 100). "
            "Default 1.0%% per Phase 9.X-O recommendation."
        ),
    )
    p.add_argument(
        "--max-units",
        type=int,
        default=_DEFAULT_MAX_UNITS,
        metavar="UNITS",
        help=(
            "Hard cap on position size in units. 0 = no cap (default); "
            "relies solely on leverage cap (50%% margin rule). "
            "Set > 0 to impose an additional upper bound."
        ),
    )
    p.add_argument(
        "--max-leverage",
        type=float,
        default=_DEFAULT_MAX_LEVERAGE,
        help=(
            "Phase 9.X-N margin-aware leverage limit. "
            "Trade skipped if margin_required = units × close / max_leverage "
            "exceeds 50%% of initial_balance. "
            "Default 25.0 (Japan FX regulation for retail accounts)."
        ),
    )
    p.add_argument(
        "--daily-dd-pct",
        type=float,
        default=_DEFAULT_DAILY_DD_PCT,
        help=(
            "Phase 9.X-J daily drawdown brake: when today's (UTC) realized P&L "
            "plus open loss of this account, in JPY, is below -daily_dd_pct%% of "
            "the opening balance, close all positions and halt new entries for the "
            "rest of the UTC day. If it cannot be computed, new entries are "
            "blocked. Default 3.0%%."
        ),
    )
    p.add_argument(
        "--session-flat-lead-minutes",
        type=float,
        default=_DEFAULT_SESSION_FLAT_LEAD_MIN,
        metavar="MIN",
        help=(
            "Close all positions this many minutes before 17:00 New York time "
            "(DST-aware, Mon-Fri). Live bar-feed mode only. Default 15."
        ),
    )
    p.add_argument(
        "--session-entry-cutoff-minutes",
        type=float,
        default=_DEFAULT_SESSION_ENTRY_CUTOFF_MIN,
        metavar="MIN",
        help=(
            "Open no new position in the last MIN minutes before 17:00 New York "
            "time; at least --session-flat-lead-minutes. Default 60."
        ),
    )
    p.add_argument(
        "--max-holding-bars",
        type=int,
        default=20,
        metavar="BARS",
        help=(
            "Exit gate: maximum bars a position may be held before "
            "max_holding_time exit fires. Converted to seconds as "
            "bars × granularity_minutes × 60. "
            "Default 20 matches the B-2 triple-barrier horizon "
            "(TP=1.5×ATR, SL=1.0×ATR, horizon=20 M5 bars)."
        ),
    )
    p.add_argument(
        "--max-open-positions",
        type=int,
        default=5,
        metavar="N",
        help=(
            "RiskManagerService G2 guard: skip new entry if the number of "
            "concurrent open positions reaches this limit. Also covers G1 "
            "(no duplicate instrument) and G3 (execution failure cooloff). "
            "Default 5 matches RiskManagerService._DEFAULT_MAX_OPEN_POSITIONS."
        ),
    )
    p.add_argument(
        "--live-execution",
        action="store_true",
        default=False,
        help=(
            "Use OandaBroker (real OANDA REST API) for position opening instead "
            "of PaperBroker simulation. Requires live bar-feed mode (no "
            "--replay-candles). Always the practice environment. Default False "
            "(paper simulation)."
        ),
    )
    p.add_argument(
        "--allow-unverified-model",
        action="store_true",
        default=False,
        help=(
            "Paper only: load an LGBM model whose manifest lacks the feature "
            "version or provenance, or was trained on another feature version. "
            "Refused with --live-execution."
        ),
    )
    args = p.parse_args(argv)
    if args.top_k < 1:
        p.error(f"--top-k must be >= 1 (got {args.top_k})")
    if args.risk_pct <= 0 or args.risk_pct > 100:
        p.error(f"--risk-pct must be in (0, 100], got {args.risk_pct}")
    if args.max_units < 0:
        p.error(f"--max-units must be >= 0 (0 = no cap), got {args.max_units}")
    if args.max_leverage <= 0:
        p.error(f"--max-leverage must be > 0, got {args.max_leverage}")
    if args.daily_dd_pct <= 0 or args.daily_dd_pct > 100:
        p.error(f"--daily-dd-pct must be in (0, 100], got {args.daily_dd_pct}")
    if args.max_holding_bars < 1:
        p.error(f"--max-holding-bars must be >= 1, got {args.max_holding_bars}")
    if args.max_open_positions < 1:
        p.error(f"--max-open-positions must be >= 1, got {args.max_open_positions}")
    if args.live_execution and args.replay_candles is not None:
        p.error("--live-execution requires live bar-feed mode (incompatible with --replay-candles)")
    if args.live_execution and args.allow_unverified_model:
        p.error("--allow-unverified-model is paper-only (incompatible with --live-execution)")
    try:
        args.session_policy = SessionClosePolicy(
            flat_lead=timedelta(minutes=args.session_flat_lead_minutes),
            entry_cutoff=timedelta(minutes=args.session_entry_cutoff_minutes),
        )
    except (ConfigError, ValueError, OverflowError) as exc:
        p.error(str(exc))
    # Must mirror feature_service._VALID_GROUPS. "moments" was scoped during
    # J-4 plumbing but never wired into FeatureService — leave it out so a
    # typo doesn't reach runtime.
    valid_groups = {"vol", "mtf"}
    feature_groups = {g.strip() for g in args.feature_groups.split(",") if g.strip()}
    invalid_groups = feature_groups - valid_groups
    if invalid_groups:
        p.error(
            f"--feature-groups: invalid value(s) {sorted(invalid_groups)} "
            f"(valid: {sorted(valid_groups)})"
        )
    args.feature_groups_set = frozenset(feature_groups)
    return args


# ---------------------------------------------------------------------------
# Spread gate helper
# ---------------------------------------------------------------------------

_PIP_SIZE: dict[str, float] = {
    "AUD_CAD": 0.0001,
    "AUD_JPY": 0.01,
    "AUD_NZD": 0.0001,
    "AUD_USD": 0.0001,
    "CHF_JPY": 0.01,
    "EUR_AUD": 0.0001,
    "EUR_CAD": 0.0001,
    "EUR_CHF": 0.0001,
    "EUR_GBP": 0.0001,
    "EUR_JPY": 0.01,
    "EUR_USD": 0.0001,
    "GBP_AUD": 0.0001,
    "GBP_CHF": 0.0001,
    "GBP_JPY": 0.01,
    "GBP_USD": 0.0001,
    "NZD_JPY": 0.01,
    "NZD_USD": 0.0001,
    "USD_CAD": 0.0001,
    "USD_CHF": 0.0001,
    "USD_JPY": 0.01,
}


def _fetch_live_quote(
    client: OandaAPIClient,
    account_id: str,
    instrument: str,
) -> tuple[float | None, float | None]:
    """Return (spread_pips, mid_price) from a live OANDA pricing tick.

    Both values are None when the pricing endpoint is unavailable or returns
    an unexpected shape.  Callers should treat None as "gate skipped" (fail-open).
    A single get_pricing call covers both the spread gate and the sudden-move
    (急変) check, avoiding a redundant round-trip.
    """
    try:
        prices = client.get_pricing(account_id, [instrument])
        if not prices:
            return None, None
        entry = prices[0]
        bids = entry.get("bids", [])
        asks = entry.get("asks", [])
        if not bids or not asks:
            return None, None
        bid = float(bids[0]["price"])
        ask = float(asks[0]["price"])
        pip = _PIP_SIZE.get(instrument, 0.0001)
        spread_pips = (ask - bid) / pip
        mid_price = (bid + ask) / 2.0
        return spread_pips, mid_price
    except Exception:
        _log.warning("live quote fetch failed for %s — gates skipped", instrument, exc_info=True)
        return None, None


def _evaluate_live_ev_gate(
    ev_after_cost: float | None,
    spread_pip: float | None,
) -> tuple[bool, str]:
    """Live spread/EV entry gate decision (F-1 crash fix).

    See docs/design/project_wide_logic_audit_fable5_findings.md §3 F-1.
    Returns ``(allow, reason)``.  Fail-closed on missing EV: an adopted
    candidate whose post-cost EV is None or non-finite is blocked
    (``ev_missing_fail_closed``) rather than silently defaulted to 0.0
    or allowed to crash the loop.  When *spread_pip* is None the pricing
    endpoint returned no usable quote and this gate cannot evaluate; the
    pre-existing fail-open behaviour for that case is preserved
    unchanged (``no_spread_quote``).
    """
    if spread_pip is None:
        return True, "no_spread_quote"
    if ev_after_cost is None or not math.isfinite(ev_after_cost):
        return False, "ev_missing_fail_closed"
    if ev_after_cost - spread_pip <= 0:
        return False, "spread_eats_ev"
    return True, "ev_clears_spread"


def _fetch_spread_pips(
    client: OandaAPIClient,
    account_id: str,
    instrument: str,
) -> float | None:
    """Return current bid/ask spread in pips, or None if unavailable."""
    spread, _ = _fetch_live_quote(client, account_id, instrument)
    return spread


# ---------------------------------------------------------------------------
# Phase 9.X-K: production lever helpers
# ---------------------------------------------------------------------------


class _DailyDrawdownBrake:
    """Intraday drawdown circuit breaker (Phase 9.X-J GO lever).

    Compares one account's P&L of the current UTC day — realized P&L plus the
    loss on open positions, in JPY — with -dd_pct% of opening_balance.  Open
    profit is not counted, because it can still vanish.

    Once engaged it stays engaged for that UTC day, so flattening the account
    or a recovering price cannot release it.
    """

    def __init__(self, opening_balance: float, dd_pct: float) -> None:
        self._threshold = opening_balance * dd_pct / 100.0
        if not math.isfinite(self._threshold):
            raise ValueError(f"daily DD brake: bad threshold {self._threshold}")
        self._opening_balance = opening_balance
        self._engaged_on: date | None = None

    def check(
        self,
        *,
        engine: Engine,
        account_id: str,
        now: datetime,
        open_pnl_jpy: float | None,
        price_of: PriceLookup,
    ) -> str:
        """Return ``"ok"``, ``"engaged"`` or ``"unknown"``.

        *open_pnl_jpy* None or NaN means the open P&L is unknown.  "unknown" must
        block new entries but is no reason to close anything.
        """
        today = now.astimezone(UTC).date()
        if self._engaged_on == today:
            return "engaged"
        realized = self._realized_jpy(engine, account_id, today, price_of)
        if (
            realized is None
            or open_pnl_jpy is None
            or not (math.isfinite(realized) and math.isfinite(open_pnl_jpy))
        ):
            _log.warning(
                "daily DD brake: daily P&L unknown (realized=%s open=%s) — no new entries",
                realized,
                open_pnl_jpy,
            )
            return "unknown"
        daily_pnl = realized + min(0.0, open_pnl_jpy)
        if daily_pnl < -self._threshold:
            _log.warning(
                "daily DD brake engaged: daily_pnl=%.2f JPY is below -%.2f (%.1f%% of %.2f)",
                daily_pnl,
                self._threshold,
                -daily_pnl / self._opening_balance * 100,
                self._opening_balance,
            )
            self._engaged_on = today
            return "engaged"
        return "ok"

    @staticmethod
    def _realized_jpy(
        engine: Engine, account_id: str, day: date, price_of: PriceLookup
    ) -> float | None:
        """Realized P&L of *day* in JPY, or None when any part of it is unknown.

        close_events.pnl_realized is in the pair's quote currency; it is
        converted at the current rate because no rate is stored with it.
        """
        start = datetime(day.year, day.month, day.day, tzinfo=UTC)
        try:
            with engine.connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT o.instrument, ce.pnl_realized FROM close_events ce "
                        "INNER JOIN orders o ON ce.order_id = o.order_id "
                        "WHERE o.account_id = :account_id "
                        "  AND ce.closed_at >= :day_start AND ce.closed_at < :day_end"
                    ),
                    {
                        "account_id": account_id,
                        "day_start": start.isoformat(),
                        "day_end": (start + timedelta(days=1)).isoformat(),
                    },
                ).fetchall()
        except Exception:  # noqa: BLE001 — unknown, and the caller fails closed
            _log.exception("daily DD brake: DB query failed")
            return None
        total = 0.0
        for instrument, pnl in rows:
            rate = quote_to_jpy_rate(instrument, price_of)
            if pnl is None or rate is None:
                _log.warning("daily DD brake: %s close has pnl=%s rate=%s", instrument, pnl, rate)
                return None
            total += float(pnl) * rate
        return total


def _open_pnl_jpy(state_manager: StateManager, price_of: PriceLookup) -> float | None:
    """Open P&L of the DB positions in JPY, or None when a price is missing."""
    total = 0.0
    for pos in state_manager.open_position_details():
        price = price_of(pos.instrument)
        rate = quote_to_jpy_rate(pos.instrument, price_of)
        if price is None or rate is None:
            return None
        sign = 1 if pos.side == "long" else -1
        total += (price - pos.avg_price) * pos.units * sign * rate
    return total


def _broker_open_pnl_jpy(broker: Broker, account_id: str) -> float | None:
    """Open P&L as the broker reports it (account currency), or None."""
    try:
        return sum(p.unrealized_pl for p in broker.get_positions(account_id))
    except Exception:  # noqa: BLE001 — unknown, and the brake fails closed
        _log.exception("daily DD brake: broker positions unreadable")
        return None


def _price_lookup(
    history: dict[str, deque], client: OandaAPIClient | None, account_id: str
) -> PriceLookup:
    """Prices for one pass: live mid when *client* is given, else last bar close.

    Each instrument is asked for at most once, so every decision of one pass
    sees the same price.  None when an instrument has no price of its own.
    """
    cache: dict[str, float | None] = {}

    def price_of(instrument: str) -> float | None:
        if client is None:
            return _last_close(history, instrument)
        if instrument not in cache:
            cache[instrument] = _fetch_live_quote(client, account_id, instrument)[1]
        return cache[instrument]

    return price_of


def _last_close(history: dict[str, deque], instrument: str) -> float | None:
    buf = history.get(instrument)
    return buf[-1].close if buf else None


def _run_exit_pass(
    *,
    engine: Engine,
    account_id: str,
    clock: Clock,
    now: datetime,
    state_manager: StateManager,
    orders_repo: OrdersRepository,
    orders_context: CommonKeysContext,
    exit_policy: ExitPolicyService,
    price_of: PriceLookup,
    tpsl_map: dict[str, tuple[float | None, float | None]],
    dd_brake: _DailyDrawdownBrake,
    session_policy: SessionClosePolicy | None,
    broker: Broker | None,
    unresolved: dict[str, tuple[str, datetime]],
) -> bool:
    """Settle unknown orders, apply the daily loss brake and run the exit gate.

    Runs on every bar and, in live mode, on a timer between bars.
    *broker* is the real broker, or None for paper closes.  *now* only selects
    the brake's UTC day (replay passes the bar time).

    A failing step never keeps the exit gate from running, but it does block
    new entries.  Returns whether new entries are permitted.
    """
    all_ok = True

    def guarded(step: str, run_step: Callable[[], _T], on_error: _T) -> _T:
        nonlocal all_ok
        try:
            return run_step()
        except Exception:  # noqa: BLE001 — exits must run regardless
            _log.exception("exit pass: %s failed — no new entries", step)
            all_ok = False
            return on_error

    def price(instrument: str) -> float:
        value = price_of(instrument)
        if value is None:
            raise LookupError(f"no price for {instrument}")
        return value

    if broker is not None:
        resolved = guarded(
            "unknown orders",
            lambda: _resolve_unknown_orders(
                broker=broker,
                clock=clock,
                state_manager=state_manager,
                orders_repo=orders_repo,
                orders_context=orders_context,
                unresolved=unresolved,
            ),
            False,
        )
        # Mark positions OANDA has already auto-closed via takeProfitOnFill /
        # stopLossOnFill, so they are not closed a second time below.
        reconciled = guarded(
            "reconcile",
            lambda: _reconcile_broker_closes(
                broker=broker,
                account_id=account_id,
                state_manager=state_manager,
                orders_repo=orders_repo,
                price_fn=price,
                tpsl_map=tpsl_map,
            ),
            False,
        )
        all_ok = all_ok and resolved and reconciled
        open_pnl = _broker_open_pnl_jpy(broker, account_id)
    else:
        open_pnl = guarded("open P&L", lambda: _open_pnl_jpy(state_manager, price_of), None)

    brake = guarded(
        "daily loss brake",
        lambda: dd_brake.check(
            engine=engine,
            account_id=account_id,
            now=now,
            open_pnl_jpy=open_pnl,
            price_of=price_of,
        ),
        "unknown",
    )
    # Nothing can fill while the market is closed; the flatten waits.
    flatten = brake == "engaged" and (
        session_policy is None or session_policy.market_open(clock.now())
    )
    results = run_exit_gate(
        broker=broker
        or PaperBroker(account_type="demo", quote_feed=callable_to_quote_feed(price, clock=clock)),
        account_id=account_id,
        clock=clock,
        state_manager=state_manager,
        exit_policy=exit_policy,
        quote_feed=price,
        tp=None,
        sl=None,
        per_position_tpsl=tpsl_map,
        context={"emergency_stop": True} if flatten else None,
        session_close_policy=session_policy,
        verify_broker_positions=broker is not None,
    )
    for res in results:
        if res.outcome == "closed":
            tpsl_map.pop(res.order_id, None)
        elif res.outcome == "close_unrecorded":
            # Its P&L is missing from the brake until reconcile books it.
            all_ok = False
    return all_ok and brake == "ok"


def _reconcile_broker_closes(
    *,
    broker: Broker,
    account_id: str,
    state_manager: StateManager,
    orders_repo: OrdersRepository,
    price_fn: Callable[[str], float],
    tpsl_map: dict[str, tuple[float | None, float | None]],
) -> bool:
    """Sync StateManager with OANDA for positions already auto-closed by TP/SL.

    When OANDA executes a takeProfitOnFill or stopLossOnFill order, the
    position disappears from OANDA's open-positions list but StateManager
    still holds it as open.  This function detects that discrepancy and
    calls on_close() so DB state stays consistent.

    Called in live-execution mode only, before run_exit_gate on each pass.
    Returns False while a close could not be booked: its loss is missing from
    the daily brake until the next pass books it.
    """
    sm_positions = state_manager.open_position_details()
    if not sm_positions:
        return True
    try:
        broker_positions = broker.get_positions(account_id)
    except Exception:
        _log.warning("reconcile: get_positions failed — skipping this bar")
        return False

    broker_open: set[tuple[str, str]] = {(p.instrument, p.side) for p in broker_positions}

    ok = True
    for pos in sm_positions:
        if (pos.instrument, pos.side) in broker_open:
            continue  # still open at OANDA

        # Position gone from OANDA — auto-executed TP/SL or manual close.
        try:
            order = orders_repo.get_by_order_id(pos.order_id)
            client_order_id = order["client_order_id"] if order else None
            actual = broker.find_close_price(client_order_id) if client_order_id else None
            tp, sl = tpsl_map.get(pos.order_id, (None, None))
            fill_price, reason, detail = _close_fill(
                pos, actual=actual, tp=tp, sl=sl, price_fn=price_fn
            )
            sign = 1 if pos.side == "long" else -1
            pnl = (fill_price - pos.avg_price) * pos.units * sign
            _log.info(
                "reconcile: OANDA closed %s %s order=%s reason=%s fill=%.5f (%s) pnl=%.2f",
                pos.instrument,
                pos.side,
                pos.order_id,
                reason,
                fill_price,
                detail,
                pnl,
            )
            state_manager.on_close(
                order_id=pos.order_id,
                instrument=pos.instrument,
                reasons=[{"priority": 1, "reason_code": reason, "detail": detail}],
                primary_reason_code=reason,
                pnl_realized=pnl,
            )
        except Exception:  # noqa: BLE001 — one position must not block the others
            _log.exception("reconcile: close of %s not booked — retried", pos.instrument)
            ok = False
            continue
        tpsl_map.pop(pos.order_id, None)
    return ok


def _close_fill(
    pos: OpenPositionInfo,
    *,
    actual: float | None,
    tp: float | None,
    sl: float | None,
    price_fn: Callable[[str], float],
) -> tuple[float, str, str]:
    """(price, reason, detail) for a position that OANDA closed by itself.

    *actual* is OANDA's own close price.  Without it the price is estimated:
    the TP when the market is there, else the worse of the market and the SL.
    """
    sign = 1 if pos.side == "long" else -1
    seen = actual if actual is not None else price_fn(pos.instrument)
    at_tp = tp is not None and sign * (seen - tp) >= -1e-8
    at_sl = sl is not None and sign * (sl - seen) >= -1e-8
    reason = "tp_hit_broker" if at_tp else "sl_hit_broker" if at_sl else "closed_by_broker"
    if actual is not None:
        return actual, reason, "oanda_auto_close"
    if at_tp:
        price = tp
    elif sl is not None and not at_sl:
        price = sl
    else:
        price = seen
    return price, reason, "oanda_auto_close; price estimated"


def _compute_position_size(
    inst: str,
    features: dict[str, FeatureSet],
    initial_balance: float,
    risk_pct: float,
    max_units: int,
    max_leverage: float,
    bar_close: float,
    price_of: PriceLookup = lambda _instrument: None,
) -> tuple[int, str | None]:
    """Compute risk-sized position with clip cap and leverage-aware margin check.

    Returns (size_units, skip_reason). size_units=0 means skip this trade.

    Steps:
      1. ATR-based SL in JPY/unit → risk-% formula
      2. Clip cap: min(computed, max_units)
      3. Leverage cap: max units such that margin ≤ 50 % of balance

    ATR and price are in the pair's quote currency and the balance is in JPY,
    so both are multiplied by that currency's own JPY rate, looked up through
    *price_of*.  Without a rate the trade is skipped ("NoJpyRate").
    """
    feat = features.get(inst)
    if feat is None:
        return 0, "NoFeatures"
    atr = feat.sampled_features.get("atr_14", 0.0)
    if not atr or atr <= 0:
        return 0, "NoATR"
    pip = _PIP_SIZE.get(inst, 0.0001)

    rate = quote_to_jpy_rate(inst, price_of)
    if rate is None:
        _log.warning("_compute_position_size: no JPY rate for the quote currency of %s", inst)
        return 0, "NoJpyRate"
    sl_value_jpy = atr * rate
    quote_ccy = inst.split("_")[1]

    instrument_ref = Instrument(
        instrument=inst,
        base_currency=inst[:3],
        quote_currency=quote_ccy,
        pip_location=-4 if pip == 0.0001 else -2,
        min_trade_units=1,
    )
    sizer = PositionSizerService(risk_pct=risk_pct)
    # Pass sl_value_jpy as sl_pips: sizer formula is risk_amount / sl_pips,
    # which is now dimensionally correct (JPY / JPY·unit⁻¹ = units).
    sr = sizer.size(initial_balance, risk_pct, sl_value_jpy, instrument_ref)
    if sr.size_units == 0:
        return 0, sr.reason or "SizeUnderMin"

    # Apply optional clip cap (max_units=0 means no cap).
    size_units = sr.size_units
    if max_units > 0 and size_units > max_units:
        _log.debug(
            "clip cap: %s raw=%d → %d (max_units=%d)",
            inst,
            size_units,
            max_units,
            max_units,
        )
        size_units = max_units

    # Leverage cap (Phase 9.X-N): margin ≤ 50 % of balance.
    # max_units_leverage = balance × 0.5 × leverage / price in JPY
    if bar_close > 0 and max_leverage > 0:
        max_units_leverage = int(initial_balance * 0.5 * max_leverage / (bar_close * rate))
        if max_units_leverage < 1:
            return 0, "InsufficientMargin"
        if size_units > max_units_leverage:
            _log.debug(
                "leverage cap: %s %d → %d (balance=%.0f, leverage=%.0f, price=%.5f)",
                inst,
                size_units,
                max_units_leverage,
                initial_balance,
                max_leverage,
                bar_close,
            )
            size_units = max_units_leverage

    return size_units, None


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


def _query_realized_pnl(engine: Engine, account_id: str) -> float:
    """Return the sum of all realized PnL for the given account.

    Used by J-1 compounding to adjust position sizing as profits accumulate.
    Returns 0.0 on DB error (fail-safe — sizing falls back to initial_balance).
    """
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT COALESCE(SUM(ce.pnl_realized), 0.0) "
                    "FROM close_events ce "
                    "INNER JOIN orders o ON ce.order_id = o.order_id "
                    "WHERE o.account_id = :account_id "
                    "  AND ce.pnl_realized IS NOT NULL"
                ),
                {"account_id": account_id},
            ).one()
        return float(row[0])
    except Exception:
        _log.debug("_query_realized_pnl: DB query failed — returning 0.0")
        return 0.0


def _query_live_balance(client: OandaAPIClient, account_id: str) -> float | None:
    """Fetch the current account balance from OANDA. Returns None on failure."""
    try:
        summary = client.get_account_summary(account_id)
        val = float(summary.get("balance", 0.0))
        return val if val > 0 else None
    except Exception:
        _log.warning("_query_live_balance: API call failed — falling back to initial_balance")
        return None


def _build_engine(src: dict[str, str]) -> Engine:
    url = (src.get(_ENV_DATABASE_URL) or "").strip()
    if not url:
        raise SystemExit(
            f"run_paper_decision_loop: {_ENV_DATABASE_URL} is not set.\n"
            "Set it to a PostgreSQL connection string and retry."
        )
    return create_engine(url)


def _build_oanda_client(src: dict[str, str]) -> OandaAPIClient:
    from fx_ai_trading.adapters.broker.oanda_api_client import OandaAPIClient

    token = (src.get(_ENV_OANDA_ACCESS_TOKEN) or "").strip()
    if not token:
        raise SystemExit(
            f"run_paper_decision_loop: {_ENV_OANDA_ACCESS_TOKEN} is not set"
            " (required for live mode)."
        )
    return OandaAPIClient(access_token=token, environment="practice")


def _persist_candle(engine: Engine, bar: Candle) -> None:
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO market_candles"
                    " (instrument, tier, event_time_utc, open, high, low, close, volume)"
                    " VALUES (:instrument, :tier, :ts, :open, :high, :low, :close, :volume)"
                    " ON CONFLICT (instrument, tier, event_time_utc) DO NOTHING"
                ),
                {
                    "instrument": bar.instrument,
                    "tier": bar.tier,
                    "ts": bar.time_utc,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": bar.volume,
                },
            )
    except Exception:
        _log.warning("_persist_candle: failed for %s %s", bar.instrument, bar.time_utc)


def _warmup_history(
    client: OandaAPIClient,
    instruments: list[str],
    granularity: str,
    history: dict[str, deque],
    depth: int,
) -> None:
    """Pre-fill rolling candle history from OANDA (live mode warmup)."""
    from fx_ai_trading.adapters.price_feed.oanda_bar_feed import _parse_oanda_time

    for inst in instruments:
        try:
            response = client.get_candles(
                inst,
                params={"granularity": granularity, "count": depth, "price": "M"},
            )
            for raw in response.get("candles", []):
                if not raw.get("complete", True):
                    continue
                mid = raw["mid"]
                history[inst].append(
                    Candle(
                        instrument=inst,
                        tier=granularity,
                        time_utc=_parse_oanda_time(raw["time"]),
                        open=float(mid["o"]),
                        high=float(mid["h"]),
                        low=float(mid["l"]),
                        close=float(mid["c"]),
                        volume=int(raw.get("volume", 0)),
                    )
                )
            _log.info("warmup: %s — %d bars loaded", inst, len(history[inst]))
        except Exception:
            _log.warning("warmup failed for %s — starting with empty history", inst, exc_info=True)


def _insert_system_job(engine: Engine, *, run_id: str, instrument: str, dry_run: bool) -> None:
    """Record this runner process in system_jobs for run_id audit trail."""
    import json as _json

    now = datetime.now(tz=UTC)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO system_jobs
                    (system_job_id, job_type, status, started_at, input_params)
                VALUES
                    (:id, :job_type, 'running', :started_at, :params)
                """
            ),
            {
                "id": run_id,
                "job_type": "paper_decision_loop",
                "started_at": now,
                "params": _json.dumps(
                    {
                        "instrument": instrument,
                        "dry_run": dry_run,
                        "host": platform.node(),
                        "pid": os.getpid(),
                    }
                ),
            },
        )


def _finish_system_job(engine: Engine, *, run_id: str, cycles: int) -> None:
    import json as _json

    now = datetime.now(tz=UTC)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE system_jobs
                   SET status = 'success',
                       ended_at = :ended_at,
                       result_summary = :summary
                 WHERE system_job_id = :id
                """
            ),
            {
                "id": run_id,
                "ended_at": now,
                "summary": _json.dumps({"cycles_completed": cycles}),
            },
        )


# ---------------------------------------------------------------------------
# External MTF bar fetcher (H4/D1/W1 direct from OANDA)
# ---------------------------------------------------------------------------

_MTF_EXT_REFRESH_SECS = 3600  # 1 時間ごとに D1/W1/H4 を再フェッチ


def _fetch_granularity_bars(
    oanda_client: object,
    instrument: str,
    granularity: str,
    count: int,
) -> list[dict]:
    """指定 granularity の完了済みバーを list[dict(open,high,low,close)] で返す。
    H4/D/W は UTC midnight アラインメントを指定して pandas resample と一致させる。
    """
    params: dict[str, object] = {"granularity": granularity, "count": count, "price": "M"}
    if granularity in ("H4", "D"):
        params.update({"dailyAlignment": 0, "alignmentTimezone": "UTC"})
    elif granularity == "W":
        params.update(
            {
                "weeklyAlignment": "Sunday",
                "dailyAlignment": 0,
                "alignmentTimezone": "UTC",
            }
        )
    try:
        resp = oanda_client.get_candles(  # type: ignore[union-attr]
            instrument,
            params=params,
        )
        bars = []
        for r in resp.get("candles", []):
            if not r.get("complete", True):
                continue
            mid = r["mid"]
            bars.append(
                {
                    "open": float(mid["o"]),
                    "high": float(mid["h"]),
                    "low": float(mid["l"]),
                    "close": float(mid["c"]),
                }
            )
        return bars
    except Exception:
        return []


def _load_ext_mtf(
    oanda_client: object,
    instruments: list[str],
    feature_service: FeatureService,
) -> None:
    """全ペアの H4(60本)/D1(30本)/W1(15本) を取得して feature_service に設定する。"""
    for inst in instruments:
        h4 = _fetch_granularity_bars(oanda_client, inst, "H4", 60)
        d1 = _fetch_granularity_bars(oanda_client, inst, "D", 30)
        w1 = _fetch_granularity_bars(oanda_client, inst, "W", 15)
        feature_service.set_ext_mtf_bars(inst, h4, d1, w1)
    _log.info("ext MTF bars loaded: %d instruments", len(instruments))


# ---------------------------------------------------------------------------
# FeatureService factory
# ---------------------------------------------------------------------------


def _make_feature_service(
    history: dict[str, deque],
    enable_groups: frozenset[str] = frozenset(),
) -> FeatureService:
    """Build FeatureService backed by the rolling bar-history deque.

    The lambda bridges ``Candle`` objects (stored in history) to the
    ``list[dict]`` format expected by FeatureService._compute_features().

    Phase 9.X-B/J-5: ``enable_groups`` activates opt-in feature groups
    (currently only "mtf"). When mtf is enabled, the rolling buffer
    depth at the call site MUST be expanded to >= 2,016 m5 bars.
    """

    def _get_candles(instrument: str, as_of_time: datetime) -> list[dict]:
        buf = history.get(instrument, deque())
        return [
            {
                "timestamp": c.time_utc,
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
            }
            for c in buf
            if c.time_utc < as_of_time
        ]

    return FeatureService(get_candles=_get_candles, enable_groups=enable_groups)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def run(args: argparse.Namespace, *, env: dict[str, str] | None = None) -> int:
    """Execute the D3 decision loop. Returns exit code."""
    src = env if env is not None else dict(os.environ)

    account_id = args.account_id.strip()
    if not account_id:
        raise SystemExit(
            f"run_paper_decision_loop: --account-id is required (or set {_ENV_OANDA_ACCOUNT_ID})."
        )

    is_live = args.replay_candles is None

    if is_live and args.instrument is None:
        # Live + dynamic all-pair mode (I-8).
        oanda_client = _build_oanda_client(src)
        registry = OandaInstrumentRegistry(oanda_client, account_id)
        active_instruments = registry.list_active()
        if not active_instruments:
            raise SystemExit(
                "run_paper_decision_loop: OandaInstrumentRegistry returned no instruments."
            )
        # Restrict to LGBM-trained pairs so strategy_signals FK (→instruments) is satisfied.
        _manifest_path = Path(__file__).resolve().parents[1] / "models" / "lgbm" / "manifest.json"
        if _manifest_path.exists():
            import json as _json

            _trained = set(_json.loads(_manifest_path.read_text()).get("trained_pairs", []))
            _before = len(active_instruments)
            active_instruments = [i for i in active_instruments if i in _trained]
            _log.info(
                "live mode: filtered %d → %d instruments (manifest trained_pairs)",
                _before,
                len(active_instruments),
            )
        reference_instrument = active_instruments[0]
        _log.info("live mode: %d instruments from registry", len(active_instruments))
    elif is_live:
        oanda_client = _build_oanda_client(src)
        registry = None
        active_instruments = [args.instrument]
        reference_instrument = args.instrument
    else:
        # Replay mode — single instrument, no OANDA creds needed.
        if args.instrument is None:
            raise SystemExit("run_paper_decision_loop: --instrument is required in replay mode.")
        oanda_client = None
        registry = None
        active_instruments = [args.instrument]
        reference_instrument = args.instrument

    engine = _build_engine(src)
    _ensure_reference_data(engine)
    clock = WallClock()
    run_id = generate_ulid()

    _log.info(
        "run_paper_decision_loop starting",
        extra={
            "run_id": run_id,
            "mode": "live" if is_live else "replay",
            "instruments": active_instruments,
            "granularity": args.granularity,
            "dry_run": args.dry_run,
        },
    )

    _insert_system_job(engine, run_id=run_id, instrument=reference_instrument, dry_run=args.dry_run)

    # Phase 9.5-A: LGBM classifier is the primary strategy.
    # TA strategies (MA/ATR/RSI/MACD/Bollinger) are retained in the codebase
    # for future A/B testing but excluded from the default loop because they
    # are not backtest-validated and use arbitrary EV formulas.
    if args.use_ta_strategies:
        strategies: list = [
            MAStrategy(strategy_id="ma"),
            ATRStrategy(strategy_id="atr"),
            RSIStrategy(strategy_id="rsi"),
            MACDStrategy(strategy_id="macd"),
            BollingerStrategy(strategy_id="bollinger"),
        ]
    else:
        lgbm = LGBMStrategy(strategy_id="lgbm", allow_unverified_model=args.allow_unverified_model)
        try:
            lgbm.register_models(engine)
        except Exception:
            _log.warning(
                "LGBMStrategy.register_models failed — predictions table may be incomplete"
            )
        strategies = [lgbm]

    # Rolling per-instrument candle history (fed before FeatureService.build).
    # Phase 9.X-B/J-5: depth auto-expanded when --feature-groups mtf or vol
    # is set; mtf needs ≥7 days of m5 bars (~2,016) and vol needs ~7
    # half-lives of EWMA convergence (~420 bars). max() picks the larger
    # when both are enabled.
    enable_groups: frozenset[str] = args.feature_groups_set
    history_depth = _HISTORY_DEPTH_BASELINE
    if "mtf" in enable_groups:
        history_depth = max(history_depth, _HISTORY_DEPTH_MTF)
    if "vol" in enable_groups:
        history_depth = max(history_depth, _HISTORY_DEPTH_VOL)
    history: dict[str, deque] = {inst: deque(maxlen=history_depth) for inst in active_instruments}
    feature_service = _make_feature_service(history, enable_groups=enable_groups)

    # Live mode: warmup history for all instruments before starting loop.
    if is_live and oanda_client is not None:
        _warmup_history(oanda_client, active_instruments, args.granularity, history, history_depth)
        # Persist warmup bars to market_candles so the dashboard chart is
        # populated immediately for all 20 pairs (not just the reference instrument).
        _log.info("persisting warmup history to market_candles (%d instruments)…", len(history))
        for _inst, _buf in history.items():
            for _bar in _buf:
                _persist_candle(engine, _bar)
        _log.info("warmup candles persisted")
        # D1/W1 warmup fix: fetch proper-depth H4/D1/W1 bars directly from OANDA.
        # M1 warmup (2100 bars = 35h) is insufficient for D1-ATR14 (needs 14+ D1 bars).
        if "mtf" in enable_groups:
            _load_ext_mtf(oanda_client, active_instruments, feature_service)

    # Phase 9.X-K: instantiate daily DD brake (J-2 lever).
    # In live mode, calibrate to the actual OANDA balance fetched at startup.
    # In paper/replay mode, fall back to --initial-balance.
    startup_balance: float = args.initial_balance
    if is_live and oanda_client is not None:
        _fetched_balance = _query_live_balance(oanda_client, account_id)
        if _fetched_balance:
            startup_balance = _fetched_balance
            _log.info(
                "startup: live balance ¥%s fetched from OANDA (DD brake threshold ¥%s/day)",
                f"{startup_balance:,.0f}",
                f"{startup_balance * args.daily_dd_pct / 100:,.0f}",
            )
        else:
            _log.warning(
                "startup: could not fetch live balance; DD brake using --initial-balance ¥%s",
                f"{startup_balance:,.0f}",
            )
    dd_brake = _DailyDrawdownBrake(
        opening_balance=startup_balance,
        dd_pct=args.daily_dd_pct,
    )

    # Paper trading collaborators (shared across the full loop lifecycle).
    state_manager = StateManager(engine, account_id=account_id, clock=clock)
    orders_repo = OrdersRepository(engine)
    orders_context = CommonKeysContext(
        run_id=run_id,
        environment="demo",
        code_version="decision-loop",
        config_version="v1",
    )

    # Live execution broker (OandaBroker) — built only when --live-execution is set.
    # In paper/replay mode oanda_exec_broker is None; positions open via PaperBroker.
    oanda_exec_broker: Broker | None = None
    if args.live_execution:
        assert oanda_client is not None, "--live-execution requires live mode (no --replay-candles)"
        from fx_ai_trading.adapters.broker.oanda import OandaBroker

        token = (src.get(_ENV_OANDA_ACCESS_TOKEN) or "").strip()
        oanda_exec_broker = OandaBroker(
            account_id=account_id,
            access_token=token,
            account_type="demo",
            environment="practice",
            api_client=oanda_client,
        )
        _log.info("live_execution: OandaBroker initialised (account_type=demo)")

    # Startup position integrity check.
    # In live-execution mode: compare DB vs broker for drift detection.
    # In paper/replay mode: broker_instruments=None (no live broker to query).
    _broker_instruments: frozenset[str] | None = None
    if oanda_exec_broker is not None:
        _raw_positions = oanda_exec_broker.get_positions(account_id)
        _broker_instruments = frozenset(p.instrument for p in _raw_positions)
    check_position_integrity(
        open_db_instruments=state_manager.open_instruments(),
        open_broker_instruments=_broker_instruments,
    )

    # Ensure the account row exists in the accounts table so the dashboard
    # sidebar can list it.  Safe to call on every startup (ON CONFLICT DO UPDATE).
    with engine.begin() as _conn:
        _conn.execute(
            text(
                "INSERT INTO accounts (account_id, broker_id, account_type, base_currency)"
                " VALUES (:aid, 'OANDA', :atype, 'JPY')"
                " ON CONFLICT (account_id) DO UPDATE SET account_type = EXCLUDED.account_type"
            ),
            {"aid": account_id, "atype": "demo" if is_live else "dummy"},
        )
    _log.info("accounts: upserted %s", account_id)

    # Exit gate: time-based policy (B-2 horizon = 20 bars × granularity).
    _gran_min = _granularity_minutes(args.granularity)
    max_holding_secs = args.max_holding_bars * _gran_min * 60
    exit_policy = ExitPolicyService(max_holding_seconds=max_holding_secs)
    _log.info(
        "exit_policy: max_holding=%ds (%d bars × %dmin)",
        max_holding_secs,
        args.max_holding_bars,
        _gran_min,
    )

    risk_manager = RiskManagerService(max_open_positions=args.max_open_positions)
    _log.info("risk_manager: max_open_positions=%d", args.max_open_positions)

    cycles_completed = 0
    current_instruments = list(active_instruments)
    _last_ext_mtf_refresh: float = 0.0  # epoch seconds; triggers first-bar refresh

    # Per-position TP/SL price map keyed by order_id.
    # Populated at open time from B-2 ATR multipliers; consumed by run_exit_gate.
    _tpsl_map: dict[str, tuple[float | None, float | None]] = {}

    # Real orders whose outcome is unknown (order_id -> instrument, first seen).
    unresolved: dict[str, tuple[str, datetime]] = {}
    if oanda_exec_broker is not None:
        unresolved = _load_unresolved_orders(
            orders_repo=orders_repo, account_id=account_id, clock=clock
        )
        halt = entry_halt.active(_ENTRY_HALT_PATH)
        if halt is not None:
            _log.warning(
                "startup: entries are halted (%s) — `ctl resume-from-safe-stop` clears it", halt
            )

    # NY 17:00 flat rule.  Not in replay: positions there carry wall-clock
    # open times, which say nothing about the replayed session.
    session_policy: SessionClosePolicy | None = args.session_policy if is_live else None

    def _exit_pass(price_of: PriceLookup, now: datetime) -> bool:
        """Run one exit pass; True only if new entries are permitted."""
        try:
            return _run_exit_pass(
                engine=engine,
                account_id=account_id,
                clock=clock,
                now=now,
                state_manager=state_manager,
                orders_repo=orders_repo,
                orders_context=orders_context,
                exit_policy=exit_policy,
                price_of=price_of,
                tpsl_map=_tpsl_map,
                dd_brake=dd_brake,
                session_policy=session_policy,
                broker=oanda_exec_broker,
                unresolved=unresolved,
            )
        except Exception:
            _log.exception("exit pass failed — retried on the next pass, no new entries")
            return False

    # Build BarFeed.
    if is_live:
        assert oanda_client is not None
        # on_idle keeps exits running on a timer when no new bar arrives.
        bar_feed: object = OandaBarFeed(
            oanda_client,
            instrument=reference_instrument,
            granularity=args.granularity,
            clock=clock,
            on_idle=lambda: _exit_pass(
                _price_lookup(history, oanda_client, account_id), clock.now()
            ),
        )
    else:
        bar_feed = CandleFileBarFeed(
            path=args.replay_candles,
            instrument=reference_instrument,
            granularity=args.granularity,
        )

    try:
        from fx_ai_trading.adapters.price_feed.oanda_bar_feed import _parse_oanda_time

        for bar in bar_feed:  # type: ignore[union-attr]
            # Accumulate reference bar into history (no look-ahead).
            history[reference_instrument].append(bar)
            _persist_candle(engine, bar)

            # In live multi-instrument mode, refresh instrument list each cycle (I-8).
            if is_live and registry is not None:
                try:
                    current_instruments = [
                        i for i in registry.list_active() if i in active_instruments
                    ]
                except Exception:
                    _log.exception("instrument list unavailable — keeping the previous one")
                for inst in current_instruments:
                    if inst not in history:
                        history[inst] = deque(maxlen=_HISTORY_DEPTH)
            else:
                current_instruments = active_instruments

            # Hourly refresh of external H4/D1/W1 bars for accurate MTF features.
            if is_live and oanda_client is not None and "mtf" in enable_groups:
                import time as _time_mod

                _now_epoch = _time_mod.time()
                if _now_epoch - _last_ext_mtf_refresh >= _MTF_EXT_REFRESH_SECS:
                    try:
                        _load_ext_mtf(oanda_client, list(current_instruments), feature_service)
                        _last_ext_mtf_refresh = _now_epoch
                    except Exception:
                        _log.exception("ext MTF refresh failed — retried on the next bar")

            # Refresh bar history for all non-reference instruments in live mode.
            # Without this, features for the other 19 pairs would be computed from
            # warmup-only data and grow increasingly stale over the session.
            if is_live and oanda_client is not None:
                for inst in current_instruments:
                    if inst == reference_instrument:
                        continue
                    try:
                        resp = oanda_client.get_candles(
                            inst,
                            params={"granularity": args.granularity, "count": 2, "price": "M"},
                        )
                        for raw in resp.get("candles", []):
                            if not raw.get("complete", True):
                                continue
                            mid = raw["mid"]
                            c = Candle(
                                instrument=inst,
                                tier=args.granularity,
                                time_utc=_parse_oanda_time(raw["time"]),
                                open=float(mid["o"]),
                                high=float(mid["h"]),
                                low=float(mid["l"]),
                                close=float(mid["c"]),
                                volume=int(raw.get("volume", 0)),
                            )
                            buf = history[inst]
                            if not buf or c.time_utc > buf[-1].time_utc:
                                buf.append(c)
                                _persist_candle(engine, c)
                    except Exception:
                        _log.debug("bar refresh failed for %s — using cached history", inst)

            # --- Exit pass (runs before open decision — exit-before-entry) ---
            # In replay the brake's day follows the bars, not the wall clock.
            price_of = _price_lookup(history, oanda_client, account_id)
            entries_permitted = _exit_pass(price_of, clock.now() if is_live else bar.time_utc)

            cycle_id = generate_ulid()

            from fx_ai_trading.domain.strategy import StrategyContext

            context = StrategyContext(
                cycle_id=cycle_id,
                account_id=account_id,
                config_version="v1",
                # Phase 9.4: read config_version from app_settings.
            )

            # Build FeatureSet for each instrument.
            features = {}
            for inst in current_instruments:
                try:
                    features[inst] = feature_service.build(
                        instrument=inst,
                        tier=args.granularity,
                        cycle_id=UUID(cycle_id) if len(cycle_id) == 32 else UUID(int=0),
                        # F8-D: as-of = decision-bar CLOSE (open + granularity)
                        # so the just-completed decision bar passes the strict
                        # `<` filter, matching training/backtest feature lag.
                        as_of_time=_feature_as_of_time(bar.time_utc, args.granularity),
                    )
                except Exception:
                    _log.warning("FeatureService.build failed for %s — skipping cycle", inst)
                    continue

            if not features:
                continue

            # --- Stage 1: run_strategy_cycle (Cycle 6.3) ---
            try:
                strategy_result = run_strategy_cycle(
                    engine,
                    cycle_id=cycle_id,
                    instruments=list(features.keys()),
                    strategies=strategies,
                    features=features,
                    context=context,
                    clock=clock,
                    run_id=run_id,
                    environment="paper",
                )
            except Exception:
                _log.exception("run_strategy_cycle failed for cycle %s", cycle_id)
                continue

            # --- Stage 2: run_meta_cycle (Cycle 6.4) ---
            try:
                meta_result = run_meta_cycle(
                    engine,
                    cycle_id=cycle_id,
                    clock=clock,
                    run_id=run_id,
                    environment="paper",
                    config=MetaCycleConfig(top_k=args.top_k),
                )
            except Exception:
                _log.exception("run_meta_cycle failed for cycle %s", cycle_id)
                continue

            _log.info(
                "cycle complete",
                extra={
                    "cycle_id": cycle_id,
                    "bar_time": bar.time_utc.isoformat(),
                    "adopted": meta_result.adopted,
                    "adopted_instrument": meta_result.adopted_instrument,
                    "adopted_direction": meta_result.adopted_direction,
                    "strategy_rows": strategy_result.rows_written,
                },
            )

            cycles_completed += 1

            # A failed entry must not end the loop: exits depend on it.
            try:
                if meta_result.adopted and not args.dry_run:
                    inst = meta_result.adopted_instrument
                    # Use the adopted instrument's latest bar close, not the reference bar.
                    inst_close = _last_close(history, inst or "")
                    if inst_close is None:
                        _log.warning("no bar close for %s — trade skipped", inst)
                        continue
                    # Live-quote gate (live mode only — replay has no real-time quotes).
                    # A single get_pricing call populates both the spread gate and the
                    # sudden-move (急変) guard; skipping if either threshold is breached.
                    if is_live and oanda_client is not None and inst is not None:
                        spread_pip, live_mid = _fetch_live_quote(oanda_client, account_id, inst)
                        ev = meta_result.adopted_ev_after_cost
                        allow, gate_reason = _evaluate_live_ev_gate(ev, spread_pip)
                        if not allow:
                            if gate_reason == "ev_missing_fail_closed":
                                # F-1 fail-closed: EV unknown — never default to 0.0.
                                _log.warning(
                                    "ev_after_cost_missing: trade skipped (fail-closed EV gate)",
                                    extra={
                                        "instrument": inst,
                                        "spread_pip": round(spread_pip, 3)
                                        if spread_pip is not None
                                        else None,
                                    },
                                )
                            else:
                                _log.info(
                                    "spread_eats_ev: trade skipped",
                                    extra={
                                        "instrument": inst,
                                        "spread_pip": round(spread_pip, 3),
                                        "ev_after_cost": round(ev, 4),
                                        "net_ev": round(ev - spread_pip, 4),
                                    },
                                )
                            continue
                        if live_mid is not None:
                            _pip_sz = _PIP_SIZE.get(inst, 0.0001)
                            dev_pips = abs(live_mid - inst_close) / _pip_sz
                            if dev_pips > args.max_slippage_pip:
                                _log.info(
                                    "sudden_move: trade skipped",
                                    extra={
                                        "instrument": inst,
                                        "dev_pips": round(dev_pips, 3),
                                        "max_slippage_pip": args.max_slippage_pip,
                                        "live_mid": live_mid,
                                        "bar_close": inst_close,
                                    },
                                )
                                continue

                    # Phase 9.X-J: daily DD brake, reconcile and unresolved orders, as
                    # evaluated by this bar's exit pass (which logs the reason).
                    if not entries_permitted:
                        _log.info(
                            "entries blocked by the exit pass: trade skipped",
                            extra={"instrument": inst, "bar_time": bar.time_utc.isoformat()},
                        )
                        continue
                    if session_policy is not None and not session_policy.entries_allowed(
                        clock.now()
                    ):
                        _log.info(
                            "session_entry_cutoff: trade skipped",
                            extra={"instrument": inst, "bar_time": bar.time_utc.isoformat()},
                        )
                        continue

                    # Live mode: use actual OANDA account balance as sizing base.
                    # Paper/replay mode: fall back to initial_balance + realized PnL
                    # (J-1 compounding) or initial_balance (--no-compound).
                    if is_live and oanda_client is not None:
                        current_balance = max(
                            _query_live_balance(oanda_client, account_id) or args.initial_balance,
                            1.0,
                        )
                    else:
                        current_balance = (
                            max(
                                args.initial_balance + _query_realized_pnl(engine, account_id),
                                1.0,
                            )
                            if args.compound
                            else args.initial_balance
                        )

                    # Phase 9.X-K: compute risk-sized position (clip cap + margin check).
                    # Sizing is logged regardless of whether the broker call is live.
                    size_units, skip_reason = _compute_position_size(
                        inst=inst or "",
                        features=features,
                        initial_balance=current_balance,
                        risk_pct=args.risk_pct,
                        max_units=args.max_units,
                        max_leverage=args.max_leverage,
                        bar_close=inst_close,
                        price_of=price_of,
                    )
                    if size_units == 0:
                        _log.info(
                            "sizing_skipped: trade skipped",
                            extra={"instrument": inst, "reason": skip_reason},
                        )
                        continue

                    _log.info(
                        "trade intent: position sized",
                        extra={
                            "instrument": inst,
                            "direction": meta_result.adopted_direction,
                            "size_units": size_units,
                            "current_balance": current_balance,
                            "initial_balance": args.initial_balance,
                            "risk_pct": args.risk_pct,
                            "max_units": args.max_units,
                        },
                    )

                    # RiskManagerService pre-execution gate (G1/G2/G3).
                    # G1: no duplicate instrument (defense-in-depth over _open_paper_position).
                    # G2: concurrent open positions cap (not checked elsewhere).
                    # G3: recent execution failure cooloff (failure_count=0 until tracked).
                    _open_instr = state_manager.open_instruments()
                    _risk_result = risk_manager.allow_trade(
                        instrument=inst or "",
                        open_instruments=_open_instr,
                        concurrent_positions=len(_open_instr),
                        recent_failure_count=0,
                    )
                    if not _risk_result.allowed:
                        _log.info(
                            "risk_gate: trade rejected",
                            extra={
                                "instrument": inst,
                                "reject_reason": _risk_result.reject_reason,
                                "concurrent_positions": len(_open_instr),
                                "max_open_positions": args.max_open_positions,
                            },
                        )
                        continue

                    # F8-C (F8_LIVE_BARRIER_ANCHOR_ALIGNED): the contract TP/SL
                    # barriers stored in _tpsl_map (consumed by run_exit_gate and
                    # _reconcile_broker_closes each bar) are anchored at the
                    # ACTUAL fill price recorded by on_fill — computed AFTER the
                    # open below via _barrier_prices().  The training/backtest
                    # label contract anchors barriers at the entry fill, not the
                    # decision-bar mid close.
                    _direction = meta_result.adopted_direction or ""
                    _feat = features.get(inst or "")
                    _atr = _feat.sampled_features.get("atr_14", 0.0) if _feat else 0.0
                    # OANDA price precision: JPY pairs = 3 dp, others = 5 dp.
                    _price_dp = 3 if (inst or "").endswith("_JPY") else 5

                    if oanda_exec_broker is not None:
                        block_reason = _live_entry_block_reason(
                            broker=oanda_exec_broker,
                            account_id=account_id,
                            instrument=inst or "",
                            state_manager=state_manager,
                            unresolved=unresolved,
                        )
                        if block_reason is not None:
                            _log.warning(
                                "live_entry_blocked: trade skipped",
                                extra={"instrument": inst, "reason": block_reason},
                            )
                            continue
                        # Pre-fill PROTECTIVE tp/sl for OANDA takeProfitOnFill /
                        # stopLossOnFill (server-side crash protection if this
                        # loop dies).  The real fill price is unknowable before a
                        # market order fills, so these use the decision-bar close
                        # as the best available pre-fill proxy.  They are NOT the
                        # contract barriers: _tpsl_map below is anchored at the
                        # actual fill once recorded.  Re-anchoring the attached
                        # broker orders post-fill would need a trade-amend API on
                        # OandaBroker (src/ change) — out of scope here; residual
                        # divergence is bounded by |fill - decision close|.
                        _protective = _barrier_prices(
                            fill_price=inst_close,
                            atr=_atr,
                            price_dp=_price_dp,
                            direction=_direction,
                        )
                        _prot_tp, _prot_sl = (
                            _protective if _protective is not None else (None, None)
                        )
                        opened_order_id = _open_live_position(
                            account_id=account_id,
                            instrument=inst or "",
                            direction=_direction,
                            size_units=size_units,
                            clock=clock,
                            state_manager=state_manager,
                            orders_repo=orders_repo,
                            orders_context=orders_context,
                            broker=oanda_exec_broker,
                            trading_signal_id=meta_result.trading_signal_id,
                            tp=_prot_tp,
                            sl=_prot_sl,
                            unresolved=unresolved,
                        )
                    else:
                        opened_order_id = _open_paper_position(
                            engine=engine,
                            account_id=account_id,
                            instrument=inst or "",
                            direction=_direction,
                            size_units=size_units,
                            fill_price=inst_close,
                            clock=clock,
                            state_manager=state_manager,
                            orders_repo=orders_repo,
                            orders_context=orders_context,
                            trading_signal_id=meta_result.trading_signal_id,
                        )
                    if opened_order_id:
                        # F8-C fail-closed anchor: read back the fill price that
                        # on_fill persisted; if unavailable, set NO price barriers
                        # (never silently re-anchor at the decision-bar mid) —
                        # the position is then governed by the exit gate's time
                        # stop (max_holding_time).  In paper mode the recorded
                        # fill equals the decision-bar close (PaperBroker nominal
                        # fill), so paper/replay barrier levels are unchanged.
                        _fill_price = _recorded_fill_price(state_manager, opened_order_id)
                        _barriers = _barrier_prices(
                            fill_price=_fill_price,
                            atr=_atr,
                            price_dp=_price_dp,
                            direction=_direction,
                        )
                        if _barriers is None:
                            _tp_price: float | None = None
                            _sl_price: float | None = None
                            _log.warning(
                                "barrier_anchor_unavailable: no price barriers set"
                                " — time stop governs (F8-C fail-closed)",
                                extra={
                                    "order_id": opened_order_id,
                                    "instrument": inst,
                                    "fill_price": _fill_price,
                                    "atr_14": _atr,
                                },
                            )
                        else:
                            _tp_price, _sl_price = _barriers
                        _tpsl_map[opened_order_id] = (_tp_price, _sl_price)
                        _log.debug(
                            "tpsl_map: stored tp=%.5f sl=%.5f for order=%s (%s %s)",
                            _tp_price or 0.0,
                            _sl_price or 0.0,
                            opened_order_id,
                            inst,
                            _direction,
                        )
            except Exception:
                _log.exception("entry failed for cycle %s — loop continues", cycle_id)

    except KeyboardInterrupt:
        _log.info("run_paper_decision_loop interrupted by user")
    finally:
        _finish_system_job(engine, run_id=run_id, cycles=cycles_completed)
        _log.info("run_paper_decision_loop finished — cycles=%d", cycles_completed)

    return 0


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    log_path = apply_logging_config(
        log_dir=args.log_dir,
        filename=args.log_filename,
        level=args.log_level,
    )
    print(f"Logging to: {log_path}  (tail -f {log_path})")
    sys.exit(run(args))


if __name__ == "__main__":
    main()
