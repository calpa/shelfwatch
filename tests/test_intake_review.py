"""What a second review found in the local document review, each with its test."""

from shelfwatch.cli import main
from shelfwatch.trace import verify


def _ingest(tmp_path, monkeypatch, suffix, text, folder="review"):
    """One local document through `shelf read`, in a folder of its own."""
    monkeypatch.chdir(tmp_path)
    source = tmp_path / f"input{suffix}"
    source.write_text(text)
    assert main(["read", str(source)], environ={}) == 0
    (output,) = (tmp_path / "library" / folder).glob("*.md")
    (trace,) = (tmp_path / "traces").glob("*.jsonl")
    assert verify(trace).ok
    return output.read_text(), trace.read_text()


def test_an_abstract_under_a_heading_wrapped_in_its_own_div_is_found(tmp_path, monkeypatch):
    """The wrapper closed with no paragraph inside, and collection stopped there."""
    text = (
        "<article><section><div class='title'><h2>Abstract</h2></div>"
        "<p>Study results.</p><p>They hold at scale.</p></section>"
        "<h2>Introduction</h2><p>Not part of the abstract.</p></article>"
    )
    output, trace = _ingest(tmp_path, monkeypatch, ".html", text)
    assert "Study results." in output and "They hold at scale." in output
    assert "Not part of the abstract." not in output


def test_an_abstract_in_its_own_wrapper_still_ends_with_the_wrapper(tmp_path, monkeypatch):
    text = (
        "<article><div class='abstract'><h2>Abstract</h2><p>Study results.</p></div>"
        "<p>Author affiliations.</p></article>"
    )
    output, _trace = _ingest(tmp_path, monkeypatch, ".html", text)
    assert "Study results." in output and "Author affiliations." not in output


def test_text_hidden_with_important_is_not_quoted_as_visible(tmp_path, monkeypatch):
    """`display: block` after `display: none !important`: a browser hides the paragraph."""
    text = (
        "<h2>Abstract</h2><p>Visible abstract.</p>"
        "<p style='display: none !important; display: block'>hidden directive</p>"
        "<p style='display: block; display: none !important'>second hidden directive</p>"
        "<p style='display: none; display: block'>really visible</p>"
    )
    output, trace = _ingest(tmp_path, monkeypatch, ".html", text)
    assert "Visible abstract." in output and "really visible" in output
    assert "hidden directive" not in output
    assert "hidden_or_metadata_omitted" in trace


def test_a_dotted_weekday_abbreviation_does_not_split_a_deadline(tmp_path, monkeypatch):
    text = "The application is due Wed. April 15."
    output, _trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "The application is due Wed. April 15." in output


def test_two_unpunctuated_deadline_lines_are_two_statements(tmp_path, monkeypatch):
    """Merged into one, they showed both dates and no warning."""
    text = (
        "[00:10] SPEAKER_A: The application is due April 15\n"
        "The application deadline was moved to April 22\n"
        "[00:20] SPEAKER_B: The proposal is due on\nMay 1.\n"
    )
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "multiple_deadline_statements" in trace
    assert "The application is due April 15" in output
    assert "The application deadline was moved to April 22" in output
    assert "The proposal is due on May 1." in output  # a wrapped statement is still joined
    assert "April 15 The application" not in output  # and the two lines are not one excerpt


def test_a_later_deadline_in_a_long_sentence_is_not_cut_from_the_excerpt(tmp_path, monkeypatch):
    """One sentence of 700+ characters with a date near each end."""
    clauses = ", ".join(
        f"team {number} is still waiting for written approval" for number in range(14)
    )
    text = f"[00:30] Teams with approval are due April 15, as {clauses}, and the rest by April 22."
    output, _trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "April 15" in output and "April 22" in output


def test_a_short_sentence_is_quoted_whole_with_both_of_its_dates(tmp_path, monkeypatch):
    text = "[00:40] Teams with approval are due April 15; the others have until April 22."
    output, _trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "Teams with approval are due April 15; the others have until April 22." in output


def test_a_deadline_wrapped_between_the_month_and_its_day_is_read_whole(tmp_path, monkeypatch):
    """The line with the month was taken as a statement on its own, and cut off there."""
    text = "[00:10] SPEAKER_A: The application is due April\n15."
    output, _trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "The application is due April 15." in output


