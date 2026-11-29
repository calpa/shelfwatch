"""What a third review found in the pinned fetch and the feed workflow, each with its test."""

import asyncio
import ipaddress
import json
import os
import ssl
from urllib.parse import urlsplit

import certifi
import httpx
import pytest

from shelfwatch import events
from shelfwatch.config import Settings
from shelfwatch.demo import fixture_pdf
from shelfwatch.fetch import Fetcher, FetchError
from shelfwatch.pipeline import Profile, execute
from shelfwatch.run import Run
from shelfwatch.trace import verify

PUBLIC = "93.184.216.34"
PDF = "https://papers.example.org/1.pdf"


async def everywhere(url: str) -> tuple[str, ...]:
    host = urlsplit(url).hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return (PUBLIC,)
    return (host,)


def run(settings, profile: Profile, transport, resolver=everywhere) -> int:
    return asyncio.run(execute(settings, profile, transport=transport, resolver=resolver))


def rss(*items: str) -> str:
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


def serve(responses: dict, types: dict[str, str] | None = None):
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


def trace_rows(run: Run) -> list[dict]:
    return [json.loads(line) for line in run.trace.path.read_text().splitlines() if line]


def titles(settings) -> list[str]:
    return sorted(
        json.loads(path.read_text())["title"]
        for path in (settings.library_root / "entries").glob("*.json")
    )


def test_a_feed_a_server_labels_plain_text_is_read(settings):
    """The fetcher accepts `text/plain`; the parser alone disliked the label, and the feed
    was lost."""
    feed = "https://feed.example.org/rss"
    body = rss(item("Citation practice", "https://journal.example.org/a/1", "Citations."))
    transport, _ = serve({feed: body, PDF: fixture_pdf()}, {feed: "text/plain; charset=utf-8"})
    profile = Profile((feed,), ("journal.example.org", "papers.example.org"), ("citations",))
    assert run(settings, profile, transport) == 0
    assert titles(settings) == ["Citation practice"]


def test_an_internationalized_hostname_goes_on_the_wire_in_ascii(settings):
    seen = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["host"] = request.headers["host"]
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, content=b"<html></html>", headers={"Content-Type": "text/html"})

    async def scenario():
        async with Run(settings, allowed_hosts={"bücher.example.org"}, resolver=everywhere) as run:
            fetcher = Fetcher(run, transport=httpx.MockTransport(handle), pin=True)
            await fetcher.get("https://bücher.example.org/seite", "page")
            await fetcher.aclose()
        return run

    asyncio.run(scenario())
    assert seen["url"] == f"https://{PUBLIC}/seite"
    assert seen["host"] == "xn--bcher-kva.example.org"
    assert seen["sni"] == "xn--bcher-kva.example.org"


def test_an_address_that_cannot_be_reached_is_followed_by_the_next_approved_one(settings):
    addresses = ("2606:4700::1111", PUBLIC)
    seen = []

    async def dual_stack(url: str) -> tuple[str, ...]:
        return addresses

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "[2606:4700::1111]" or request.url.host == "2606:4700::1111":
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(200, content=b"<html></html>", headers={"Content-Type": "text/html"})

    async def scenario():
        async with Run(settings, allowed_hosts={"papers.example.org"}, resolver=dual_stack) as run:
            fetcher = Fetcher(run, transport=httpx.MockTransport(handle), pin=True)
            got = await fetcher.get("https://papers.example.org/page", "page")
            await fetcher.aclose()
        return run, got

    run_, got = asyncio.run(scenario())
    assert got.size == 13 and run_.budget.fetches == 1  # one fetch, one charge
    retries = [row for row in trace_rows(run_) if row["event"] == events.FETCH_ADDRESS_RETRY]
    assert [row["data"]["address"] for row in retries] == ["2606:4700::1111"]


