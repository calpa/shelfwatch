"""Run a recorded session again and say what differs.

The replay asks nothing of a model and nothing of the network: the sources are the bytes
the run fetched, the answers are the ones it was given, in the order it was given them, and
the clock stands at the minute the run started. What comes out is compared with the
recorded trace on the decisions a judge can see: every candidate's states and reasons,
every file written with its digest, every deadline filed, and how the run ended.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

from shelfwatch import clock
from shelfwatch.budget import BudgetExhausted, Budgets
from shelfwatch.config import LLMSettings, Settings
from shelfwatch.control import Stopped
from shelfwatch.fetch import Fetcher
from shelfwatch.ingest import read_paths
from shelfwatch.library import LibraryWriter
from shelfwatch.mocknet import no_lookup
from shelfwatch.model import ModelUnavailable, user_message
from shelfwatch.profile import Profile
from shelfwatch.redact import redact
from shelfwatch.run import Run
from shelfwatch.session import Session
from shelfwatch.watch import Pipeline


class RecordedModel:
    """Answers what the session recorded for exactly that question, or fails as it failed."""

    def __init__(self, session: Session) -> None:
        self.name = f"replay of {session.meta['model']}"
        self._session = session
        self.unanswered: list[str] = []

    async def ask(
        self,
        run: Run,
        kind: str,
        system: str,
        payload: dict[str, Any],
        max_tokens: int,
        correction: str | None = None,
    ) -> str:
        user = user_message(kind, redact(payload, run.known), redact(correction, run.known))
        record = self._session.take(kind, system, user)
        if record is None:
            self.unanswered.append(kind)
            raise ModelUnavailable(
                "replay_mismatch", f"{kind}: no recorded answer for this question"
            )
        if "failed" in record:
            raise ModelUnavailable(
                record["failed"], str(record.get("detail") or f"{kind}: the recorded answer failed")
            )
        return str(record["answer"])

    async def aclose(self) -> None:
        pass


class RecordedNet(httpx.AsyncBaseTransport):
    """Serves the bytes the run fetched for a URL; a URL it never fetched does not connect."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self.missing: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        record = self._session.source_for(url)
        if record is None:
            self.missing.append(url)
            raise httpx.ConnectError(f"not in the session: {url}", request=request)
        body = (self._session.folder / "sources" / record["sha256"]).read_bytes()
        return httpx.Response(
            int(record["status"]),
            content=body,
            headers={"content-type": str(record["content_type"])},
        )


def _as_recorded(session: Session, settings: Settings) -> Settings:
    """The settings a replay runs under. A live recording is replayed as a live run: what a
    run does only when a model is paid for, such as keeping a triage's record, is part of
    what was recorded. The limits are the ones the run started with, so a run a limit
    stopped stops its replay at the same step. A replay never records a session of its own,
    whatever the environment says: it must not write into the recording it replays."""
    settings = replace(settings, record_session=False, budgets=_budgets(session, settings.budgets))
    if session.meta.get("mode") != "live":
        return settings
    llm = {**(session.meta.get("llm") or {}), "model": str(session.meta["model"])}
    return replace(settings, mode="live", llm=LLMSettings(**llm))


def _budgets(session: Session, budgets: Budgets) -> Budgets:
    """The limits the run started with, where the session kept them."""
    limits = session.meta.get("limits") or {}
    kept = {
        "run_usd": limits.get("run_limit_usd"),
        "daily_usd": limits.get("day_limit_usd"),
        "total_usd": limits.get("total_limit_usd"),
        "report_at_usd": limits.get("report_at_usd"),
        "llm_calls": limits.get("llm_call_limit"),
        "fetches": limits.get("fetch_limit"),
    }
    return replace(budgets, **{name: value for name, value in kept.items() if value is not None})


def _aside(session: Session) -> str:
    """What the recording does not hold, if anything: the owner's extra request body, which
    is hashed into a triage record's name and so into the entry that cites it. Said only
    when the recorded trace wrote such a file; a trace without them compares whole."""
    if session.meta.get("mode") != "live":
        return ""
    if session.meta.get("llm") and session.meta.get("extra_body_kept", True):
        return ""
    wrote = {str(data.get("path")) for data in _events(session.trace, "file.written")}
    return "the input id" if any(p.startswith(("triage/", "entries/")) for p in wrote) else ""


async def replay(session: Session, settings: Settings, profile: Profile) -> list[str]:
    """What differs between the session's trace and a run made from its sources and answers.
    An empty list: every decision reproduced."""
    started = dt.datetime.fromisoformat(str(session.meta["started_at"]).replace("Z", "+00:00"))
    model = RecordedModel(session)
    net = RecordedNet(session)
    # The run's own id: it is written into every entry's provenance, so the files come
    # out with the digests they had.
    run_id = str(session.trace[0]["run_id"])
    settings = _as_recorded(session, settings)
    with clock.frozen(started):
        async with Run(
            settings,
            run_id=run_id,
            allowed_hosts=profile.allow_hosts,
            resolver=no_lookup,
            allow_loopback=True,
        ) as run:
            fetcher = Fetcher(run, transport=net, user_agent="shelfwatch-replay")
            pipeline = Pipeline(run, model, profile, fetcher, LibraryWriter(run))
            try:
                await pipeline.watch()
                await pipeline.brief()
            except (Stopped, BudgetExhausted, ModelUnavailable):
                pass  # the replay's own trace says where it stopped; the comparison says
            finally:  # whether the run stopped there too
                trace_path = run.trace.path
    rows = _rows(trace_path)
    said = differences(session.trace, rows, aside=_aside(session))
    if model.unanswered:
        # A changed decision changes what is asked next: the brief, for one.
        said.append(f"the replay asked what the run never asked: {sorted(set(model.unanswered))}")
    if net.missing:
        said.append(f"the replay fetched what the run never fetched: {sorted(set(net.missing))}")
    return said


