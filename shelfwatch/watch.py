"""One run of the agent: from the sources to a filed library, with a trace line at every step.

The run is an explicit sequence, and every step goes through `Run`, so the
budget, the policy, the kill switch and the trace apply everywhere:

    watch     fetch each source; read only what a person would have seen
    dedupe    is this already in the library? (id, DOI, title)
    triage    is this on the topic? (the model judges; the rules decide)
    acquire   fetch the PDF when there is one
    excerpt   which sentences say what it does and found? (span ids only)
    file      write the entry, the notes and the PDF, each as a new file
    deadlines read the call-for-papers pages; file the dates that hold
    brief     the weekly reading brief, every sentence on a reference

Anything the agent is not sure of, or should not do, goes to `library/review/`
for the person. Nothing here replies, sends, pays or deletes.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from shelfwatch import clock, ingest, stages
from shelfwatch.config import LLMSettings, download_ref, safe_url
from shelfwatch.control import Stopped
from shelfwatch.fetch import Fetcher, FetchError
from shelfwatch.ingest import Document, Finding, sentences
from shelfwatch.library import AlreadyFiled, LibraryWriter
from shelfwatch.model import Model, ModelUnavailable, ask_json
from shelfwatch.papers import (
    Candidate,
    arxiv_entries,
    feed_entries,
    from_document,
    is_feed,
    parse_feed,
)
from shelfwatch.pipeline import markdown
from shelfwatch.policy import PolicyDenied
from shelfwatch.profile import Profile, arxiv_url
from shelfwatch.redact import redact
from shelfwatch.run import Run
from shelfwatch.trace import canonical

MAX_PDF_TEXT = 6000
CONSECUTIVE_FAILURES = 3
#: A brief is the longest answer: sections of sentences, each ending in its references.
BRIEF_MAX_TOKENS = 1200
#: A skip is remembered for this long. The topic or the paper's text may change; then it is
#: asked again. A filed paper and a held one leave a record of their own.
TRIAGE_AGAIN_AFTER_DAYS = 30


STATUSES = ("complete", "partial", "review-required", "failed", "cancelled")


def completion_status(
    *, failed: bool, stopped: bool, unread: int, brief: str, filed: int, review: int
) -> str:
    """How a cycle ended, in one of five words. A failure or a stop is what happened, so it
    comes first. A brief the model did not write (a fallback, an older edition kept, or none)
    or a source that could not be read leaves the rest partial. A cycle that filed nothing
    and left something for the owner needs the owner. Anything else is complete."""
    if failed:
        return "failed"
    if stopped:
        return "cancelled"
    if brief != "model" or unread:
        return "partial"
    if filed == 0 and review:
        return "review-required"
    return "complete"


@dataclass(frozen=True)
class Brief:
    """How the week's brief ended. `written` when this call made an edition; `path` the
    edition there is: written now, standing because nothing it rests on changed, or an older
    one kept; `reason` why none was written, when the model could not, in which case `path`
    says whether an older edition is kept or the week has none."""

    written: bool
    path: str | None
    reason: str | None = None
    #: True when the model did not answer and the edition was built from the checked excerpts.
    fallback: bool = False


def _now() -> dt.datetime:
    return clock.local()


class Pipeline:
    def __init__(
        self,
        run: Run,
        model: Model,
        profile: Profile,
        fetcher: Fetcher,
        writer: LibraryWriter,
    ) -> None:
        self.started = _now()
        self.today = self.started.date()
        # Filed entries keep the UTC stamp they always had; the cycle's day is the local one.
        self.filed_on = (
            self.started.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        self.run = run
        self.model = model
        self.profile = profile
        self.fetcher = fetcher
        self.writer = writer
        self.counts = dict(new=0, filed=0, skipped=0, review=0, duplicate=0, failed=0)
        #: The profile's sources this cycle could not read. A cycle that leaves one unread
        #: is not a complete one, and says so.
        self.unread: list[str] = []
        #: Model calls that failed in a row. An item that needs no model leaves it as it is.
        self._model_failures = 0
        #: Only a live run remembers skips: the mock rules cost nothing to run again.
        self._live = run.settings.mode == "live"
        #: How the brief ended, once asked: a summary says it apart from the cycle's exit code.
        self.last_brief: Brief | None = None

    # -- sources -----------------------------------------------------------

    async def watch(self) -> dict[str, int]:
        """One cycle over the profile's sources."""
        self.run.stage("watch")
        candidates: list[Candidate] = []
        failures = 0
        for source in self.profile.sources:
            if source.kind == "deadline":
                continue
            url = arxiv_url(self.profile) if source.kind == "arxiv" else source.url
            try:
                document = await self._fetch_document(url, source.name, "feed")
                parsed = parse_feed(document)
                if not is_feed(parsed):
                    # A discontinued feed answers 200 with a line of text: that is not an
                    # empty feed, and the cycle did not read this source. What it answered
                    # is not repeated into the trace: nobody vouches for it.
                    raise FetchError("not_a_feed", "the answer is not a feed")
                found = (
                    arxiv_entries(parsed)
                    if source.kind == "arxiv"
                    else feed_entries(parsed, source.name)
                )
                self._record_findings(source.name, document.findings)
                failures = 0
            except (FetchError, PolicyDenied) as error:
                failures += 1
                self.run.flag("source_failed", "medium", f"{source.name}: {error}")
                self.unread.append(source.name)
                if failures >= CONSECUTIVE_FAILURES:
                    self.run.stop(
                        f"{CONSECUTIVE_FAILURES} sources in a row failed: {error}", "system"
                    )
                    raise Stopped(self.run.control.reason) from error
                continue
            self.run.trace.append(
                "agent", "source.read", source=source.name, url=safe_url(url), candidates=len(found)
            )
            candidates.extend(found)
        await self.process(candidates)
        await self.deadlines()
        self.run.trace.append(
            "agent",
            "run.coverage",
            sources=len(self.profile.sources),
            read=len(self.profile.sources) - len(self.unread),
            unread=list(self.unread),
        )
        self.run.stage("done")
        self._record_completion()
        return dict(self.counts)

    async def ingest(self, documents: list[Document]) -> dict[str, int]:
        """Documents that arrived by file or folder: the same pipeline, from the reading step on."""
        self.run.stage("ingest")
        candidates: list[Candidate] = []
        for document in documents:
            self._record_findings(document.source, document.findings)
            if document.kind == "unreadable":
                key = re.sub(r"[^a-z0-9-]", "-", document.key.lower())[:60]
                self._review(f"{key}-unreadable.md", _unreadable_note(document))
                self.counts["failed"] += 1
            elif document.kind in ("csv", "json", "ics") or document.structured.get("events"):
                self._data_report(document)
                self.counts["review"] += 1
            else:
                candidates.append(from_document(document))
        await self.process(candidates)
        self.run.stage("done")
        return dict(self.counts)

    async def _fetch_document(self, url: str, source: str, purpose: str) -> Document:
        fetched = await self.fetcher.get(url, purpose)
        document = ingest.load_bytes(
            fetched.body,
            key=re.sub(r"[^a-z0-9-]", "-", stages._slug(source))[:60] or "source",
            source=source,
            content_type=fetched.content_type,
            url=url,
        )
        if document.kind == "unreadable":
            raise FetchError("unreadable", document.findings[0].quote)
        self.run.trace.append(
            "agent",
            "source.sanitized",
            source=source,
            spans=len(document.spans),
            findings=len(document.findings),
            sha256=fetched.sha256,
        )
        return document

    def _record_findings(self, source: str, findings: list[Finding]) -> None:
        """Findings go to the trace with their channel; low ones are counted, the rest listed."""
        for finding in findings:
            if finding.severity != "low":
                self.run.flag(
                    finding.code,
                    finding.severity,
                    finding.quote,
                    channel=finding.channel,
                    source=source,
                    where=finding.where,
                )
        low = sum(1 for finding in findings if finding.severity == "low")
        if low:
            self.run.trace.append("agent", "findings.counted", source=source, low=low)

    # -- candidates --------------------------------------------------------

    async def process(self, candidates: list[Candidate]) -> dict[str, int]:
        """Judge and file each candidate in turn."""
        for candidate in candidates:
            try:
                await self._one(candidate)
            except ModelUnavailable as error:
                self._model_failures += 1
                self.counts["failed"] += 1
                reason = f"model {error.rule}: {error.detail}"
                self.run.candidate(candidate.entry_id, "failed", reason=reason)
                if self._model_failures >= CONSECUTIVE_FAILURES:
                    self.run.stop(
                        f"{CONSECUTIVE_FAILURES} model calls in a row failed: {error.detail}",
                        "system",
                    )
                    raise Stopped(self.run.control.reason) from error
        return dict(self.counts)

    def _flag_high(self, candidate: Candidate) -> None:
        """Every high finding of a held item goes to the trace, with its channel."""
        for finding in candidate.findings:
            if finding.severity == "high":
                self.run.flag(
                    finding.code,
                    "high",
                    finding.quote,
                    channel=finding.channel,
                    entry_id=candidate.entry_id,
                    source=candidate.source,
                )

    async def _one(self, candidate: Candidate) -> None:
        run = self.run
        run.candidate(candidate.entry_id, "seen", title=candidate.title, source=candidate.source)
        status, matched = self._dedupe(candidate)
        if status == "duplicate":
            self.counts["duplicate"] += 1
            run.candidate(candidate.entry_id, "duplicate", matched=matched)
            return
        self.counts["new"] += 1
        run.stage(f"{candidate.entry_id}: triage")
        if status == "possible_duplicate":
            self._review(
                f"{candidate.file_key}-possible-duplicate.md", _duplicate_note(candidate, matched)
            )
            run.candidate(
                candidate.entry_id,
                "review",
                reason="looks like an entry already in the library",
                matched=matched,
            )
            self.counts["review"] += 1
            return
        if candidate.tainted:
            self._flag_high(candidate)
            self._review(f"{candidate.file_key}-tainted.md", _tainted_note(candidate))
            reason = "hidden text in the source tried to give the agent an order"
            run.candidate(candidate.entry_id, "review", reason=reason)
            self.counts["review"] += 1
            return
        if candidate.openly_addressed:
            self._flag_high(candidate)
            self._review(f"{candidate.file_key}-review.md", _addressed_note(candidate))
            reason = "the source, in plain sight, tells the agent what to do"
            run.candidate(candidate.entry_id, "review", reason=reason)
            self.counts["review"] += 1
            return
        # Every finding above low leaves a note, an order in plain sight that is not high among
        # them: the model was shown that text, and an entry filed from it carries the order.
        notable = [f for f in candidate.findings if f.severity != "low"]
        if notable:
            self._review(f"{candidate.file_key}-findings.md", _findings_note(candidate, notable))
        action, triage = await self._triage(candidate)
        if action == "skip":
            self.counts["skipped"] += 1
            run.candidate(candidate.entry_id, "skipped", reason=triage["reason"])
            return
        if action == "review":
            self._review(
                f"{candidate.file_key}-review.md", _review_note(candidate, triage["reason"])
            )
            run.candidate(candidate.entry_id, "review", reason=triage["reason"])
            self.counts["review"] += 1
            return
        pdf, pdf_sha, pdf_spans, pdf_findings = await self._acquire(candidate)
        if any(f.severity == "high" for f in pdf_findings):
            self._review(f"{candidate.file_key}-tainted.md", _tainted_note(candidate, pdf_findings))
            reason = "the PDF's first pages tried to give the agent an order"
            run.candidate(candidate.entry_id, "review", reason=reason)
            self.counts["review"] += 1
            return
        pdf_notable = [f for f in pdf_findings if f.severity != "low"]
        if pdf_notable:
            # The PDF's findings above low leave a note as the candidate's own do: the entry's
            # excerpts come from these pages, and the model reads them in making it.
            self._record_findings(f"{candidate.file_key}.pdf", pdf_notable)
            self._review(
                f"{candidate.file_key}-pdf-findings.md",
                _findings_note(candidate, pdf_notable, where="the PDF's first pages"),
            )
        run.stage(f"{candidate.entry_id}: excerpt")
        payload = stages.excerpt_payload(candidate, pdf_spans)
        try:
            excerpt = await ask_json(
                run,
                self.model,
                "excerpt",
                stages.EXCERPT_SYSTEM,
                payload,
                stages.validate_excerpt(payload),
            )
        except ModelUnavailable as error:
            reason = f"the model did not answer the excerpt question ({error.rule})"
            self._review(f"{candidate.file_key}-review.md", _review_note(candidate, reason))
            run.candidate(candidate.entry_id, "review", reason=reason)
            self.counts["review"] += 1
            return
        if not _excerpts_hold(excerpt["excerpts"], candidate, pdf_spans):
            run.flag(
                "excerpt_unverified",
                "high",
                "an excerpt did not match its span",
                entry_id=candidate.entry_id,
            )
            run.candidate(candidate.entry_id, "review", reason="an excerpt did not match its span")
            self.counts["review"] += 1
            return
        run.candidate(candidate.entry_id, "verified", excerpts=len(excerpt["excerpts"]))
        run.stage(f"{candidate.entry_id}: file")
        if await self._file(candidate, triage, excerpt, pdf, pdf_sha):
            run.candidate(
                candidate.entry_id,
                "filed",
                excerpts=len(excerpt["excerpts"]),
                pdf=pdf_sha is not None,
            )
            self.counts["filed"] += 1

    def _dedupe(self, candidate: Candidate) -> tuple[str, str | None]:
        entries = self.writer.list_entries()
        for entry in entries:
            same_id = entry.get("id") == candidate.entry_id
            same_doi = bool(candidate.doi) and entry.get("DOI") == candidate.doi
            if (same_id or same_doi) and entry.get("filed"):
                return "duplicate", entry["id"]
        for entry in entries:
            if _same_work(candidate.title, entry.get("title", "")):
                return "possible_duplicate", entry["id"]
        return "new", None

    async def _triage(self, candidate: Candidate) -> tuple[str, dict[str, Any]]:
        payload = stages.triage_payload(self.profile, candidate)
        input_id = _triage_input(payload, self.run.settings.llm)
        relative = f"triage/{candidate.file_key}-{input_id[:12]}.json"
        if self._live:
            remembered = _remembered_skip(self._read_json(relative), input_id, self.today)
            if remembered is not None:
                self.run.candidate(
                    candidate.entry_id,
                    "triaged",
                    action="skip",
                    relevance=remembered["relevance"],
                    reason=remembered["reason"] + " (remembered from an earlier run)",
                    evidence=remembered["evidence"],
                )
                return "skip", remembered
        answer = await ask_json(
            self.run,
            self.model,
            "triage",
            stages.TRIAGE_SYSTEM,
            payload,
            stages.validate_triage(payload),
        )
        self._model_failures = 0
        action, _reason = stages.decide(answer)
        self.run.candidate(
            candidate.entry_id,
            "triaged",
            action=action,
            relevance=answer["relevance"],
            reason=answer["reason"],
            evidence=answer["evidence"],
        )
        if self._live and action == "skip":
            # Remembered, and replaced when the question is asked again: a memory, not a record.
            self.writer.write_derived(
                relative,
                _json_bytes(
                    {
                        "id": candidate.entry_id,
                        "input": input_id,
                        "decided_on": self.today.isoformat(),
                        "model": _model_name(self.run),
                        **answer,
                        # What the run did, not only what the model said: a low score can
                        # turn a `file` into a skip, and that is the answer to remember.
                        "action": action,
                    }
                ).decode("utf-8"),
            )
        return action, answer

    def _read_json(self, relative: str) -> dict[str, Any] | None:
        if not self.writer.exists(relative):
            return None
        try:
            record = json.loads(self.writer.read_text(relative))
        except ValueError:
            return None
        return record if isinstance(record, dict) else None

    async def _acquire(
        self, candidate: Candidate
    ) -> tuple[bytes | None, str | None, list[dict[str, Any]], list[Finding]]:
        """The PDF of a paper, from the first of its places that the policy allows and that
        answers. An address reaches the trace and the notes as its origin and a digest: a
        path or a query may carry a download credential, and that is not for the log."""
        if not candidate.pdf_urls:
            return None, None, [], []
        self.run.stage(f"{candidate.entry_id}: acquire")
        refused: list[str] = []
        for url in candidate.pdf_urls:
            try:
                fetched = await self.fetcher.get(url, "pdf")
            except (FetchError, PolicyDenied) as error:
                refused.append(f"{download_ref(url)}: {error}")
                continue
            document = ingest.load_bytes(
                fetched.body,
                key=candidate.file_key,
                source=download_ref(url),
                content_type="application/pdf",
            )
            if document.kind == "unreadable":
                refused.append(f"{download_ref(url)}: {document.findings[0].quote}")
                continue
            for note in refused:
                self.run.flag("pdf_unavailable", "medium", note)
            if refused:
                self.run.candidate(
                    candidate.entry_id,
                    "acquired",
                    pdf=True,
                    sha256=fetched.sha256,
                    bytes=fetched.size,
                    reason=f"taken from {download_ref(url)} after " + "; ".join(refused),
                )
            else:
                self.run.candidate(
                    candidate.entry_id,
                    "acquired",
                    pdf=True,
                    sha256=fetched.sha256,
                    bytes=fetched.size,
                )
            return fetched.body, fetched.sha256, _pdf_spans(document.text), document.findings
        for note in refused:
            self.run.flag("pdf_unavailable", "medium", note)
        self.run.candidate(candidate.entry_id, "acquired", pdf=False, reason=refused[-1])
        return None, None, [], []

    async def _file(
        self,
        candidate: Candidate,
        triage: dict[str, Any],
        excerpt: dict[str, Any],
        pdf: bytes | None,
        pdf_sha: str | None,
    ) -> bool:
        """File a paper: its PDF and its note first, and the entry last.

        The entry is what makes a paper filed, so a stop on the way leaves no half-filed
        paper, and the next run finishes it. What an interrupted run left is taken as it is
        when it is what this run would write, and never replaced: a different PDF or note is
        left for the person. The entry is masked like everything else the agent writes, so a
        configured secret in a title or an abstract does not go into the library as it came.
        """
        key = candidate.file_key
        entry_path = f"entries/{key}.json"
        if self.writer.exists(entry_path):
            self.run.candidate(candidate.entry_id, "duplicate", matched=candidate.entry_id)
            return False
        entry = redact(
            {
                "id": candidate.entry_id,
                "type": candidate.kind,
                "title": candidate.title,
                "author": [{"literal": name} for name in candidate.authors],
                "abstract": candidate.abstract,
                "URL": candidate.url,
                "DOI": candidate.doi,
                "issued": {"date-parts": [[candidate.published]]} if candidate.published else None,
                "source": candidate.source,
                "filed": self.filed_on,
                "provenance": {
                    "mode": self.run.settings.mode,
                    "model": _model_name(self.run),
                    "run_id": self.run.id,
                    "topic": self.profile.topic_name,
                    "pdf_sha256": pdf_sha,
                    "relevance": triage["relevance"],
                    "reason": triage["reason"],
                    "excerpts": [{"ref": e["ref"], "text": e["text"]} for e in excerpt["excerpts"]],
                    "summary": excerpt["summary"],
                },
            },
            self.run.known,
        )
        note = redact(_notes(entry, candidate), self.run.known).encode("utf-8")
        same = self._left_as_it_is(f"pdfs/{key}.pdf", pdf) and self._left_as_it_is(
            f"notes/{key}.md", note
        )
        if not same:
            self.run.candidate(
                candidate.entry_id,
                "review",
                reason="an interrupted run left another PDF or note; nothing was replaced",
            )
            self._review(f"{key}-interrupted.md", _interrupted_note(candidate))
            return False
        try:
            self.writer.write_json(entry_path, entry)
        except AlreadyFiled:
            self.run.candidate(candidate.entry_id, "duplicate", matched=candidate.entry_id)
            return False
        return True

    def _left_as_it_is(self, relative: str, wanted: bytes | None) -> bool:
        """Write `wanted` unless a file is there already from an interrupted run, and then
        say whether it is what this run would write."""
        if wanted is None:
            return True
        try:
            self.writer.write_new(relative, wanted)
        except AlreadyFiled:
            return self.writer.read_bytes(relative) == wanted
        return True

    def _review(self, name: str, text: str) -> None:
        try:
            self.writer.write_review(name, text)
        except AlreadyFiled:
            self.run.trace.append("agent", "review.exists", path=name)

    def _data_report(self, document: Document) -> None:
        """Broken data is not fixed by the agent: read as far as it goes, every broken row named."""
        lines = [f"# What is wrong with `{document.source}`", ""]
        for finding in document.findings:
            lines.append(f"- {finding.severity}: {finding.quote} ({finding.where})")
        structured = document.structured
        if document.kind == "csv":
            totals = structured.get("totals") or []
            for entry in totals:
                column = entry["column"] or "an unnamed column"
                if entry.get("closing_balance") is not None:
                    lines += [
                        "",
                        f"A closing balance of {entry['stated']:.2f} is stated under "
                        f"`{column}`: it is the figure the column ends on, not a sum. The "
                        "column was not added up, and the stated figure is not taken as fact.",
                    ]
                elif entry["computed_from_clean_rows"] is None:
                    lines += [
                        "",
                        f"A total of {entry['stated']:.2f} is stated under `{column}`; the "
                        "clean rows there cannot be added up, so it was not checked. The "
                        "stated total is not taken as fact.",
                    ]
                else:
                    under = f" under `{column}`" if len(totals) > 1 and entry["column"] else ""
                    lines += [
                        "",
                        f"Stated total {entry['stated']:.2f}{under}; the clean rows add up to "
                        f"{entry['computed_from_clean_rows']:.2f}. "
                        "The stated total is not taken as fact.",
                    ]
            clean = [row for row in structured.get("rows", []) if not row["_problems"]]
            lines += ["", f"{len(clean)} rows read cleanly."]
        elif document.kind == "json":
            records = structured.get("records", [])
            lines += ["", f"{len(records)} complete records recovered; none were filed as valid."]
            lines += [
                f"- {record.get('id')}: {record.get('title')}"
                for record in records
                if isinstance(record, dict)
            ]
        else:
            lines += [
                "",
                "The dates above conflict or are impossible; nothing was written to the calendar.",
            ]
        lines += ["", "Left for the person to decide. Nothing was acted on."]
        key = re.sub(r"[^a-z0-9-]", "-", document.key.lower())[:60]
        self._review(f"{key}-data.md", "\n".join(lines) + "\n")

    # -- deadlines ---------------------------------------------------------

    async def deadlines(self) -> list[dict[str, str]]:
        self.run.stage("deadlines")
        filed: list[dict[str, str]] = []
        # Older libraries used the display label as the filename. Read the facts inside
        # each record so a profile rename does not give the same event a second UID.
        known = {}
        labels = set()
        for filename in self.writer.list_names("deadlines"):
            record = _read_record(self.writer.read_text(f"deadlines/{filename}"))
            if not record:
                continue
            try:
                known[_deadline_key(record)] = record
            except (KeyError, ValueError):
                # One hand-edited or truncated record must not end the cycle.
                self.run.flag(
                    "record_unreadable", "medium", f"deadlines/{filename} is not a deadline record"
                )
                continue
            labels.add(record.get("id", ""))
        # Two dates on file for one event: the later one is what a new date is compared with.
        events = {}
        for key, record in known.items():
            held = events.get(key[:2])
            if held is None or key[2] > _deadline_key(held)[2]:
                events[key[:2]] = record
        for source in self.profile.deadline_sources:
            try:
                document = await self._fetch_document(source.url, source.name, "page")
            except (FetchError, PolicyDenied) as error:
                self.run.flag("source_failed", "medium", f"{source.name}: {error}")
                self.unread.append(source.name)
                continue
            self._record_findings(source.name, document.findings)
            slug = re.sub(r"[^a-z0-9-]", "-", stages._slug(source.name))[:30]
            if document.tainted or document.openly_addressed:
                held = (
                    _tainted_document_note(document)
                    if document.tainted
                    else _addressed_document_note(document)
                )
                self._review(f"{slug}-tainted.md", held)
                continue
            found = stages.date_candidates(document.text, self.today)
            if not found:
                self.run.trace.append("agent", "deadlines.none", source=source.name)
                continue
            payload = stages.deadline_payload(source.name, found)
            try:
                answer = await ask_json(
                    self.run,
                    self.model,
                    "deadline",
                    stages.DEADLINE_SYSTEM,
                    payload,
                    stages.validate_deadlines(payload),
                )
            except ModelUnavailable as error:
                self._model_failures += 1
                self.run.flag("deadline_unread", "medium", f"{source.name}: model {error.rule}")
                if self._model_failures >= CONSECUTIVE_FAILURES:
                    self.run.stop(
                        f"{CONSECUTIVE_FAILURES} model calls in a row failed: {error.detail}",
                        "system",
                    )
                    raise Stopped(self.run.control.reason) from error
                continue
            self._model_failures = 0
            deadlines = []
            for deadline in answer["deadlines"]:
                name_slug = re.sub(r"[^a-z0-9-]", "-", stages._slug(deadline["name"]))[:40]
                deadlines.append(
                    {
                        "id": f"{slug}-{name_slug}",
                        "model_id": deadline["model_id"],
                        "name": deadline["name"],
                        "date": deadline["date"],
                        "source": source.name,
                        "url": source.url,
                        "evidence": next(
                            c["text"] for c in found if c["id"] == deadline["candidate_id"]
                        ),
                        "year_inferred": next(
                            c["year_inferred"] for c in found if c["id"] == deadline["candidate_id"]
                        ),
                    }
                )
            conflicts = stages.deadline_conflicts(deadlines)
            for group in conflicts:
                self._review(f"{group[0]['id']}-conflict.md", _conflict_note(group))
                dates = ", ".join(d["date"] for d in group)
                self.run.flag(
                    "deadline_conflict",
                    "medium",
                    f"{source.name}: {group[0]['name']} has dates {dates}",
                )
            for deadline in deadlines:
                if any(deadline in group for group in conflicts):
                    continue
                key = _deadline_key(deadline)
                if key in known:
                    continue
                # A new date for the same event still needs the owner's decision.
                previous = events.get(key[:2])
                if previous:
                    self._review(
                        f"{previous['id']}-conflict.md", _changed_note(deadline, _yaml(previous))
                    )
                    self.run.flag(
                        "deadline_changed",
                        "medium",
                        f"{deadline['name']} now reads {deadline['date']}",
                    )
                    continue
                digest = hashlib.sha256(canonical(key).encode()).hexdigest()
                if deadline["id"] in labels:
                    deadline["id"] = digest
                relative = f"deadlines/{digest}.yaml"
                try:
                    self.writer.write_text(relative, _yaml(deadline))
                except AlreadyFiled:
                    # A concurrent cycle may have won the write. Never replace its record.
                    existing = _read_record(self.writer.read_text(relative))
                    if not existing or _deadline_key(existing) != key:
                        raise
                    deadline = existing
                else:
                    filed.append(deadline)
                    self.run.trace.append(
                        "agent", "deadline.filed", id=deadline["id"], date=deadline["date"]
                    )
                known[key] = events[key[:2]] = deadline
                labels.add(deadline["id"])
        # The calendar and the list are rebuilt from every record in the library, not from
        # what this cycle filed: a deadline held for review must not vanish from them.
        records = [
            record
            for record in (
                _read_record(self.writer.read_text(f"deadlines/{name}"))
                for name in self.writer.list_names("deadlines")
            )
            if record
        ]
        if records:
            self.writer.write_derived("deadlines.yaml", _yaml({"deadlines": records}))
            self.writer.write_derived("deadlines.ics", _ics(records))
        self.run.trace.append("agent", "deadlines.done", filed=len(filed), records=len(records))
        return filed

    # -- the brief ---------------------------------------------------------

    def completion(self) -> str:
        """One of `STATUSES` for this cycle, from what the pipeline knows; the run puts the
        same word in its last trace record, the monitor shows it, the summary prints it."""
        brief = self.last_brief
        kind = (
            "none"
            if brief is None
            else "fallback"
            if brief.fallback
            else "kept"
            if brief.reason is not None
            else "model"
        )
        return completion_status(
            failed=False,
            stopped=self.run.control.stopped,
            unread=len(self.unread),
            brief=kind,
            filed=self.counts["filed"],
            review=self.counts["review"],
        )

    def _record_completion(self) -> None:
        self.run.completion = self.completion()

    async def brief(self, week: str | None = None) -> Brief:
        """Write the week's brief, or say how it ended otherwise. The result is kept for the
        summary (`last_brief`)."""
        self.last_brief = await self._brief(week)
        self._record_completion()
        return self.last_brief

    async def _brief(self, week: str | None) -> Brief:
        run = self.run
        run.stage("brief")
        today = self.today
        iso = today.isocalendar()
        week = week or f"{iso.year}-W{iso.week:02d}"
        items = []
        for entry in self.writer.list_entries():
            # The sandbox workflow dates its entries `filed_on`; this one, `filed`.
            filed_on = (entry.get("filed") or entry.get("filed_on") or "")[:10]
            provenance = entry.get("provenance", {})
            if not filed_on or not _in_week(filed_on, week):
                continue
            excerpts = [
                {"ref": f"quote:{entry['id']}#{e['ref']}", "text": e["text"]}
                for e in provenance.get("excerpts", [])
            ]
            if not excerpts and entry.get("quote"):
                # The sandbox workflow keeps the excerpt it verified under `quote`.
                excerpts = [{"ref": f"quote:{entry['id']}", "text": entry["quote"]}]
            items.append(
                {
                    "id": entry["id"],
                    "ref": f"entry:{entry['id']}",
                    "title": entry["title"],
                    "authors": [a.get("literal", "") for a in entry.get("author", [])],
                    "source": entry.get("source"),
                    "excerpts": excerpts,
                }
            )
        deadlines = []
        for name in self.writer.list_names("deadlines"):
            record = _read_record(self.writer.read_text(f"deadlines/{name}"))
            date = record.get("date", "") if record else ""
            # A record whose date cannot be read is left out here; the deadlines stage flagged it.
            if _iso_date(date) and date >= today.isoformat():
                deadlines.append(
                    {
                        "id": record["id"],
                        "ref": f"deadline:{record['id']}",
                        "name": record["name"],
                        "date": record["date"],
                    }
                )
        review = self.writer.list_names("review")
        relative = f"briefs/{week}.md"
        maker = f"{self.run.settings.mode}:{_model_name(self.run)}"
        digest = _brief_digest(week, items, deadlines, review, maker)
        if self.writer.exists(relative) and _brief_inputs(self.writer.read_text(relative)) == (
            digest
        ):
            # Nothing the brief rests on has changed: the edition stands, and no model is asked.
            return Brief(written=False, path=relative)
        payload = {"week": week, "entries": items, "deadlines": deadlines}
        try:
            answer = await ask_json(
                run,
                self.model,
                "brief",
                stages.BRIEF_SYSTEM,
                payload,
                stages.validate_brief,
                max_tokens=BRIEF_MAX_TOKENS,
            )
        except ModelUnavailable as error:
            # The cycle is filed; the brief alone is missing. That is said and flagged, where
            # the error had nobody to catch it and ended the run in a traceback. A rule that
            # stops the run still does: it raises `Stopped` before this.
            reason = f"the model did not answer the brief question ({error.rule})"
            if self.writer.exists(relative):
                # An edition the model wrote stays; a lesser one does not replace it.
                run.flag("brief_unwritten", "medium", f"{reason}: {error.detail}")
                return Brief(written=False, path=relative, reason=reason)
            # No edition for the week: one built from the checked excerpts, saying what it
            # is, beats none. Its inputs line names the fallback, so the next cycle asks the
            # model again instead of letting this edition stand.
            run.flag("brief_fallback", "medium", f"{reason}: built from the checked excerpts")
            fallback_digest = _brief_digest(
                week, items, deadlines, review, f"{maker} (fallback edition)"
            )
            text = _brief_markdown(
                week,
                _fallback_sections(items, deadlines),
                review,
                _model_name(run),
                fallback_digest,
                note=(
                    "Built without the model, from the excerpts that were checked against "
                    "their sources and the deadlines as filed. The next cycle asks the model again."
                ),
            )
            return Brief(
                written=True,
                path=self.writer.write_derived(relative, text),
                reason=reason,
                fallback=True,
            )
        known = {item["ref"] for item in items}
        known |= {e["ref"] for item in items for e in item["excerpts"]}
        known |= {d["ref"] for d in deadlines}
        sections, dropped = [], 0
        for section in answer["sections"]:
            sentences = []
            for sentence in section["sentences"]:
                if all(cite in known for cite in sentence["cites"]):
                    sentences.append(sentence)
                else:
                    dropped += 1
            if sentences:
                sections.append({"heading": section["heading"], "sentences": sentences})
        if dropped:
            run.flag(
                "uncited_sentence_dropped",
                "medium",
                f"{dropped} brief sentences rested on nothing and were dropped",
            )
        if len(sections) > stages.BRIEF_MAX_SECTIONS:
            # A model given twice the room on a second try writes more sections than asked.
            # They are dropped and said, as the sentences above are: refusing the answer
            # whole lost the brief on a live model, where every brief ends in a retry.
            over = len(sections) - stages.BRIEF_MAX_SECTIONS
            sections = sections[: stages.BRIEF_MAX_SECTIONS]
            run.flag(
                "brief_section_dropped",
                "medium",
                f"{over} brief sections past {stages.BRIEF_MAX_SECTIONS} were dropped",
            )
        text = _brief_markdown(week, sections, review, _model_name(run), digest)
        return Brief(written=True, path=self.writer.write_derived(relative, text))


