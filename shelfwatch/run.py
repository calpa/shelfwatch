"""One run of the agent: the object every stage and tool talks to.

A run owns its trace, monitor, kill switch, budget and policy. Tools ask it
before they act, so the same limits apply everywhere and every event lands in
the same trace.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

from shelfwatch import __version__, clock, events
from shelfwatch.budget import Budget, BudgetExhausted, Reservation
from shelfwatch.config import LLMSettings, Settings, safe_url
from shelfwatch.control import Control, Stopped
from shelfwatch.logs import ScrubbedLogs, origin_only_httpx_logs
from shelfwatch.model import describe
from shelfwatch.monitor import Monitor
from shelfwatch.policy import Decision, Policy, PolicyDenied, ResolutionError, resolve
from shelfwatch.session import SessionRecorder
from shelfwatch.trace import Event, Trace


def _llm_settings(llm: LLMSettings) -> dict[str, Any]:
    """What a replay must know of the model's settings to name a triage record as the run
    did. The key is not among them, and nothing else that is not a setting."""
    return {
        "backend": llm.backend,
        "model": llm.model,
        "base_url": llm.base_url,
        "extra_body": llm.extra_body,
    }


LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
Resolver = Callable[[str], Awaitable[tuple[str, ...]]]


def new_run_id(now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now(dt.UTC)
    return f"{now:%Y%m%dT%H%M%S}Z-{secrets.token_hex(3)}"


class Run:
    """Use it as `async with Run(settings) as run:`. On exit the trace gets its last line."""

    def __init__(
        self,
        settings: Settings,
        *,
        trace_dir: Path | None = None,
        allowed_hosts: Iterable[str] | None = None,
        run_id: str | None = None,
        max_redirects: int = 3,
        allow_loopback: bool | None = None,
        resolver: Resolver = resolve,
        on_event: Callable[[Event], None] | None = None,
    ) -> None:
        self.settings = settings
        self.id = run_id or new_run_id()
        self.known = settings.secrets
        self.monitor = Monitor()
        directory = trace_dir if trace_dir is not None else settings.trace_dir

        def listen(event: Event) -> None:
            self.monitor.listen(event)
            if on_event is not None:
                on_event(event)

        self.trace = Trace(
            directory / f"{self.id}.jsonl", self.id, known=self.known, listener=listen
        )
        self.control = Control(settings.state_dir)
        self.budget = Budget(
            settings.budgets, settings.state_dir / "spend.json", on_report_due=self._report_due
        )
        if allowed_hosts is None:
            allowed_hosts = LOOPBACK_HOSTS if settings.mode == "mock" else ()
        self.policy = Policy(
            frozenset(allowed_hosts),
            allow_loopback=(settings.mode == "mock" if allow_loopback is None else allow_loopback),
            max_redirects=max_redirects,
        )
        self._resolver = resolver
        self._watchdog: asyncio.Task[None] | None = None
        #: How the cycle ended, in one of `watch.STATUSES`; the pipeline sets it, the last
        #: trace record carries it, and a failure or a stop overrides it here.
        self.completion: str | None = None
        #: What the run was shown and answered, when `RECORD_SESSION` asked for it.
        self.session: SessionRecorder | None = (
            SessionRecorder(self.settings.state_dir / "sessions" / self.id, self.known)
            if self.settings.record_session
            else None
        )
        self._logs = ScrubbedLogs(self.known)
        origin_only_httpx_logs()
        self._started = 0.0

    async def __aenter__(self) -> Run:
        self._started = time.monotonic()
        # Every date and stamp a run writes into its files is the instant it began, so a
        # replay standing at that instant writes the same files. The trace's own times,
        # and the ledger's day, are real: they say when each thing happened.
        self._stand = clock.frozen(clock.utc())
        self._stand.__enter__()
        self._logs.__enter__()
        self.control.set_deadline(self.settings.budgets.seconds)
        self.control.start()
        self._watchdog = asyncio.create_task(self.control.watchdog())
        # The model is described at the start of every trace, and a mock run says so.
        self.trace.append(
            "system",
            events.RUN_STARTED,
            version=__version__,
            mode=self.settings.mode,
            library_root=str(self.settings.library_root),
            model=describe(self.settings),
            egress={
                "allowed_hosts": sorted(self.policy.allowed_hosts),
                "loopback": self.policy.allow_loopback,
                "max_redirects": self.policy.max_redirects,
            },
            budget=self.budget.snapshot(),
        )
        # A hold charged while the ledger was first read may have taken the total across
        # the report line: said now, with the run on record, and not before it.
        if self.budget.take_expired_report():
            self._report_due(self.budget.total_usd)
        return self

    def _status(self, outcome: str) -> str | None:
        """The completion word for the last trace record: a failure or a stop is what happened;
        otherwise what the pipeline recorded, and nothing for a run that was not a cycle."""
        if outcome == "failed":
            return "failed"
        if outcome == "stopped":
            return "cancelled"
        return self.completion

    async def __aexit__(self, exc_type: object, exc: BaseException | None, _: object) -> bool:
        outcome = "completed"
        if exc_type is not None:
            if issubclass(exc_type, BudgetExhausted) and isinstance(exc, BudgetExhausted):
                self.control.stop(f"budget {exc.rule}", "system")
            if not issubclass(exc_type, (Stopped, BudgetExhausted)):
                outcome = "failed"
        if outcome != "failed" and self.control.stopped:
            outcome = "stopped"
        if self._watchdog is not None:
            self._watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watchdog
        self.trace.append(
            "system",
            events.RUN_FINISHED,
            outcome=outcome,
            **({} if (status := self._status(outcome)) is None else {"status": status}),
            error=None if exc is None else f"{type(exc).__name__}: {exc}",
            stop=self.control.snapshot(),
            elapsed_s=round(time.monotonic() - self._started, 3),
            budget=self.budget.snapshot(),
            counts=dict(self.monitor.counts),
        )
        self.control.close()
        self.trace.close()
        if self.session is not None:
            self.session.close(
                started_at=str(self.monitor.started_at),
                mode=self.settings.mode,
                model=self._model_name(),
                limits=self.budget.snapshot(),
                trace=self.trace.path,
                profile=self.settings.profile_path,
                llm=None if self.settings.llm is None else _llm_settings(self.settings.llm),
            )
        self._logs.__exit__(None, None, None)
        self._stand.__exit__(None, None, None)
        return False

    def _model_name(self) -> str:
        return self.settings.llm.model if self.settings.llm is not None else "mock"

    def stage(self, stage: str) -> None:
        self.trace.append("agent", events.RUN_STAGE, stage=stage)

    def candidate(self, entry_id: str, state: str, **info: Any) -> None:
        self.trace.append("agent", events.CANDIDATE_STATE, entry_id=entry_id, state=state, **info)

    def flag(self, code: str, severity: str, detail: str, **info: Any) -> None:
        self.trace.append(
            "policy", events.FLAG_RAISED, code=code, severity=severity, detail=detail, **info
        )

    def stop(self, reason: str, actor: str = "human") -> None:
        self.trace.append(actor, events.RUN_STOP_REQUESTED, reason=reason)
        self.control.stop(reason, actor)

    def reserve_fetch(self) -> None:
        try:
            self.budget.reserve_fetch()
        except BudgetExhausted as exc:
            self._exhausted(exc)

    def reserve_llm(self, tokens_in: int, tokens_out: int) -> Reservation:
        llm = self.settings.llm
        try:
            return self.budget.reserve_llm(
                tokens_in,
                tokens_out,
                llm.price_in_per_mtok if llm else 0.0,
                llm.price_out_per_mtok if llm else 0.0,
            )
        except BudgetExhausted as exc:
            self._exhausted(exc)

    def charge_llm(self, reservation: Reservation, tokens_in: int, tokens_out: int) -> float:
        """Charge what a model call really used, and let go of what it reserved.

        A ledger that cannot take the charge ends the run, as a limit would.
        """
        llm = self.settings.llm
        try:
            return self.budget.commit_llm(
                reservation,
                tokens_in,
                tokens_out,
                llm.price_in_per_mtok if llm else 0.0,
                llm.price_out_per_mtok if llm else 0.0,
            )
        except BudgetExhausted as exc:
            self._exhausted(exc)

    def release_llm(self, reservation: Reservation) -> None:
        """Give back a reservation: the call that asked for it did not happen."""
        self.budget.release(reservation)

    def over_budget(self) -> None:
        """End the run when a call that was paid for took the spend over a limit. Nothing
        inside a call can be stopped; the limit holds from the moment the call is over."""
        over = self.budget.over_limit()
        if over is not None:
            self._exhausted(over)

    async def guard_url(self, url: str, shown: str | None = None) -> tuple[str, ...]:
        """Ask the policy about `url`, in two steps: the host first, then the addresses.

        A host that is not allowed is refused before anything is asked of DNS, so
        a redirect to a host nobody approved leaves no lookup behind. The lookup
        itself runs under the stop flag.

        Returns the addresses a real connection may use: every one the host
        resolved to when the policy looked, and no other. The fetcher connects to
        these alone, so a host that answers with a public address and then with a
        private one is never reached.

        `shown` is how the trace names `url` when it is refused; None names it as a
        page's address. The policy judges the address as it is, whatever is shown.
        """
        decision = self.policy.check_url(url)
        if not decision.allowed:
            self._deny(url, decision, shown)
        ips = await self.control.call(self._resolver(url))
        if not ips:
            raise ResolutionError(f"{urlsplit(url).hostname or url} resolved to no address")
        decision = self.policy.check_url(url, ips)
        if not decision.allowed:
            self._deny(url, decision, shown)
        return tuple(ips)

    def _deny(self, url: str, decision: Decision, shown: str | None = None) -> NoReturn:
        self.trace.append(
            "policy",
            events.POLICY_DENIED,
            tool="fetch.get",
            target=safe_url(url) if shown is None else shown,
            rule=decision.rule,
            detail=decision.detail,
        )
        raise PolicyDenied(decision)

    def _report_due(self, total_usd: float) -> None:
        self.trace.append(
            "policy",
            events.BUDGET_REPORT,
            total_usd=round(total_usd, 6),
            report_at_usd=self.settings.budgets.report_at_usd,
        )

    def _exhausted(self, exc: BudgetExhausted) -> NoReturn:
        self.trace.append(
            "policy",
            events.BUDGET_DENIED,
            rule=exc.rule,
            detail=exc.detail,
            budget=self.budget.snapshot(),
        )
        self.control.stop(f"budget {exc.rule}", "system")
        raise Stopped(self.control.reason) from exc
