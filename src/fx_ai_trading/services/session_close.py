"""NY 17:00 flat rule: no position is carried across the daily FX rollover.

The FX trading day ends at 17:00 America/New_York, Monday to Friday; the
market is then closed from Friday 17:00 to Sunday 17:00.  All arithmetic is
done on the New York calendar and compared as absolute instants, so the UTC
time of the close moves by itself when daylight saving starts or ends.

Exchange holidays and early closes are not modelled.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from fx_ai_trading.common.exceptions import ConfigError

_NEW_YORK = ZoneInfo("America/New_York")
_CLOSE_TIME = time(17, 0)
_FRIDAY = 4
_SATURDAY = 5
_SUNDAY = 6


@dataclass(frozen=True)
class SessionClosePolicy:
    """When positions must be flat and when entries must stop.

    flat_lead: how long before the close open positions are force-closed.
    entry_cutoff: how long before the close new entries stop; must be at
        least *flat_lead*, or an entry could be opened only to be closed.
    """

    flat_lead: timedelta = timedelta(minutes=15)
    entry_cutoff: timedelta = timedelta(minutes=60)

    def __post_init__(self) -> None:
        if not timedelta(0) < self.flat_lead <= self.entry_cutoff < timedelta(days=1):
            raise ConfigError(
                "session close: need 0 < flat_lead <= entry_cutoff < 24h, got "
                f"flat_lead={self.flat_lead}, entry_cutoff={self.entry_cutoff}"
            )

    def next_close(self, now: datetime) -> datetime:
        """First NY 17:00 (Mon-Fri) strictly after *now*."""
        day = now.astimezone(_NEW_YORK).date()
        while True:
            close = datetime.combine(day, _CLOSE_TIME, tzinfo=_NEW_YORK)
            if day.weekday() <= _FRIDAY and close.timestamp() > now.timestamp():
                return close
            day += timedelta(days=1)

    def last_close(self, now: datetime) -> datetime:
        """Latest NY 17:00 (Mon-Fri) at or before *now*."""
        day = now.astimezone(_NEW_YORK).date()
        while True:
            close = datetime.combine(day, _CLOSE_TIME, tzinfo=_NEW_YORK)
            if day.weekday() <= _FRIDAY and close.timestamp() <= now.timestamp():
                return close
            day -= timedelta(days=1)

    def market_open(self, now: datetime) -> bool:
        """False from Friday 17:00 to Sunday 17:00 New York time."""
        local = now.astimezone(_NEW_YORK)
        if local.weekday() == _SATURDAY:
            return False
        if local.weekday() == _FRIDAY:
            return local.time() < _CLOSE_TIME
        if local.weekday() == _SUNDAY:
            return local.time() >= _CLOSE_TIME
        return True

    def entries_allowed(self, now: datetime) -> bool:
        """True while the market is open and the cut-off has not been reached."""
        return self.market_open(now) and not self._within(now, self.entry_cutoff)

    def must_close(self, now: datetime, opened_at: datetime) -> bool:
        """True when a position opened at *opened_at* may not stay open.

        Covers the window before the close and any position that has already
        outlived one, so a close that failed before 17:00 keeps being retried
        instead of being held for another day.  False while the market is
        closed, when no order could fill.
        """
        if not self.market_open(now):
            return False
        if self._within(now, self.flat_lead):
            return True
        return opened_at.timestamp() < self.last_close(now).timestamp()

    def _within(self, now: datetime, window: timedelta) -> bool:
        return self.next_close(now).timestamp() - now.timestamp() <= window.total_seconds()


__all__ = ["SessionClosePolicy"]