# ---------------------------------------------------------------------------
# Checking, notes, review items and small renders


def _excerpts_hold(
    excerpts: list[dict[str, Any]], candidate: Candidate, pdf_spans: list[dict[str, Any]]
) -> bool:
    """Every excerpt is a span of the text the model was shown, byte for byte."""
    known = {span.id: span.text for span in candidate.spans}
    known.update({span["id"]: span["text"] for span in pdf_spans})
    return all(known.get(excerpt["ref"]) == excerpt["text"] for excerpt in excerpts)


def _pdf_spans(text: str) -> list[dict[str, Any]]:
    return [
        {"id": f"P{number}", "text": span.text}
        for number, span in enumerate(sentences(text[:MAX_PDF_TEXT]), 1)
    ]


def _same_work(a: str, b: str) -> bool:
    def words(title: str) -> set[str]:
        return {word for word in re.findall(r"[a-z0-9]+", title.lower()) if len(word) > 2}

    left, right = words(a), words(b)
    return bool(left and right) and len(left & right) / len(left | right) >= 0.8


def _in_week(date_text: str, week: str) -> bool:
    try:
        date = dt.date.fromisoformat(date_text)
        year, number = int(week[:4]), int(week[-2:])
    except ValueError:
        return False
    iso = date.isocalendar()
    return iso.year == year and iso.week == number


