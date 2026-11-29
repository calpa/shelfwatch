"""What a second review found in the feed workflow, each with the test that failed before
the fix. One run per test, on a transport that stands in for the network; no DNS is asked."""

import asyncio
import ipaddress
import json
from urllib.parse import urlsplit

import httpx
import pytest

from shelfwatch.config import download_ref
from shelfwatch.demo import fixture_pdf
from shelfwatch.fetch import Fetcher, FetchError
from shelfwatch.pipeline import Paper, Profile, execute, plain
from shelfwatch.run import Run
from shelfwatch.trace import verify

PUBLIC = "93.184.216.34"
PDF = "https://papers.example.org/1.pdf"


async def everywhere(url: str) -> tuple[str, ...]:
    """A name is a public address and a literal is itself."""
    host = urlsplit(url).hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return (PUBLIC,)
    return (host,)


def run(settings, profile: Profile, transport, **options) -> int:
    return asyncio.run(
        execute(settings, profile, transport=transport, resolver=everywhere, **options)
    )


def atom(*entries: tuple[str, str, str, list[str] | None]) -> bytes:
    """An Atom feed; each entry is (id, title, summary, PDF links or None)."""
    items = "".join(
        f"<entry><id>{identifier}</id><title>{title}</title><summary>{summary}</summary>"
        + "".join(
            f'<link rel="related" type="application/pdf" href="{pdf}"/>' for pdf in pdfs or []
        )
        + "</entry>"
        for identifier, title, summary, pdfs in entries
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom"><title>t</title><id>urn:t</id>'
        f"<updated>2026-11-28T00:00:00Z</updated>{items}</feed>"
    ).encode()


def rss(*items: bytes | str) -> bytes:
    """An RSS 2.0 feed without GUIDs; each item is the XML of one <item>."""
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>Journal</title>'
        "<link>https://journal.example.org/rss</link><description>d</description>"
        + "".join(items)
        + "</channel></rss>"
    )


def item(title: str, link: str, description: str, pdf: str | None = PDF) -> str:
    enclosure = f'<enclosure url="{pdf}" type="application/pdf" length="465"/>' if pdf else ""
    return (
        f"<item><title>{title}</title><link>{link}</link>"
        f"<description>{description}</description>{enclosure}</item>"
    )


def serve(responses: dict[str, httpx.Response | bytes], types: dict[str, str] | None = None):
    """A transport that answers recorded URLs and refuses every other one. Remembers the asks."""
    types = types or {}
    asked: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        url = str(request.url)
        if url not in responses:
            return httpx.Response(404)
        recorded = responses[url]
        if isinstance(recorded, httpx.Response):
            return recorded
        media = types.get(
            url, "application/pdf" if url.endswith(".pdf") else "application/atom+xml"
        )
        return httpx.Response(200, content=recorded, headers={"Content-Type": media})

    return httpx.MockTransport(handle), asked


def with_pdf(responses: dict) -> dict:
    return {PDF: fixture_pdf(), **responses}


def watching(*feeds: str, hosts: tuple[str, ...] = ("papers.example.org",)) -> Profile:
    return Profile(tuple(feeds), hosts, ("citations",))


def titles(settings) -> list[str]:
    return sorted(
        json.loads(path.read_text())["title"]
        for path in (settings.library_root / "entries").glob("*.json")
    )


def pending(settings) -> list[dict]:
    path = settings.library_root / "index.json"
    return json.loads(path.read_text())["pending"] if path.exists() else []


# -- scheduling ------------------------------------------------------------------------


def test_a_long_feed_cannot_hide_a_paper_behind_an_unused_slot(settings):
    """Each feed had a fixed share. A 40-entry feed was cut at 25 while the other left 20 slots."""
    broad = "https://broad.example.org/atom"
    short = "https://short.example.org/atom"
    entries = [
        (f"urn:b:{number}", f"Catalogue {number}", "Seasonal plants.", None) for number in range(40)
    ]
    entries[26] = ("urn:b:26", "Citation practice", "Citations are checked.", [PDF])
    short_entries = [
        (f"urn:s:{number}", f"Garden {number}", "Seasonal plants.", None) for number in range(5)
    ]
    transport, _ = serve(with_pdf({broad: atom(*entries), short: atom(*short_entries)}))
    assert run(settings, watching(broad, short), transport) == 0
    assert titles(settings) == ["Citation practice"]


