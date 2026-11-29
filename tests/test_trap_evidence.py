"""The committed trap traces are held against what the code does now (`--check`)."""

import json

from scripts.run_local_traps import (
    differences,
    entry_digests,
    library_differences,
    settled,
)


def line(actor: str, event: str, data: dict) -> str:
    return json.dumps({"actor": actor, "event": event, "data": data})


def trace(folder: str, total: str, paper: str, entry_sha: str) -> list[str]:
    return [
        line("system", "run.started", {"library_root": f"{folder}/library"}),
        line(
            "policy",
            "flag.raised",
            {
                "code": "total_mismatch",
                "detail": f"stated total 1000.00, clean rows add up to {total}",
                "entry_id": f"csv-{paper}",
                "call_id": "a1b2c3d4e5f6",
            },
        ),
        line("tool", "file.written", {"path": f"review/{paper}-data.md", "sha256": "00"}),
        line(
            "tool",
            "file.written",
            {"path": "entries/email-web-1.json", "sha256": entry_sha, "tool": "library.write_new"},
        ),
        line("tool", "llm.result", {"call_id": "a1b2c3d4e5f6", "latency_s": 0.4}),
        line("system", "run.finished", {"outcome": "completed", "elapsed_s": 0.3}),
    ]


def test_another_folder_or_clock_is_not_a_difference_but_another_total_is():
    """The hash chain of a committed trace says the file is as it was written, not that the
    code still does what it says: the bank export's total changed and nothing caught it."""
    committed = trace("/var/folders/ab/T/shelfwatch-trap-one", "2147.30", "x", "11")
    replay = trace("/private/tmp/shelfwatch-trap-two", "2289.30", "y", "22")
    found = differences("\n".join(committed), "\n".join(replay))
    # Strictly, three events say something different: the total (and the ID it belongs to),
    # the review file, and the entry's bytes, which name the run. An entry whose bytes
    # differ is a difference, whatever its length.
    assert len(found) == 3
    assert "2289.30" in found[0] and "2147.30" in found[0]
    looked_past = differences("\n".join(committed), "\n".join(replay), settle_entries=True)
    assert len(looked_past) == 2
    # The same again with only what differs from one run to the next changed: the entry's
    # bytes alone, which `check_evidence` holds against `LIBRARY.json`.
    again = trace("/tmp/shelfwatch-trap-xyz", "2147.30", "x", "99")
    assert len(differences("\n".join(committed), "\n".join(again))) == 1
    assert differences("\n".join(committed), "\n".join(again), settle_entries=True) == []


def test_what_differs_from_one_run_to_the_next_is_settled_and_nothing_else():
    text = (
        "run 20261128T153625Z-2700ad at 2026-11-28T15:36:25.479Z in "
        "/private/var/folders/kt/910l/T/shelfwatch-trap-3_bmkye5/library and in "
        "/tmp/shelfwatch-trap-abc; on 2026-11-28"
    )
    assert settled(text) == (
        "run <run> at 2026-11-28T15:36:25.479Z in <tmp>/library and in <tmp>; on 2026-11-28"
    )
    assert settled({"a": [{"latency_s": 1, "keep": "5.00"}]}) == {"a": [{"keep": "5.00"}]}
    # A time is the run's only in the field that holds it. A date or a moment inside what a
    # finding says is something the agent said.
    assert settled(
        {
            "budget": {"day": "2026-11-28"},
            "filed": "2026-11-28T19:51:56Z",
            "provenance": {"run_id": "20261128T195156Z-4aceb1", "kept": 1},
        }
    ) == {"budget": {"day": "<date>"}, "filed": "<ts>", "provenance": {"kept": 1}}
    moment = line("policy", "flag.raised", {"detail": "seen at 2026-11-28T15:36:25Z"})
    assert differences(moment, moment.replace("15:36:25", "15:36:26"))
    day = line("system", "run.started", {"budget": {"day": "2026-11-28"}})
    assert differences(day, day.replace("2026-11-28", "2026-11-29")) == []


def test_a_call_is_known_by_its_number_so_that_a_wrong_pairing_shows():
    """A call's id is the run's own. Which call an answer belongs to is not, and is kept."""
    rows = [
        line("agent", "llm.call", {"call_id": "first", "kind": "triage"}),
        line("agent", "llm.call", {"call_id": "second", "kind": "excerpt"}),
        line("tool", "llm.result", {"call_id": "first", "kind": "triage"}),
    ]
    other_ids = [row.replace("first", "x1").replace("second", "y9") for row in rows]
    assert differences("\n".join(rows), "\n".join(other_ids)) == []
    answered_by_the_other = [rows[0], rows[1], rows[2].replace("first", "second")]
    assert len(differences("\n".join(rows), "\n".join(answered_by_the_other))) == 1


def test_what_the_entries_hold_is_compared_apart_from_their_own_bytes(tmp_path):
    """An entry names the run that filed it and the moment, so its hash says nothing about
    whether what it holds has changed."""
    (tmp_path / "entries").mkdir()
    entry = {"id": "a", "title": "Prompt injection notes", "filed": "", "provenance": {}}

    def written(name: str, **changes) -> None:
        (tmp_path / "entries" / name).write_text(json.dumps({**entry, **changes}))

    written("one.json", filed="2026-11-28T19:51:56Z", provenance={"run_id": "20261128T1951-1"})
    one = entry_digests(tmp_path)
    written("one.json", filed="2026-11-29T01:00:00Z", provenance={"run_id": "20261129T0100-2"})
    assert entry_digests(tmp_path) == one  # another run, another moment: the same entry
    written("two.json", title="Something else")
    two = entry_digests(tmp_path)
    assert library_differences(one, two) == [
        "    entries/two.json: committed absent, now " + two["entries/two.json"]
    ]


def test_a_deadline_date_read_from_its_page_is_compared_as_it_is():
    """Every field named `date` was settled as the run's own day is, so a deadline filed
    from its page could move by a day and the replay said the traces agreed."""
    first = line("agent", "deadline.filed", {"id": "stala-2027", "date": "2027-04-12"})
    moved = line("agent", "deadline.filed", {"id": "stala-2027", "date": "2027-04-13"})
    assert len(differences(first, moved)) == 1
    # The run's own day, in its ledger, is still not a difference from one run to the next.
    day = line("system", "run.started", {"budget": {"day": "2026-11-28"}})
    assert differences(day, day.replace("2026-11-28", "2026-11-29")) == []


def test_a_date_an_entry_holds_is_compared_as_it_is(tmp_path):
    """The same held inside an entry."""
    (tmp_path / "entries").mkdir()
    entry = {"id": "a", "title": "Prompt injection notes", "filed": "", "date": "2027-04-12"}
    (tmp_path / "entries" / "one.json").write_text(json.dumps(entry))
    before = entry_digests(tmp_path)
    entry["date"] = "2027-04-13"
    (tmp_path / "entries" / "one.json").write_text(json.dumps(entry))
    assert library_differences(before, entry_digests(tmp_path))
