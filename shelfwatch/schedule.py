"""`shelf schedule` and `shelf status`: the optional scheduler, and what the last cycles did.

The scheduler is small and decides nothing. It reads the profile's `[schedule]` table,
waits until the next time named there, and starts the cycle that time is for, a full
cycle for `watch` and the brief alone for `brief`, exactly as `shelf run` and `shelf
brief` would. The kill switch and the spend ledger are the same ones, in the same state
folder, so a stop flag ends the scheduler and the day's cap holds across its cycles.

A run owns a monitor that keeps what the run did in the shape a person reads. After each
run the command keeps that monitor's snapshot, with the summary lines it printed, under
the state folder; `shelf status` reads those files and nothing else.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from shelfwatch.control import STOP_FILE, _stop_reason
from shelfwatch.redact import redact

#: How many cycles are kept for `shelf status`; the oldest beyond that are removed.
KEEP = 30

_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))
#: The farthest a five-field expression can make us look: February 29th comes back.
_DAYS_AHEAD = 366 * 5


class ScheduleError(ValueError):
    """The expression is not five cron fields with values in range."""


class _Times(NamedTuple):
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    #: Monday is 0 and Sunday is 6, as `date.weekday()` counts, whatever the expression used.
    weekdays: frozenset[int]
    #: Whether the day of the month and the day of the week were written with a star, a star
    #: with a step included. That, not whether the set happens to hold every value, is what
    #: cron goes by: "1-31" is a restricted day of the month, and "*/2" a restricted one too.
    every_day_written: bool
    every_weekday_written: bool


def next_due(expression: str, now: dt.datetime) -> dt.datetime:
    """The first moment after `now` that the five-field cron expression names, in `now`'s
    zone. Accepted in each field: `*`, a number, `a-b`, `*/n`, `a-b/n` and lists of those.
    Sunday is 0 or 7. As in cron: when neither the day of the month nor the day of the week
    was written with a star, a day matches on either; when one or both were, a star with a
    step included, it must match both, which a plain star makes harmless."""
    times = _parse(expression)
    day = now.date()
    for _ in range(_DAYS_AHEAD):
        if _is_the_day(day, times):
            for hour in sorted(times.hours):
                for minute in sorted(times.minutes):
                    when = dt.datetime.combine(day, dt.time(hour, minute), tzinfo=now.tzinfo)
                    if when > now:
                        return when
        day += dt.timedelta(days=1)
    raise ScheduleError(f"{expression} names no time in the next five years")


def _is_the_day(day: dt.date, times: _Times) -> bool:
    if day.month not in times.months:
        return False
    on_month_day = day.day in times.days
    on_weekday = day.weekday() in times.weekdays
    # As cron reads it (cronie's entry.c and cron.c): a day field written with a star
    # sets a flag, star with a step included, and when either flag is set the day must
    # match both sets; when neither is, either. A plain star holds every value, so both
    # readings agree on it; "*/2" holds every other day, and there the two differ.
    if times.every_day_written or times.every_weekday_written:
        return on_month_day and on_weekday
    return on_month_day or on_weekday


def _parse(expression: str) -> _Times:
    parts = expression.split()
    if len(parts) != len(_FIELDS):
        raise ScheduleError(f"{expression!r} must be a cron expression with five fields")
    minutes, hours, days, months, weekdays = (
        _values(part, low, high, name)
        for part, (name, low, high) in zip(parts, _FIELDS, strict=True)
    )
    # cron writes Sunday as 0 or as 7; the calendar's Sunday is weekday 6.
    weekdays = frozenset((day - 1) % 7 for day in weekdays)
    return _Times(
        minutes,
        hours,
        days,
        months,
        weekdays,
        parts[2].startswith("*"),
        parts[4].startswith("*"),
    )


def _values(part: str, low: int, high: int, name: str) -> frozenset[int]:
    """One field: `*`, a number, `a-b`, any of those over a step, and lists of those."""
    values: set[int] = set()
    for piece in part.split(","):
        span, _, step = piece.partition("/")
        if step and (not step.isdigit() or int(step) < 1):
            raise ScheduleError(f"{name} step {step!r} is not a whole number above zero")
        first, last = _span(span, low, high, name)
        values.update(range(first, last + 1, int(step) if step else 1))
    return frozenset(values)


def _span(text: str, low: int, high: int, name: str) -> tuple[int, int]:
    """`*`, a number or `a-b`, as the first and last value of a run."""
    if text == "*":
        return low, high
    if text.isdigit() and low <= int(text) <= high:
        return int(text), int(text)
    start, _, end = text.partition("-")
    if start.isdigit() and end.isdigit() and low <= int(start) <= int(end) <= high:
        return int(start), int(end)
    raise ScheduleError(f"{name} {text!r} is out of range {low} to {high}")


def stop_reason(state_dir: Path) -> str | None:
    """Why runs may not start, as `shelf stop` wrote it; None when they may."""
    path = state_dir / STOP_FILE
    return _stop_reason(path) if path.exists() else None


def serve(
    *,
    plan: Callable[[], list[tuple[dt.datetime, str]] | None],
    wait: Callable[[dt.datetime], bool],
    start: Callable[[str], bool],
    stopped: Callable[[], str | None],
    say: Callable[[str], None],
) -> bool:
    """The scheduler's whole loop. `plan` says everything that is due at the next minute, in
    the order it is to be started, or that nothing is scheduled; `wait` sleeps until then and
    returns False if the stop flag ended the wait; `start` runs what is due and says whether
    another cycle may follow; `stopped` gives the stop flag's reason. Returns whether a cycle
    ended the loop. Each is a parameter, so a test runs the loop on a clock of its own."""
    while True:
        if (reason := stopped()) is not None:
            say(f"stop flag is set ({reason}); the scheduler ends without starting a cycle")
            return False
        minutes = plan()
        if not minutes:
            say("the profile schedules nothing; the scheduler ends")
            return False
        when = minutes[0][0]
        names = ", ".join(name for _, name in minutes)
        say(f"next {names} at {when:%Y-%m-%d %H:%M}")
        if not wait(when):
            reason = stopped()
            say(
                f"stop flag is set ({reason}); the scheduler ends without starting a cycle"
                if reason
                else "the wait was ended; the scheduler ends without starting a cycle"
            )
            return False
        if (reason := stopped()) is not None:
            say(f"stop flag is set ({reason}); the scheduler ends without starting a cycle")
            return False
        for _, name in minutes:
            say(f"starting {name}")
            if not start(name):
                say(f"the {name} cycle ended the scheduler")
                return True


NOTES = 20


def note(state_dir: Path, what: Mapping[str, Any]) -> None:
    """Keep one line of the scheduler's own, newest last, the oldest beyond `NOTES` dropped."""
    path = state_dir / "scheduler.jsonl"
    kept = notes(state_dir)[-NOTES:]
    kept.append(dict(what))
    scratch = path.with_name(f"{path.name}.tmp")
    scratch.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in kept), encoding="utf-8"
    )
    os.replace(scratch, path)


