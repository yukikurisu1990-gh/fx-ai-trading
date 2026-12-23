"""Entry halt: a file that stops every real entry order until an operator clears it.

``ctl emergency-flat-all`` engages it before closing anything and
``ctl resume-from-safe-stop`` releases it.  Runners that send real orders
check it right before each entry; exits never do.

The file's existence is the signal, so a half-written file still halts, and
a file that cannot be read halts too.  A runner sees the halt only when it
runs from the same checkout as ctl.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

FILE_NAME = "entry_halt.json"


def engage(path: Path, *, reason: str, occurred_at: datetime) -> None:
    """Halt entries; raises OSError when the file cannot be written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump({"reason": reason, "occurred_at": occurred_at.isoformat()}, handle)
        handle.flush()
        os.fsync(handle.fileno())


def release(path: Path) -> bool:
    """Allow entries again; returns whether a halt was in place."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def active(path: Path) -> str | None:
    """Why entries are halted, or None when they are not."""
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"halt file unreadable: {exc}"
    return content.strip() or "no reason recorded"


__all__ = ["FILE_NAME", "active", "engage", "release"]
