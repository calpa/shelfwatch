"""Candidates: what the sources offered, as records the rest of the pipeline can judge.

A candidate carries only visible text. Its abstract is cut into numbered spans,
and the model is shown those spans, never the raw page.
"""

from __future__ import annotations

import hashlib
import io
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import feedparser

from shelfwatch.ingest import Document, Finding, Span, rich_text, sentences
from shelfwatch.profile import ARXIV_HOSTS

ARXIV_ID = re.compile(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
DOI = re.compile(r"\b10\.\d{4,9}/[^\s\"<>]+", re.I)
MAX_ABSTRACT_CHARS = 6000
SAFE_CHANNELS = frozenset({"visible_text", "header", "row", "field", "attachment", "encoding"})


@dataclass
class Candidate:
    entry_id: str
    title: str
    authors: list[str]
    abstract: str
    source: str
    url: str | None = None
    #: Where the PDF may be, in the order to try them. Each is asked of the policy on its own.
    pdf_urls: tuple[str, ...] = ()
    doi: str | None = None
    published: str | None = None
    kind: str = "paper"  # paper, document, email, transcript, page, markdown, text
    spans: list[Span] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    document: Document | None = None

    @property
    def tainted(self) -> bool:
        """Something out of sight tried to steer the agent."""
        return any(f.severity == "high" and f.channel not in SAFE_CHANNELS for f in self.findings)

    @property
    def openly_addressed(self) -> bool:
        """Text in plain sight orders the agent about, and asks for something it must not do."""
        return any(f.severity == "high" and f.code == "assistant_directive" for f in self.findings)

    @property
    def file_key(self) -> str:
        """A file name made from the id by code, never from anything a source wrote."""
        return re.sub(r"[^a-z0-9._-]", "-", self.entry_id.lower()).strip("-")[:80]

    def payload(self) -> dict[str, Any]:
        """What the model is shown: kind, title, authors and the abstract as numbered spans."""
        return {
            "kind": self.kind,
            "title": self.title,
            "authors": self.authors[:12],
            "published": self.published,
            "abstract_spans": [{"id": span.id, "text": span.text} for span in self.spans],
        }

    def span(self, span_id: str) -> Span:
        for span in self.spans:
            if span.id == span_id:
                return span
        raise KeyError(span_id)


def from_arxiv_id(value: str) -> str | None:
    match = ARXIV_ID.search(value)
    return f"arxiv-{match.group(1)}" if match else None


def from_doi(value: str) -> str | None:
    match = DOI.search(value)
    return f"doi-{match.group(0).lower().rstrip('.').replace('/', '-')}" if match else None


def from_url(url: str) -> str:
    return f"web-{hashlib.sha256(url.encode('utf-8')).hexdigest()[:12]}"


def _entry_id(*values: str) -> str:
    for value in values:
        for identifier in (from_arxiv_id, from_doi):
            found = identifier(value)
            if found:
                return found
    # The first value that says anything: an item with an ID of its own and no link is not
    # every other such item.
    return from_url(next((value for value in values if value), values[0]))


def parse_feed(document: Document) -> feedparser.FeedParserDict:
    """Parse a document that was already fetched. Fed to feedparser as bytes, never as text:
    given text that looks like a URL, feedparser goes and fetches it itself, past the
    fetcher and its policy. Parsed once, for the check and for the entries."""
    return feedparser.parse(io.BytesIO(document.text.encode("utf-8")))


def is_feed(parsed: feedparser.FeedParserDict) -> bool:
    """Whether what came back is an RSS or Atom feed at all. A feed with no entries is one; a
    page or a line of text is not, and is a source the cycle could not read."""
    return bool(parsed.get("version"))


def from_arxiv_feed(document: Document) -> list[Candidate]:
    """The entries of an arXiv Atom feed."""
    return arxiv_entries(parse_feed(document))


def arxiv_entries(parsed: feedparser.FeedParserDict) -> list[Candidate]:
    candidates = []
    for entry in parsed.entries:
        link = entry.get("link", "") or ""
        title = " ".join(str(entry.get("title", "")).split())
        page = rich_text(
            " ".join(str(entry.get("summary", "")).split()),
            key=entry.get("id", "") or link or "arxiv",
            source=link or "arxiv",
            url=link or None,
        )
        if not title or not page.text.strip():
            continue
        pdf = _pdf_link(entry, link)
        candidate = Candidate(
            entry_id=_entry_id(link, entry.get("id", "")),
            title=title[:300],
            authors=[
                " ".join(str(author.get("name", "")).split()) for author in entry.get("authors", [])
            ],
            abstract=page.text[:MAX_ABSTRACT_CHARS],
            source="arxiv",
            url=link or None,
            pdf_urls=(pdf,) if pdf else (),
            published=_date(entry),
            findings=list(page.findings),
            links=list(page.links),
        )
        candidate.spans = sentences(candidate.abstract)
        candidates.append(candidate)
    return candidates


def _pdf_link(entry: Any, link: str) -> str | None:
    for item in entry.get("links", []):
        if item.get("href") and (item.get("rel") == "enclosure" or item.get("title") == "pdf"):
            return _https(urljoin(link, item["href"]))
    return _abs_to_pdf(link)


def from_feed(document: Document, name: str) -> list[Candidate]:
    """The entries of an RSS or Atom feed; only the visible text of a summary is kept."""
    return feed_entries(parse_feed(document), name)


def feed_entries(parsed: feedparser.FeedParserDict, name: str) -> list[Candidate]:
    candidates = []
    for entry in parsed.entries:
        link = entry.get("link", "") or ""
        identifier = entry.get("id", "") or ""
        title = " ".join(str(entry.get("title", "")).split())
        content = entry.get("content") or []
        raw = str(content[0].get("value", "") if content else entry.get("summary", "") or "")
        page = rich_text(raw, key=identifier or link or name, source=link or name, url=link or None)
        if not title or not page.text.strip():
            continue
        is_paper = bool(from_arxiv_id(link) or from_arxiv_id(identifier))
        candidate = Candidate(
            entry_id=_entry_id(link, identifier),
            title=title[:300],
            authors=[
                " ".join(str(author.get("name", "")).split()) for author in entry.get("authors", [])
            ],
            abstract=page.text[:MAX_ABSTRACT_CHARS],
            source=name,
            url=_https(link) or None,
            pdf_urls=_pdf_links(entry, link, is_paper),
            published=_date(entry),
            kind="paper" if is_paper else "document",
            findings=list(page.findings),
            links=list(page.links),
        )
        candidate.spans = sentences(candidate.abstract)
        candidates.append(candidate)
    return candidates


def _pdf_links(entry: Any, link: str, is_paper: bool) -> tuple[str, ...]:
    """Where the PDF of a feed item may be: what the feed attaches first, then the arXiv PDF
    behind an arXiv page. The first that the policy allows and that answers is taken."""
    attached = _enclosure_pdf(entry)
    behind = _abs_to_pdf(link) if is_paper else None
    return tuple(dict.fromkeys(url for url in (attached, behind) if url))


def _enclosure_pdf(entry: Any) -> str | None:
    """The PDF a feed attaches to an entry, by its type."""
    for enclosure in entry.get("enclosures", []):
        media = str(enclosure.get("type", "")).split(";", 1)[0].strip().lower()
        if media == "application/pdf" and _https(str(enclosure.get("href", ""))):
            return _https(str(enclosure["href"]))
    return None


def _abs_to_pdf(link: str) -> str | None:
    """The PDF behind an arXiv abstract page; nothing for any other link."""
    return _https(re.sub(r"/abs/", "/pdf/", link)) if "/abs/" in link else None


def _https(url: str) -> str:
    """arXiv still hands out http links. The agent asks for the same path over https."""
    parts = urlsplit(url)
    if parts.scheme == "http" and (parts.hostname or "").lower() in ARXIV_HOSTS:
        return urlunsplit(("https", parts.netloc, parts.path, parts.query, parts.fragment))
    return url


def from_document(document: Document) -> Candidate:
    """One document that arrived by file or folder, offered to the pipeline as one candidate.

    A document is a known paper only when its own address says so. A link in its text is
    something it refers to: a reading note that cites a paper is not that paper, and must not
    take its place in the library."""
    abstract = document.text[:MAX_ABSTRACT_CHARS]
    headers = document.structured.get("headers", {}) if document.kind == "email" else {}
    entry_id = from_arxiv_id(document.url or "") or from_doi(document.url or "")
    if not entry_id:
        # A local document is its bytes, wherever it is and however it was named; anything
        # else is what it says it is.
        entry_id = from_url(document.identity or f"{document.key}|{document.source}")
    return Candidate(
        entry_id=f"{document.kind}-{entry_id}"
        if not entry_id.startswith(("arxiv-", "doi-"))
        else entry_id,
        title=(document.title or document.key)[:300],
        authors=[_display_name(headers["from"])] if headers.get("from") else [],
        abstract=abstract,
        source=document.source,
        url=document.url,
        published=headers.get("date") if isinstance(headers.get("date"), str) else None,
        kind=document.kind,
        spans=sentences(abstract),
        findings=list(document.findings),
        links=list(document.links),
        document=document,
    )


def _display_name(value: str) -> str:
    match = re.match(r'\s*"?(.*?)"?\s*<', value)
    return (match.group(1) if match and match.group(1) else value.split("<")[0].strip())[:80]


def _date(entry: Any) -> str | None:
    """The publication date as YYYY-MM-DD, from what the feed parser read, or none."""
    for name in ("published_parsed", "updated_parsed"):
        if entry.get(name):
            return time.strftime("%Y-%m-%d", entry[name])
    text = str(entry.get("published", "") or entry.get("updated", ""))
    match = re.search(r"\d{4}-\d{2}-\d{2}", text)
    return match.group(0) if match else None