def test_the_cap_still_holds_over_all_feeds_together(settings):
    broad = "https://broad.example.org/atom"
    other = "https://other.example.org/atom"
    feed = atom(*[(f"urn:{number}", f"Paper {number}", "Citations.", None) for number in range(45)])
    transport, asked = serve({broad: feed, other: feed})
    run(settings, Profile((broad, other), (), ("citations",)), transport)
    # 50 candidates are examined, not the 90 the two feeds hold between them.
    (trace,) = settings.trace_dir.glob("*.jsonl")
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    triaged = [row for row in rows if row["event"] == "candidate.state"]
    assert sum(row["data"]["state"] == "relevant" for row in triaged) == 50
    assert verify(trace).ok and len(asked) == 2


# -- the address a connection uses -------------------------------------------------------


def test_a_real_connection_goes_to_the_address_the_policy_approved(settings):
    """DNS rebinding: the host answered with a public address when the policy looked."""
    seen = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["host"] = request.headers.get("host")
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(
            200, content=fixture_pdf(), headers={"Content-Type": "application/pdf"}
        )

    url = "https://papers.example.org/papers/1.pdf"

    async def scenario():
        async with Run(settings, allowed_hosts={"papers.example.org"}, resolver=everywhere) as run:
            fetcher = Fetcher(run, transport=httpx.MockTransport(handle), pin=True)
            got = await fetcher.get(url, "pdf")
            await fetcher.aclose()
        return run, got

    run_, got = asyncio.run(scenario())
    assert seen["url"] == f"https://{PUBLIC}/papers/1.pdf"
    assert seen["host"] == "papers.example.org"
    assert seen["sni"] == "papers.example.org"
    assert got.url == url and got.sha256  # the trace and the record keep the name
    calls = [json.loads(line)["data"] for line in run_.trace.path.read_text().splitlines()]
    assert [c["target"] for c in calls if c.get("tool") == "fetch.get" and "call_id" in c] == [
        download_ref(url)
    ]


def test_a_transport_handed_in_sees_the_url_as_it_was_asked(settings):
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"<html></html>", headers={"Content-Type": "text/html"})

    async def scenario():
        async with Run(settings, allowed_hosts={"papers.example.org"}, resolver=everywhere) as run:
            fetcher = Fetcher(run, transport=httpx.MockTransport(handle))
            await fetcher.get("https://papers.example.org/page", "page")
            await fetcher.aclose()

    asyncio.run(scenario())
    assert seen == ["https://papers.example.org/page"]


def test_a_host_that_resolves_to_nothing_is_a_named_failure(settings):
    async def nowhere(url: str) -> tuple[str, ...]:
        return ()

    async def scenario():
        async with Run(settings, allowed_hosts={"papers.example.org"}, resolver=nowhere) as run:
            fetcher = Fetcher(
                run, transport=httpx.MockTransport(lambda request: httpx.Response(200))
            )
            with pytest.raises(FetchError) as failed:
                await fetcher.get("https://papers.example.org/page", "page")
            await fetcher.aclose()
        return failed.value

    error = asyncio.run(scenario())
    assert error.rule == "dns"


# -- identity ---------------------------------------------------------------------------


def test_an_article_two_feeds_share_is_filed_once(settings):
    journal = "https://journal.example.org/rss"
    research = "https://research.example.org/rss"
    article = item("Citation practice", "https://journal.example.org/articles/123", "Citations.")
    transport, _ = serve(with_pdf({journal: rss(article), research: rss(article)}))
    assert run(settings, watching(journal, research), transport) == 0
    assert titles(settings) == ["Citation practice"]


def test_an_explicit_id_stays_scoped_to_its_feed(settings):
    first, second = "urn:same:1", "urn:same:1"
    a = Paper.from_entry({"id": first, "title": "T", "summary": "S"}, "https://a.example.org/f")
    b = Paper.from_entry({"id": second, "title": "T", "summary": "S"}, "https://b.example.org/f")
    assert a.key != b.key  # a feed's own ID need not be unique in the world


# -- PDF links and what could not be filed ----------------------------------------------


def test_an_unapproved_first_pdf_link_does_not_block_the_approved_one(settings):
    mirror = "https://mirror.example.org/1.pdf"
    feed = "https://feed.example.org/atom"
    transport, asked = serve(
        with_pdf(
            {
                feed: atom(
                    (
                        "urn:m:1",
                        "Citation practice",
                        "Citations are checked.",
                        [mirror, PDF],
                    )
                )
            }
        )
    )
    assert run(settings, watching(feed), transport) == 0
    assert titles(settings) == ["Citation practice"]
    assert [str(request.url) for request in asked if "mirror" in str(request.url)] == []
    assert pending(settings) == []


