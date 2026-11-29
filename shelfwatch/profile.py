"""profile.toml: the one place instructions to the agent come from. It is read, never written.

The topic, the sources to watch and the schedule live here. Nothing a
document says can add a source, widen the topic or change the schedule.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

#: The arXiv API answers on one host; the PDFs of its entries are served on the other.
ARXIV_HOSTS = frozenset({"export.arxiv.org", "arxiv.org"})
ARXIV_API = "https://export.arxiv.org/api/query"


class ProfileError(Exception):
    """The profile cannot be used. The agent refuses to run on a guess."""


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    kind: str  # arxiv, feed, deadline


@dataclass(frozen=True)
class Profile:
    topic_name: str
    keywords: tuple[str, ...]
    contact: str
    sources: tuple[Source, ...]
    arxiv_query: str = ""
    arxiv_categories: tuple[str, ...] = ()
    arxiv_max_results: int = 25
    schedule: tuple[tuple[str, str], ...] = ()

    @property
    def allow_hosts(self) -> frozenset[str]:
        hosts: set[str] = set()
        for source in self.sources:
            if source.kind == "arxiv":
                hosts |= ARXIV_HOSTS
            else:
                hosts.add(_host(source.url))
        return frozenset(hosts)

    @property
    def feeds(self) -> tuple[Source, ...]:
        return tuple(source for source in self.sources if source.kind == "feed")

    @property
    def deadline_sources(self) -> tuple[Source, ...]:
        return tuple(source for source in self.sources if source.kind == "deadline")

    @property
    def arxiv(self) -> Source | None:
        return next((source for source in self.sources if source.kind == "arxiv"), None)

    def topic(self) -> dict[str, Any]:
        return {"name": self.topic_name, "keywords": list(self.keywords)}


def load(path: str | Path) -> Profile:
    path = Path(path)
    if not path.is_file():
        raise ProfileError(f"no profile at {path}: start from profile.example.toml")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ProfileError(f"{path} is not valid TOML: {error}") from error

    topic = _table(data.get("topic"), "topic")
    name = _text(topic, "name", "topic")
    if not name:
        raise ProfileError("[topic] needs a name")
    keywords = tuple(
        word.lower().strip() for word in _texts(topic, "keywords", "topic") if word.strip()
    )
    if not keywords:
        raise ProfileError("[topic] needs at least one keyword")
    owner = _table(data.get("owner", {}), "owner")
    contact = (_text(owner, "user_agent_contact", "owner", "") or "").strip()
    if "@" not in contact:
        raise ProfileError("[owner] needs user_agent_contact: arXiv asks for a contact")

    sources: list[Source] = []
    tables = _table(data.get("sources", {}), "sources")
    for entry in _tables(tables.get("feeds", []), "sources.feeds")[:3]:
        sources.append(_source(entry, "feed", path))
    for entry in _tables(tables.get("deadlines", []), "sources.deadlines")[:3]:
        sources.append(_source(entry, "deadline", path))
    arxiv_query, arxiv_categories, arxiv_max = "", (), 25
    arxiv = tables.get("arxiv") or []
    for entry in _tables(arxiv if isinstance(arxiv, list) else [arxiv], "sources.arxiv")[:1]:
        # The arXiv API is asked at its own address unless the profile names another.
        sources.append(_source({**entry, "url": entry.get("url") or ARXIV_API}, "arxiv", path))
        arxiv_query = (_text(entry, "query", "sources.arxiv", "") or "").strip()
        arxiv_categories = tuple(
            c.strip() for c in _texts(entry, "categories", "sources.arxiv") if c.strip()
        )
        arxiv_max = _whole(entry, "max_results", "sources.arxiv", 25)
        if not arxiv_query and not arxiv_categories:
            raise ProfileError("[sources.arxiv] needs a query or categories")
    if not sources:
        raise ProfileError(
            "no sources: give one of [sources.arxiv], [[sources.feeds]] or [[sources.deadlines]]"
        )

    table = _table(data.get("schedule", {}), "schedule")
    schedule = tuple(
        (name, _text(table, name, "schedule") or "") for name in ("watch", "brief") if name in table
    )
    for scheduled, value in schedule:
        if len(value.split()) != 5:
            raise ProfileError(f"schedule.{scheduled} must be a cron expression with five fields")

    profile = Profile(
        topic_name=topic["name"],
        keywords=keywords,
        contact=contact,
        sources=tuple(sources),
        arxiv_query=arxiv_query,
        arxiv_categories=arxiv_categories,
        arxiv_max_results=max(1, min(arxiv_max, 100)),
        schedule=schedule,
    )
    return profile


def _table(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProfileError(f"{where} must be a table")
    return value


def _tables(value: Any, where: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ProfileError(f"{where} must be a list of tables")
    return value


def _text(table: dict[str, Any], name: str, where: str, default: str | None = None) -> str | None:
    value = table.get(name, default)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProfileError(f"{where}.{name} must be text, not {type(value).__name__}")
    return value


def _texts(table: dict[str, Any], name: str, where: str) -> list[str]:
    value = table.get(name, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ProfileError(f"{where}.{name} must be a list of text")
    return value


def _whole(table: dict[str, Any], name: str, where: str, default: int) -> int:
    value = table.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProfileError(f"{where}.{name} must be a whole number, not {type(value).__name__}")
    return value


def _source(entry: dict[str, Any], kind: str, path: Path) -> Source:
    url = str(entry.get("url", "")).strip()
    name = str(entry.get("name", "")).strip() or f"{kind}-{_host(url)}"
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ProfileError(
            f"{path}: the {kind} source {name!r} needs an https URL without user information"
        )
    return Source(name=name, url=url, kind=kind)


def _host(url: str) -> str:
    host = urlsplit(url).hostname or ""
    return host.lower()


def arxiv_url(profile: Profile) -> str:
    """The arXiv API request for the profile: categories and query, newest first."""
    terms = [f"cat:{category}" for category in profile.arxiv_categories]
    query = profile.arxiv_query.strip()
    search = " OR ".join(terms) if terms else ""
    if query:
        search = f"({search}) AND ({query})" if search else query
    from urllib.parse import urlencode

    return "https://export.arxiv.org/api/query?" + urlencode(
        {
            "search_query": search,
            "start": 0,
            "max_results": profile.arxiv_max_results,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }
    )
