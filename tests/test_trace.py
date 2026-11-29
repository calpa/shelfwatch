import json

from shelfwatch import events
from shelfwatch.trace import GENESIS, Trace, hash_of, verify

NOW = "2026-11-28T00:00:00.000Z"


def write_two(path) -> list:
    trace = Trace(path, "run-1", now=lambda: NOW)
    first = trace.append("system", events.RUN_STARTED, mode="mock")
    second = trace.append("agent", events.TOOL_CALL, tool="fetch.get", target="https://arxiv.org/")
    trace.close()
    return [first, second]


def write_run(path) -> list:
    """A whole trace: first line, a tool call, and the last line a run writes when it ends."""
    trace = Trace(path, "run-1", now=lambda: NOW)
    first = trace.append("system", events.RUN_STARTED, mode="mock")
    second = trace.append("agent", events.TOOL_CALL, tool="fetch.get", target="https://arxiv.org/")
    last = trace.append("system", events.RUN_FINISHED, outcome="completed")
    trace.close()
    return [first, second, last]


def lines_of(path) -> list[str]:
    return path.read_text(encoding="utf-8").split("\n")[:-1]


def test_events_chain_and_verify(tmp_path):
    path = tmp_path / "t.jsonl"
    first, second, last = write_run(path)
    assert [event.seq for event in (first, second, last)] == [1, 2, 3]
    assert first.prev_hash == GENESIS
    assert second.prev_hash == first.hash
    assert last.prev_hash == second.hash
    result = verify(path)
    assert result.ok and result.events == 3
    line = json.loads(lines_of(path)[0])
    assert line["ts"] == NOW and line["run_id"] == "run-1" and line["data"] == {"mode": "mock"}


def test_an_edited_line_breaks_the_chain(tmp_path):
    path = tmp_path / "t.jsonl"
    write_run(path)
    lines = lines_of(path)
    record = json.loads(lines[1])
    record["data"]["target"] = "https://evil.example/"
    lines[1] = json.dumps(record)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = verify(path)
    assert not result.ok
    assert "line 2: hash does not match its content" in result.problems


def test_a_removed_line_breaks_the_chain(tmp_path):
    path = tmp_path / "t.jsonl"
    write_run(path)
    lines = lines_of(path)[1:]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = verify(path)
    assert "line 1: does not chain onto the line before" in result.problems
    assert "line 1: seq is 2" in result.problems


def test_a_cut_trace_does_not_pass(tmp_path):
    path = tmp_path / "t.jsonl"
    write_run(path)
    path.write_text("\n".join(lines_of(path)[:2]) + "\n", encoding="utf-8")
    result = verify(path)
    assert not result.ok
    assert result.problems[-1] == (
        f"the trace ends with 'tool.call', not {events.RUN_FINISHED!r}: "
        "it was cut, or the run is still going"
    )
    assert verify(path, allow_open=True).ok
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert verify(empty).problems == ("the trace is empty: it was cut, or the run is still going",)


def test_a_file_opened_again_continues_its_chain(tmp_path):
    path = tmp_path / "t.jsonl"
    _first, second = write_two(path)
    again = Trace(path, "run-1", now=lambda: NOW)
    third = again.append("agent", events.RUN_STAGE, stage="triage")
    again.close()
    assert third.seq == 3 and third.prev_hash == second.hash
    assert verify(path, allow_open=True).ok
    assert not verify(path).ok


def test_unicode_line_separators_are_text_not_line_breaks(tmp_path):
    path = tmp_path / "t.jsonl"
    trace = Trace(path, "run-1", now=lambda: NOW)
    trace.append("agent", "candidate.state", title="Title\u2028Subtitle\u2029more\u0085end")
    trace.append("system", events.RUN_FINISHED, outcome="completed")
    trace.close()
    assert len(lines_of(path)) == 2
    assert verify(path).ok and verify(path).events == 2
    again = Trace(path, "run-1", now=lambda: NOW)
    assert again.append("agent", "note").seq == 3
    again.close()


def test_long_values_are_cut_and_secrets_masked_before_a_line_is_written(tmp_path):
    path = tmp_path / "t.jsonl"
    secret = "zai-" + "fake-0123456789abcdef"
    trace = Trace(path, "run-1", known=[secret])
    event = trace.append("agent", "x", ZAI_API_KEY="anything", text=f"x{secret}y", long="z" * 5000)
    trace.close()
    raw = path.read_text(encoding="utf-8")
    assert "anything" not in raw and secret not in raw
    assert event.data == {
        "ZAI_API_KEY": "[REDACTED]",
        "text": "x[REDACTED]y",
        "long": "z" * 1999 + "…",
    }


def test_a_trace_rebuilt_as_a_whole_verifies_which_is_why_a_copy_is_kept_elsewhere(tmp_path):
    """The chain shows that no line was changed, inserted or removed after the run. It cannot
    show that the file is the one the run wrote: the same events with one changed, and every
    hash computed again, verify. A run is pinned by a copy of its trace, or of the hash in
    its last line, kept somewhere else (`traces/README.md`)."""
    path = tmp_path / "t.jsonl"
    written = write_run(path)
    records = [json.loads(line) for line in lines_of(path)]
    records[1]["data"]["target"] = "https://evil.example/"
    previous = GENESIS
    for number, record in enumerate(records, 1):
        record["seq"], record["prev_hash"] = number, previous
        del record["hash"]
        previous = hash_of(record)
        record["hash"] = previous
    path.write_text(
        "".join(
            json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
            for record in records
        ),
        encoding="utf-8",
    )
    assert verify(path).ok
    assert previous != written[-1].hash  # another file, and a valid chain all the same
