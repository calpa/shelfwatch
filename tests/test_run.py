import asyncio
import json
import logging
import os
import time
from dataclasses import replace

import pytest

from shelfwatch import events
from shelfwatch.budget import RESERVATION_TTL_S, Budget
from shelfwatch.cli import main
from shelfwatch.config import Settings
from shelfwatch.control import STOP_FILE, Stopped
from shelfwatch.library import LibraryWriter
from shelfwatch.run import Run
from shelfwatch.trace import verify

FAKE_ZAI = "zai-fake-0123456789abcdef0123456789"
FAKE_TREG = "treg_" + "fake-0123456789abcdef0123456789"


def records(run: Run) -> list[dict]:
    text = run.trace.path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.split("\n")[:-1]]


def test_a_run_writes_its_first_and_last_line_and_names_its_file(
    tmp_path, settings, public_resolver
):
    async def scenario():
        async with Run(settings, resolver=public_resolver, run_id="run-1") as run:
            assert run.monitor.snapshot()["limits"] == run.budget.snapshot()
            run.stage("watch")
            run.candidate("arxiv-2611.01234", "triaged", reason="on the topic")
            run.flag("hidden_text", "high", "a white on white paragraph")
            run.trace.append("agent", "note", prompt_tokens=1200, model="glm-5.3-flash")
        return run

    run = asyncio.run(scenario())
    path = tmp_path / "traces" / "run-1.jsonl"
    assert run.trace.path == path and path.is_file()
    trace = records(run)
    assert [record["event"] for record in trace] == [
        events.RUN_STARTED,
        events.RUN_STAGE,
        events.CANDIDATE_STATE,
        events.FLAG_RAISED,
        "note",
        events.RUN_FINISHED,
    ]
    first, last = trace[0], trace[-1]
    assert first["seq"] == 1 and first["actor"] == "system"
    assert first["data"]["mode"] == "mock" and first["data"]["model"]["kind"] == "mock"
    assert first["data"]["egress"] == {
        "allowed_hosts": ["127.0.0.1", "::1", "localhost"],
        "loopback": True,
        "max_redirects": 3,
    }
    assert first["data"]["budget"]["total_limit_usd"] == 5.0
    assert trace[4]["data"] == {"prompt_tokens": 1200, "model": "glm-5.3-flash"}
    assert last["data"]["outcome"] == "completed" and last["data"]["stop"]["stopped"] is False
    assert last["data"]["counts"]["flags"] == 1 and verify(path).ok
    snapshot = run.monitor.snapshot()
    assert snapshot["stage"] == "watch" and snapshot["mode"] == "mock"
    assert snapshot["candidates"] == [
        {
            "entry_id": "arxiv-2611.01234",
            "state": "triaged",
            "reason": "on the topic",
            "at": trace[2]["ts"],
            "seq": 3,
        }
    ]
    assert snapshot["flags"][0]["code"] == "hidden_text"


def test_a_failure_is_recorded_and_still_raised(tmp_path, settings, public_resolver):
    async def scenario():
        with pytest.raises(ValueError, match="stage broke"):
            async with Run(settings, resolver=public_resolver, run_id="run-2") as run:
                run.stage("broken")
                raise ValueError("stage broke")
        return run

    run = asyncio.run(scenario())
    last = records(run)[-1]
    assert last["data"]["outcome"] == "failed"
    assert last["data"]["error"] == "ValueError: stage broke"
    assert last["data"]["stop"]["stopped"] is False


def test_a_stop_ends_the_run_as_stopped_with_its_reason(tmp_path, settings, public_resolver):
    async def scenario():
        with pytest.raises(Stopped):
            async with Run(settings, resolver=public_resolver, run_id="run-3") as run:
                run.stage("watch")
                run.stop("dashboard button")
                run.control.check()
        return run

    run = asyncio.run(scenario())
    trace = records(run)
    assert trace[2]["event"] == events.RUN_STOP_REQUESTED and trace[2]["actor"] == "human"
    assert trace[-1]["data"]["outcome"] == "stopped"
    assert trace[-1]["data"]["stop"] == {
        "stopped": True,
        "reason": "dashboard button",
        "actor": "human",
        "stop_latency_s": None,
    }


