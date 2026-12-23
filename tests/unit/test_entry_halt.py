"""Unit tests: the operator's entry halt (``ops/entry_halt.py``)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from fx_ai_trading.ops import entry_halt

_AT = datetime(2026, 6, 10, 15, 0, tzinfo=UTC)


def test_engage_and_release(tmp_path: Path) -> None:
    path = tmp_path / "logs" / entry_halt.FILE_NAME  # the directory does not exist yet
    assert entry_halt.active(path) is None
    entry_halt.engage(path, reason="flat", occurred_at=_AT)
    entry_halt.engage(path, reason="flat again", occurred_at=_AT)
    assert "flat again" in (entry_halt.active(path) or "")
    assert entry_halt.release(path) is True
    assert entry_halt.active(path) is None
    assert entry_halt.release(path) is False


@pytest.mark.parametrize("content", [b"", b"{", b"\xff\xfe"])
def test_a_damaged_file_still_halts(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / entry_halt.FILE_NAME
    path.write_bytes(content)
    assert entry_halt.active(path)


def test_an_unreadable_file_halts(tmp_path: Path) -> None:
    path = tmp_path / entry_halt.FILE_NAME
    path.mkdir()
    assert "unreadable" in (entry_halt.active(path) or "")
    with pytest.raises(OSError):
        entry_halt.release(path)
