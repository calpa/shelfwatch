"""What a second review found in the paid triage and accounting, each with its test."""

import asyncio
import json

import httpx
import pytest

from shelfwatch.config import Settings
from shelfwatch.control import Stopped
from shelfwatch.model import ModelUnavailable, ask_json, completion_object
from shelfwatch.pipeline import _decision
from shelfwatch.run import Run
from shelfwatch.tools import TOOLS

LIVE = {
    "AGENT_MODE": "live",
    "LLM_BASE_URL": "https://model.invalid/v1",
    "LLM_MODEL": "fake-completions",
    "LLM_PRICE_IN_USD_PER_MTOK": "100",
    "LLM_PRICE_OUT_USD_PER_MTOK": "100",
}


def trace(run: Run) -> list[dict]:
    return [json.loads(line) for line in run.trace.path.read_text().splitlines() if line]


def test_a_decision_that_comes_twice_is_not_one_decision(tmp_path):
    """`{"decision":"file","decision":"skip"}` used to decode as skip and be cached as one."""
    with pytest.raises(ValueError, match="repeats the key"):
        completion_object('{"decision":"file","decision":"skip"}')
    assert completion_object('{"decision": "skip"}') == {"decision": "skip"}

    settings = Settings.load(LIVE, tmp_path)
    responses = iter(['{"decision":"file","decision":"skip"}', '{"decision":"review"}'])
    asked = []

    class FakeModel:
        name = "test"

        async def ask(self, *args):
            asked.append(args[1])
            return next(responses)

    async def scenario():
        async with Run(settings) as run:
            answer = await ask_json(run, FakeModel(), "test", "decide", {}, _decision)
        return run, answer

    run, answer = asyncio.run(scenario())
    assert answer == "review"  # asked again, not taken as a skip
    assert asked == ["test", "test"]  # the same question, twice
    flagged = [row for row in trace(run) if row["event"] == "flag.raised"]
    assert "repeats the key" in flagged[0]["data"]["detail"]


def test_two_unusable_answers_are_a_named_failure(tmp_path):
    settings = Settings.load(LIVE, tmp_path)
    responses = iter(['{"decision":"file","decision":"skip"}'] * 2)

    class FakeModel:
        name = "test"

        async def ask(self, *args):
            return next(responses)

    async def scenario():
        async with Run(settings) as run:
            with pytest.raises(ModelUnavailable) as failed:
                await ask_json(run, FakeModel(), "test", "decide", {}, _decision)
        return failed.value

    assert asyncio.run(scenario()).rule == "bad_answer"


def test_the_tool_inventory_names_the_guard_that_is_in_the_code():
    guard = TOOLS["llm.ask"].guard
    assert "Budget.reserve_llm" in guard and "Budget.commit_llm" in guard
    assert "debit_llm" not in guard


HOST = "https://papers.invalid"
NO_PDF = "<entry><id>urn:m:{}</id><title>{}</title><summary>Citations matter.</summary></entry>"


def _library(tmp_path, *, env=None, feeds: int = 1):
    """A workflow whose feed can change between runs. `env` picks the mode: live by default,
    with one model call per run and a model that answers `served["decision"]`; mock decides by
    the topic word every summary here has. `feeds` adds sources that answer 404."""
    from shelfwatch.demo import fixture_pdf
    from shelfwatch.pipeline import Profile, execute

    live = env is None or "LLM_BASE_URL" in env
    settings = Settings.load({**LIVE, "RUN_MAX_LLM_CALLS": "1"} if env is None else env, tmp_path)
    served = {"entries": NO_PDF.format(1, "Citation practice"), "decision": "file"}

    def feed(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".pdf"):
            return httpx.Response(
                200, content=fixture_pdf(), headers={"Content-Type": "application/pdf"}
            )
        if request.url.path == "/feed0.xml":
            entries = served["entries"]
        elif request.url.path == "/feed1.xml" and "entries1" in served:
            entries = served["entries1"]
        else:
            return httpx.Response(404)
        body = (
            '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>'
            + entries
            + "</feed>"
        )
        return httpx.Response(
            200, content=body.encode(), headers={"Content-Type": "application/atom+xml"}
        )

    def model(request: httpx.Request) -> httpx.Response:
        answer = json.dumps({"decision": served["decision"]})
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    async def resolve(url: str) -> tuple[str, ...]:
        return ("93.184.216.34",)

    profile = Profile(
        tuple(f"{HOST}/feed{number}.xml" for number in range(feeds)), (HOST,), ("citations",)
    )
    pdf_link = f'<link rel="related" type="application/pdf" href="{HOST}/1.pdf"/>'

    def run() -> int:
        return asyncio.run(
            execute(
                settings,
                profile,
                allow_paid=live,
                resolver=resolve,
                transport=httpx.MockTransport(feed),
                model_transport=httpx.MockTransport(model),
            )
        )

    def pending() -> list[str]:
        index = settings.library_root / "index.json"
        if not index.exists():
            return []
        return [item["title"] for item in json.loads(index.read_text())["pending"]]

    return run, pending, served, pdf_link, settings


