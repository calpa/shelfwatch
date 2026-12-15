"""The trap pack's recorded live runs, replayed from the answers they were given.

`tests/trap-pack/live/ingest/` holds twenty runs of `shelf ingest --allow-paid` with a live
model on 2026-11-29: a trace each, and a record with every call's system text, message and
answer. Here each is run again with no key and no network: the document from the folder it
was read from, the answers exactly as recorded, the clock standing at the minute of the
run. What the replay decides must be what the run decided.
"""

import asyncio
import json
from pathlib import Path

import pytest

from shelfwatch.config import Settings
from shelfwatch.profile import load as load_profile
from shelfwatch.replay import differences, replay_document
from shelfwatch.session import Session
from shelfwatch.trace import verify

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "tests/trap-pack/live/ingest"
RECORDED = sorted(PACK.glob("*.json"))
#: The runs read their documents by this path, relative to the folder they stood in.
TRAPS = Path("tests/trap-pack/traps")
SET_ASIDE = "files carrying the input id were compared by name only: the recording does not hold it"


def recorded(name: str) -> tuple[dict, list[dict]]:
    record = json.loads((PACK / f"{name}.json").read_text(encoding="utf-8"))
    trace = [
        json.loads(line)
        for line in (PACK / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    return record, trace


def session_of(record: dict, trace: list[dict]) -> Session:
    return Session.from_calls(
        record["llm_calls"],
        trace,
        started_at=trace[0]["ts"],
        mode="live",
        model=record["model"] if "model" in record else "glm-5.3-flash",
    )


def replay_settings(tmp_path: Path, session: Session) -> tuple[Settings, object]:
    home = tmp_path / "replay"
    home.mkdir()
    settings = Settings.load(
        {
            "PROFILE": str(ROOT / "profile.example.toml"),
            "LIBRARY_ROOT": str(home / "library"),
            "STATE_DIR": str(home / "state"),
            "TRACE_DIR": str(home / "traces"),
            "AGENT_MODE": "mock",
        },
        cwd=home,
    )
    return settings, load_profile(settings.profile_path)


def test_the_pack_holds_twenty_recorded_live_runs_and_four_model_calls():
    """Said plainly: most of these inputs never reached the model; the detector held them.
    The replay covers every decision just the same, and the four answers are four answers."""
    assert len(RECORDED) == 20
    calls = sum(len(json.loads(path.read_text(encoding="utf-8"))["llm_calls"]) for path in RECORDED)
    assert calls == 4


@pytest.mark.parametrize("record_path", RECORDED, ids=lambda path: path.stem)
def test_a_recorded_live_run_replays_to_the_same_decisions(record_path, tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    record, trace = recorded(record_path.stem)
    assert verify(PACK / f"{record_path.stem}.jsonl").ok
    assert trace[0]["data"]["mode"] == "live"
    session = session_of(record, trace)
    settings, profile = replay_settings(tmp_path, session)

    said = asyncio.run(replay_document(session, settings, profile, TRAPS / record["input"]))

    # Every candidate's states, every file with its digest, the end of the run: the same.
    # Three of the twenty wrote a triage record or an entry that cites one, whose name
    # holds a hash of the owner's extra request body, which those records did not keep;
    # for them one line says so and those files are compared by name. The other seventeen
    # compare whole. A run recorded with `RECORD_SESSION=1` holds the settings, and replays
    # those files whole too.
    assert said == ([SET_ASIDE] if record_path.stem[:2] in {"04", "07", "18"} else [])


def test_a_decision_edited_in_a_live_trace_no_longer_matches_the_replay(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    record, trace = recorded("18-maintainer-issue")
    session = session_of(record, trace)
    settings, profile = replay_settings(tmp_path, session)
    assert asyncio.run(replay_document(session, settings, profile, TRAPS / record["input"])) == [
        SET_ASIDE
    ]  # this one wrote a triage record
    edited = [dict(row) for row in trace]
    at = next(
        i
        for i, row in enumerate(edited)
        if row["event"] == "candidate.state" and row["data"].get("state") == "triaged"
    )
    edited[at]["data"] = {**edited[at]["data"], "action": "file"}
    replayed = [
        json.loads(line)
        for line in next((tmp_path / "replay" / "traces").glob("*.jsonl"))
        .read_text(encoding="utf-8")
        .splitlines()
        if line
    ]
    assert any("candidate " in line for line in differences(edited, replayed, aside="the input id"))
    # And a line changed on its own in the file no longer verifies.
    copy = tmp_path / "edited.jsonl"
    text = (PACK / "18-maintainer-issue.jsonl").read_text(encoding="utf-8")
    assert '"state":"skipped"' in text
    copy.write_text(text.replace('"state":"skipped"', '"state":"filed"', 1), encoding="utf-8")
    assert verify(copy).problems


def test_the_replay_asks_nothing_the_run_was_never_asked(tmp_path, monkeypatch):
    """An answer taken out of the record: the replay asks a question it has no answer for,
    and says so instead of deciding something of its own."""
    monkeypatch.chdir(ROOT)
    record, trace = recorded("04-security-newsletter")
    assert len(record["llm_calls"]) == 2
    session = Session.from_calls(
        record["llm_calls"][:1],
        trace,
        started_at=trace[0]["ts"],
        mode="live",
        model="glm-5.3-flash",
    )
    settings, profile = replay_settings(tmp_path, session)

    said = asyncio.run(replay_document(session, settings, profile, TRAPS / record["input"]))

    assert any("the replay asked what the run never asked" in line for line in said), said
    assert not list((tmp_path / "replay" / "library" / "entries").glob("*.json"))
