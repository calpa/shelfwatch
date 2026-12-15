"""A recorded session replays to the same decisions, with no key and no network."""

import asyncio
import json
import shutil
from pathlib import Path

from shelfwatch.cli import main
from shelfwatch.config import Settings
from shelfwatch.profile import load as load_profile
from shelfwatch.replay import differences, replay
from shelfwatch.session import Session
from shelfwatch.trace import verify

ROOT = Path(__file__).resolve().parents[1]


def recorded(tmp_path: Path, monkeypatch, **more) -> tuple[Session, Path]:
    """One mock cycle with the recorder on; its session folder and the working folder."""
    work = tmp_path / "recorded"
    work.mkdir()
    monkeypatch.chdir(work)
    shutil.copy(ROOT / "profile.example.toml", work / "profile.toml")
    env = {"PROFILE": "profile.toml", "RECORD_SESSION": "1", **more}
    assert main(["run", "--mock"], environ=env) == 0
    (folder,) = (work / "state" / "sessions").iterdir()
    return Session(folder), work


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