def test_no_cookie_and_no_connection_is_carried_between_two_hosts_on_one_address(settings):
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        response = httpx.Response(
            200, content=b"<html></html>", headers={"Content-Type": "text/html"}
        )
        if request.headers["host"] == "first.example.org":
            response.headers["set-cookie"] = "session=abc; Path=/"
        return response

    async def scenario():
        async with Run(
            settings, allowed_hosts={"first.example.org", "second.example.org"}, resolver=everywhere
        ) as run:
            fetcher = Fetcher(run, transport=httpx.MockTransport(handle), pin=True)
            await fetcher.get("https://first.example.org/page", "page")
            await fetcher.get("https://second.example.org/page", "page")
            await fetcher.aclose()

    asyncio.run(scenario())
    assert [request.headers.get("cookie") for request in seen] == [None, None]
    assert all(request.headers["connection"] == "close" for request in seen)
    assert {request.headers["host"] for request in seen} == {
        "first.example.org",
        "second.example.org",
    }
    assert {request.url.host for request in seen} == {PUBLIC}


def test_an_ipv6_literal_keeps_its_brackets_in_the_host_header(settings):
    """`Host: 2606:4700::1111` without brackets is not an authority; servers that check
    refuse it, and the feed is lost."""
    seen = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen["host"] = request.headers["host"]
        seen["url"] = str(request.url)
        return httpx.Response(200, content=b"<html></html>", headers={"Content-Type": "text/html"})

    async def scenario():
        async with Run(settings, allowed_hosts={"2606:4700::1111"}, resolver=everywhere) as run:
            fetcher = Fetcher(run, transport=httpx.MockTransport(handle), pin=True)
            await fetcher.get("https://[2606:4700::1111]/feed", "page")
            await fetcher.aclose()

    asyncio.run(scenario())
    assert seen["host"] == "[2606:4700::1111]"
    assert seen["url"] == "https://[2606:4700::1111]/feed"


def test_the_owner_ca_setting_is_read_for_a_real_connection_only(tmp_path, monkeypatch):
    """No proxy comes from the environment, but the CA bundle still does when TLS is real:
    nothing is read for a sandboxed request, so a bad setting cannot stop the demo."""
    settings = Settings.load({}, tmp_path)
    built = []
    client = httpx.AsyncClient

    def spy(**kwargs):
        built.append(kwargs["verify"])
        return client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", spy)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "no-such-bundle.pem"))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path / "no-such-dir"))

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html></html>", headers={"Content-Type": "text/html"})

    async def scenario():
        async with Run(settings, allowed_hosts={"papers.example.org"}, resolver=everywhere) as run:
            offline = Fetcher(run, transport=httpx.MockTransport(handle))
            await offline.get("https://papers.example.org/page", "page")
            await offline.aclose()

            monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
            monkeypatch.delenv("SSL_CERT_DIR")
            real = Fetcher(run)
            assert real.client is not None  # the first request is what makes the client
            await real.aclose()

            monkeypatch.delenv("SSL_CERT_FILE")
            plain = Fetcher(run)
            assert plain.client is not None
            await plain.aclose()

    asyncio.run(scenario())
    assert built[0] is True and built[2] is True
    context = built[1]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