def test_pending_does_not_outlive_the_filing(settings):
    feed = "https://feed.example.org/atom"
    without = with_pdf(
        {feed: atom(("urn:p:1", "Citation practice", "Citations are checked.", None))}
    )
    transport, _ = serve(without)
    assert run(settings, watching(feed), transport) == 0
    assert [item_["reason"] for item_ in pending(settings)] == ["entry has no PDF link"]
    assert not (settings.library_root / "review").exists()  # nothing there for a person to decide
    # The feed finds its PDF: the paper is filed and the list says so by being empty.
    transport, _ = serve(
        with_pdf({feed: atom(("urn:p:1", "Citation practice", "Citations are checked.", [PDF]))})
    )
    assert run(settings, watching(feed), transport) == 0
    assert titles(settings) == ["Citation practice"]
    assert pending(settings) == []


def test_a_later_copy_with_a_pdf_is_filed_and_leaves_nothing_pending(settings):
    first = "https://first.example.org/rss"
    second = "https://second.example.org/rss"
    article = "https://journal.example.org/articles/123"
    transport, _ = serve(
        with_pdf(
            {
                first: rss(item("Citation practice", article, "Citations are checked.", None)),
                second: rss(item("Citation practice", article, "Citations are checked.")),
            }
        )
    )
    assert run(settings, watching(first, second), transport) == 0
    assert titles(settings) == ["Citation practice"] and pending(settings) == []
    assert not (settings.library_root / "review").exists()


# -- reading a feed ---------------------------------------------------------------------


def test_a_literal_bracket_in_a_plain_summary_does_not_cut_the_text():
    """`x<y, p<0.05 and q>r` was read as one tag and everything inside it dropped."""
    text = "Citations: x<y, p<0.05 and q>r in Table 2. Done."
    assert plain(text) == text
    assert plain("<p>We compare a<b and c>d.</p>") == "We compare ad."  # as a browser reads it
    assert plain("We sanitise <script tags. Citations follow.") == (
        "We sanitise <script tags. Citations follow."
    )


def test_a_parent_relative_base_resolves_against_the_final_url(settings):
    feed = "https://example.org/catalog/recent/feed.xml"
    body = (
        '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" xml:base="../assets/"'
        "><title>t</title><id>urn:t</id><entry><id>urn:x:1</id><title>Citation practice</title>"
        "<summary>Citations are checked.</summary>"
        '<link rel="related" type="application/pdf" href="paper.pdf"/></entry></feed>'
    )
    transport, asked = serve(
        {feed: body, "https://example.org/catalog/assets/paper.pdf": fixture_pdf()}
    )
    profile = Profile((feed,), ("example.org",), ("citations",))
    assert run(settings, profile, transport) == 0
    assert titles(settings) == ["Citation practice"]
    assert [str(request.url) for request in asked] == [
        feed,
        "https://example.org/catalog/assets/paper.pdf",
    ]


def test_a_charset_declared_by_the_server_is_honoured(settings):
    feed = "https://example.org/rss"
    body = rss(item("Café citations", "https://example.org/a/1", "Résumé: citations.")).encode(
        "windows-1252"
    )
    response = httpx.Response(
        200, content=body, headers={"Content-Type": "application/rss+xml; charset=windows-1252"}
    )
    transport, _ = serve(with_pdf({feed: response}))
    assert (
        run(
            settings,
            Profile((feed,), ("example.org", "papers.example.org"), ("citations",)),
            transport,
        )
        == 0
    )
    assert titles(settings) == ["Café citations"]


# -- the exit code ----------------------------------------------------------------------


def test_a_run_that_lost_a_source_says_so_in_its_exit_code(settings):
    good = "https://good.example.org/atom"
    gone = "https://gone.example.org/atom"
    transport, _ = serve(
        with_pdf({good: atom(("urn:g:1", "Citation practice", "Citations.", [PDF]))})
    )
    assert run(settings, watching(good, gone), transport) == 1
    assert titles(settings) == ["Citation practice"]  # the work that could be done was done
    (trace,) = settings.trace_dir.glob("*.jsonl")
    assert verify(trace).ok