async def replay_document(
    session: Session, settings: Settings, profile: Profile, path: Path
) -> list[str]:
    """`shelf ingest` of one local document, asked of nothing but the session's answers.
    The document is read from `path` as the run read it, so the path is given as it was
    then, relative to the folder the run stood in."""
    model = RecordedModel(session)
    net = RecordedNet(session)
    started = dt.datetime.fromisoformat(str(session.meta["started_at"]).replace("Z", "+00:00"))
    run_id = str(session.trace[0]["run_id"])
    settings = _as_recorded(session, settings)
    with clock.frozen(started):
        async with Run(
            settings,
            run_id=run_id,
            allowed_hosts=profile.allow_hosts,
            resolver=no_lookup,
            allow_loopback=True,
        ) as run:
            fetcher = Fetcher(run, transport=net, user_agent="shelfwatch-replay")
            pipeline = Pipeline(run, model, profile, fetcher, LibraryWriter(run))
            own = (
                settings.library_root,
                settings.trace_dir,
                settings.state_dir,
                settings.profile_path,
            )
            try:
                documents = [document async for document in read_paths(run, [path], own=own)]
                await pipeline.ingest(documents)
            except (Stopped, BudgetExhausted, ModelUnavailable):
                pass  # as above: where the replay stopped is for the comparison to say
            finally:
                trace_path = run.trace.path
    rows = _rows(trace_path)
    said = differences(session.trace, rows, aside=_aside(session))
    if model.unanswered:
        said.append(f"the replay asked what the run never asked: {sorted(set(model.unanswered))}")
    if net.missing:
        said.append(f"the replay fetched what the run never fetched: {sorted(set(net.missing))}")
    return said


def differences(
    recorded: list[dict[str, Any]],
    replayed: list[dict[str, Any]],
    *,
    aside: str = "",
) -> list[str]:
    """The decisions of two traces side by side: candidates, files, deadlines, the end.

    `aside` names an ingredient of file names that an older recording did not keep (the
    owner's extra request body, which is hashed into a triage record's name and so into
    the entry that cites it). While it is named, those files are compared by name with
    the hash set aside, and not by digest; everything else is compared whole."""
    said: list[str] = []
    before, after = _by_entry(recorded), _by_entry(replayed)
    for entry in sorted(set(before) | set(after)):
        if before.get(entry) != after.get(entry):
            said.append(
                f"candidate {entry}: recorded {before.get(entry)}, replayed {after.get(entry)}"
            )
    files_before, files_after = _files(recorded, aside), _files(replayed, aside)
    if files_before != files_after:
        said.append(
            f"files written differ: recorded only {sorted(files_before - files_after)}, "
            f"replayed only {sorted(files_after - files_before)}"
        )
    deadlines_before, deadlines_after = _deadlines(recorded), _deadlines(replayed)
    if deadlines_before != deadlines_after:
        said.append(
            f"deadlines filed differ: {sorted(deadlines_before)} against {sorted(deadlines_after)}"
        )
    end_before, end_after = _end(recorded), _end(replayed)
    if end_before != end_after:
        said.append(f"the run ended {end_before}, the replay {end_after}")
    if aside:
        said.append(
            f"files carrying {aside} were compared by name only: the recording does not hold it"
        )
    return said


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _events(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [row["data"] for row in rows if row.get("event") == kind]


def _by_entry(rows: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Each candidate's states as they were said, every field of each: the action, the
    relevance and the evidence of a triage are part of the decision, not only its end."""
    out: dict[str, list[str]] = {}
    for data in _events(rows, "candidate.state"):
        out.setdefault(str(data.get("entry_id")), []).append(json.dumps(data, sort_keys=True))
    return out


_INPUT_ID = re.compile(r"^(triage/.+-)[0-9a-f]{12}\.json$")


def _files(rows: list[dict[str, Any]], aside: str = "") -> set[tuple[str, str | None]]:
    """Each file written with its digest; a triage record's input id as `<input>`, and no
    digest for it nor for an entry that cites it, while `aside` is named."""
    files: set[tuple[str, str | None]] = set()
    for data in _events(rows, "file.written"):
        path = str(data.get("path"))
        digest: str | None = str(data.get("sha256"))
        named = _INPUT_ID.sub(r"\1<input>.json", path)
        if aside and (named != path or path.startswith("entries/")):
            digest = None
        files.add((named, digest))
    return files


def _deadlines(rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {(str(d.get("id")), str(d.get("date"))) for d in _events(rows, "deadline.filed")}


def _end(rows: list[dict[str, Any]]) -> tuple[str, str]:
    """How the run ended: its outcome, and its status where the trace carries one (a trace
    from before the five statuses does not, and says so as an empty word)."""
    for data in _events(rows, "run.finished"):
        return str(data.get("outcome")), str(data.get("status") or "")
    return ("unfinished", "unfinished")