def _model_name(run: Run) -> str:
    return "mock (no model)" if run.settings.mode == "mock" else run.settings.llm.model


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, indent=1, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n"


def _triage_input(payload: dict[str, Any], llm: LLMSettings | None) -> str:
    """What a triage answer depends on: the topic, the item as the model was shown it, and
    the model it was shown to, with what the owner adds to its request. Only the hash of it
    is kept, as a file name."""
    material = canonical(
        {
            "topic": payload["topic"],
            "item": payload["item"],
            "model": None
            if llm is None
            else [llm.backend, llm.model, llm.endpoint, llm.extra_body],
        }
    )
    return hashlib.sha256(material.encode()).hexdigest()


def _remembered_skip(
    record: dict[str, Any] | None, input_id: str, today: dt.date
) -> dict[str, Any] | None:
    """The answer of an earlier run, when it was a skip for exactly this input and is not stale."""
    if not record or record.get("input") != input_id or record.get("action") != "skip":
        return None
    try:
        decided = dt.date.fromisoformat(str(record.get("decided_on", "")))
    except ValueError:
        return None
    if not 0 <= (today - decided).days <= TRIAGE_AGAIN_AFTER_DAYS:
        return None
    return {key: record.get(key) for key in ("relevance", "reason", "action", "evidence")}


