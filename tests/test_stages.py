"""The four questions: what a bad answer is refused for, what the rules decide, the mock."""

import datetime as dt
import re

import pytest

from shelfwatch import stages
from shelfwatch.ingest import sentences
from shelfwatch.papers import Candidate
from shelfwatch.profile import Profile

TODAY = dt.date(2026, 11, 28)
PROFILE = Profile(
    topic_name="Prompt injection",
    keywords=("prompt injection", "llm agent"),
    contact="owner@example.org",
    sources=(),
)


def item(abstract="Prompt injection fools LLM agents. We defend them.", title="A paper"):
    candidate = Candidate(
        entry_id="arxiv-2611.00001",
        title=title,
        authors=["A. Author"],
        abstract=abstract,
        source="arxiv",
    )
    candidate.spans = sentences(abstract)
    return candidate


# -- triage ------------------------------------------------------------------


def test_a_triage_answer_must_rest_on_spans_the_model_was_shown():
    payload = stages.triage_payload(PROFILE, item())
    validate = stages.validate_triage(payload)
    good = {
        "relevance": 0.9,
        "reason": "The abstract is about prompt injection",
        "action": "file",
        "evidence": ["S1"],
    }
    assert validate(good) == good
    for bad in (
        {**good, "evidence": ["S9"]},
        {**good, "evidence": "S1"},
        {**good, "relevance": 1.5},
        {**good, "relevance": True},
        {**good, "action": "publish"},
        {**good, "reason": ""},
        "not an object",
    ):
        with pytest.raises(ValueError):
            validate(bad)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"relevance": 0.9, "action": "file", "reason": "r"}, ("file", "r")),
        ({"relevance": 0.2, "action": "file", "reason": "r"}, ("skip", "r")),
        ({"relevance": 0.9, "action": "skip", "reason": "r"}, ("skip", "r")),
        ({"relevance": 0.5, "action": "file", "reason": "r"}, ("review", "r")),
        ({"relevance": 0.95, "action": "review", "reason": "r"}, ("review", "r")),
    ],
)
def test_the_rules_decide_over_the_model(answer, expected):
    assert stages.decide(answer) == expected


# -- excerpts ----------------------------------------------------------------


def test_an_excerpt_is_copied_from_its_span_by_code_and_never_typed_by_the_model():
    candidate = item()
    payload = stages.excerpt_payload(candidate, [{"id": "P1", "text": "Results hold at scale."}])
    validate = stages.validate_excerpt(payload)
    answer = validate({"span_ids": ["P1", "S2"], "summary": "It defends agents."})
    assert [e["text"] for e in answer["excerpts"]] == ["Results hold at scale.", "We defend them."]
    assert answer["excerpts"][0]["ref"] == "P1"
    for bad in (
        {"span_ids": ["S1", "S2", "S1", "S1", "S1", "S1", "S1"], "summary": "s"},
        {"span_ids": ["S1", 3], "summary": "s"},
        {"span_ids": [], "summary": "s"},
        {"span_ids": ["P2"], "summary": "s"},
        {"span_ids": ["S1"], "summary": ""},
    ):
        with pytest.raises(ValueError):
            validate(bad)


def test_extra_spans_are_numbered_after_the_abstract_and_capped():
    extra = [{"id": f"P{n}", "text": f"Sentence {n}."} for n in range(1, 120)]
    payload = stages.excerpt_payload(item(), extra)
    assert [span["id"] for span in payload["spans"]][-1] == "P78"
    assert len(payload["spans"]) == stages.MAX_EXCERPT_SPANS


# -- deadlines ---------------------------------------------------------------


def test_every_date_near_a_deadline_word_is_found_with_its_line_and_a_said_so_year():
    page = "\n".join(
        [
            "STALA 2027",
            "Paper submission deadline: 11 December 2026, 23:59 AoE",
            "Notification of acceptance: 1 Feb 2027",
            "The essay is due Friday the fourth of December, by noon.",
            "Workshop on 22 March 2027",
            "Camera-ready due 31 November 2026",
        ]
    )
    found = stages.date_candidates(page, today=TODAY)
    assert [(f["id"], f["date"], f["line"], f["year_inferred"]) for f in found] == [
        ("D1", "2026-12-11", 2, False),
        ("D2", "2027-02-01", 3, False),
        ("D3", "2026-12-04", 4, True),
    ]
    assert found[2]["text"].startswith("The essay is due Friday the fourth of December")


def test_a_date_that_has_passed_is_next_year_and_says_so():
    found = stages.date_candidates("Registration closes 5 January", today=TODAY)
    assert found[0]["date"] == "2027-01-05" and found[0]["year_inferred"]


def test_a_deadline_answer_may_only_pick_from_the_candidates_and_takes_its_date_from_them():
    payload = stages.deadline_payload(
        "STALA 2027", stages.date_candidates("Paper deadline 11 Dec 2026", today=TODAY)
    )
    validate = stages.validate_deadlines(payload)
    assert validate({"deadlines": [{"name": "Paper", "candidate_id": "D1"}]}) == {
        "deadlines": [
            {"name": "Paper", "candidate_id": "D1", "date": "2026-12-11", "model_id": "D1"}
        ]
    }
    for bad in (
        {"deadlines": [{"name": "Paper", "candidate_id": "D2", "date": "2027-01-01"}]},
        {"deadlines": [{"name": "", "candidate_id": "D1"}]},
        {"deadlines": ["D1"]},
        {},
    ):
        with pytest.raises(ValueError):
            validate(bad)


