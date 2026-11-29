"""The audit trail: one append-only, hash-chained JSONL file per run.

Each line is one event. Its `hash` covers every field of the event, including the
previous event's hash, so a line cannot be changed, removed or inserted without
breaking the chain; `verify` recomputes it. Secrets are masked and long strings
are cut before a line is written.

A trace is whole when its last line is `run.finished`: a run writes that line
when it ends, so a file that stops earlier was cut, or its run is still going.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shelfwatch import events
from shelfwatch.redact import clip, redact

GENESIS = "sha256:" + "0" * 64
MAX_FIELD_CHARS = 2000


def utc_now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical(obj: Any) -> str:
    """One JSON encoding for a structure, so the same event always hashes the same."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def hash_of(body: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Event:
    seq: int
    ts: str
    run_id: str
    actor: str
    event: str
    data: dict[str, Any]
    prev_hash: str
    hash: str

    def body(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "run_id": self.run_id,
            "actor": self.actor,
            "event": self.event,
            "data": self.data,
            "prev_hash": self.prev_hash,
        }

    def to_json(self) -> str:
        return canonical({**self.body(), "hash": self.hash})


@dataclass(frozen=True)
class Verification:
    events: int
    problems: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


def verify(path: Path, *, allow_open: bool = False) -> Verification:
    """Recompute the chain of a trace file and name every line that does not hold.

    A trace that does not end with `run.finished` was cut, or its run is still
    going. That is a problem, unless `allow_open` says the run is still going.
    """
    problems: list[str] = []
    previous = GENESIS
    events_seen = 0
    last_event: str | None = None
    for number, line in enumerate(_lines(path), 1):
        try:
            record = json.loads(line)
            stored = record.pop("hash")
            expected = hash_of(record)
        except (json.JSONDecodeError, AttributeError, KeyError, TypeError) as exc:
            problems.append(f"line {number}: not a trace event ({type(exc).__name__})")
            break
        if record.get("seq") != number:
            problems.append(f"line {number}: seq is {record.get('seq')}")
        if record.get("prev_hash") != previous:
            problems.append(f"line {number}: does not chain onto the line before")
        if stored != expected:
            problems.append(f"line {number}: hash does not match its content")
        previous = stored
        events_seen += 1
        last_event = record.get("event")
    if last_event != events.RUN_FINISHED and not allow_open:
        state = (
            "is empty"
            if events_seen == 0
            else f"ends with {last_event!r}, not {events.RUN_FINISHED!r}"
        )
        problems.append(f"the trace {state}: it was cut, or the run is still going")
    return Verification(events_seen, tuple(problems))


class Trace:
    """Writes one run's events to `<trace_dir>/<run_id>.jsonl`, appending only."""

    def __init__(
        self,
        path: Path,
        run_id: str,
        *,
        known: Sequence[str] = (),
        listener: Callable[[Event], None] | None = None,
        now: Callable[[], str] = utc_now,
    ) -> None:
        self.path = path
        self.run_id = run_id
        self.events = 0
        self._known = tuple(known)
        self._listener = listener
        self._now = now
        self._seq = 0
        self._previous = GENESIS
        path.parent.mkdir(parents=True, exist_ok=True)
        last = _last_event(path)
        if last is not None:
            self._seq, self._previous = last
        self._file = path.open("a", encoding="utf-8", newline="\n")

    def append(self, actor: str, event: str, **data: Any) -> Event:
        self._seq += 1
        body: dict[str, Any] = {
            "seq": self._seq,
            "ts": self._now(),
            "run_id": self.run_id,
            "actor": actor,
            "event": event,
            "data": clip(redact(data, self._known), MAX_FIELD_CHARS),
            "prev_hash": self._previous,
        }
        record = Event(**body, hash=hash_of(body))
        self._file.write(record.to_json() + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())
        self._previous = record.hash
        self.events += 1
        if self._listener is not None:
            self._listener(record)
        return record

    def close(self) -> None:
        self._file.close()


def _lines(path: Path) -> Iterator[str]:
    """The newline-delimited records of a trace file.

    Only `\\n` ends a record. U+2028, U+2029 and U+0085 are text inside a JSON
    string, and `str.splitlines` would cut them apart.
    """
    with path.open(encoding="utf-8", newline="") as stream:
        lines = stream.read().split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return iter(lines)


def _last_event(path: Path) -> tuple[int, str] | None:
    """Seq and hash of the last well-formed line, so a file opened again continues its chain."""
    if not path.is_file():
        return None
    last: tuple[int, str] | None = None
    for line in _lines(path):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            last = (int(record["seq"]), str(record["hash"]))
        except (ValueError, KeyError, TypeError):
            last = None
    return last
