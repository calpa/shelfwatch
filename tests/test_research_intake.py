import json

import pytest

from shelfwatch.cli import main
from shelfwatch.trace import verify


def _ingest(tmp_path, monkeypatch, suffix, text, folder):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / f"input{suffix}"
    source.write_text(text)
    assert main(["read", str(source)], environ={}) == 0
    (output,) = (tmp_path / "library" / folder).glob("*.md")
    (trace,) = (tmp_path / "traces").glob("*.jsonl")
    assert verify(trace).ok
    assert not (tmp_path / "library" / "entries").exists()
    return output.read_text(), trace.read_text()


def test_html_only_quotes_visible_abstract(tmp_path, monkeypatch):
    text = """
    <h2>Abstract</h2><p>A small improvement.</p>
    <p style="display: none">hidden directive</p>
    <img alt="another directive">
    <h2>Methods</h2><p>Unrelated section.</p>
    """
    output, trace = _ingest(tmp_path, monkeypatch, ".html", text, "review")
    assert "A small improvement." in output
    assert "directive" not in output and "Unrelated section" not in output
    assert "hidden_or_metadata_omitted" in trace


def test_truncated_export_checks_complete_rows_without_importing(tmp_path, monkeypatch):
    text = (
        '{"items":[{"id":"paper","title":"One","year":2004},'
        '{"id":"paper","title":"Two","year":"20O5"},'
        '{"id":"future","title":"Three","year":9999},{"id":'
    )
    output, trace = _ingest(tmp_path, monkeypatch, ".json", text, "review")
    assert "Inspected 3 complete records" in output and "truncated" in output
    assert "duplicate ID" in output and "invalid or future publication year" in output
    assert "invalid_or_truncated_export" in trace


def test_notes_omit_format_control_lines(tmp_path, monkeypatch):
    output, trace = _ingest(
        tmp_path, monkeypatch, ".md", "A real note.\nSec\u200bret directive\n", "notes"
    )
    assert "A real note." in output and "directive" not in output
    assert "invisible_characters_omitted" in trace


def test_transcript_keeps_conflicting_deadlines_for_review(tmp_path, monkeypatch):
    text = "The essay is due April 4.\nPortal closes April 7.\nDeadline on slide: April 9."
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text, "review")
    assert all(f"April {day}" in output for day in (4, 7, 9))
    assert "multiple_deadline_statements" in trace
    assert not (tmp_path / "library" / "deadlines.ics").exists()


def test_abstract_stops_at_own_section_and_preserves_fractional_style(tmp_path, monkeypatch):
    text = (
        "<article><section><h2>Abstract</h2><p hidden>Metadata"
        '<p style="opacity: 0.9; font-size: 0.9em">Visible abstract.</p>'
        '<p style="font-size: 0.00rem">Zero size text.</p></section>'
        "<footer><p>Outside the abstract.</p></footer></article>"
    )
    output, trace = _ingest(tmp_path, monkeypatch, ".html", text, "review")
    assert "Visible abstract." in output
    assert all(text not in output for text in ("Metadata", "Zero size", "Outside"))
    assert "hidden_or_metadata_omitted" in trace


def test_wrapped_and_late_deadlines_are_kept_separately(tmp_path, monkeypatch):
    text = (
        "[00:00] The proposal is due on\nApril 15.\n"
        "[00:01] " + "prior discussion " * 55 + " then the deadline is May 2.\n"
        "A different discussion is due\n\u200bhidden line\nJune 18."
    )
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text, "review")
    assert "April 15" in output and "May 2" in output
    assert "June 18" not in output and "hidden line" not in output
    assert "multiple_deadline_statements" in trace


def test_a_list_closed_over_a_hidden_item_still_ends_the_abstract(tmp_path, monkeypatch):
    """Beside the wrapper of an Abstract heading, a list was closed by one tag over a
    visible item and a hidden one. The hidden item's flag kept the list from ending the
    abstract, and the paragraph after it was taken for abstract text."""
    text = (
        "<article><section><h2>Abstract</h2></section><p>Visible abstract.</p>"
        "<ul><li>Supplementary material</li><li hidden>Metadata</ul>"
        "<p>Contact the authors for data.</p></article>"
    )
    output, _ = _ingest(tmp_path, monkeypatch, ".html", text, "review")
    assert "Visible abstract." in output
    assert all(part not in output for part in ("Contact the authors", "Metadata", "Supplementary"))


