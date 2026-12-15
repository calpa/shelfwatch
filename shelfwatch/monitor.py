"""What the agent is doing and why, held in memory for `shelf run --monitor`.

The monitor never decides anything. It is fed by the trace's listener and keeps
the last events in the shape a person reads: the stage, one card per candidate
with the reason it is where it is, the latest tool calls, and what was blocked.
"""

from __future__ import annotations

import copy
import json
import os
import queue
import threading
from collections import Counter, deque
from typing import Any

from shelfwatch import events
from shelfwatch.trace import Event

RECENT = 50
_RESULT_FIELDS = (
    "status",
    "bytes",
    "content_type",
    "usd",
    "model",
    "path",
    "outcome",
    "status",
    "kind",
    "latency_s",
)


class Monitor:
    """Safe to read from the monitor's thread while the run writes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[queue.SimpleQueue[Event]] = []
        self._open_calls: dict[str, dict[str, Any]] = {}
        self.started_at: str | None = None
        self.mode: str | None = None
        #: The limits and counters as `run.started` gave them. They are not updated while the
        #: run goes on; what the run ended with is in `finished`, once there is one.
        self.limits: dict[str, Any] = {}
        self.stage = "starting"
        #: The whole `run.finished` event, counters included, once the run has ended.
        self.finished: dict[str, Any] | None = None
        self.report_due = False
        self.candidates: dict[str, dict[str, Any]] = {}
        self.calls: deque[dict[str, Any]] = deque(maxlen=RECENT)
        self.blocked: deque[dict[str, Any]] = deque(maxlen=RECENT)
        self.flags: deque[dict[str, Any]] = deque(maxlen=RECENT)
        self.counts: Counter[str] = Counter()

    def listen(self, event: Event) -> None:
        with self._lock:
            self._apply(event)
            for subscriber in self._subscribers:
                subscriber.put(event)

    def subscribe(self) -> queue.SimpleQueue[Event]:
        subscriber: queue.SimpleQueue[Event] = queue.SimpleQueue()
        with self._lock:
            self._subscribers.append(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: queue.SimpleQueue[Event]) -> None:
        with self._lock:
            if subscriber in self._subscribers:
                self._subscribers.remove(subscriber)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "started_at": self.started_at,
                "mode": self.mode,
                "limits": copy.deepcopy(self.limits),
                "stage": self.stage,
                "finished": copy.deepcopy(self.finished),
                "report_due": self.report_due,
                "candidates": list(self.candidates.values()),
                "calls": list(self.calls),
                "blocked": list(self.blocked),
                "flags": list(self.flags),
                "counts": dict(self.counts),
            }

    def _apply(self, event: Event) -> None:
        data = event.data
        kind = event.event
        self.counts["events"] += 1
        if kind == events.RUN_STARTED:
            self.started_at = event.ts
            self.mode = data.get("mode")
            self.limits = dict(data.get("budget", {}))
        elif kind == events.RUN_STAGE:
            self.stage = str(data.get("stage"))
        elif kind == events.RUN_FINISHED:
            self.finished = dict(data)
            for call in self._open_calls.values():
                if call["state"] == "running":
                    call["state"] = "cancelled"
            self._open_calls.clear()
        elif kind == events.CANDIDATE_STATE:
            entry_id = str(data.get("entry_id"))
            self.candidates[entry_id] = {
                **self.candidates.get(entry_id, {}),
                **data,
                "at": event.ts,
                "seq": event.seq,
            }
        elif kind in (events.TOOL_CALL, events.LLM_CALL):
            call = {
                "seq": event.seq,
                "at": event.ts,
                "call_id": data.get("call_id"),
                "tool": data.get("tool"),
                "target": data.get("target"),
                "state": "running",
            }
            if call["tool"] == "fetch.get":
                self.counts["fetches"] += 1
            self.calls.append(call)
            if kind == events.LLM_CALL:
                self.counts["llm_calls"] += 1
            if call["call_id"] is not None:
                self._open_calls[str(call["call_id"])] = call
        elif kind in (events.TOOL_RESULT, events.LLM_RESULT):
            if kind == events.LLM_RESULT:
                self.counts["usd"] += float(data.get("usd", 0))  # as the ledger has it
            call = self._open_calls.pop(str(data.get("call_id")), None)
            if call is not None:
                call["state"] = "done"
                call["result"] = {name: data[name] for name in _RESULT_FIELDS if name in data}
        elif kind in (events.TOOL_FAILED, events.LLM_FAILED):
            if kind == events.LLM_FAILED:
                self.counts["usd"] += float(data.get("usd", 0))  # a failed call was paid for
            call = self._open_calls.pop(str(data.get("call_id")), None)
            if call is not None:
                call["state"] = "failed"
                call["result"] = f"{data.get('rule')}: {data.get('detail')}"
            self.counts["failed"] += 1
        elif kind == events.TOOL_CANCELLED:
            if data.get("tool") == "llm.ask":
                self.counts["usd"] += float(data.get("usd", 0))  # it may have been paid for
            call = self._open_calls.pop(str(data.get("call_id")), None)
            if call is not None:
                call["state"] = "cancelled"
            self.counts["cancelled"] += 1
        elif kind == events.FETCH_REDIRECT:
            self.counts["redirects"] += 1
        elif kind in (events.POLICY_DENIED, events.BUDGET_DENIED):
            self.blocked.appendleft(
                {
                    "seq": event.seq,
                    "at": event.ts,
                    "kind": kind,
                    "rule": data.get("rule"),
                    "tool": data.get("tool"),
                    "target": data.get("target"),
                    "detail": data.get("detail"),
                }
            )
            self.counts["blocked"] += 1
        elif kind == events.BUDGET_REPORT:
            self.report_due = True
        elif kind == events.FLAG_RAISED:
            self.flags.appendleft(
                {
                    "seq": event.seq,
                    "at": event.ts,
                    "code": data.get("code"),
                    "severity": data.get("severity"),
                    "detail": data.get("detail"),
                    "entry_id": data.get("entry_id"),
                }
            )
            self.counts["flags"] += 1
        elif kind == events.FILE_WRITTEN:
            self.counts["files"] += 1


def event_line(event: Event) -> str:
    """Format one sanitized event without allowing terminal control characters."""

    data = event.data
    display: dict[str, Any] = {}
    fields = (
        "stage",
        "trigger",
        "entry_id",
        "state",
        "reason",
        "tool",
        "call_id",
        "target",
        "status",
        "rule",
        "detail",
        "path",
        "outcome",
        "status",
        "stop",
        "usd",
        "sha256",
        "kind",
        "latency_s",
        "source_failures",
        "candidates",
    )
    display.update((key, data[key]) for key in fields if key in data)
    if "budget" in data:
        budget = data["budget"]
        display["spend_usd"] = budget.get("run_usd")
        display["spend_limit_usd"] = budget.get("run_limit_usd")
    return f"{event.seq:03} {event.event} {json.dumps(display, ensure_ascii=True)}"


class MonitorOutput:
    """Best-effort stdout stream. The JSONL audit is persisted separately."""

    def __init__(self, fd: int = 1) -> None:
        self._fd = fd
        self._lines: queue.Queue[bytes] = queue.Queue(maxsize=128)
        self._closing = threading.Event()
        self._disconnected = threading.Event()
        self._writer = threading.Thread(target=self._drain, daemon=True)
        self._writer.start()

    def emit(self, event: Event) -> None:
        self.write(event_line(event))

    def write(self, line: str) -> None:
        if not self._disconnected.is_set():
            try:
                self._lines.put_nowait((line + "\n").encode("utf-8"))
            except queue.Full:
                pass  # The persisted audit is authoritative when a reader lags.

    def close(self) -> None:
        self._closing.set()
        self._writer.join(timeout=0.2)

    def _drain(self) -> None:
        while not (self._closing.is_set() and self._lines.empty()):
            try:
                line = self._lines.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                while line:
                    written = os.write(self._fd, line)
                    line = line[written:]
            except OSError:
                self._disconnected.set()
                return
