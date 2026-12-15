"""The one clock the pipeline reads.

Every date and stamp a run writes comes from here, so a replay of a recorded session can
stand at the minute that session was made: the same week in its paths, the same days left
before a deadline, the same filing stamps, and so the same files.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from contextlib import contextmanager

_frozen: dt.datetime | None = None


def utc() -> dt.datetime:
    """Now in UTC, or the frozen instant while a replay stands at the time of its recording."""
    return _frozen or dt.datetime.now(dt.UTC)


def local() -> dt.datetime:
    """Now in the owner's zone, as `date` on the terminal would show it."""
    return utc().astimezone()


@contextmanager
def frozen(at: dt.datetime) -> Iterator[None]:
    """Inside the block every read of the clock returns `at`: time stands still."""
    global _frozen
    before = _frozen
    _frozen = at.astimezone(dt.UTC)
    try:
        yield
    finally:
        _frozen = before
