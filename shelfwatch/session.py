"""A recorded session: what a run was shown and what it answered.

With `RECORD_SESSION=1` a run keeps, in a folder of its own under the state folder, every
source it fetched (the bytes, named by their digest) and every answer the model gave (the
digest of what it was asked and the answer's text, or the rule it failed by), and at the
end its trace and its profile. `shelfwatch.replay` runs that cycle again from these files
alone, with no key and no network, standing at the minute it was made.

Nothing is written into the trace that was not written before: the answers live in the
session folder, which is the owner's to keep or to commit as evidence.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections import defaultdict, deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from shelfwatch.fetch import _shown
from shelfwatch.redact import redact


def source_key(url: str) -> str:
    """What a fetched source is looked up by: the digest of its URL as an HTTP client
    normalizes it, so a host in capitals or a space in a path is the same source on both
    sides, and the URL's secret parts stay out of the index."""
    return hashlib.sha256(str(httpx.URL(url)).encode()).hexdigest()[:16]


def _masked_settings(llm: Mapping[str, Any], known: tuple[str, ...]) -> dict[str, Any]:
    """The model's settings as a session keeps them. What the owner adds to every request may
    hold a credential, so each string inside it is replaced in place, at any depth: the
    keys, the backend, the model and the endpoint stay whole, for a replay builds its
    settings from them, and a short value masked as a substring would damage those."""
    kept = redact(dict(llm), known)
    kept["extra_body"] = _masked(kept.get("extra_body") or {})
    return kept


def _masked(value: Any) -> Any:
    """The extra body with every string inside replaced, whatever it is nested in: a value
    may be a dict or a list, and a secret travels in those as well. The shape stays, the
    keys stay, and numbers and booleans stay."""
    if isinstance(value, str):
        return "[REDACTED]" if value else value
    if isinstance(value, dict):
        return {name: _masked(item) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_masked(item) for item in value]
    return value


def request_digest(system: str, user: str) -> str:
    """What names a question: the system text and the message, together."""
    named = json.dumps({"system": system, "user": user}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(named.encode()).hexdigest()


class SessionRecorder:
    """Writes one run's session as it goes. Every write is a whole line appended."""

    def __init__(self, folder: Path, known: tuple[str, ...]) -> None:
        self.folder = folder
        self.known = known
        (folder / "sources").mkdir(parents=True, exist_ok=True)
        self._answers = (folder / "answers.jsonl").open("a", encoding="utf-8")
        self._sources = (folder / "sources.jsonl").open("a", encoding="utf-8")

    def answered(self, call_id: str, kind: str, system: str, user: str, answer: str) -> None:
        self._write(
            self._answers,
            {
                "call_id": call_id,
                "kind": kind,
                "request": request_digest(system, user),
                "answer": redact(answer, self.known),
            },
        )

    def failed(
        self, call_id: str, kind: str, system: str, user: str, rule: str, detail: str
    ) -> None:
        self._write(
            self._answers,
            {
                "call_id": call_id,
                "kind": kind,
                "request": request_digest(system, user),
                "failed": rule,
                "detail": detail,
            },
        )

    def source(self, url: str, purpose: str, status: int, content_type: str, body: bytes) -> None:
        """One fetched source. The URL is kept as the trace shows it, never whole: a path or
        a query may carry a signed or encoded credential. What the replay looks it up by is
        `source_key`, which does not need the URL's secret parts."""
        digest = hashlib.sha256(body).hexdigest()
        path = self.folder / "sources" / digest
        if not path.exists():
            path.write_bytes(body)
        self._write(
            self._sources,
            {
                "url": _shown(url, purpose),
                "key": source_key(url),
                "status": status,
                "content_type": content_type,
                "bytes": len(body),
                "sha256": digest,
            },
        )

    def close(
        self,
        *,
        started_at: str,
        mode: str,
        model: str,
        limits: Mapping[str, Any],
        trace: Path,
        profile: Path,
        llm: Mapping[str, Any] | None = None,
    ) -> None:
        self._answers.close()
        self._sources.close()
        # What a triage record is named by: the backend, the model, the endpoint and what
        # the owner adds to every request. The key is never here, and the values the owner
        # adds are masked as secrets are, for they may be one. A replay that then cannot
        # rebuild those names says so, which is better than keeping them.
        kept = None if llm is None else _masked_settings(llm, self.known)
        self._write(
            (self.folder / "meta.json").open("w", encoding="utf-8"),
            {
                "started_at": started_at,
                "mode": mode,
                "model": model,
                "llm": kept,
                "extra_body_kept": kept is None
                or kept.get("extra_body") == (llm or {}).get("extra_body"),
                "limits": dict(limits),
            },
        )
        shutil.copyfile(trace, self.folder / "trace.jsonl")
        shutil.copyfile(profile, self.folder / "profile.toml")

    @staticmethod
    def _write(handle: Any, record: Mapping[str, Any]) -> None:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()


class Session:
    """A recorded session as a replay reads it: answers by the digest of their question,
    sources by their URL, the trace, and what the run started with."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.meta: dict[str, Any] = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        self.answers: dict[tuple[str, str], deque[dict[str, Any]]] = defaultdict(deque)
        for line in (folder / "answers.jsonl").read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            self.answers[(record["kind"], record["request"])].append(record)
        self.sources: dict[str, dict[str, Any]] = {}
        for line in (folder / "sources.jsonl").read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            self.sources.setdefault(record["key"], record)
        self.trace: list[dict[str, Any]] = [
            json.loads(line)
            for line in (folder / "trace.jsonl").read_text(encoding="utf-8").splitlines()
            if line
        ]

    @classmethod
    def from_calls(
        cls, calls: list[dict[str, Any]], trace: list[dict[str, Any]], **meta: Any
    ) -> Session:
        """A session from what a harness recorded by hand: each call's system text, message
        and answer, the run's trace, and what the run started with. No folder is read."""
        session = cls.__new__(cls)
        session.folder = Path(".")
        session.meta = dict(meta)
        session.answers = defaultdict(deque)
        for call in calls:
            session.answers[
                (str(call["kind"]), request_digest(call["system"], call["user"]))
            ].append({"answer": call["answer"]})
        session.sources = {}
        session.trace = trace
        return session

    def take(self, kind: str, system: str, user: str) -> dict[str, Any] | None:
        """The next recorded answer to exactly this question, or None when there is none."""
        queue = self.answers.get((kind, request_digest(system, user)))
        return queue.popleft() if queue else None

    def source_for(self, url: str) -> dict[str, Any] | None:
        return self.sources.get(source_key(url))
