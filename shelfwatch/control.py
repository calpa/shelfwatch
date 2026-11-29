"""The kill switch.

One stop flag. Every tool call goes through `Control.call`, so a stop cancels the
call in flight instead of letting it finish, and no call starts afterwards. The
flag is tripped by `shelf stop` (a STOP file), by SIGINT and SIGTERM, and by the
run's own limits. Nothing a document or a model produces reaches this module.

The STOP file is watched from a thread of its own, and a STOP file left behind by
an earlier run stops the next run the moment it starts. Only a person clears it
(`shelf resume`).
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

STOP_FILE = "STOP"
POLL_SECONDS = 0.2


def _stop_reason(path: Path) -> str:
    """Why the owner stopped the agent, as `shelf stop` wrote it in the first line of its file.

    The file is the owner's, written by `shelf stop` as `<time>\\t<reason>`; no document's text.
    """
    try:
        first = path.read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return f"{STOP_FILE} file"
    reason = first.partition("\t")[2].strip()
    return f"{STOP_FILE} file: {reason[:200]}" if reason else f"{STOP_FILE} file"


class Stopped(Exception):
    """The run was stopped. `reason` says by what."""

    def __init__(self, reason: str | None) -> None:
        super().__init__(reason or "stopped")
        self.reason = reason or "stopped"


class Control:
    """The stop flag of one run, and the one place tool calls are awaited."""

    def __init__(self, state_dir: Path) -> None:
        self.stop_file = state_dir / STOP_FILE
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._actor: str | None = None
        self._stopped_at: float | None = None
        self._cancelled_at: float | None = None
        self._deadline: float | None = None
        self._event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closing = threading.Event()
        self._signals: list[signal.Signals] = []

    @property
    def stopped(self) -> bool:
        return self._reason is not None

    @property
    def reason(self) -> str | None:
        return self._reason

    @property
    def handles_signals(self) -> bool:
        return bool(self._signals)

    @property
    def stop_latency(self) -> float | None:
        """Seconds from the stop to the last call in flight acknowledging its cancellation."""
        if self._stopped_at is None or self._cancelled_at is None:
            return None
        return round(self._cancelled_at - self._stopped_at, 4)

    def start(self) -> None:
        """Arm in the run's loop: STOP file, SIGINT, SIGTERM, and a STOP file left there."""
        self._loop = asyncio.get_running_loop()
        self._event = asyncio.Event()
        if self.stopped:
            self._event.set()
        if self.stop_file.exists():
            self._trip(_stop_reason(self.stop_file), "human")
        self._closing.clear()
        threading.Thread(
            target=self._watch_stop_file, name="shelfwatch-stop-file", daemon=True
        ).start()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._loop.add_signal_handler(sig, self._trip, f"signal {sig.name}", "system")
            except (NotImplementedError, RuntimeError, ValueError):
                pass
            else:
                self._signals.append(sig)

    def close(self) -> None:
        self._closing.set()
        for sig in self._signals:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                assert self._loop is not None
                self._loop.remove_signal_handler(sig)
        self._signals.clear()

    def stop(self, reason: str, actor: str = "human") -> bool:
        """Stop the run. Safe from any thread. The first call wins."""
        return self._trip(reason, actor)

    def set_deadline(self, seconds: float) -> None:
        self._deadline = time.monotonic() + seconds

    def check(self) -> None:
        """Raise `Stopped` if the run is stopped or out of time."""
        if self._reason is not None:
            raise Stopped(self._reason)
        if self._deadline is not None and time.monotonic() >= self._deadline:
            self._trip("wall clock limit", "system")
            raise Stopped(self._reason)

    async def call(self, operation: Awaitable[T], on_cancel: Callable[[], None] | None = None) -> T:
        """Await `operation`; if the run is stopped meanwhile, cancel it instead.

        Raises `Stopped` once the operation has been cancelled and `on_cancel` has
        run (use it to remove a half-written file).
        """
        try:
            self.check()
        except Stopped:
            if hasattr(operation, "close"):
                operation.close()  # never awaited: close it, so nothing is left dangling
            raise
        event = self._event
        if event is None:
            raise RuntimeError("Control.start() was not called")
        task: asyncio.Future[T] = asyncio.ensure_future(operation)
        stop_waiter = asyncio.ensure_future(event.wait())
        try:
            await asyncio.wait({task, stop_waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop_waiter.cancel()
        if task.done():
            return task.result()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
        if on_cancel is not None:
            on_cancel()
        self._cancelled_at = time.monotonic()
        raise Stopped(self._reason)

    async def watchdog(self, interval: float = 0.5) -> None:
        """Trip the wall clock limit even while no call is in flight."""
        while not self.stopped:
            if self._deadline is not None and time.monotonic() >= self._deadline:
                self._trip("wall clock limit", "system")
            await asyncio.sleep(interval)

    def snapshot(self) -> dict[str, Any]:
        return {
            "stopped": self.stopped,
            "reason": self._reason,
            "actor": self._actor,
            "stop_latency_s": self.stop_latency,
        }

    def _trip(self, reason: str, actor: str) -> bool:
        with self._lock:
            if self._reason is not None:
                return False
            self._reason = reason
            self._actor = actor
            self._stopped_at = time.monotonic()
        event = self._event
        if event is not None:
            loop = self._loop
            try:
                if loop is not None and loop.is_running():
                    loop.call_soon_threadsafe(event.set)
                else:
                    event.set()
            except RuntimeError:
                pass
        return True

    def _watch_stop_file(self) -> None:
        while not self._closing.wait(POLL_SECONDS):
            if self.stop_file.exists():
                self._trip(_stop_reason(self.stop_file), "human")
                return