@pytest.mark.parametrize("setting", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_an_unreadable_ca_bundle_stops_https_and_costs_no_fetch(tmp_path, monkeypatch, setting):
    """The fetcher raised at its creation, before any source was read: an hourly job on a
    plain HTTP feed exited 1 without sending a request. A refusal that sends nothing must not
    spend the fetch unit either, or an HTTPS feed before an HTTP one starves it."""
    monkeypatch.setenv(setting, str(tmp_path / "no-such-roots"))
    other = "SSL_CERT_DIR" if setting == "SSL_CERT_FILE" else "SSL_CERT_FILE"
    monkeypatch.delenv(other, raising=False)
    sent = []

    async def fake_send(self, request, **options):
        sent.append(request.url.scheme)
        return httpx.Response(200, content=b"<html></html>", headers={"Content-Type": "text/html"})

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    settings = Settings.load({"RUN_MAX_FETCHES": "1"}, tmp_path)

    async def scenario():
        async with Run(settings, allowed_hosts={"papers.example.org"}, resolver=everywhere) as run:
            fetcher = Fetcher(run)  # nothing is read here: no request has been made yet
            with pytest.raises(FetchError, match="^tls") as failed:
                await fetcher.get("https://papers.example.org/page", "page")
            got = await fetcher.get("http://papers.example.org/page", "page")
            await fetcher.aclose()
        return run, got, failed.value

    run_, got, failed = asyncio.run(scenario())
    assert got.size == 13 and sent == ["http"]
    assert "no-such-roots" in failed.detail
    assert run_.budget.fetches == 1  # the refusal sent nothing and spent nothing
    refused = [
        row["data"]["rule"] for row in trace_rows(run_) if row["event"] == events.TOOL_FAILED
    ]
    assert refused == ["tls"]


def test_a_list_of_ca_directories_is_read_as_a_list(tmp_path, monkeypatch):
    """`SSL_CERT_DIR` may name more than one directory. The list was checked as one path, and
    every HTTPS request of such an owner was refused."""
    from shelfwatch.fetch import source_tls_context

    first, second = tmp_path / "roots-a", tmp_path / "roots-b"
    first.mkdir()
    second.mkdir()
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", os.pathsep.join([str(first), str(second), ""]))
    assert isinstance(source_tls_context(), ssl.SSLContext)

    monkeypatch.setenv("SSL_CERT_DIR", os.pathsep.join([str(first), str(tmp_path / "no-such")]))
    with pytest.raises(OSError, match="no-such: not a directory"):
        source_tls_context()


def test_a_pdf_host_that_is_not_approved_is_traced_as_refused(settings):
    """The host check before a PDF request was silent: the refusal is now in the trace."""
    mirror = "https://mirror.example.org/1.pdf"
    feed = "https://feed.example.org/atom"
    body = (
        '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>'
        f"<entry><id>urn:m:1</id><title>Citation practice</title><summary>Citations.</summary>"
        f'<link rel="related" type="application/pdf" href="{mirror}"/></entry></feed>'
    )
    transport, asked = serve({feed: body.encode()})
    assert run(settings, Profile((feed,), (), ("citations",)), transport) == 0
    assert [str(request.url) for request in asked] == [feed]  # nothing went to the mirror
    (trace,) = settings.trace_dir.glob("*.jsonl")
    assert verify(trace).ok
    denied = [
        row["data"]
        for row in (json.loads(line) for line in trace.read_text().splitlines() if line)
        if row["event"] == events.POLICY_DENIED
    ]
    assert [(row["target"], row["rule"]) for row in denied] == [
        (mirror, "egress.host_not_allowlisted")
    ]
    index = json.loads((settings.library_root / "index.json").read_text())
    assert index["pending"][0]["reason"] == (
        "acquisition refused: https://mirror.example.org/1.pdf: egress.host_not_allowlisted"
    )


def test_a_ca_directory_that_cannot_be_searched_is_refused_where_the_bundle_is_read(
    tmp_path, monkeypatch
):
    """`SSL_CERT_DIR=/root:/etc/ssl/certs` under a service user: the first directory is
    there, and OpenSSL looks inside it only while verifying, passing over what it cannot
    read. It is refused where the bundle is read, before any context is made."""
    from shelfwatch.fetch import source_tls_context

    closed = tmp_path / "roots-closed"
    closed.mkdir()
    real = os.access
    monkeypatch.setattr(
        os, "access", lambda path, mode: real(path, mode) and os.fspath(path) != str(closed)
    )
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", str(closed))
    with pytest.raises(OSError, match="roots-closed: cannot be searched"):
        source_tls_context()
