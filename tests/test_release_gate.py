import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.check_release import scan_history, trace_manifest


def test_manifest_returns_missing_trace_for_gate_to_reject(tmp_path):
    report = tmp_path / "RESULTS.md"
    report.write_text("[JSONL](traces/01.jsonl)\n[JSONL](traces/02.jsonl)\n")
    listed = trace_manifest(report, 2)
    assert len(listed) == 2 and not listed[1].exists()
    with pytest.raises(ValueError, match="3 distinct"):
        trace_manifest(report, 3)


def _trace(digest: str, *, trigger: str | None = None) -> str:
    """A trace in the order the run writes it: the stage comes before the `run.trigger` event
    that carries the input's digest, and a later event carries the same text, as a feed's own
    content could."""
    first = '{"event": "run.started"}\n{"event": "run.stage", "data": {"stage": "discover"}}\n'
    fired = "trap-pack:sha256:" + digest if trigger is None else trigger
    trigger_line = f'{{"event": "run.trigger", "data": {{"trigger": "{fired}"}}}}\n'
    other = f'{{"event": "tool.call", "data": {{"note": "trap-pack:sha256:{digest}"}}}}\n'
    return first + trigger_line + other


def _report(tmp_path, first: str, second: str, *, trigger: str | None = None) -> Path:
    traces = tmp_path / "traces"
    traces.mkdir(parents=True)
    (traces / "01.jsonl").write_text(_trace(first, trigger=trigger))
    (traces / "02.jsonl").write_text(_trace(second))
    report = tmp_path / "RESULTS.md"
    row = "| `track/{}` | `{}` | `{}` | Unsupported | [JSONL](traces/{}.jsonl) |\n"
    report.write_text(
        "| Input | SHA-256 prefix | Refusal | Status | Trace |\n| --- | --- | --- | --- | --- |\n"
        + row.format("01-a.html", first[:12], "content_type", "01")
        + row.format("02-b.html", second[:12], "bad_feed", "02")
    )
    return report


def test_swapped_evidence_links_do_not_pass(tmp_path):
    """Two valid traces whose links were swapped each verify on their own."""
    first, second = "a" * 64, "b" * 64
    assert len(trace_manifest(_report(tmp_path, first, second), 2)) == 2
    swapped = _report(tmp_path / "other", first, second)
    text = (
        swapped.read_text()
        .replace("traces/01.jsonl", "T")
        .replace("traces/02.jsonl", "traces/01.jsonl")
        .replace("T", "traces/02.jsonl")
    )
    swapped.write_text(text)
    with pytest.raises(ValueError, match="does not record that input"):
        trace_manifest(swapped, 2)


def test_a_digest_outside_the_trigger_event_does_not_stand_for_the_input(tmp_path):
    """The first matching text anywhere used to be taken, whoever wrote it into the trace."""
    first, second = "a" * 64, "b" * 64
    with pytest.raises(ValueError, match="does not record that input"):
        trace_manifest(_report(tmp_path, first, second, trigger="manual"), 2)


def test_reviewed_blob_still_scanned_at_another_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    (tmp_path / "docs").mkdir()
    line = 'example = "https://user:' + 'pass@sample.example/"'
    digest = hashlib.sha256(line.encode()).hexdigest()
    (tmp_path / "a.py").write_text(line + "\n")
    (tmp_path / "b.py").write_text(line + "\n")
    (tmp_path / "docs/release-reviewed-fixtures.txt").write_text(f"a.py url_userinfo {digest}\n")
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    _, _, reviewed, findings = scan_history()
    assert reviewed == 1
    assert len(findings) == 1 and findings[0].startswith("b.py at ")


def test_a_missing_destination_folder_stops_the_recorder_before_anything_is_written(
    tmp_path, monkeypatch
):
    from scripts.record_demo import main

    output = tmp_path / "demo.mp4"
    trace = tmp_path / "demo.jsonl"
    stop = tmp_path / "audits" / "stop.jsonl"  # its folder does not exist
    monkeypatch.setattr(
        sys, "argv", ["record_demo", str(output), "--trace", str(trace), "--stop-trace", str(stop)]
    )
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 2
    assert not output.exists() and not trace.exists()


def test_the_gate_runs_when_its_file_is_run_directly(tmp_path):
    """`python scripts/check_release.py` raised ModuleNotFoundError: only `python -m
    scripts.check_release` worked, and a judge who runs the file gets a traceback from the
    release gate. The file is run from another folder, without the editable install that
    would put the repository on the path for it."""
    import sysconfig

    root = Path(__file__).resolve().parents[1]
    packages = sysconfig.get_paths()["purelib"]  # this interpreter's third-party packages
    program = (
        "import runpy, sys\n"
        "sys.path.append(sys.argv[2])  # those alone: no editable install, no repository\n"
        "sys.argv = [sys.argv[1], '--help']\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    done = subprocess.run(
        [
            sys.executable,
            "-I",  # no PYTHONPATH, no user site
            "-S",  # no site: no editable install puts the repository on the path
            "-c",
            program,
            str(root / "scripts" / "check_release.py"),
            packages,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert "release candidate" in done.stdout
