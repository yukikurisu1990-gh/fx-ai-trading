"""Emergency flat: close every position the broker holds.

The broker is the only source of truth for what is open.  The DB is written
after the fact, and only for positions whose close the broker confirmed with
a complete fill; a DB position the broker does not hold is reported and left
for reconciliation, because its exit price is unknown here.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

from fx_ai_trading.common.ulid import generate_ulid
from fx_ai_trading.domain.broker import Broker, BrokerPosition, OrderRequest, OrderResult
from fx_ai_trading.services.state_manager import OpenPositionInfo, StateManager

_log = logging.getLogger(__name__)

_CLOSE_SIDE: dict[str, str] = {"long": "short", "short": "long"}


@dataclass
class EmergencyFlatReport:
    """What happened, and what is still open.

    remaining: positions the broker still holds after the closes, or None
        when that could not be read (unknown is not flat).
    problems: every failure or DB/broker disagreement, in plain words.
    """

    closed: list[BrokerPosition] = field(default_factory=list)
    remaining: list[BrokerPosition] | None = None
    db_closed: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def confirmed_flat(self) -> bool:
        return self.remaining == []


def flatten_account(
    *,
    broker: Broker,
    account_id: str,
    state_manager: StateManager | None,
) -> EmergencyFlatReport:
    """Close all broker positions reduce-only and record the confirmed ones.

    *state_manager* may be None: a missing or broken DB must not keep real
    positions open.
    """
    report = EmergencyFlatReport()
    try:
        held = broker.get_positions(account_id)
    except Exception as exc:  # noqa: BLE001 — every failure must be reported
        _log.exception("emergency-flat: broker positions unreadable")
        report.problems.append(f"broker positions unreadable, no order was sent: {exc}")
        return report

    fills: dict[tuple[str, str], OrderResult] = {}
    for position in held:
        result = _close(broker, account_id, position, report)
        if result is not None:
            report.closed.append(position)
            fills[(position.instrument, position.side)] = result

    try:
        report.remaining = broker.get_positions(account_id)
    except Exception as exc:  # noqa: BLE001
        _log.exception("emergency-flat: broker positions unreadable after the closes")
        report.problems.append(f"broker positions unreadable after the closes: {exc}")

    if state_manager is not None:
        try:
            _record(state_manager, fills, report)
        except Exception as exc:  # noqa: BLE001
            _log.exception("emergency-flat: DB update failed")
            report.problems.append(f"DB not fully updated: {exc}")
    return report


def _close(
    broker: Broker,
    account_id: str,
    position: BrokerPosition,
    report: EmergencyFlatReport,
) -> OrderResult | None:
    """Close one position; return the fill only when it was complete."""
    label = f"{position.instrument} {position.side} {position.units}"
    if not math.isfinite(position.units):
        report.problems.append(f"{label}: size unreadable, no order was sent")
        return None
    client_order_id = generate_ulid()
    result: OrderResult | None
    try:
        result = broker.place_order(
            OrderRequest(
                client_order_id=client_order_id,
                account_id=account_id,
                instrument=position.instrument,
                side=_CLOSE_SIDE[position.side],
                size_units=position.units,
                reduce_only=True,
            )
        )
    except Exception as exc:  # noqa: BLE001
        _log.exception("emergency-flat: close order failed for %s", label)
        # The order may have been filled although the reply was lost.
        try:
            result = broker.find_order(client_order_id)
        except Exception as lookup_exc:  # noqa: BLE001
            report.problems.append(f"{label}: close outcome unknown: {exc}; {lookup_exc}")
            return None
        if result is None:
            report.problems.append(f"{label}: close order failed: {exc}")
            return None
    if result.status != "filled" or result.filled_units < position.units:
        report.problems.append(
            f"{label}: close {result.status}, {result.filled_units} units filled"
            + (f" ({result.message})" if result.message else "")
        )
        return None
    return result


def _record(
    state_manager: StateManager,
    fills: dict[tuple[str, str], OrderResult],
    report: EmergencyFlatReport,
) -> None:
    by_key: dict[tuple[str, str], list[OpenPositionInfo]] = {}
    for info in state_manager.open_position_details():
        by_key.setdefault((info.instrument, info.side), []).append(info)

    for key, infos in by_key.items():
        fill = fills.get(key)
        units = sum(info.units for info in infos)
        if fill is None or units > fill.filled_units:
            report.problems.append(
                f"{key[0]} {key[1]} {units}: open in the DB without a matching broker fill; "
                "DB row left open"
            )
            continue
        for info in infos:
            pnl: float | None = None
            if fill.fill_price is not None:
                sign = 1 if info.side == "long" else -1
                pnl = (fill.fill_price - info.avg_price) * info.units * sign
            try:
                state_manager.on_close(
                    order_id=info.order_id,
                    instrument=info.instrument,
                    reasons=[{"priority": 1, "reason_code": "emergency_stop", "detail": ""}],
                    primary_reason_code="emergency_stop",
                    pnl_realized=pnl,
                )
            except Exception as exc:  # noqa: BLE001 — the other rows can still be recorded
                _log.exception("emergency-flat: close of %s not recorded", info.order_id)
                report.problems.append(
                    f"{key[0]} {key[1]} {info.units}: closed at the broker, "
                    f"but the DB row of order {info.order_id} was not updated: {exc}"
                )
                continue
            report.db_closed += 1


__all__ = ["EmergencyFlatReport", "flatten_account"]