def test_deadlines_that_share_a_name_but_not_a_date_are_a_conflict():
    same = [
        {"name": "Paper submission deadline", "date": "2026-12-11", "id": "a"},
        {"name": "paper submissions deadline", "date": "2026-12-18", "id": "b"},
    ]
    assert stages.deadline_conflicts(same) == [same]
    apart = same[:1] + [{"name": "Author notification", "date": "2027-02-01", "id": "c"}]
    assert stages.deadline_conflicts(apart) == []


# -- brief -------------------------------------------------------------------


def test_a_brief_sentence_needs_well_formed_references():
    good = {
        "sections": [
            {"heading": "New", "sentences": [{"text": "A paper.", "cites": ["entry:x-1"]}]}
        ]
    }
    assert stages.validate_brief(good) == good
    for bad in (
        {"sections": [{"heading": "New", "sentences": [{"text": "A paper.", "cites": []}]}]},
        {"sections": [{"heading": "New", "sentences": [{"text": "A paper.", "cites": ["x-1"]}]}]},
        {
            "sections": [
                {"heading": "New", "sentences": [{"text": "A paper.", "cites": ["entry:x 1"]}]}
            ]
        },
        {"sections": [{"heading": "New", "sentences": [{"text": "", "cites": ["entry:x-1"]}]}]},
        {"sections": "New"},
    ):
        with pytest.raises(ValueError):
            stages.validate_brief(bad)


# -- mock answers ------------------------------------------------------------


def test_the_mock_judges_by_the_keywords_of_the_profile_and_says_so():
    rules = stages.mock_rules(PROFILE)
    on = rules["triage"](stages.triage_payload(PROFILE, item()))
    assert on["action"] == "file" and on["relevance"] == 0.9 and "prompt injection" in on["reason"]
    off = rules["triage"](
        stages.triage_payload(PROFILE, item("Caches sit between the CPU and memory.", "Notes"))
    )
    assert off == {
        "relevance": 0.1,
        "reason": "No topic keyword appears in the title or the abstract",
        "action": "skip",
        "evidence": [],
    }


def test_the_mock_excerpts_only_pick_spans_that_were_shown():
    rules = stages.mock_rules(PROFILE)
    candidate = item("Prompt injection fools agents. Caches are fast. LLM agents need defense.")
    payload = stages.excerpt_payload(candidate)
    answer = stages.validate_excerpt(payload)(rules["excerpt"](payload))
    shown = {span.id: span.text for span in candidate.spans}
    assert all(shown[e["ref"]] == e["text"] for e in answer["excerpts"])
    assert len(answer["excerpts"]) == 2


def test_the_mock_names_deadlines_from_the_words_around_the_date():
    rules = stages.mock_rules(PROFILE)
    page = "\n".join(
        [
            "Paper submission deadline: 11 December 2026",
            "Author notification 1 February 2027",
            "[00:02:10] DR_OKAFOR: Right, the literature review essay. "
            "That is due Friday the fourth of December.",
        ]
    )
    answer = rules["deadline"](
        stages.deadline_payload("Seminar", stages.date_candidates(page, TODAY))
    )
    assert [(d["name"], d["candidate_id"]) for d in answer["deadlines"]] == [
        ("Paper submission deadline", "D1"),
        ("Author notification", "D2"),
        ("the literature review essay", "D3"),
    ]


def test_the_mock_brief_cites_what_it_was_given_and_nothing_else():
    rules = stages.mock_rules(PROFILE)
    payload = {
        "week": "2026-W48",
        "entries": [
            {
                "id": "arxiv-2611.00001",
                "ref": "entry:arxiv-2611.00001",
                "title": "A paper",
                "authors": ["A. Author", "B. Author"],
                "excerpts": [{"ref": "quote:arxiv-2611.00001#S1", "text": "Prompt injection."}],
            }
        ],
        "deadlines": [
            {
                "id": "ex-2027-paper",
                "ref": "deadline:ex-2027-paper",
                "name": "Paper",
                "date": "2026-12-11",
            }
        ],
    }
    answer = stages.validate_brief(rules["brief"](payload))
    given = {e["ref"] for e in payload["entries"]} | {d["ref"] for d in payload["deadlines"]}
    given |= {q["ref"] for e in payload["entries"] for q in e["excerpts"]}
    cites = [c for s in answer["sections"][0]["sentences"] for c in s["cites"]]
    assert cites and set(cites) <= given
    assert (
        "A paper (A. Author et al.): Prompt injection."
        in answer["sections"][0]["sentences"][0]["text"]
    )
    assert not re.search(r"quote:quote:", str(answer))


def test_a_question_without_a_rule_is_not_answered_by_the_mock():
    with pytest.raises(KeyError):
        stages.mock_rules(PROFILE)["publish"]


def test_every_date_on_one_line_is_kept_in_the_order_of_the_line():
    """Only the first date of a line in each form was kept; the rest could not be filed."""
    page = "Paper due 11 December 2026, notification 1 February 2027, camera-ready 15 March 2027"
    found = stages.date_candidates(page, today=TODAY)
    assert [(f["id"], f["date"]) for f in found] == [
        ("D1", "2026-12-11"),
        ("D2", "2027-02-01"),
        ("D3", "2027-03-15"),
    ]
