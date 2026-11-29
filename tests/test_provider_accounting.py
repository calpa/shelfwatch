import asyncio
from dataclasses import replace

import httpx
import pytest

from shelfwatch.config import Settings
from shelfwatch.control import Stopped
from shelfwatch.model import ModelUnavailable, OpenAIModel
from shelfwatch.run import Run

LIVE = {
    "AGENT_MODE": "live",
    "LLM_BASE_URL": "https://model.invalid/v1",
    "LLM_MODEL": "fake-completions",
    "LLM_PRICE_IN_USD_PER_MTOK": "100",
    "LLM_PRICE_OUT_USD_PER_MTOK": "100",
}


@pytest.mark.parametrize("limit", ["run_usd", "daily_usd", "total_usd"])
@pytest.mark.parametrize("response", ["missing", "empty", "timeout"])
def test_unknown_usage_cannot_replenish_a_spend_limit(tmp_path, limit, response):
    settings = Settings.load(LIVE, tmp_path)
    # One call's ceiling is about $0.018 at these prices; a second one crosses $0.03.
    budgets = replace(settings.budgets, report_at_usd=0, **{limit: 0.03})
    settings = replace(settings, budgets=budgets)

    async def test():
        sent = 0

        async def endpoint(request):
            nonlocal sent
            sent += 1
            if response == "timeout":
                raise httpx.ReadTimeout("timed out after dispatch", request=request)
            text = "" if response == "empty" else "{}"
            # No usage in any of these: the provider counted nothing that can be read.
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

        model = OpenAIModel(settings.llm, transport=httpx.MockTransport(endpoint))
        try:
            async with Run(settings) as run:
                if response == "missing":
                    assert await model.ask(run, "test", "classify", {}, 64) == "{}"
                else:
                    with pytest.raises(ModelUnavailable):
                        await model.ask(run, "test", "classify", {}, 64)
                assert 0 < run.budget.run_usd <= 0.09
                assert run.budget.reserved_usd == 0
                with pytest.raises(Stopped):
                    await model.ask(run, "test", "classify", {}, 64)
            assert sent == 1
            assert Run(settings).budget.snapshot()["total_usd"] > 0
        finally:
            await model.aclose()

    asyncio.run(test())


def test_paid_workflow_requires_explicit_opt_in(tmp_path, monkeypatch, capsys):
    from shelfwatch.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(["run", "--once"], environ=LIVE) == 2
    assert "--allow-paid" in capsys.readouterr().out
    assert not (tmp_path / "traces").exists()


def test_model_can_classify_but_cannot_choose_tools_or_paths(tmp_path):
    import json

    from shelfwatch.demo import FEED, fixture_pdf
    from shelfwatch.pipeline import Profile, execute

    settings = Settings.load(LIVE, tmp_path)
    origin = "https://papers.invalid"
    profile = Profile((f"{origin}/feed.xml",), (), ("citations",))

    def feed(request):
        if request.url.path == "/feed.xml":
            return httpx.Response(
                200,
                content=FEED.replace(b"http://127.0.0.1", origin.encode()),
                headers={"Content-Type": "application/atom+xml"},
            )
        assert request.url.path == "/paper.pdf"
        return httpx.Response(
            200, content=fixture_pdf(), headers={"Content-Type": "application/pdf"}
        )

    async def resolve(url):
        return ("93.184.216.34",)

    def completion(request):
        body = json.loads(request.content)
        assert not {"tools", "functions"}.intersection(body)
        context = body["messages"][1]["content"]
        decision = "skip" if "garden catalogue" in context else "file"
        answer = json.dumps({"decision": decision})
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    assert (
        asyncio.run(
            execute(
                settings,
                profile,
                allow_paid=True,
                resolver=resolve,
                transport=httpx.MockTransport(feed),
                model_transport=httpx.MockTransport(completion),
            )
        )
        == 0
    )
    (entry,) = (settings.library_root / "entries").glob("*.json")
    assert "Verified citations let readers check the source text." in entry.read_text()
    (trace,) = settings.trace_dir.glob("*.jsonl")
    assert '"event":"llm.result"' in trace.read_text()


def test_a_call_is_paid_on_the_day_it_ends(settings, tmp_path):
    from shelfwatch.budget import Budget, BudgetExhausted

    day = ["2026-11-28"]
    limits = replace(settings.budgets, daily_usd=0.05)
    ledger = tmp_path / "spend.json"
    budget = Budget(limits, ledger, today=lambda: day[0])
    for _day in ("2026-11-28", "2026-11-29"):
        reserved = budget.reserve_llm(40, 0, 1000, 0)
        budget.commit_llm(reserved, 40, 0, 1000, 0)
        day[0] = "2026-11-29"
    same_day = Budget(limits, ledger, today=lambda: day[0])
    assert same_day.day_usd == pytest.approx(0.04)
    assert same_day.total_usd == pytest.approx(0.08)
    with pytest.raises(BudgetExhausted, match="daily_usd"):
        same_day.reserve_llm(20, 0, 1000, 0)
    # Reserved before midnight and paid after it: the day it ended carries it.
    reserved = same_day.reserve_llm(10, 0, 1000, 0)
    day[0] = "2026-11-30"
    same_day.commit_llm(reserved, 10, 0, 1000, 0)
    later = Budget(limits, ledger, today=lambda: day[0])
    assert later.days["2026-11-29"] == pytest.approx(0.04)
    assert later.day_usd == pytest.approx(0.01) and later.total_usd == pytest.approx(0.09)