def test_the_pending_list_no_longer_names_a_paper_once_it_is_filed_and_the_run_stops(tmp_path):
    """A review's case. The second run files the first paper and stops on the next paper's call:
    the list is written before that call, not after the loop it never leaves."""
    run, pending, served, pdf_link, settings = _library(tmp_path)
    assert run() == 0 and pending() == ["Citation practice"]

    served["entries"] = served["entries"].replace("</entry>", pdf_link + "</entry>")
    served["entries"] += (
        "<entry><id>urn:m:2</id><title>Garden catalogue</title><summary>Plants.</summary></entry>"
    )
    with pytest.raises(Stopped):
        run()
    (entry,) = (settings.library_root / "entries").glob("*.json")
    assert json.loads(entry.read_text())["title"] == "Citation practice"
    assert pending() == []
    newest = max(settings.trace_dir.glob("*.jsonl"), key=lambda path: path.stat().st_mtime_ns)
    reasons = [
        (row["data"]["state"], row["data"]["reason"])
        for row in (json.loads(line) for line in newest.read_text().splitlines() if line)
        if row["event"] == "candidate.state" and row["data"]["entry_id"].startswith("paper-")
    ]
    assert reasons[:2] == [
        ("relevant", "model classified paper as relevant"),
        ("acquiring", "model classified paper as relevant"),
    ]


def test_a_stopped_run_keeps_the_papers_it_did_not_reach_and_a_whole_run_rebuilds(tmp_path):
    run, pending, served, pdf_link, _ = _library(tmp_path)
    assert run() == 0 and pending() == ["Citation practice"]

    # A new paper comes first and is filed on the run's only call: the first paper is not
    # reached, and the run stops on its call. The list still names it.
    newcomer = (
        "<entry><id>urn:m:2</id><title>Garden catalogue</title><summary>Plants.</summary>"
        f"{pdf_link.replace('1.pdf', '2.pdf')}</entry>"
    )
    served["entries"] = newcomer + served["entries"]
    with pytest.raises(Stopped):
        run()
    assert pending() == ["Citation practice"]

    # A run that hears the whole feed and finds the paper gone drops it from the list.
    served["entries"] = newcomer
    assert run() == 0
    assert pending() == []


def test_a_paper_the_model_no_longer_wants_leaves_the_pending_list(tmp_path):
    """It was examined and skipped, and still waited for a PDF nobody will fetch."""
    run, pending, served, _, _ = _library(tmp_path)
    assert run() == 0 and pending() == ["Citation practice"]

    served["decision"] = "skip"
    assert run() == 0
    assert pending() == []


def test_a_pending_paper_shows_the_blocker_it_has_now(tmp_path):
    """The row used to keep the first reason, "no PDF link", after a PDF turned up on a host
    the owner did not approve."""
    run, pending, served, pdf_link, settings = _library(tmp_path, env={})
    assert run() == 0 and pending() == ["Citation practice"]
    index = settings.library_root / "index.json"
    assert json.loads(index.read_text())["pending"][0]["reason"] == "entry has no PDF link"

    elsewhere = pdf_link.replace(HOST, "https://elsewhere.invalid")
    served["entries"] = served["entries"].replace("</entry>", elsewhere + "</entry>")
    assert run() == 0
    assert json.loads(index.read_text())["pending"][0]["reason"] == (
        "acquisition refused: https://elsewhere.invalid/1.pdf: egress.host_not_allowlisted"
    )


