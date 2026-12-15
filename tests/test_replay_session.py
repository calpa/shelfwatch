"""A recorded session replays to the same decisions, with no key and no network."""

import asyncio
import datetime as dt
import json
import re
import shutil
from dataclasses import replace
from pathlib import Path

import httpx
from test_model import KEY, live, ok_body

from shelfwatch.budget import BudgetExhausted
from shelfwatch.cli import main
from shelfwatch.config import Settings
from shelfwatch.control import Stopped
from shelfwatch.fetch import Fetcher
from shelfwatch.library import LibraryWriter
from shelfwatch.mocknet import MockNet, no_lookup
from shelfwatch.mocknet import recorded as recorded_sources
from shelfwatch.model import OpenAIModel, canonical
from shelfwatch.profile import load as load_profile
from shelfwatch.replay import RecordedNet, differences, replay
from shelfwatch.run import Run
from shelfwatch.session import Session, SessionRecorder
from shelfwatch.stages import mock_rules
from shelfwatch.trace import verify
from shelfwatch.watch import Pipeline

ROOT = Path(__file__).resolve().parents[1]


def recorded(tmp_path: Path, monkeypatch, code: int = 0, **more) -> tuple[Session, Path]:
    """One mock cycle with the recorder on; its session folder and the working folder."""
    work = tmp_path / "recorded"
    work.mkdir()
    monkeypatch.chdir(work)
    shutil.copy(ROOT / "profile.example.toml", work / "profile.toml")
    env = {"PROFILE": "profile.toml", "RECORD_SESSION": "1", **more}
    assert main(["run", "--mock"], environ=env) == code
    (folder,) = (work / "state" / "sessions").iterdir()
    return Session(folder), work


SET_ASIDE = "files carrying the input id were compared by name only: the recording does not hold it"


def live_recorded(
    tmp_path: Path, monkeypatch, refusing: bool = False, **more
) -> tuple[Session, Settings, object]:
    """One cycle in live mode, with the recorder on: the recorded sources as its network
    and a canned OpenAI-compatible endpoint as its model, answering what the mock rules
    would. What a live run writes, a live run writes here, without a key or a network."""
    home = tmp_path / "live"
    home.mkdir()
    monkeypatch.chdir(home)
    shutil.copy(ROOT / "profile.example.toml", home / "profile.toml")
    settings = Settings.load(
        live(
            PROFILE="profile.toml",
            LIBRARY_ROOT="library",
            STATE_DIR="state",
            TRACE_DIR="traces",
            LLM_BASE_URL="http://127.0.0.1:9/v1",
            LLM_MODEL="canned",
            RECORD_SESSION="1",
            **more,
        ),
        cwd=home,
    )
    profile = load_profile(settings.profile_path)
    rules = mock_rules(profile)

    def handler(request: httpx.Request) -> httpx.Response:
        if refusing:  # a closed port: nothing leaves the machine
            raise httpx.ConnectError("connection refused")
        user = json.loads(request.content)["messages"][-1]["content"]
        kind = re.search(r"^TASK: (\w+)", user, re.M).group(1)
        payload = json.loads(re.search(r"```json\n(.*?)\n```", user, re.S).group(1))
        return httpx.Response(200, json=ok_body(canonical(rules[kind](payload))))

    async def cycle():
        async with Run(
            settings,
            allowed_hosts=profile.allow_hosts,
            resolver=no_lookup,
            allow_loopback=True,
        ) as run:
            fetcher = Fetcher(
                run, transport=MockNet(recorded_sources()), user_agent="shelfwatch-test"
            )
            pipeline = Pipeline(
                run,
                OpenAIModel(settings.llm, transport=httpx.MockTransport(handler)),
                profile,
                fetcher,
                LibraryWriter(run),
            )
            try:
                await pipeline.watch()
                await pipeline.brief()
            except (Stopped, BudgetExhausted):
                pass  # a run that stopped is recorded as much as one that completed

    asyncio.run(cycle())
    (folder,) = (home / "state" / "sessions").iterdir()
    return Session(folder), settings, profile


def folder_text(folder: Path) -> str:
    """Every byte of the folder as text, source bodies included, secrets looked for in all."""
    return b"".join(
        path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()
    ).decode("utf-8", "replace")


def replay_settings(tmp_path: Path, session: Session) -> tuple[Settings, object]:
    """Settings for the replay: the session's own profile, a library that is empty as the
    recorded one was at the start, and mock mode, which asks for no key."""
    home = tmp_path / "replay"
    home.mkdir()
    settings = Settings.load(
        {
            "PROFILE": str(session.folder / "profile.toml"),
            "LIBRARY_ROOT": str(home / "library"),
            "STATE_DIR": str(home / "state"),
            "TRACE_DIR": str(home / "traces"),
            "AGENT_MODE": "mock",
        },
        cwd=home,
    )
    return settings, load_profile(settings.profile_path)


def rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_a_recorded_cycle_replays_to_the_same_decisions(tmp_path, monkeypatch):
    """Every candidate's states and reasons, every file with its digest, every deadline and
    the end of the run come out again from the recorded sources and answers."""
    session, _ = recorded(tmp_path, monkeypatch)
    assert session.meta["mode"] == "mock" and session.meta["model"] == "mock"
    assert len(session.sources) >= 1 and sum(map(len, session.answers.values())) >= 1
    settings, profile = replay_settings(tmp_path, session)

    assert asyncio.run(replay(session, settings, profile)) == []


def test_nothing_is_recorded_unless_asked(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    shutil.copy(ROOT / "profile.example.toml", tmp_path / "profile.toml")
    assert main(["run", "--mock"], environ={"PROFILE": "profile.toml"}) == 0
    assert not (tmp_path / "state" / "sessions").exists()


def test_an_answer_changed_in_the_session_is_seen(tmp_path, monkeypatch):
    """The answers are what the decisions were made from. A filed paper's triage answer
    changed to a skip: the replay skips it, and the files and the candidate's states differ
    from the recorded ones."""
    session, work = recorded(tmp_path, monkeypatch)
    settings, profile = replay_settings(tmp_path, session)
    answers = session.folder / "answers.jsonl"
    lines = answers.read_text(encoding="utf-8").splitlines()
    at = next(i for i, line in enumerate(lines) if '"action":"file"' in json.loads(line)["answer"])
    changed = json.loads(lines[at])
    changed["answer"] = json.dumps({**json.loads(changed["answer"]), "action": "skip"})
    lines[at] = json.dumps(changed, ensure_ascii=False)
    answers.write_text("\n".join(lines) + "\n", encoding="utf-8")

    said = asyncio.run(replay(Session(session.folder), settings, profile))

    assert any("files written differ" in line for line in said), said
    assert any("candidate " in line for line in said), said


def test_a_decision_edited_in_the_trace_no_longer_matches_the_replay(tmp_path, monkeypatch):
    """The trace is compared with what the session's sources and answers produce. A
    candidate's state edited by hand does not match, whether or not the hashes were made
    again; and a line changed on its own no longer verifies."""
    session, _ = recorded(tmp_path, monkeypatch)
    settings, profile = replay_settings(tmp_path, session)
    assert asyncio.run(replay(session, settings, profile)) == []
    edited = [dict(row) for row in session.trace]
    at = next(i for i, row in enumerate(edited) if row["event"] == "candidate.state")
    edited[at]["data"] = {**edited[at]["data"], "state": "filed"}
    replayed = rows(next((tmp_path / "replay" / "traces").glob("*.jsonl")))
    assert differences(edited, replayed)
    assert differences(session.trace, replayed) == []

    # A byte changed in the file itself: the chain no longer holds.
    copy = tmp_path / "copy.jsonl"
    text = (session.folder / "trace.jsonl").read_text(encoding="utf-8")
    assert '"mode":"mock"' in text
    copy.write_text(text.replace('"mode":"mock"', '"mode":"mockd"', 1), encoding="utf-8")
    assert verify(copy).problems


def test_the_recorder_masks_what_the_run_was_started_with(tmp_path, monkeypatch):
    session, _ = recorded(tmp_path, monkeypatch, LLM_API_KEY="s3cr3t-value-xyz")
    for path in (session.folder / "answers.jsonl", session.folder / "sources.jsonl"):
        assert "s3cr3t-value-xyz" not in path.read_text(encoding="utf-8")


def test_a_live_cycle_recorded_against_a_canned_endpoint_replays_whole(tmp_path, monkeypatch):
    """The path a live recording takes: the session's model settings rebuild the names of
    the triage records the run wrote, and every file comes out with its digest."""
    session, _settings, profile = live_recorded(tmp_path, monkeypatch)
    assert session.meta["mode"] == "live" and session.meta["llm"]["model"] == "canned"
    assert session.meta["extra_body_kept"] is True

    settings, _ = replay_settings(tmp_path, session)

    assert asyncio.run(replay(session, settings, profile)) == []


def test_the_session_folder_holds_neither_the_key_nor_what_the_owner_adds(tmp_path, monkeypatch):
    """The key is never written; what the owner adds to every request may be a credential
    of its own, so its values are masked as secrets are, and the replay then says it
    cannot rebuild the names that were hashed with them, instead of keeping them."""
    session, _settings, profile = live_recorded(
        tmp_path, monkeypatch, LLM_EXTRA_BODY='{"vendor_token": "vt-S3CRET-9f", "effort": 2}'
    )
    text = folder_text(session.folder)
    assert KEY not in text and "vt-S3CRET-9f" not in text
    assert session.meta["llm"]["extra_body"] == {"vendor_token": "[REDACTED]", "effort": 2}
    assert session.meta["extra_body_kept"] is False

    settings, _ = replay_settings(tmp_path, session)

    # Every decision is reproduced; the triage records and the entries are compared by name.
    assert asyncio.run(replay(session, settings, profile)) == [SET_ASIDE]


def test_a_fetched_url_is_kept_as_the_trace_shows_it(tmp_path):
    """A signed link's query is a credential: the session keeps the origin and a digest, as
    the trace does, and looks the source up by a key that does not need the query."""
    recorder = SessionRecorder(tmp_path / "session", ())
    recorder.source(
        "https://cdn.example.org/paper.pdf?X-Amz-Signature=abc123&X-Amz-Credential=me",
        "pdf",
        200,
        "application/pdf",
        b"%PDF-1.4",
    )
    recorder.source("https://arxiv.org/abs/1?x=1", "page", 200, "text/html", b"<p>one</p>")
    kept = (tmp_path / "session" / "sources.jsonl").read_text(encoding="utf-8")
    assert "X-Amz-Signature" not in kept and "abc123" not in kept and "Credential=me" not in kept
    # An ordinary address is kept as it is, its query included; a signed one is not.
    assert "https://cdn.example.org#" in kept and "https://arxiv.org/abs/1" in kept


def test_a_source_is_found_however_its_url_is_spelled(tmp_path):
    """The recorder is given the URL as asked for; the replay's client hands over its
    normalized form. A host in capitals, a space in the path or in the query is the same
    source on both sides."""
    recorder = SessionRecorder(tmp_path / "session", ())
    recorder.source("https://EXAMPLE.org/a b?q=x y", "page", 200, "text/html", b"<p>one</p>")
    recorder._sources.close()
    recorder._answers.close()
    (tmp_path / "session" / "meta.json").write_text(
        json.dumps(
            {"started_at": "2026-12-15T00:00:00Z", "mode": "live", "model": "canned", "limits": {}}
        ),
        encoding="utf-8",
    )
    (tmp_path / "session" / "trace.jsonl").write_text("", encoding="utf-8")
    session = Session(tmp_path / "session")
    assert session.source_for("https://example.org/a%20b?q=x%20y") is not None
    assert session.source_for("https://example.org/other") is None

    async def serve():
        net = RecordedNet(session)
        request = httpx.Request("GET", "https://example.org/a b?q=x y")
        return await net.handle_async_request(request)

    assert asyncio.run(serve()).content == b"<p>one</p>"


def test_a_replay_never_records_and_never_writes_into_the_recording(tmp_path, monkeypatch):
    """The owner's environment still says RECORD_SESSION=1 and names the same state folder
    when a replay runs: the replay must not open the recording's folder as its own session
    and overwrite it."""
    session, work = recorded(tmp_path, monkeypatch)
    before = {path: path.read_bytes() for path in session.folder.rglob("*") if path.is_file()}
    home = tmp_path / "replay"
    home.mkdir()
    settings = replace(
        session_settings(work),
        library_root=home / "library",
        trace_dir=home / "traces",
    )
    assert settings.record_session is True  # what the environment says

    assert asyncio.run(replay(session, settings, load_profile(settings.profile_path))) == []

    after = {path: path.read_bytes() for path in session.folder.rglob("*") if path.is_file()}
    assert after == before
    assert len(list((work / "state" / "sessions").iterdir())) == 1


def session_settings(work: Path) -> Settings:
    return Settings.load(
        {
            "PROFILE": str(work / "profile.toml"),
            "LIBRARY_ROOT": str(work / "library"),
            "STATE_DIR": str(work / "state"),
            "TRACE_DIR": str(work / "traces"),
            "AGENT_MODE": "mock",
            "RECORD_SESSION": "1",
        },
        cwd=work,
    )


def test_a_run_a_limit_stopped_replays_whole_under_its_own_limits(tmp_path, monkeypatch):
    """The run an owner most wants to see again is one that stopped. The session holds the
    limits the run started with; the replay runs under them, stops at the same step, and
    the comparison finds nothing different."""
    session, work = recorded(tmp_path, monkeypatch, code=130, RUN_MAX_FETCHES="1")
    assert session.trace[-1]["data"]["outcome"] == "stopped"

    settings, _ = replay_settings(tmp_path, session)
    assert settings.budgets.fetches == 80  # the replay's own settings know nothing of it

    assert asyncio.run(replay(session, settings, load_profile(settings.profile_path))) == []


def test_a_replay_that_stops_where_the_run_did_not_says_so(tmp_path, monkeypatch):
    session, _ = recorded(tmp_path, monkeypatch)
    settings, profile = replay_settings(tmp_path, session)
    session.meta["limits"]["fetch_limit"] = 1  # as if the run had been allowed one fetch

    said = asyncio.run(replay(session, settings, profile))

    assert any("the run ended" in line and "the replay" in line for line in said), said


def test_a_servers_date_counts_from_the_real_clock_whatever_the_run_s():
    """A server's Retry-After date is about the world: two seconds ahead is two seconds,
    not two seconds plus the age of the run. The seconds form never read the clock."""
    from shelfwatch import clock
    from shelfwatch.fetch import _retry_after

    soon = (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=2)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    with clock.frozen(dt.datetime.now(dt.UTC) - dt.timedelta(seconds=300)):
        assert 0 < _retry_after(soon) <= 2.5
        assert _retry_after("2") == 2.0


def test_a_date_in_a_document_is_judged_against_the_runs_day():
    """What is future is future for the run, so a replay judges as the run did; the wall
    clock would make a different finding of the same document years later."""
    from shelfwatch import clock, ingest
    from shelfwatch.intake import _review_export

    export = '{"items":[{"id":"paper","title":"One","year":2029}]}'
    listing = b'[{"id": "r-1", "title": "One", "year": 2029, "date": "2029-01-01"}]'

    def findings():
        document = ingest.load_bytes(
            listing, key="list", source="list.json", content_type="application/json"
        )
        report = _review_export(export)
        return {f.code for f in document.findings}, "\n".join(report.lines)

    with clock.frozen(dt.datetime(2035, 1, 1, tzinfo=dt.UTC)):
        codes, problems = findings()
        assert "future_date" not in codes
        assert "invalid or future publication year" not in problems
    codes, problems = findings()
    assert "future_date" in codes and "invalid or future publication year" in problems


def test_a_live_cycle_whose_model_never_answered_replays_to_the_same_words(tmp_path, monkeypatch):
    """The run an owner most wants to see again may be one whose model was unreachable.
    What the trace says of each candidate, 'model network: ConnectError', is the failure's
    detail, so the session keeps the detail beside the rule and the replay raises with it."""
    session, _settings, profile = live_recorded(tmp_path, monkeypatch, refusing=True)
    reasons = {
        (row["data"]["state"], row["data"].get("reason"))
        for row in session.trace
        if row["event"] == "candidate.state"
    }
    assert ("failed", "model network: ConnectError") in reasons
    assert {reason for state, reason in reasons if state == "failed"} == {
        "model network: ConnectError"
    }
    assert session.trace[-1]["data"]["outcome"] == "stopped"

    settings, _ = replay_settings(tmp_path, session)

    assert asyncio.run(replay(session, settings, profile)) == []


def test_a_secret_nested_in_the_extra_body_is_masked_too(tmp_path, monkeypatch):
    """The extra body is a JSON object a vendor may fill with dicts and lists; a secret
    travels in those as well as at the top."""
    session, _settings, profile = live_recorded(
        tmp_path,
        monkeypatch,
        LLM_EXTRA_BODY='{"vendor": {"id": "nested-secret-1"}, "recipients": ["nested-secret-2"]}',
    )
    text = folder_text(session.folder)
    assert "nested-secret-1" not in text and "nested-secret-2" not in text
    assert session.meta["llm"]["extra_body"] == {
        "vendor": {"id": "[REDACTED]"},
        "recipients": ["[REDACTED]"],
    }
    assert session.meta["extra_body_kept"] is False

    settings, _ = replay_settings(tmp_path, session)

    assert asyncio.run(replay(session, settings, profile)) == [SET_ASIDE]


def test_what_the_owner_adds_is_masked_in_place_and_nothing_else_is_touched(tmp_path, monkeypatch):
    """A short or common value in the extra body must not be masked as a substring, which
    would cut into the keys and the other settings a replay builds from. Each string value
    goes in place; the keys, the backend, the model and the endpoint stay whole."""
    session, _settings, profile = live_recorded(
        tmp_path, monkeypatch, LLM_EXTRA_BODY='{"note": "x", "vendor": "openai"}'
    )
    kept = session.meta["llm"]
    assert set(kept) == {"backend", "model", "base_url", "extra_body"}
    assert kept["backend"] == "openai" and kept["model"] == "canned"
    assert kept["extra_body"] == {"note": "[REDACTED]", "vendor": "[REDACTED]"}
    assert session.meta["extra_body_kept"] is False

    settings, _ = replay_settings(tmp_path, session)

    assert asyncio.run(replay(session, settings, profile)) == [SET_ASIDE]