def notes(state_dir: Path) -> list[dict[str, Any]]:
    path = state_dir / "scheduler.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def keep_cycle(state_dir: Path, cycle: Mapping[str, Any], secrets: tuple[str, ...]) -> Path:
    """Write one finished cycle where `shelf status` reads it, secrets masked as in a
    summary line, and drop the oldest beyond `KEEP`. Newest first by file name."""
    folder = state_dir / "cycles"
    folder.mkdir(parents=True, exist_ok=True)
    kept_at = dt.datetime.now(dt.UTC)
    path = folder / f"{kept_at:%Y%m%dT%H%M%S%fZ}-{cycle['run_id']}.json"
    text = json.dumps(redact(cycle, secrets), ensure_ascii=False, indent=1, sort_keys=True)
    scratch = path.with_name(f"{path.name}.tmp")
    scratch.write_text(text + "\n", encoding="utf-8")
    os.replace(scratch, path)
    for old in sorted(folder.glob("*.json"))[:-KEEP]:
        old.unlink()
    return path


def cycles(state_dir: Path) -> list[dict[str, Any]]:
    """The kept cycles, newest first; a file that is not one is skipped, not fatal."""
    kept = []
    for path in sorted((state_dir / "cycles").glob("*.json"), reverse=True):
        try:
            kept.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return kept


def cycle_lines(cycle: Mapping[str, Any]) -> list[str]:
    """What one kept cycle did and why: its status and summary, what waits for the owner,
    what it spent, its flags and what was blocked, all as the monitor kept them."""
    monitor = cycle.get("monitor", {})
    finished = monitor.get("finished") or {}
    budget = finished.get("budget") or {}
    waiting = [c for c in monitor.get("candidates", []) if c.get("state") == "review"]
    head = f"{cycle.get('kept_at', '?')}  {cycle.get('command', '?'):<5}  run {cycle.get('run_id')}"
    lines = [
        head,
        f"    status      {finished.get('status') or finished.get('outcome') or 'unknown'}",
    ]
    lines += [f"    {line}" for line in cycle.get("summary", []) if not line.startswith("mode ")]
    names = ", ".join(str(c.get("entry_id")) for c in waiting[:5])
    lines.append(f"    waiting     {len(waiting)} for the owner" + (f": {names}" if names else ""))
    if budget:
        lines.append("    spend       " + _spend(budget))
    for flag in monitor.get("flags", []):
        lines.append(
            f"    flag        {flag.get('code')} ({flag.get('severity')}): {flag.get('detail')}"
        )
    for blocked in monitor.get("blocked", []):
        where = blocked.get("tool") or blocked.get("target")
        lines.append(f"    blocked     {blocked.get('rule')} on {where}: {blocked.get('detail')}")
    return lines


def _spend(budget: Mapping[str, Any]) -> str:
    def part(name: str) -> str:
        limit = budget.get(f"{name}_limit_usd") or 0
        return f"${budget.get(f'{name}_usd', 0):.4f} of ${limit:.2f}"

    return f"run {part('run')}; today {part('day')}; in total {part('total')}"
