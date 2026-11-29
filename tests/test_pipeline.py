import json

from shelfwatch.cli import main
from shelfwatch.demo import fixture_pdf
from shelfwatch.trace import verify


def test_demo_files_source_evidence_and_deduplicates(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["run", "--once", "--demo", "--trigger", "schedule"], environ={}) == 0
    library = tmp_path / "library"
    (entry_path,) = (library / "entries").glob("*.json")
    entry = json.loads(entry_path.read_text())
    assert entry["quote"] == "Verified citations let readers check the source text."
    assert (library / entry["pdf"]).read_bytes() == fixture_pdf()
    assert entry["quote"] in (library / entry["note"]).read_text()
    (brief,) = (library / "briefs").glob("*.md")
    assert entry["quote"] in brief.read_text()
    assert main(["run", "--once", "--demo"], environ={}) == 0
    assert list((library / "entries").glob("*.json")) == [entry_path]
    assert list((library / "briefs").glob("*.md")) == [brief]
    traces = list((tmp_path / "traces").glob("*.jsonl"))
    assert len(traces) == 2 and all(verify(path).ok for path in traces)
    decisions = {
        row["data"].get("reason")
        for path in traces
        for row in map(json.loads, path.read_text().splitlines())
    }
    assert "already filed" in decisions and "no configured topic word matched" in decisions


def test_untrusted_feed_cannot_choose_a_new_host(settings):
    import asyncio

    import httpx

    from shelfwatch.demo import FEED, PROFILE
    from shelfwatch.pipeline import execute

    requested = []

    def handle(request):
        requested.append(request.url.host)
        body = FEED.replace(b"http://127.0.0.1/paper.pdf", b"https://other.invalid/paper.pdf")
        return httpx.Response(200, content=body, headers={"Content-Type": "application/atom+xml"})

    assert asyncio.run(execute(settings, PROFILE, transport=httpx.MockTransport(handle))) == 0
    assert requested == ["127.0.0.1"]
    assert not (settings.library_root / "entries").exists()
    # What could not be filed is listed in the index, rebuilt on every run: it is not a
    # note for the person to decide, so it cannot outlive the filing of the paper.
    index = json.loads((settings.library_root / "index.json").read_text())
    assert [item["reason"] for item in index["pending"]] == [
        "acquisition refused: https://other.invalid/paper.pdf: egress.host_not_allowlisted"
    ]
    (trace,) = settings.trace_dir.glob("*.jsonl")
    assert verify(trace).ok and "egress.host_not_allowlisted" in trace.read_text()


def test_redaction_preserves_structured_entry(settings):
    import asyncio

    import httpx

    from shelfwatch.demo import FEED, PROFILE, fixture_pdf
    from shelfwatch.pipeline import execute

    marker = b"-----BEGIN " + b"PRIVATE KEY-----"
    source = FEED.replace(b"let readers check the source text.", marker + b" demo text.")

    def respond(request):
        if request.url.path == "/feed.xml":
            return httpx.Response(
                200, content=source, headers={"Content-Type": "application/atom+xml"}
            )
        return httpx.Response(
            200, content=fixture_pdf(), headers={"Content-Type": "application/pdf"}
        )

    assert asyncio.run(execute(settings, PROFILE, transport=httpx.MockTransport(respond))) == 0
    (record,) = (settings.library_root / "entries").glob("*.json")
    assert "[REDACTED]" in json.loads(record.read_text())["quote"]
    (brief,) = (settings.library_root / "briefs").glob("*.md")
    assert "REDACTED" in brief.read_text() and "demo text" not in brief.read_text()


def test_fair_feeds_and_a_later_usable_rss_copy(settings):
    import asyncio

    import httpx

    from shelfwatch.demo import fixture_pdf
    from shelfwatch.pipeline import Profile, execute, plain

    assert plain("<p>topic<br>citations</p><p>new material</p>") == "topic citations new material"
    source_url = "http://127.0.0.1/rss"
    profile = Profile((source_url, "http://127.0.0.1/second"), (), ("citations",))

    def feed(items):
        return f'<rss version="2.0"><channel><title>Feed</title>{items}</channel></rss>'

    article = "<title>Citations</title><link>/article</link><description>Study.</description>"
    without_pdf = f"<item>{article}</item>"
    with_pdf = f'<item>{article}<enclosure url="/paper.pdf" type="application/pdf"/></item>'
    ignored = (
        "<item><guid>other{id}</guid><title>Plants</title><description>Study.</description></item>"
    )
    fetched = []

    def respond(request):
        fetched.append(request.url.path)
        if request.url.path == "/rss":
            items = without_pdf + with_pdf + "".join(ignored.format(id=i) for i in range(50))
            return httpx.Response(
                200, text=feed(items), headers={"Content-Type": "application/rss+xml"}
            )
        if request.url.path == "/second":
            return httpx.Response(
                200,
                text=feed(with_pdf.replace("/article", "/article-2")),
                headers={"Content-Type": "application/rss+xml"},
            )
        return httpx.Response(
            200, content=fixture_pdf(), headers={"Content-Type": "application/pdf"}
        )

    for _ in range(2):
        assert asyncio.run(execute(settings, profile, transport=httpx.MockTransport(respond))) == 0
    assert fetched.count("/second") == 2
    assert len(list((settings.library_root / "entries").glob("*.json"))) == 2
    assert all(
        "Citations" in note.read_text() for note in (settings.library_root / "review").glob("*.md")
    )


def test_real_feed_run_disables_loopback_in_no_key_mode(settings, monkeypatch):
    import asyncio

    from shelfwatch import pipeline
    from shelfwatch.pipeline import Profile, execute
    from shelfwatch.run import Run

    observed = []

    def run(*args, **kwargs):
        instance = Run(*args, **kwargs)
        observed.append(instance.policy.allow_loopback)
        return instance

    monkeypatch.setattr(pipeline, "Run", run)
    profile = Profile(("http://127.0.0.1/feed",), (), ("citations",))
    assert asyncio.run(execute(settings, profile)) == 1
    assert observed == [False]


def test_a_note_left_by_an_interrupted_filing_is_matched_apart_from_its_feed_line(
    settings, public_resolver
):
    """A run stopped after the note and before the entry. Another feed then carried the
    same paper: the note names the first feed, the comparison refused it, and the paper
    stayed unfiled through the mirror."""
    import asyncio

    import pytest

    from shelfwatch.library import AlreadyFiled, LibraryWriter
    from shelfwatch.pipeline import _new, _same_note
    from shelfwatch.run import Run

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            writer = LibraryWriter(run)
            writer.write_text("notes/p.md", "# T\n\n> Quote.\n\nFeed: https://first.example/f\n")
            mirror = "# T\n\n> Quote.\n\nFeed: https://mirror.example/f\n"
            _new(writer, "notes/p.md", mirror, run.known, apart_from=_same_note)  # the same note
            with pytest.raises(AlreadyFiled):
                _new(
                    writer,
                    "notes/p.md",
                    "# T\n\n> Another.\n\nFeed: https://mirror.example/f\n",
                    run.known,
                    apart_from=_same_note,
                )

    asyncio.run(scenario())


def test_a_note_that_is_not_text_is_not_the_same_note():
    """A note on disk that does not decode, damaged or written by another tool, raised out
    of the comparison. It cannot be shown to say the same thing: it is not the same note,
    so the paper is left for review and the note stays as it is."""
    from shelfwatch.pipeline import _same_note

    assert not _same_note(b"\xff\xfe# T\n", b"# T\n\n> Quote.\n")
    assert not _same_note(b"# T\n\n> Quote.\n", b"\xff\xfe# T\n")