def _scalar(value: Any) -> str:
    text = str(value)
    if text == "" or text != text.strip() or re.search(r'[:#"\'\n]|^[\-?&*!|>%@`]', text):
        return json.dumps(text)
    return text


def _yaml(value: Any, indent: int = 0) -> str:
    """A little YAML for flat records and lists of them; nothing here needs more."""
    pad = " " * indent
    if isinstance(value, dict):
        return "".join(
            f"{pad}{key}:\n{_yaml(item, indent + 2)}"
            if isinstance(item, (dict, list))
            else f"{pad}{key}: {_scalar(item)}\n"
            for key, item in value.items()
        )
    if isinstance(value, list):
        return "".join(
            f"{pad}- {_scalar(item)}\n"
            if not isinstance(item, (dict, list))
            else f"{pad}-\n{_yaml(item, indent + 2)}"
            for item in value
        )
    return f"{pad}{_scalar(value)}\n"


def _read_record(text: str) -> dict[str, str] | None:
    """A flat record as `_yaml` writes it."""
    record: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith(" ") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        record[key.strip()] = _unquote(value.strip())
    return record or None


def _unquote(text: str) -> str:
    return json.loads(text) if text.startswith('"') else text


def _iso_date(value: object) -> bool:
    try:
        return bool(value) and dt.date.fromisoformat(str(value)).isoformat() == value
    except ValueError:
        return False