@pytest.mark.parametrize(
    "invalid",
    ['[{"decision":"file"}]', '{"decision":"file"} {}', '{"decision":"file","decision":"skip"}'],
)
def test_non_object_model_decisions_retry(tmp_path, invalid):
    from shelfwatch.model import ask_json
    from shelfwatch.pipeline import _decision

    settings = Settings.load(LIVE, tmp_path)
    responses = iter([invalid, '{"decision":"review"}'])

    class FakeModel:
        name = "test"

        async def ask(self, *args):
            return next(responses)

    async def scenario():
        async with Run(settings) as run:
            assert await ask_json(run, FakeModel(), "test", "decide", {}, _decision) == "review"

    asyncio.run(scenario())


def test_repeat_run_reuses_a_valid_skip_to_reach_next_paper(tmp_path):
    import json

    from shelfwatch.demo import FEED
    from shelfwatch.pipeline import Profile, execute

    settings = Settings.load({**LIVE, "RUN_MAX_LLM_CALLS": "1"}, tmp_path)
    host = "https://papers.invalid"
    profile = Profile((f"{host}/feed.xml",), (), ("citations",))
    calls = []

    def feed(request):
        return httpx.Response(
            200,
            content=FEED.replace(b"http://127.0.0.1", host.encode()),
            headers={"Content-Type": "application/atom+xml"},
        )

    def model(request):
        calls.append(json.loads(request.content)["messages"][1]["content"])
        output = "review" if "garden catalogue" in calls[-1] else "skip"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"decision": output})}}]},
        )

    async def resolve(url):
        return ("93.184.216.34",)

    def run():
        return asyncio.run(
            execute(
                settings,
                profile,
                allow_paid=True,
                resolver=resolve,
                transport=httpx.MockTransport(feed),
                model_transport=httpx.MockTransport(model),
            )
        )

    with pytest.raises(Stopped):
        run()
    assert run() == 0
    assert len(calls) == 2 and "garden catalogue" in calls[1]
    (review,) = (settings.library_root / "review").glob("*.md")
    assert "Illustrated garden catalogue" in review.read_text()
    assert "papers.invalid" in review.read_text()


def test_missing_endpoint_is_fatal(settings, tmp_path):
    from shelfwatch.model import ask_json
    from shelfwatch.pipeline import _decision

    settings = Settings.load(LIVE, tmp_path)
    model = OpenAIModel(
        settings.llm,
        transport=httpx.MockTransport(lambda request: httpx.Response(404)),
    )

    async def scenario():
        try:
            async with Run(settings) as run:
                with pytest.raises(Stopped, match="endpoint"):
                    await ask_json(run, model, "test", "classify", {}, _decision)
        finally:
            await model.aclose()

    asyncio.run(scenario())


def test_a_stop_after_the_reservation_and_before_the_request_owes_nothing(tmp_path):
    """The reservation was written, and the stop came before `Control.call` let the request
    go: the call was charged at its ceiling and counted, though no request had left (0 to
    the transport, 1 in the ledger)."""
    import json

    settings = Settings.load(LIVE, tmp_path)

    async def test():
        sent = 0

        async def endpoint(request):
            nonlocal sent
            sent += 1
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

        model = OpenAIModel(settings.llm, transport=httpx.MockTransport(endpoint))
        try:
            async with Run(settings) as run:
                reserve = run.reserve_llm

                def reserved_then_stopped(tokens_in, tokens_out):
                    hold = reserve(tokens_in, tokens_out)
                    run.stop("between the reservation and the request", "human")
                    return hold

                run.reserve_llm = reserved_then_stopped  # type: ignore[method-assign]
                with pytest.raises(Stopped):
                    await model.ask(run, "test", "classify", {}, 64)
                ledger = run.budget.snapshot()
                assert (sent, ledger["run_usd"], ledger["llm_calls"]) == (0, 0.0, 0)
                assert run.budget.reserved_usd == 0
                rows = [json.loads(line) for line in run.trace.path.read_text().splitlines()]
                (cancelled,) = [row for row in rows if row["event"] == "tool.cancelled"]
                assert cancelled["data"]["usd"] == 0.0
        finally:
            await model.aclose()

    asyncio.run(test())


def test_a_stop_while_the_request_is_out_is_paid_for_at_its_ceiling(tmp_path):
    """The other side of the line: once the request has left, a stop cannot say the provider
    did not get it, so the call is charged at its ceiling and counted."""
    settings = Settings.load(LIVE, tmp_path)

    async def test():
        out, release = asyncio.Event(), asyncio.Event()

        async def endpoint(request):
            out.set()
            await release.wait()
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

        model = OpenAIModel(settings.llm, transport=httpx.MockTransport(endpoint))
        try:
            async with Run(settings) as run:
                asking = asyncio.create_task(model.ask(run, "test", "classify", {}, 64))
                await asyncio.wait_for(out.wait(), 5)
                run.stop("dashboard button", "human")
                with pytest.raises(Stopped):
                    await asyncio.wait_for(asking, 5)
                release.set()
                ledger = run.budget.snapshot()
                assert ledger["llm_calls"] == 1 and ledger["run_usd"] > 0
        finally:
            await model.aclose()

    asyncio.run(test())