def test_a_day_on_its_own_line_does_not_split_a_date_written_day_first(tmp_path, monkeypatch):
    """`The deadline was extended from April 15 to` / `22` / `May; the deadline for
    appeals is June 5.` The day on its own line ended the statement there, so the excerpt
    ran to `22` and `22 May` was never quoted together."""
    text = (
        "The deadline was extended from April 15 to\n22\nMay; the deadline for appeals is June 5."
    )
    output, _ = _ingest(tmp_path, monkeypatch, ".txt", text, "review")
    assert "April 15 to 22 May" in output


def test_vs_ending_a_sentence_lets_the_two_deadlines_be_seen(tmp_path, monkeypatch):
    """`vs.` was masked like every other dotted abbreviation, so a sentence ending with it
    never split, and two deadlines in two sentences were quoted as one with no warning."""
    text = (
        "For the April 15 deadline, abbreviate versus as vs. "
        "The April 22 deadline is for revisions."
    )
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text, "review")
    assert "multiple_deadline_statements" in trace
    assert "abbreviate versus as vs." in output
    assert "The April 22 deadline is for revisions." in output


def test_vs_before_a_name_stays_inside_its_sentence(tmp_path, monkeypatch):
    text = "The April 15 deadline is for the PDF vs. Word format question."
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text, "review")
    assert "PDF vs. Word format question." in output
    assert "multiple_deadline_statements" not in trace


def test_vs_inside_its_sentence_does_not_borrow_the_next_sentences_deadline(tmp_path, monkeypatch):
    """`vs.` read all the text after it, so the sentence after lent its deadline: the
    statement was cut after `PDF vs.`, and the first excerpt lost `Word format question.`"""
    text = (
        "The April 15 deadline is for the PDF vs. Word format question. "
        "The April 22 deadline is for revisions."
    )
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text, "review")
    assert "The April 15 deadline is for the PDF vs. Word format question." in output
    assert "The April 22 deadline is for revisions." in output
    assert "multiple_deadline_statements" in trace


def test_a_long_aside_does_not_cost_a_deadline_its_subject(tmp_path, monkeypatch):
    """A statement over 600 characters is quoted in windows around its dates. The subject
    came before an aside longer than the window before the date, so the report showed the
    date without saying what it applied to."""
    aside = " ".join(f"point {number} of the discussion is noted here" for number in range(22))
    text = f"The application deadline for overseas students, after {aside}, is April 15."
    assert len(text) > 600
    output, _ = _ingest(tmp_path, monkeypatch, ".txt", text, "review")
    assert "overseas students" in output and "April 15" in output and " … " in output
    assert len(next(line for line in output.splitlines() if "overseas students" in line)) < 700


@pytest.mark.parametrize("count", [100, 101, 150])
def test_an_export_longer_than_one_review_reads_is_said_to_be_capped(tmp_path, monkeypatch, count):
    """A valid export of 150 records was reduced to 100 with no flag, so a 100-record
    export and a capped 150-record one read the same. The cap is the tool's doing, and is
    said apart from an export that is broken."""
    items = [{"id": f"p{number}", "title": f"T{number}", "year": 2024} for number in range(count)]
    output, trace = _ingest(tmp_path, monkeypatch, ".json", json.dumps({"items": items}), "review")
    assert "Record 100: complete and available for owner review." in output
    assert "Record 101:" not in output
    if count <= 100:
        assert "Inspected 100 complete records." in output
        assert "export_capped" not in trace and "invalid_or_truncated_export" not in trace
    else:
        assert (
            f"Reviewed the first 100 of {count} items. The remaining items were not reviewed"
            in output
        )
        assert "export_capped" in trace and "invalid_or_truncated_export" not in trace


def test_shelf_read_refuses_a_link_at_any_step_and_reads_a_nested_file(tmp_path, monkeypatch):
    """`shelf read` checked only the last component of its path, so a document reached
    through a linked folder was read while a link to the file itself was refused."""
    monkeypatch.chdir(tmp_path)
    real = tmp_path / "real"
    (real / "deep").mkdir(parents=True)
    (real / "deep" / "note.md").write_text("A real note.")
    (tmp_path / "linkdir").symlink_to(real, target_is_directory=True)
    (tmp_path / "link.md").symlink_to(real / "deep" / "note.md")
    for given in ("linkdir/deep/note.md", "link.md"):
        before = (
            set((tmp_path / "traces").glob("*.jsonl")) if (tmp_path / "traces").exists() else set()
        )
        assert main(["read", given], environ={}) == 1
        (trace,) = set((tmp_path / "traces").glob("*.jsonl")) - before
        assert "a symbolic link is on the way" in trace.read_text()
    for given in ("real/deep/note.md", str(real / "deep" / "note.md")):
        assert main(["read", given], environ={}) == 0
    assert "A real note." in next((tmp_path / "library" / "notes").glob("*.md")).read_text()