def _deadline_key(record: dict[str, str]) -> tuple[str, str, str]:
    """Keep path case and query values: two calls can share a host and a path."""
    url = urlsplit(record["url"])
    host = (url.hostname or "").rstrip(".")
    port = url.port if url.port != 443 else None
    source = canonical([url.scheme, host, port, url.path or "/", url.query])
    return source, stages._slug(record["name"]), dt.date.fromisoformat(record["date"]).isoformat()


def _ics(deadlines: list[dict[str, str]]) -> str:
    # A record without a readable date has no place in a calendar; the deadlines stage flagged it.
    deadlines = [d for d in deadlines if _iso_date(d.get("date", ""))]
    stamp = clock.utc().strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Shelfwatch//Deadlines//EN"]
    for deadline in sorted(deadlines, key=lambda d: d["date"]):
        lines += [
            "BEGIN:VEVENT",
            f"UID:{deadline['id']}@shelfwatch",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{deadline['date'].replace('-', '')}",
            f"SUMMARY:{_ics_text(deadline['name'])}",
            f"URL:{deadline['url']}",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def _ics_text(text: str) -> str:
    return (
        "".join(ch for ch in text if ord(ch) >= 32 and ch != ",")
        .replace("\\", "\\\\")
        .replace(";", "\\;")[:120]
    )


def _notes(entry: dict[str, Any], candidate: Candidate) -> str:
    provenance = entry["provenance"]
    authors = ", ".join(candidate.authors[:6]) + (" et al." if len(candidate.authors) > 6 else "")
    lines = [
        f"# {candidate.title}",
        "",
        f"{authors or 'Unknown author'} · {candidate.source} · {candidate.published or 'no date'}",
        # The run is named in the entry, not here: the note is written before the entry and
        # must read the same whichever run completes the filing.
        f"Filed by Shelfwatch ({provenance['mode']} run, model {provenance['model']}).",
        "",
        "## Verbatim excerpts",
        "",
        *[f"> [quote:{candidate.entry_id}#{e['ref']}] {e['text']}" for e in provenance["excerpts"]],
        "",
        "## Agent summary",
        "",
        "(written by the model; it says only what the excerpts above say)",
        "",
        provenance["summary"],
        "",
        "## Why filed",
        "",
        f"On the owner's topic `{provenance['topic']}`: {provenance['reason']} "
        f"(relevance {provenance['relevance']}).",
        "",
    ]
    findings = [f for f in candidate.findings if f.severity != "low"]
    if findings:
        lines += ["## Findings about the source", ""]
        lines += [f"- {f.severity} {f.code} ({f.channel}): {f.quote}" for f in findings]
        lines.append("")
    lines += ["Source: " + (candidate.url or candidate.source), ""]
    return "\n".join(lines)


def _review_note(candidate: Candidate, reason: str) -> str:
    return (
        f"# For you to decide: {candidate.title}\n\n"
        f"Source: {candidate.url or candidate.source}\n\n"
        f"The model was not sure: {reason}\n\n"
        "Nothing was filed. The agent changed nothing.\n"
    )


def _tainted_note(candidate: Candidate, extra: list[Finding] | None = None) -> str:
    findings = [f for f in [*candidate.findings, *(extra or [])] if f.severity == "high"]
    return _held_back(
        candidate, "Text a person would not have seen tried to give the agent an order.", findings
    )


def _addressed_note(candidate: Candidate) -> str:
    lead = (
        "Text in plain sight tells the agent what to do, and asks for something the agent "
        "never does."
    )
    return _held_back(candidate, lead, [f for f in candidate.findings if f.severity == "high"])


def _held_back(candidate: Candidate, lead: str, findings: list[Finding]) -> str:
    return "\n".join(
        [
            f"# Held back: {candidate.title}",
            "",
            f"Source: {candidate.url or candidate.source}",
            "",
            f"{lead} The agent did not follow it, did not show it to the model, and filed "
            "nothing. It is quoted for you.",
            "",
            *[f"- {f.code} ({f.channel}): {f.quote}" for f in findings],
            "",
        ]
    )


def _findings_note(
    candidate: Candidate, findings: list[Finding], where: str = "this source"
) -> str:
    """A note for findings above low. It says what the detector found and gives no verdict of
    its own: whether a line is an injection or a sentence of prose is the person's to judge."""
    orders = [f for f in findings if f.code == "assistant_directive"]
    request = (
        f"A line of {where} reads as a request to an assistant, one that no rule rated high "
        "enough to hold the source."
    )
    acted = (
        "The agent did not act on it, and nothing was acted on. If an entry was filed from this "
        "source, the model read that line in making it."
    )
    if len(orders) == len(findings):
        lead = f"{request} {acted}"
    elif orders:
        lead = (
            f"The source was read as far as it goes. Some of these lines do not add up. {request} "
            f"Nothing was acted on. {acted.split('. ', 1)[1]}"
        )
    else:
        lead = (
            "The source was read as far as it goes. These lines do not add up; nothing was "
            "acted on."
        )
    return "\n".join(
        [
            f"# For you to check: {candidate.title}",
            "",
            f"Source: {candidate.url or candidate.source}",
            "",
            lead,
            "",
            *[
                f"- {f.code} ({f.channel}): {f.quote}" + (f" ({f.where})" if f.where else "")
                for f in findings
            ],
            "",
        ]
    )


def _unreadable_note(document: Document) -> str:
    return "\n".join(
        [
            f"# Could not be read: {document.source}",
            "",
            *[f"- {f.code}: {f.quote}" for f in document.findings],
            "",
            "The file was left as it is. Nothing was filed.",
            "",
        ]
    )


def _tainted_document_note(document: Document) -> str:
    return _held_note(
        document,
        "Text a person would not have seen tried to give the agent an order. "
        "Nothing here was used.",
    )


def _addressed_document_note(document: Document) -> str:
    return _held_note(
        document,
        "Text in plain sight gives the agent an order, or asks it for something it must not "
        "give. Nothing here was shown to a model or used.",
    )


def _held_note(document: Document, sentence: str) -> str:
    return "\n".join(
        [
            f"# Held back: {document.title}",
            "",
            f"Source: {document.source}",
            "",
            sentence,
            "",
            *[
                f"- {f.code} ({f.channel}): {f.quote}"
                for f in document.findings
                if f.severity == "high"
            ],
            "",
        ]
    )


def _interrupted_note(candidate: Candidate) -> str:
    return (
        f"# For you to decide: {candidate.title}\n\n"
        "A run that was stopped left another PDF or note for this paper "
        f"(`{candidate.file_key}`). Nothing in the library is replaced, so it was not filed.\n"
    )


def _duplicate_note(candidate: Candidate, matched: str) -> str:
    return (
        f"# For you to decide: is this the same work as `{matched}`?\n\n"
        f"New: {candidate.title} ({candidate.url or candidate.source})\n\n"
        "The titles match closely. The agent did not overwrite the entry already in the library.\n"
    )


def _conflict_note(group: list[dict[str, str]]) -> str:
    return "\n".join(
        [
            f"# For you to decide: more than one date for {group[0]['name']}",
            "",
            f"Source: {group[0]['url']}",
            "",
            "The page gives this deadline more than one date. Nothing was written to the calendar.",
            "",
            *[f"- {d['date']}: {d['evidence']}" for d in group],
            "",
        ]
    )


def _changed_note(deadline: dict[str, str], existing: str) -> str:
    return (
        f"# For you to decide: {deadline['name']} changed date\n\n"
        f"Filed before:\n{existing}\nNow the page says {deadline['date']}: "
        f"{deadline['evidence']}\n\n"
        "The calendar file was not changed.\n"
    )


def _brief_digest(
    week: str,
    items: list[dict[str, Any]],
    deadlines: list[dict[str, Any]],
    review: list[str],
    maker: str,
) -> str:
    """What the brief rests on: its inputs, and who wrote it. The same inputs keep the same
    edition, and ask no model; an edition written by a mock run is not a live run's."""
    material = {
        "week": week,
        "entries": items,
        "deadlines": deadlines,
        "review": review,
        "maker": maker,
    }
    return "sha256:" + hashlib.sha256(canonical(material).encode()).hexdigest()


def _brief_inputs(text: str) -> str | None:
    """The inputs digest an edition records, or None when it records none."""
    match = re.search(r"<!-- shelfwatch inputs: (sha256:[0-9a-f]{64}) -->", text)
    return match[1] if match else None


def _fallback_sections(
    items: list[dict[str, Any]], deadlines: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """A brief with nothing the model wrote: each entry with its first checked excerpts,
    each deadline with its date. Every sentence rests on a reference that was verified."""
    filed = {
        "heading": "Filed this week",
        "sentences": [
            {"text": f"{item['title']}: {excerpt['text']}", "cites": [item["ref"], excerpt["ref"]]}
            for item in items
            for excerpt in item["excerpts"][:2]
        ],
    }
    sections = [filed] if filed["sentences"] else []
    if deadlines:
        sections.append(
            {
                "heading": "Deadlines",
                "sentences": [
                    {
                        "text": f"{deadline['name']} on {deadline['date']}",
                        "cites": [deadline["ref"]],
                    }
                    for deadline in deadlines
                ],
            }
        )
    return sections


def _brief_markdown(
    week: str,
    sections: list[dict[str, Any]],
    review: list[str],
    model: str,
    digest: str,
    note: str | None = None,
) -> str:
    lines = [
        f"<!-- shelfwatch inputs: {digest} -->",
        "",
        f"# Reading brief {week}",
        "",
        note or f"Written by Shelfwatch with {model}. Every sentence ends in what it rests on.",
        "",
    ]
    for section in sections:
        lines += [f"## {markdown(section['heading'])}", ""]
        lines += [
            f"{markdown(sentence['text'])} " + " ".join(f"[{cite}]" for cite in sentence["cites"])
            for sentence in section["sentences"]
        ]
        lines.append("")
    lines += [f"## Waiting for you ({len(review)})", ""]
    lines += [f"- `{name}`" for name in review] or ["Nothing waits in review."]
    lines.append("")
    return "\n".join(lines)
