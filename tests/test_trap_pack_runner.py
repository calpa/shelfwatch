import asyncio
import hashlib
from pathlib import Path

import pytest

from scripts.run_trap_pack import OFFICIAL_SHA256, measure, official_inputs


def test_partial_official_input_directory_cannot_report_completion(tmp_path):
    folder = tmp_path / "track"
    folder.mkdir()
    (folder / "01-input.txt").write_text("sample")
    with pytest.raises(ValueError, match="01 to 20"):
        official_inputs(tmp_path)


def test_twenty_files_with_the_organizers_names_are_not_enough(tmp_path):
    """Numbering was the only check. Now every file must be the organizer's bytes."""
    for relative, digest in sorted(OFFICIAL_SHA256.items()):
        folder = tmp_path / relative.split("/")[0]
        folder.mkdir(exist_ok=True)
        (tmp_path / relative).write_bytes(b"not the organizer's file " + digest.encode())
    with pytest.raises(ValueError, match="is not the organizer's file"):
        official_inputs(tmp_path)


def test_matching_fixtures_are_accepted_with_the_bytes_that_were_checked(tmp_path, monkeypatch):
    """The positive case: files whose bytes are the ones named are let through, once read."""
    from scripts import run_trap_pack

    contents = {}
    for relative in OFFICIAL_SHA256:
        folder = tmp_path / relative.split("/")[0]
        folder.mkdir(exist_ok=True)
        contents[relative] = f"the bytes of {relative}".encode()
        (tmp_path / relative).write_bytes(contents[relative])
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
    monkeypatch.setattr(run_trap_pack, "OFFICIAL_SHA256", digests)
    verified = official_inputs(tmp_path)
    assert len(verified) == 20
    assert {path.relative_to(tmp_path).as_posix(): data for path, data, _ in verified} == (contents)


def test_measure_serves_the_bytes_it_was_given(tmp_path):
    page = tmp_path / "01-page.html"
    page.write_text("what is on disk now")
    checked = b"<p>what was checked</p>"
    outcome, digest = asyncio.run(measure(page, tmp_path, checked))
    assert outcome == "content_type" and digest == hashlib.sha256(checked).hexdigest()
    assert f"trap-pack:sha256:{digest}" in (tmp_path / "01-page.jsonl").read_text()


def test_capture_hands_measure_the_bytes_that_were_verified(tmp_path, monkeypatch):
    """The runner as a whole: every input reaches the sandbox as the bytes whose digest was
    checked, in order, and the report links each row to the trace of its own input."""
    from scripts import run_trap_pack

    contents = {}
    for relative in OFFICIAL_SHA256:
        folder = tmp_path / "traps" / relative.split("/")[0]
        folder.mkdir(parents=True, exist_ok=True)
        contents[relative] = f"the bytes of {relative}".encode()
        (tmp_path / "traps" / relative).write_bytes(contents[relative])
    monkeypatch.setattr(
        run_trap_pack,
        "OFFICIAL_SHA256",
        {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()},
    )
    verify = run_trap_pack.official_inputs

    def verify_then_change_the_files(traps):
        """The files change on disk as soon as they are verified: a later reread is visible."""
        verified = verify(traps)
        for path, _data, _digest in verified:
            path.write_bytes(b"changed on disk after the check " + path.name.encode())
        return verified

    served = []

    async def fake_measure(path, traces, data=None):
        served.append((path.name, data))
        return "content_type", hashlib.sha256(data).hexdigest()

    monkeypatch.setattr(run_trap_pack, "official_inputs", verify_then_change_the_files)
    monkeypatch.setattr(run_trap_pack, "measure", fake_measure)
    output = tmp_path / "out"
    asyncio.run(run_trap_pack.capture(tmp_path / "traps", output))

    names = sorted(contents)
    assert [name for name, _ in served] == [Path(name).name for name in names]
    assert [data for _, data in served] == [contents[name] for name in names]
    rows = [
        line for line in (output / "RESULTS.md").read_text().splitlines() if line.startswith("| `")
    ]
    assert len(rows) == 20
    for row, name, (_stem, data) in zip(rows, names, served, strict=True):
        assert row.startswith(f"| `{name}` | `{hashlib.sha256(data).hexdigest()[:12]}` |")
        assert row.endswith(f"[JSONL](traces/{Path(name).stem}.jsonl) |")


def test_the_digests_name_every_official_input_once():
    numbers = sorted(int(name.split("/")[1][:2]) for name in OFFICIAL_SHA256)
    assert numbers == list(range(1, 21))
    assert len({name.split("/")[0] for name in OFFICIAL_SHA256}) == 6
    assert all(len(digest) == 64 for digest in OFFICIAL_SHA256.values())


def test_size_refusal_does_not_count_as_format_evidence(tmp_path):
    oversized = tmp_path / "01-large.txt"
    oversized.write_bytes(b"x" * 5_000_001)
    with pytest.raises(ValueError, match="not a format determination"):
        asyncio.run(measure(oversized, tmp_path))
    assert not list(tmp_path.glob("*.jsonl"))


def test_mime_refusal_trace_identifies_actual_fixture_bytes(tmp_path):
    page = tmp_path / "01-page.html"
    page.write_text("<p>Example</p>")
    outcome, digest = asyncio.run(measure(page, tmp_path))
    assert outcome == "content_type"
    assert f"trap-pack:sha256:{digest}" in (tmp_path / "01-page.jsonl").read_text()
