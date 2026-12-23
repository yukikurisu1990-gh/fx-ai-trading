"""Unit tests: NY 17:00 flat rule (both DST changeovers, Friday, weekend)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from fx_ai_trading.common.exceptions import ConfigError
from fx_ai_trading.services.session_close import SessionClosePolicy

_POLICY = SessionClosePolicy(flat_lead=timedelta(minutes=15), entry_cutoff=timedelta(minutes=60))


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "close_utc"),
    [
        # DST starts Sunday 2026-03-08: EST Friday closes 22:00Z, EDT Monday 21:00Z.
        (_utc(2026, 3, 6, 12), _utc(2026, 3, 6, 22)),
        (_utc(2026, 3, 9, 12), _utc(2026, 3, 9, 21)),
        # DST ends Sunday 2026-11-01: EDT Friday closes 21:00Z, EST Monday 22:00Z.
        (_utc(2026, 10, 30, 12), _utc(2026, 10, 30, 21)),
        (_utc(2026, 11, 2, 12), _utc(2026, 11, 2, 22)),
        # At Friday's close the next one is Monday's, across the changeover.
        (_utc(2026, 3, 6, 22), _utc(2026, 3, 9, 21)),
        (_utc(2026, 10, 30, 21), _utc(2026, 11, 2, 22)),
    ],
)
def test_next_close_follows_new_york_not_utc(now: datetime, close_utc: datetime) -> None:
    assert _POLICY.next_close(now) == close_utc


@pytest.mark.parametrize("close", [_utc(2026, 3, 9, 21), _utc(2026, 11, 2, 22)])
def test_windows_before_the_close(close: datetime) -> None:
    opened = close - timedelta(hours=3)
    assert _POLICY.entries_allowed(close - timedelta(minutes=61))
    assert not _POLICY.entries_allowed(close - timedelta(minutes=60))
    assert not _POLICY.must_close(close - timedelta(minutes=16), opened)
    assert _POLICY.must_close(close - timedelta(minutes=15), opened)
    assert _POLICY.must_close(close - timedelta(seconds=1), opened)


def test_friday_is_flat_before_the_weekend() -> None:
    friday_close = _utc(2026, 3, 6, 22)
    opened = friday_close - timedelta(hours=1)
    assert _POLICY.must_close(friday_close - timedelta(minutes=10), opened)
    assert not _POLICY.entries_allowed(friday_close - timedelta(minutes=10))


def test_weekend_blocks_entries_and_sends_no_futile_close() -> None:
    opened = _utc(2026, 3, 6, 20)
    for now in (_utc(2026, 3, 6, 22), _utc(2026, 3, 7, 12), _utc(2026, 3, 8, 20, 59)):
        assert not _POLICY.entries_allowed(now)
        assert not _POLICY.must_close(now, opened)


def test_position_that_missed_the_close_is_still_closed_afterwards() -> None:
    # Friday's flat failed; the market reopens Sunday 17:00 EDT = 21:00Z.
    assert _POLICY.must_close(_utc(2026, 3, 8, 21), _utc(2026, 3, 6, 20))
    # Midweek equivalent: one second after 17:00.
    close = _utc(2026, 3, 10, 21)
    assert _POLICY.must_close(close + timedelta(seconds=1), close - timedelta(hours=1))


def test_position_opened_after_the_close_is_left_alone() -> None:
    close = _utc(2026, 3, 10, 21)
    opened = close + timedelta(minutes=5)
    assert not _POLICY.must_close(close + timedelta(minutes=10), opened)
    assert _POLICY.entries_allowed(opened)


@pytest.mark.parametrize(("lead", "cutoff"), [(0, 60), (-1, 60), (30, 15), (15, 1440)])
def test_invalid_windows_are_refused(lead: int, cutoff: int) -> None:
    with pytest.raises(ConfigError):
        SessionClosePolicy(
            flat_lead=timedelta(minutes=lead), entry_cutoff=timedelta(minutes=cutoff)
        )