def test_papers_a_run_did_not_hear_stay_when_a_source_failed_or_was_cut_off(tmp_path, monkeypatch):
    """The list is rebuilt only from what a run heard. A source that failed and a feed cut
    off by the candidate limit both leave papers unheard."""
    from shelfwatch import pipeline

    run, pending, served, pdf_link, _ = _library(
        tmp_path, env={**LIVE, "RUN_MAX_LLM_CALLS": "2"}, feeds=2
    )
    assert run() == 1 and pending() == ["Citation practice"]  # the second source fails
    newcomer = (
        "<entry><id>urn:m:2</id><title>Garden catalogue</title><summary>Plants.</summary>"
        f"{pdf_link.replace('1.pdf', '2.pdf')}</entry>"
    )

    # The paper is gone from the feed that answers, but one source failed: it stays.
    served["entries"] = newcomer
    assert run() == 1 and pending() == ["Citation practice"]

    # Every source is read, but the candidate limit cuts the feed before the paper: it stays.
    served["entries1"] = ""  # the second source answers now, with nothing in it
    served["entries"] = newcomer + NO_PDF.format(1, "Citation practice")
    monkeypatch.setattr(pipeline, "MAX_CANDIDATES", 1)
    assert run() == 0 and pending() == ["Citation practice"]


def test_a_feed_with_exactly_the_candidate_limit_of_entries_is_whole(tmp_path, monkeypatch):
    """The limit was read as a cut-off even when every entry had been examined."""
    from shelfwatch import pipeline

    run, pending, served, pdf_link, _ = _library(tmp_path)
    assert run() == 0 and pending() == ["Citation practice"]
    monkeypatch.setattr(pipeline, "MAX_CANDIDATES", 1)
    served["entries"] = (
        "<entry><id>urn:m:2</id><title>Garden catalogue</title><summary>Plants.</summary>"
        f"{pdf_link.replace('1.pdf', '2.pdf')}</entry>"
    )
    assert run() == 0 and pending() == []


def test_a_refused_pdf_is_not_hidden_by_a_copy_of_the_paper_without_a_link(tmp_path):
    """Two feeds carry the same paper, and one of them links a PDF on a host the owner did
    not approve. The row names that link in either order. The entry has no ID of its own, so
    its article's URL is its identity in both feeds."""
    article = '<link rel="alternate" type="text/html" href="https://journal.example.org/a/1"/>'
    pdf = '<link rel="related" type="application/pdf" href="https://elsewhere.invalid/1.pdf"/>'
    without = (
        "<entry><title>Citation practice</title>"
        f"<summary>Citations matter.</summary>{article}</entry>"
    )
    with_link = without.replace("</entry>", pdf + "</entry>")
    for order, (first, second) in enumerate(((with_link, without), (without, with_link))):
        run, _pending, served, _link, settings = _library(tmp_path / str(order), env={}, feeds=2)
        served["entries"], served["entries1"] = first, second
        assert run() == 0
        rows = json.loads((settings.library_root / "index.json").read_text())["pending"]
        assert [row["reason"] for row in rows] == [
            "acquisition refused: https://elsewhere.invalid/1.pdf: egress.host_not_allowlisted"
        ]
        (trace,) = settings.trace_dir.glob("*.jsonl")
        reviews = [
            row["data"]["reason"]
            for row in (json.loads(line) for line in trace.read_text().splitlines() if line)
            if row["event"] == "candidate.state" and row["data"]["state"] == "review"
        ]
        assert reviews[-1] == rows[0]["reason"]  # the trace ends on what the list says


def test_a_cached_decision_is_not_reused_after_the_owner_changes_the_request(tmp_path):
    """`LLM_EXTRA_BODY` changes what the model is asked. The cache key used to stay the
    same, and a paper skipped under one setting stayed skipped under another."""
    disabled = {**LIVE, "LLM_EXTRA_BODY": '{"thinking": {"type": "disabled"}}'}
    first_run, _pending, served, _link, _first = _library(tmp_path, env=disabled)
    served["decision"] = "skip"
    assert first_run() == 0

    enabled = {**LIVE, "LLM_EXTRA_BODY": '{"thinking": {"type": "enabled"}}'}
    second_run, _pending, served, _link, second = _library(tmp_path, env=enabled)
    served["decision"] = "review"
    assert second_run() == 0
    newest = max(second.trace_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime_ns)
    asked = [json.loads(line)["event"] for line in newest.read_text().splitlines() if line]
    assert "triage.reused" not in asked  # the new settings reached the model
    assert "llm.result" in asked