def test_the_wall_clock_limit_ends_a_run_that_goes_on_too_long(tmp_path):
    settings = Settings.load({"RUN_MAX_SECONDS": "0.3"}, tmp_path)

    async def scenario():
        with pytest.raises(Stopped) as stopped:
            async with Run(settings, run_id="run-4") as run:
                for _ in range(100):
                    run.control.check()
                    await asyncio.sleep(0.02)
        assert stopped.value.reason == "wall clock limit"
        return run

    run = asyncio.run(scenario())
    last = records(run)[-1]["data"]
    assert last["outcome"] == "stopped" and last["elapsed_s"] < 2


def test_a_run_refuses_to_work_while_a_stop_file_is_left_behind(tmp_path, settings):
    settings.state_dir.mkdir()
    (settings.state_dir / STOP_FILE).write_text("", encoding="utf-8")

    async def scenario():
        with pytest.raises(Stopped, match=STOP_FILE):
            async with Run(settings, run_id="run-5") as run:
                await run.control.call(asyncio.sleep(0))
        return run

    run = asyncio.run(scenario())
    assert records(run)[-1]["data"]["stop"]["reason"] == f"{STOP_FILE} file"


def test_a_lookup_runs_under_the_stop_flag(tmp_path, settings):
    async def never_answers(url: str):
        await asyncio.sleep(30)

    async def scenario():
        async with Run(settings, resolver=never_answers, run_id="run-6") as run:
            task = asyncio.create_task(run.guard_url("http://127.0.0.1:8765/arxiv/api/query"))
            await asyncio.sleep(0.05)
            run.stop("dashboard button")
            with pytest.raises(Stopped):
                await asyncio.wait_for(task, 5)
            assert run.control.stop_latency < 1.0
        assert records(run)[-1]["data"]["outcome"] == "stopped"

    asyncio.run(scenario())


def test_crossing_the_report_point_is_traced(tmp_path):
    settings = Settings.load(
        {
            "AGENT_MODE": "live",
            "LLM_BASE_URL": "https://llm.example/v1",
            "LLM_MODEL": "m",
            "LLM_PRICE_IN_USD_PER_MTOK": "0.15",
            "LLM_PRICE_OUT_USD_PER_MTOK": "0.50",
            "REPORT_SPEND_AT_USD": "0.0001",
            "TOTAL_BUDGET_USD": "0.001",
        },
        tmp_path,
    )

    async def scenario():
        async with Run(settings, run_id="run-7") as run:
            reserved = run.reserve_llm(1000, 100)
            run.charge_llm(reserved, 1000, 100)  # $0.0002 crosses $0.0001
        return run

    run = asyncio.run(scenario())
    reported = [record for record in records(run) if record["event"] == events.BUDGET_REPORT]
    assert reported[0]["actor"] == "policy"
    assert reported[0]["data"] == {"total_usd": 0.0002, "report_at_usd": 0.0001}
    assert run.monitor.snapshot()["report_due"] is True


def test_keys_from_the_environment_never_reach_a_trace_a_file_or_a_log(
    tmp_path, capsys, caplog, public_resolver
):
    environ = {
        "AGENT_MODE": "live",
        "LLM_BASE_URL": "https://api.z.ai/api/paas/v4",
        "LLM_MODEL": "glm-5.3-flash",
        "LLM_PRICE_IN_USD_PER_MTOK": "0.15",
        "LLM_PRICE_OUT_USD_PER_MTOK": "0.50",
    }
    environ["ZAI_API_KEY"] = FAKE_ZAI
    environ["TREG_TOKEN"] = FAKE_TREG
    settings = Settings.load(environ, tmp_path)
    assert FAKE_ZAI not in repr(settings)
    assert FAKE_ZAI not in repr(settings.llm)

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            run.trace.append(
                "agent",
                "careless.dump",
                environ=environ,
                settings=repr(settings),
                note=f"call with {FAKE_ZAI} and {FAKE_TREG}",
            )
            LibraryWriter(run).write_text(
                "notes/leak.md", f"- key: {FAKE_ZAI}\n- token: {FAKE_TREG}\n"
            )
            logging.getLogger("shelfwatch.test").warning("environment %s", environ)
            assert main(["doctor"], environ=environ) == 0

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    files = "".join(
        path.read_text(encoding="utf-8")
        for path in tmp_path.rglob("*")
        if path.is_file() and path.suffix in {".jsonl", ".md"}
    )
    output = capsys.readouterr().out
    assert "[REDACTED]" in files and "[REDACTED]" in caplog.text
    assert "glm-5.3-flash at https://api.z.ai" in output  # where the endpoint is, not its path
    for name, text in (("files", files), ("output", output), ("log", caplog.text)):
        assert FAKE_ZAI not in text, f"{name} holds the model key"
        assert FAKE_TREG not in text, f"{name} holds the Treg token"