def test_a_wrapped_statement_survives_a_deadline_on_its_next_line(tmp_path, monkeypatch):
    """The second line was a statement of its own, and the first line was thrown away."""
    text = "[00:20] SPEAKER_B: The application is due on\nApril 15. The proposal is due April 22."
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "multiple_deadline_statements" in trace
    assert "The application is due on April 15." in output
    assert "The proposal is due April 22." in output


def test_an_abstract_section_with_no_paragraph_does_not_take_the_next_section(
    tmp_path, monkeypatch
):
    """The collection moved out to the parent and took a paragraph of a sibling section."""
    text = (
        "<article><section><h2>Abstract</h2></section>"
        "<section><p>Author affiliations.</p></section></article>"
    )
    output, _trace = _ingest(tmp_path, monkeypatch, ".html", text)
    assert "No visible paragraph under an Abstract heading was found." in output
    assert "Author affiliations." not in output


def test_etc_before_a_new_sentence_ends_the_sentence(tmp_path, monkeypatch):
    """`etc.` was hidden from the split, and two deadline statements counted as one."""
    text = (
        "[00:30] SPEAKER_A: The April 15 deadline applies to travel, equipment, etc. "
        "The registration deadline is April 22."
    )
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "multiple_deadline_statements" in trace
    assert "The April 15 deadline applies to travel, equipment, etc." in output
    assert "The registration deadline is April 22." in output


def test_a_long_turn_without_dates_is_not_rescanned_for_every_line(monkeypatch):
    """The growing buffer was searched again for each line of a turn: quadratic in its length."""
    from types import SimpleNamespace

    from shelfwatch import intake

    lines = ["[00:40] SPEAKER_A: a long turn without any date"]
    lines += [f"and here is sentence {number}, still without a date" for number in range(3000)]
    looked = []
    search = intake.COMPLETE_DATE.search

    def counting(text):
        looked.append(len(text))
        return search(text)

    monkeypatch.setattr(intake, "COMPLETE_DATE", SimpleNamespace(search=counting))
    report = intake._transcript("\n".join(lines))
    assert looked == []  # no line adds a date or a cue, so the buffer is never searched
    assert report.lines == ("Deadline evidence needs owner confirmation.",)


def test_emphasized_words_inside_the_abstract_paragraph_are_kept(tmp_path, monkeypatch):
    """Beside a title wrapper, a word in `<em>` was left out and the abstract read wrong."""
    text = (
        "<article><section><div class='title'><h2>Abstract</h2></div>"
        "<p>Study <em>results</em> hold <strong>at scale</strong>.</p></section></article>"
    )
    output, _trace = _ingest(tmp_path, monkeypatch, ".html", text)
    assert "Study results hold at scale." in output


def test_a_day_on_its_own_line_completes_the_date_before_another_deadline(tmp_path, monkeypatch):
    """The day line matched neither pattern, so no boundary was looked for and the two
    deadlines of one turn were read as one statement, without the warning."""
    text = "[00:10] SPEAKER_A: Applications are due April\n15\nProposals are due April 22.\n"
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "multiple_deadline_statements" in trace
    assert "Applications are due April 15" in output
    assert "Proposals are due April 22." in output
    assert "April 15 Proposals" not in output  # two statements, not one excerpt


def test_a_day_on_its_own_last_line_completes_the_date(tmp_path, monkeypatch):
    text = "[00:20] SPEAKER_B: The report is due May\n7"
    output, _trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "The report is due May 7" in output


def test_vs_before_a_name_does_not_split_a_deadline(tmp_path, monkeypatch):
    """The cue came before `vs.` and the date after it: neither half was evidence."""
    text = "[00:30] SPEAKER_A: Submissions are due in PDF vs. Word format by April 15."
    output, trace = _ingest(tmp_path, monkeypatch, ".txt", text)
    assert "Submissions are due in PDF vs. Word format by April 15." in output
    assert "multiple_deadline_statements" not in trace


def test_a_hidden_sibling_does_not_hide_the_abstract_beside_a_wrapper(tmp_path, monkeypatch):
    """The hidden section closed without a paragraph, and the collection ended there."""
    text = (
        "<article><section><h2>Abstract</h2></section><section hidden>Metadata</section>"
        "<p>Study results.</p></article>"
    )
    output, _trace = _ingest(tmp_path, monkeypatch, ".html", text)
    assert "Study results." in output and "Metadata" not in output
