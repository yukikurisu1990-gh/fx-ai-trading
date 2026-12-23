"""Broker domain interface and DTOs (D3 §2.6.1).

Broker is the critical abstraction for order submission.
Implementations: OandaBroker (live) / PaperBroker (backtest) / MockBroker (test).

Critical Invariant (6.18): place_order must call _verify_account_type_or_raise()
before submitting. Verified by contract tests.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OrderRequest:
    """Request to place an order (D3 §2.6.1).

    client_order_id must be a ULID (6.4) for idempotency.
    side: 'long' | 'short'
    reduce_only: True for every order that closes a position.  A broker must
        never open or grow a position from such an order, so a close that
        races a broker-side SL/TP cannot turn into a new opposite position.
    """

    client_order_id: str
    account_id: str
    instrument: str
    side: str
    size_units: int
    tp: float | None = None
    sl: float | None = None
    expires_at: datetime | None = None
    reduce_only: bool = False


@dataclass(frozen=True)
class OrderResult:
    """Result of a place_order / find_order call.

    status: 'filled' | 'pending' | 'rejected' | 'cancelled' (or an
    adapter-specific failure value).  Only 'filled' means units changed hands.
    filled_at: the broker's own fill time (UTC), when it reports one.
    """

    client_order_id: str
    broker_order_id: str
    status: str
    filled_units: int
    fill_price: float | None = None
    message: str | None = None
    filled_at: datetime | None = None


@dataclass(frozen=True)
class CancelResult:
    """Result of a cancel_order call."""

    order_id: str
    cancelled: bool
    message: str | None = None


@dataclass(frozen=True)
class BrokerPosition:
    """A position as reported by the broker.

    units is > 0 for anything held: fractional when the broker says so, and
    ``math.inf`` when the broker reports a position whose size cannot be read,
    so that it is never mistaken for flat.
    """

    instrument: str
    side: str
    units: int | float
    avg_price: float
    unrealized_pl: float


@dataclass(frozen=True)
class BrokerOrder:
    """A pending order as reported by the broker."""

    broker_order_id: str
    client_order_id: str
    instrument: str
    side: str
    size_units: int
    status: str


@dataclass(frozen=True)
class BrokerTransactionEvent:
    """A broker transaction event from get_recent_transactions() (D3 §2.6.1).

    Distinct from price_feed.TransactionEvent which carries streaming
    Common Keys fields (event_time_utc, received_at_utc) for ingestion.
    This DTO represents the broker's view of a completed transaction.
    """

    transaction_id: str
    account_id: str
    event_type: str
    instrument: str | None
    units: int | None
    price: float | None
    occurred_at: datetime


# ---------------------------------------------------------------------------
# Interface (ABC — contract enforcement via _verify_account_type_or_raise)
# ---------------------------------------------------------------------------


class Broker(ABC):
    """Abstract base for all broker implementations (D3 §2.6.1).

    ABC is used instead of Protocol so that _verify_account_type_or_raise()
    can be provided as a concrete protected method that all subclasses inherit
    and are required to call in place_order (Decision 2.6.1-1).

    account_type must be 'demo' or 'live' (6.18).
    """

    @property
    @abstractmethod
    def account_type(self) -> str:
        """Return 'demo' or 'live' (6.18 mandatory property)."""

    @abstractmethod
    def place_order(self, request: OrderRequest) -> OrderResult:
        """Submit an order. Must call _verify_account_type_or_raise() first."""

    @abstractmethod
    def cancel_order(self, order_id: str) -> CancelResult:
        """Cancel an open order."""

    @abstractmethod
    def get_positions(self, account_id: str) -> list[BrokerPosition]:
        """Return open positions for the account."""

    @abstractmethod
    def get_pending_orders(self, account_id: str) -> list[BrokerOrder]:
        """Return pending orders for the account."""

    @abstractmethod
    def get_recent_transactions(self, since: str) -> list[BrokerTransactionEvent]:
        """Return transactions since the given bookmark."""

    def find_order(self, client_order_id: str) -> OrderResult | None:
        """Look an order up by the client ID it was submitted with.

        Used after a submission whose outcome is unknown (timeout, dropped
        connection).  Returns None only when the broker positively reports
        that no such order exists; any other failure raises, because "could
        not find out" must not be read as "was not placed".
        """
        raise NotImplementedError(f"{type(self).__name__} cannot look up orders by client ID")

    def find_close_price(self, client_order_id: str) -> float | None:
        """Average price at which the trade opened by this order was closed.

        None means the broker cannot say.  A failed lookup raises, and so does
        a trade the broker still reports as open.
        """
        return None

    # ------------------------------------------------------------------
    # Protected contract method (Decision 2.6.1-1)
    # ------------------------------------------------------------------

    def _verify_account_type_or_raise(self, expected: str) -> None:
        """Assert self.account_type == expected; raise on mismatch (6.18).

        All place_order implementations must call this as their first action.
        Verified by tests/contract/test_protocols_exist.py.
        """
        from fx_ai_trading.common.exceptions import AccountTypeMismatchRuntime

        if self.account_type != expected:
            raise AccountTypeMismatchRuntime(
                f"Broker account_type {self.account_type!r} != expected {expected!r}"
            )
