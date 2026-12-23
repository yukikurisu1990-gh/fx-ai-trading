"""Exit gate runner — Cycle 6.7c (position close pipeline).

Evaluates all currently-open positions against ExitPolicyService and
closes those where a rule fires.  One call → 0‥N close actions.

Design decisions (Cycle 6.7c):

  L2  order_id is the logical position identity (1 order = 1 position).
      Partial close, scale-in/out, and position_id are Phase 7 scope.

  E1  All close-event DB writes are delegated to ``StateManager.on_close``,
      which performs a single atomic transaction covering positions,
      close_events, and the secondary_sync_outbox.  The exit runner
      calls Broker directly and never writes close_events itself —
      doing so would duplicate the on_close write.

  E2  Broker close order uses the OPPOSITE side of the open position.
      M-1b (post-M-1a): the open side is read from
      ``OpenPositionInfo.side``, which ``StateManager.open_position_details``
      derives from ``orders.direction`` per row.  The runner no longer
      accepts a per-call ``side=`` argument (it was the paper-mode
      long-only fixture from Cycle 6.7c) and ``ExitPolicyService.evaluate``
      receives the per-position side as well.

  E3  M-2 (post-M-1b): pnl_realized is computed at close time from
      ``(result.fill_price - pos.avg_price) * pos.units`` with the sign
      flipped for short positions, and forwarded to
      ``StateManager.on_close``.  This is **gross PnL only — fees,
      spread, swap and any quote-currency conversion are NOT included**;
      net PnL is a separate milestone.  When the broker returns
      ``fill_price=None`` (a known OANDA edge case), ``pnl_realized``
      is left as ``None`` so the close still records but downstream
      aggregates remain ANSI-NULL-aware.

  E4  M-3b (post-M-3a): the price source is now a ``QuoteFeed`` — the
      runner reads ``.price`` from ``quote_feed.get_quote(instrument)``.
      For backward compatibility, ``quote_feed`` also accepts a legacy
      ``Callable[[str], float]``; in that case the runner internally
      wraps it via ``callable_to_quote_feed(fn, clock=clock)`` so the
      consumer logic stays uniform.

      M-3c (post-M-3b): a stale-quote gate runs **before** policy
      evaluation.  When ``(clock.now() - quote.ts).total_seconds() >
      stale_max_age_seconds`` AND ``context.get("emergency_stop")`` is
      falsy, the position is reported as
      ``outcome="noop_stale_quote"`` and the close path is skipped
      entirely (no broker call, no on_close).  Emergency stop bypasses
      the gate so an operator-triggered flat-all is never blocked by
      stale market data.  The legacy ``Callable[[str], float]`` adapter
      synthesizes ``ts`` from ``clock.now()`` (M-3a), so callers on the
      legacy path always observe ``age_seconds == 0`` and never trip
      the gate — that is intentional and gives M-3c zero behavioural
      delta against existing legacy fixtures.

  E5  Context dict is passed through to ExitPolicyService.evaluate()
      unchanged.  Callers may include ``{"emergency_stop": True}`` to
      trigger immediate flat-all.

  E6  Closing orders are ``reduce_only``: a close that races a
      broker-side SL/TP is cancelled by the broker instead of opening the
      opposite position, and is reported as ``broker_rejected``.

  E7  ``session_close`` is a forced close like ``emergency_stop``: neither a
      stale nor an unavailable quote may keep a position open past it.

  E8  One position's failure, wherever it happens, does not stop the others
      from being evaluated.  ``AccountTypeMismatchRuntime`` still aborts.

  E9  With ``verify_broker_positions`` the broker's own position is read
      before each close.  Unreadable or absent means no order is sent, and
      never more units are sent than the broker holds.  Off by default
      because the paper broker is rebuilt per pass and holds nothing.

Append-only: StateManager.on_close() only inserts rows.  This runner
never issues UPDATE or DELETE.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fx_ai_trading.common.clock import Clock
from fx_ai_trading.common.exceptions import AccountTypeMismatchRuntime
from fx_ai_trading.common.ulid import generate_ulid
from fx_ai_trading.domain.broker import Broker, OrderRequest
from fx_ai_trading.domain.price_feed import Quote, QuoteFeed, callable_to_quote_feed
from fx_ai_trading.services.exit_policy import ExitPolicyService
from fx_ai_trading.services.session_close import SessionClosePolicy
from fx_ai_trading.services.state_manager import StateManager

if TYPE_CHECKING:
    from fx_ai_trading.supervisor.supervisor import Supervisor

_log = logging.getLogger(__name__)

# Closing side is always the opposite of the open side.
_CLOSE_SIDE: dict[str, str] = {"long": "short", "short": "long"}


# ---------------------------------------------------------------------------
# Result DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExitGateRunResult:
    """Outcome for one position evaluated by ``run_exit_gate``.

    outcome:
      'noop'             — ExitPolicy did not fire; position held.
      'noop_stale_quote' — M-3c: quote was older than
                           ``stale_max_age_seconds``; close evaluation
                           skipped (no broker call, no on_close).
                           Bypassed when ``context['emergency_stop']``
                           or ``context['session_close']`` is truthy.
      'quote_error'      — E8: no quote available; position not evaluated.
      'policy_error'     — E8: the exit rules raised; no order sent.
      'closed'           — Broker accepted close; on_close written.
      'close_unrecorded' — E8: Broker accepted close but on_close raised; the
                           position is still open in the DB.
      'broker_rejected'  — Broker returned non-filled; no state change.
      'partial_fill'     — Fewer units filled than requested; no state
                           change, so the remainder is not forgotten.
      'broker_error'     — E8: close order raised; outcome unknown, no
                           state change.
      'broker_unreadable' — E9: broker positions could not be read; no
                           order sent.
      'broker_flat'      — E9: the broker holds no such position (its own
                           SL/TP closed it); no order sent, no state change
                           because the exit price is unknown here.
    """

    instrument: str
    order_id: str
    outcome: str
    primary_reason: str | None = None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def run_exit_gate(
    *,
    broker: Broker,
    account_id: str,
    clock: Clock,
    state_manager: StateManager,
    exit_policy: ExitPolicyService,
    quote_feed: QuoteFeed | Callable[[str], float],
    tp: float | None = None,
    sl: float | None = None,
    per_position_tpsl: dict[str, tuple[float | None, float | None]] | None = None,
    stale_max_age_seconds: float = 60.0,
    context: dict[str, Any] | None = None,
    supervisor: Supervisor | None = None,
    session_close_policy: SessionClosePolicy | None = None,
    verify_broker_positions: bool = False,
) -> list[ExitGateRunResult]:
    """Evaluate all open positions and close those where ExitPolicy fires.

    Reads open positions from ``StateManager.open_position_details()``,
    calls ``ExitPolicyService.evaluate()`` for each, and — when
    ``should_exit`` is True — places a closing order via Broker and
    appends state via ``StateManager.on_close()``.

    Args:
        broker: Paper or mock Broker implementation.
        account_id: Account scope (must match state_manager.account_id).
        clock: Injected time source.
        state_manager: Authoritative positions source and write path.
        exit_policy: Configured ExitPolicyService instance.
        quote_feed: ``QuoteFeed`` providing ``get_quote(instrument) -> Quote``.
                    For backward compatibility a legacy
                    ``Callable[[str], float]`` is also accepted and
                    wrapped internally via ``callable_to_quote_feed``;
                    in that case ``Quote.ts`` is synthesized from
                    ``clock.now()`` and ``Quote.source`` defaults to
                    ``"legacy_callable"``.
        tp: Take-profit level (global fallback); None disables TP rule.
        sl: Stop-loss level (global fallback); None disables SL rule.
        per_position_tpsl: Optional mapping of order_id → (tp_price, sl_price).
                When provided, each position uses its stored entry-computed
                TP/SL price levels instead of the global ``tp``/``sl``.
                Positions absent from the mapping fall back to global values.
                Phase 9.X-K+1 production lever for B-2 price-based exits.
        stale_max_age_seconds: M-3c freshness threshold.  When
                 ``(clock.now() - quote.ts).total_seconds()`` exceeds
                 this value AND the close is not forced (E7),
                 the position skips close evaluation and reports
                 ``outcome='noop_stale_quote'``.  Default 60s matches
                 the M-3 design memo's conservative paper / live OANDA
                 envelope and is intentionally a per-call argument
                 rather than an ``app_settings`` key (deferred).
        context: Passed to ExitPolicyService.evaluate(), with
                 ``session_close`` added for positions that
                 *session_close_policy* says must be closed.
                 Pass ``{"emergency_stop": True}`` for M22 flat-all.
        supervisor: Optional Supervisor for safe_stop wiring (PR-5 / U-2).
                    When provided, an ``AccountTypeMismatchRuntime`` raised
                    inside ``broker.place_order`` triggers
                    ``supervisor.trigger_safe_stop`` with the canonical
                    reason ``"account_type_mismatch_runtime"`` (per
                    phase6_hardening §6.18 / operations F14) before the
                    exception propagates.  The for-loop is then aborted
                    without writing the close_event or invoking
                    ``state_manager.on_close`` for that position.  When
                    None, behaviour is unchanged from pre-PR-5.
        session_close_policy: NY 17:00 flat rule; None disables it.
        verify_broker_positions: E9.  Set for any broker that holds real
                    positions.

    Returns:
        One ``ExitGateRunResult`` per open position evaluated.
        Empty list when no positions are open.

    M-1b note:
        The open-side is now ``pos.side`` (per-position, derived from
        ``orders.direction`` by ``StateManager.open_position_details``).
        The pre-M-1b ``side=`` per-call argument has been removed; both
        ``ExitPolicyService.evaluate`` and the closing ``OrderRequest``
        consume ``pos.side`` directly.
    """
    ctx = context or {}
    now = clock.now()
    positions = state_manager.open_position_details()

    if not positions:
        _log.debug("run_exit_gate(account=%s): no open positions", account_id)
        return []

    # M-3b: normalize a legacy callable to QuoteFeed via the M-3a adapter
    # so the per-position loop reads price uniformly through .get_quote().
    # Discrimination uses the @runtime_checkable QuoteFeed Protocol — a
    # bare lambda has no get_quote and falls into the wrap branch.
    qf: QuoteFeed = (
        quote_feed
        if isinstance(quote_feed, QuoteFeed)
        else callable_to_quote_feed(quote_feed, clock=clock)
    )

    results: list[ExitGateRunResult] = []

    for pos in positions:
        holding_seconds = max(0, int((now - pos.open_time_utc).total_seconds()))
        pos_ctx = ctx
        if session_close_policy is not None and session_close_policy.must_close(
            now, pos.open_time_utc
        ):
            pos_ctx = {**ctx, "session_close": True}
        # M-3c / E7: forced closes bypass the stale gate so a flat-all is
        # never blocked by an upstream feed outage.
        forced_close = bool(pos_ctx.get("emergency_stop") or pos_ctx.get("session_close"))
        quote: Quote | None
        try:
            quote = qf.get_quote(pos.instrument)
        except Exception as exc:  # noqa: BLE001 — E8
            _log.warning("run_exit_gate: no quote for %s: %s", pos.instrument, exc)
            if not forced_close:
                results.append(
                    ExitGateRunResult(
                        instrument=pos.instrument,
                        order_id=pos.order_id,
                        outcome="quote_error",
                    )
                )
                continue
            quote = None
        age_seconds = 0.0 if quote is None else (now - quote.ts).total_seconds()

        # M-3c: stale-quote gate.  Skip close evaluation entirely when
        # the quote is older than the freshness threshold AND the close
        # is not forced.  No broker call, no
        # on_close — the position is reported as noop_stale_quote and
        # the next tick gets a fresh chance.
        if quote is not None and age_seconds > stale_max_age_seconds and not forced_close:
            _log.warning(
                "run_exit_gate: stale quote — instrument=%s age=%.1fs "
                "source=%s max_age=%.1fs; skipping close evaluation",
                pos.instrument,
                age_seconds,
                quote.source,
                stale_max_age_seconds,
            )
            results.append(
                ExitGateRunResult(
                    instrument=pos.instrument,
                    order_id=pos.order_id,
                    outcome="noop_stale_quote",
                )
            )
            continue

        # Only a forced close gets here without a quote; the entry price keeps
        # the SL/TP rules quiet so the recorded reason stays the forced one.
        current_price = pos.avg_price if quote is None else quote.price

        # Use per-position TP/SL levels when available (Phase 9.X-K+1),
        # falling back to the global tp/sl for positions that pre-date
        # the map or were opened without ATR data.
        if per_position_tpsl and pos.order_id in per_position_tpsl:
            pos_tp, pos_sl = per_position_tpsl[pos.order_id]
        else:
            pos_tp, pos_sl = tp, sl

        try:
            decision = exit_policy.evaluate(
                position_id=pos.order_id,
                instrument=pos.instrument,
                side=pos.side,
                current_price=current_price,
                tp=pos_tp,
                sl=pos_sl,
                holding_seconds=holding_seconds,
                context=pos_ctx,
            )
        except Exception:  # noqa: BLE001 — E8
            _log.exception(
                "run_exit_gate: exit rules failed for %s order=%s", pos.instrument, pos.order_id
            )
            results.append(
                ExitGateRunResult(
                    instrument=pos.instrument,
                    order_id=pos.order_id,
                    outcome="policy_error",
                )
            )
            continue

        if not decision.should_exit:
            _log.debug(
                "run_exit_gate: hold %s order=%s holding=%ds",
                pos.instrument,
                pos.order_id,
                holding_seconds,
            )
            results.append(
                ExitGateRunResult(
                    instrument=pos.instrument,
                    order_id=pos.order_id,
                    outcome="noop",
                )
            )
            continue

        # Build D1-format reasons list for on_close.
        reasons = [
            {"priority": i + 1, "reason_code": r, "detail": ""}
            for i, r in enumerate(decision.reasons)
        ]

        close_units = pos.units
        if verify_broker_positions:
            skipped: str | None = None
            try:
                held = sum(
                    p.units
                    for p in broker.get_positions(account_id)
                    if p.instrument == pos.instrument and p.side == pos.side
                )
            except Exception as exc:  # noqa: BLE001 — E9
                _log.error(
                    "run_exit_gate: broker positions unreadable, close of %s order=%s not sent: %s",
                    pos.instrument,
                    pos.order_id,
                    exc,
                )
                skipped = "broker_unreadable"
            else:
                if held <= 0:
                    _log.warning(
                        "run_exit_gate: broker holds no %s %s, close of order=%s not sent",
                        pos.side,
                        pos.instrument,
                        pos.order_id,
                    )
                    skipped = "broker_flat"
                close_units = min(pos.units, held)
            if skipped is not None:
                results.append(
                    ExitGateRunResult(
                        instrument=pos.instrument,
                        order_id=pos.order_id,
                        outcome=skipped,
                        primary_reason=decision.primary_reason,
                    )
                )
                continue

        client_order_id = generate_ulid()
        try:
            result = broker.place_order(
                OrderRequest(
                    client_order_id=client_order_id,
                    account_id=account_id,
                    instrument=pos.instrument,
                    side=_CLOSE_SIDE[pos.side],
                    size_units=close_units,
                    reduce_only=True,
                )
            )
        except AccountTypeMismatchRuntime as exc:
            # PR-5 (U-2): Mid-flight account_type drift detected by the
            # broker's pre-place_order assertion (Decision 2.6.1-1).  Per
            # phase6_hardening §6.18 / operations F14, this MUST trigger
            # safe_stop(reason=account_type_mismatch_runtime) and write
            # NO close_event / NO state_manager.on_close row for this
            # position.  We fire the wired Supervisor (if any) and then
            # re-raise so the for-loop aborts and any remaining positions
            # are NOT evaluated against the now-untrusted broker.
            #
            # ``expected_account_type`` is None here because run_exit_gate
            # has no per-call expected value (unlike run_execution_gate);
            # the mismatch text is fully captured in ``detail`` (str(exc)).
            if supervisor is not None:
                payload = {
                    "actual_account_type": broker.account_type,
                    "expected_account_type": None,
                    "instrument": pos.instrument,
                    "client_order_id": client_order_id,
                    "detail": str(exc),
                }
                # Never let a downstream safe_stop bug swallow the
                # original mismatch exception.
                with contextlib.suppress(Exception):
                    supervisor.trigger_safe_stop(
                        reason="account_type_mismatch_runtime",
                        occurred_at=now,
                        payload=payload,
                    )
            raise
        except Exception as exc:  # noqa: BLE001 — E8
            _log.error(
                "run_exit_gate: close order failed for %s order=%s (outcome unknown): %s",
                pos.instrument,
                pos.order_id,
                exc,
            )
            results.append(
                ExitGateRunResult(
                    instrument=pos.instrument,
                    order_id=pos.order_id,
                    outcome="broker_error",
                    primary_reason=decision.primary_reason,
                )
            )
            continue

        if result.status == "filled" and result.filled_units < pos.units:
            _log.error(
                "run_exit_gate: partial close for %s order=%s (%s of %s units); not recorded",
                pos.instrument,
                pos.order_id,
                result.filled_units,
                pos.units,
            )
            results.append(
                ExitGateRunResult(
                    instrument=pos.instrument,
                    order_id=pos.order_id,
                    outcome="partial_fill",
                    primary_reason=decision.primary_reason,
                )
            )
            continue

        if result.status != "filled":
            _log.warning(
                "run_exit_gate: broker rejected close for %s order=%s status=%s",
                pos.instrument,
                pos.order_id,
                result.status,
            )
            results.append(
                ExitGateRunResult(
                    instrument=pos.instrument,
                    order_id=pos.order_id,
                    outcome="broker_rejected",
                    primary_reason=decision.primary_reason,
                )
            )
            continue

        # M-2 (E3): compute gross realized PnL in quote currency.  Units
        # are unsigned by repo convention (direction lives in pos.side),
        # so we apply the long/short sign explicitly.  When the broker
        # could not report a fill price, leave pnl_realized as None
        # rather than fabricate a value — the close itself still records.
        if result.fill_price is None:
            pnl_realized: float | None = None
        else:
            sign = 1 if pos.side == "long" else -1
            pnl_realized = (result.fill_price - pos.avg_price) * pos.units * sign

        # Append-only state update (E1, E3).
        try:
            state_manager.on_close(
                order_id=pos.order_id,
                instrument=pos.instrument,
                reasons=reasons,
                primary_reason_code=decision.primary_reason or "",
                pnl_realized=pnl_realized,
            )
        except Exception:  # noqa: BLE001 — E8
            _log.exception(
                "run_exit_gate: %s order=%s was closed at the broker but not recorded",
                pos.instrument,
                pos.order_id,
            )
            results.append(
                ExitGateRunResult(
                    instrument=pos.instrument,
                    order_id=pos.order_id,
                    outcome="close_unrecorded",
                    primary_reason=decision.primary_reason,
                )
            )
            continue
        _log.info(
            "run_exit_gate: closed %s order=%s reason=%s holding=%ds",
            pos.instrument,
            pos.order_id,
            decision.primary_reason,
            holding_seconds,
        )
        results.append(
            ExitGateRunResult(
                instrument=pos.instrument,
                order_id=pos.order_id,
                outcome="closed",
                primary_reason=decision.primary_reason,
            )
        )

    return results


__all__ = ["ExitGateRunResult", "run_exit_gate"]
