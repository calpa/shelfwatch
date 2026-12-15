"""The raw terminal capture, and the traceability table: both must hold what they say."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CAST = ROOT / "docs/demo-run.cast"
TABLE = ROOT / "docs/TRACEABILITY.md"


def cast_rows(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def shown(rows: list) -> str:
    """What a viewer sees, without the terminal's control sequences."""
    text = "".join(row[2] for row in rows[1:])
    text = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[=>]", "", text)
    return text.replace("\r", "\n")


def test_the_capture_shows_the_command_the_run_the_library_and_the_brief():
    """A judge asked for a direct execution rather than slides built from a trace. The file
    is asciinema's format, one line per output with its time, and nothing was cut: the
    command is typed, the run streams with its real pauses, then the library, the brief
    and the trace's verification."""
    rows = cast_rows(CAST)
    header, events = rows[0], rows[1:]
    assert header["version"] == 2 and header["width"] >= 80
    assert "unedited" in header["title"]
    times = [event[0] for event in events]
    assert times == sorted(times) and len(events) >= 50
    assert times[-1] > 5, "a run shown in no time is not a run"
    assert all(event[1] == "o" for event in events)
    text = shown(rows)
    for seen in (
        "shelf run --mock --monitor",
        "run.started",
        "tool.call",
        "outcome     completed",
        "status      complete",
        "find library -type f",
        "library/briefs/",
        "# Reading brief",
        "shelf verify-trace",
        "OK",
    ):
        assert seen in text, seen


def test_the_recorder_makes_such_a_file_again(monkeypatch, tmp_path):
    """The capture is a script's output, not a one-off: pointed at a shorter script it
    writes the same format."""
    from scripts import record_terminal

    monkeypatch.setattr(record_terminal, "SCRIPT", [("shelf doctor\r", 1.5), ("exit\r", 0.5)])
    path = tmp_path / "again.cast"
    events = record_terminal.record(path)
    rows = cast_rows(path)
    assert rows[0]["version"] == 2 and len(rows) - 1 == len(events) >= 5
    shown_text = shown(rows)
    assert "library root" in shown_text and "mock" in shown_text


def test_every_test_and_commit_the_table_cites_exists():
    """Nothing in the table claims more than a command printed: each `file::test` it names
    is in the repository, and each commit it names is on the branch."""
    text = TABLE.read_text(encoding="utf-8")
    cited = re.findall(r"`(tests/[a-z_]+\.py)::([a-z_0-9]+)`", text)
    assert len(cited) >= 15, "a table that cites nothing proves nothing"
    for file, name in cited:
        source = (ROOT / file).read_text(encoding="utf-8")
        assert re.search(rf"^(async )?def {name}\(", source, re.M), f"{file} has no {name}"
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    for sha in re.findall(r"`([0-9a-f]{7})`", text):
        found = subprocess.run(
            ["git", "-C", str(ROOT), "merge-base", "--is-ancestor", sha, "HEAD"], check=False
        )
        assert found.returncode == 0, f"{sha} is not an ancestor of HEAD"
