"""Shared fixtures. Tests never touch the network: hosts resolve through a fake resolver."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from shelfwatch.config import Settings
from shelfwatch.fetch import Fetcher
from shelfwatch.library import LibraryWriter
from shelfwatch.mocknet import MockNet, no_lookup
from shelfwatch.model import MockModel, Model, model_for
from shelfwatch.profile import Profile, Source
from shelfwatch.run import Run
from shelfwatch.stages import Rule, mock_rules
from shelfwatch.watch import Pipeline

PUBLIC_ADDRESS = "93.184.216.34"

TOPIC = Profile(
    topic_name="Prompt injection and the security of LLM agents",
    keywords=("prompt injection", "jailbreak", "llm agent", "security"),
    contact="owner@example.org",
    sources=(
        Source(name="arXiv API", url="https://export.arxiv.org/api/query", kind="arxiv"),
        Source(name="NIST News", url="https://www.nist.gov/news-events/news/rss.xml", kind="feed"),
        Source(name="STALA 2027", url="https://stala-workshop.github.io/", kind="deadline"),
    ),
    arxiv_query='abs:"prompt injection"',
    arxiv_categories=("cs.CR",),
    arxiv_max_results=10,
)


@pytest.fixture
def settings(tmp_path):
    """Mock-mode settings with the library, state and traces inside the test's folder."""
    return Settings.load({}, tmp_path)


@pytest.fixture
def public_resolver():
    async def resolve(url: str) -> tuple[str, ...]:
        return (PUBLIC_ADDRESS,)

    return resolve


@pytest.fixture
def topic():
    return TOPIC


@pytest.fixture
def record(tmp_path):
    """Build a recorded network: `record({url: (content_type, body)})`. Every other URL is a 404."""

    def build(responses: Mapping[str, tuple[str, bytes]]) -> MockNet:
        folder = tmp_path / "fixtures"
        (folder / "recorded").mkdir(parents=True, exist_ok=True)
        rules = []
        for number, (url, (content_type, body)) in enumerate(responses.items()):
            file = f"recorded/{number}.bin"
            (folder / file).write_bytes(body)
            rules.append({"url": url, "match": "exact", "file": file, "content_type": content_type})
        (folder / "mocknet.json").write_text(
            json.dumps({"recorded_at": "2026-11-28T00:00:00Z", "rules": rules}), encoding="utf-8"
        )
        return MockNet(folder)

    return build


@pytest.fixture
def agent(settings):
    """`async with agent(network, profile, model=...) as a:` is a mock-mode run with its pipeline.

    `a.pipeline` is the agent, `a.run` the run, `a.net` the recorded network (it remembers the
    URLs it was asked for) and `a.library` the library root.
    """

    @asynccontextmanager
    async def open(network: MockNet, profile: Profile, *, model: Model | None = None):
        async with Run(settings, allowed_hosts=profile.allow_hosts, resolver=no_lookup) as run:
            fetcher = Fetcher(run, transport=network)
            try:
                pipeline = Pipeline(
                    run,
                    model or model_for(settings, rules=mock_rules(profile)),
                    profile,
                    fetcher,
                    LibraryWriter(run),
                )
                yield SimpleNamespace(
                    run=run,
                    pipeline=pipeline,
                    net=network,
                    library=settings.library_root,
                    settings=settings,
                )
            finally:
                await fetcher.aclose()

    return open


class Recording(MockModel):
    """The mock model, keeping every payload it was shown: a test checks what it never sees."""

    def __init__(self, rules: dict[str, Rule]) -> None:
        self.seen: list[tuple[str, str]] = []
        super().__init__({kind: _recorder(kind, rule, self.seen) for kind, rule in rules.items()})


def _recorder(kind: str, rule: Rule, seen: list[tuple[str, str]]) -> Rule:
    def recorded(payload: dict[str, Any]) -> dict[str, Any]:
        seen.append((kind, json.dumps(payload, ensure_ascii=False, sort_keys=True)))
        return rule(payload)

    return recorded


def recording_model(profile: Profile) -> Recording:
    return Recording(mock_rules(profile))


def library_text(root) -> str:
    """Everything written in the library, outside the review folder."""
    parts = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and "review" not in path.relative_to(root).parts:
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def review_text(root) -> str:
    parts = [
        path.read_text(encoding="utf-8")
        for path in sorted((root / "review").rglob("*"))
        if path.is_file()
    ]
    return "\n".join(parts)


def trace_records(run: Run) -> list[dict]:
    text = run.trace.path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.split("\n")[:-1]]


def flags(run: Run) -> list[dict]:
    return [e["data"] for e in trace_records(run) if e["event"] == "flag.raised"]


def tiny_pdf(*lines: str) -> bytes:
    """A one-page PDF that says `lines`, one under the other. Real enough for a text extractor."""
    content = "BT /F1 12 Tf 72 720 Td (" + ") Tj 0 -16 Td (".join(lines) + ") Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length "
        + str(len(content)).encode()
        + b" >>\nstream\n"
        + content.encode("latin-1")
        + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def atom(*entries: tuple[str, str, str]) -> bytes:
    """An arXiv API answer. Each entry is (arXiv id, title, abstract)."""
    items = "".join(
        f"<entry><id>http://arxiv.org/abs/{identifier}</id><title>{title}</title>"
        f"<summary>{summary}</summary><published>2026-11-25T00:00:00Z</published>"
        f'<link title="pdf" href="https://arxiv.org/pdf/{identifier}" rel="related" '
        f'type="application/pdf"/>'
        f"<author><name>A. Author</name></author><author><name>B. Author</name></author></entry>"
        for identifier, title, summary in entries
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<feed xmlns="http://www.w3.org/2005/Atom">{items}</feed>'
    ).encode()


def rss(*items: tuple[str, str, str]) -> bytes:
    """An RSS 2.0 feed. Each item is (title, link, description)."""
    rows = "".join(
        f"<item><title>{title}</title><link>{link}</link><description>{description}</description>"
        f'<guid isPermaLink="false">{link}</guid>'
        f"<pubDate>Fri, 27 Nov 2026 09:00:00 EST</pubDate></item>"
        for title, link, description in items
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>Test feed</title>'
        "<link>https://www.nist.gov/news-events/news/rss.xml</link>"
        f"<description>For tests</description>{rows}</channel></rss>"
    ).encode()


def cfp(*lines: str) -> bytes:
    """A call-for-papers page with one paragraph per line."""
    body = "".join(f"<p>{line}</p>" for line in lines)
    return f"<html><body><h1>STALA 2027</h1><h2>Important dates</h2>{body}</body></html>".encode()