def test_a_charge_the_ledger_cannot_take_ends_the_run(tmp_path, settings, public_resolver):
    """The ledger damaged while a call was in flight: the run stops with the rule named,
    instead of going on with a cost that nobody recorded."""

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            reserved = run.reserve_llm(1000, 100)
            (settings.state_dir / "spend.json").write_text("{not json", encoding="utf-8")
            with pytest.raises(Stopped):
                run.charge_llm(reserved, 1000, 100)
        assert run.control.reason == "budget ledger"
        denied = [row for row in records(run) if row["event"] == events.BUDGET_DENIED]
        assert [row["data"]["rule"] for row in denied] == ["ledger"]

    asyncio.run(scenario())


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0,
    reason="root can write in read-only ledger directories",
)
def test_a_ledger_that_cannot_be_written_stops_the_run_as_a_budget_stop(
    tmp_path, settings, public_resolver
):
    """The I/O error used to escape `charge_llm`, and the run was recorded as failed."""

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            reserved = run.reserve_llm(1000, 100)
            settings.state_dir.chmod(0o500)
            try:
                with pytest.raises(Stopped):
                    run.charge_llm(reserved, 1000, 100)
            finally:
                settings.state_dir.chmod(0o700)
        assert run.control.reason == "budget ledger"
        assert records(run)[-1]["data"]["outcome"] == "stopped"

    asyncio.run(scenario())


def test_a_report_line_crossed_before_the_run_started_is_said_once_the_run_has(
    tmp_path, settings, public_resolver
):
    """A hold charged when the ledger was first read can take the total across the report
    line. That is said after `run.started`, when a run starts, and not before any run."""
    settings = replace(settings, budgets=replace(settings.budgets, report_at_usd=0.0001))
    before = Budget(settings.budgets, settings.state_dir / "spend.json")
    before.reserve_llm(10_000, 0, 0.15, 0)  # $0.0015, then out of time
    ledger = settings.state_dir / "spend.json"
    saved = json.loads(ledger.read_text(encoding="utf-8"))
    for entry in saved["reserved"].values():
        entry["until"] = time.time() - RESERVATION_TTL_S
    ledger.write_text(json.dumps(saved), encoding="utf-8")

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            pass
        return run

    run = asyncio.run(scenario())
    names = [record["event"] for record in records(run)]
    assert names[:2] == [events.RUN_STARTED, events.BUDGET_REPORT]
    assert names.count(events.BUDGET_REPORT) == 1


def test_a_report_line_seen_by_shelf_spend_is_said_by_the_next_run(
    tmp_path, monkeypatch, capsys, settings, public_resolver
):
    """`shelf spend` reads the ledger and finds a hold that ran out of time across the
    report line. It writes nothing; the run that follows says it, after `run.started`."""
    monkeypatch.chdir(tmp_path)
    settings = replace(settings, budgets=replace(settings.budgets, report_at_usd=0.0001))
    ledger = settings.state_dir / "spend.json"
    Budget(settings.budgets, ledger).reserve_llm(10_000, 0, 0.15, 0)  # $0.0015
    saved = json.loads(ledger.read_text(encoding="utf-8"))
    for entry in saved["reserved"].values():
        entry["until"] = time.time() - RESERVATION_TTL_S
    ledger.write_text(json.dumps(saved), encoding="utf-8")

    environ = {"REPORT_SPEND_AT_USD": "0.0001"}
    assert main(["spend"], environ=environ) == 0
    assert "(due)" in capsys.readouterr().out
    assert json.loads(ledger.read_text(encoding="utf-8")) == saved  # a read writes nothing

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            pass
        return run

    run = asyncio.run(scenario())
    names = [record["event"] for record in records(run)]
    assert names[:2] == [events.RUN_STARTED, events.BUDGET_REPORT]
    assert names.count(events.BUDGET_REPORT) == 1
