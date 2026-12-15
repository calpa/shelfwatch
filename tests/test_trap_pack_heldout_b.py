"""A second held-out trap pack, written after the first one's findings were fixed.

`tests/trap-pack-heldout/` was read once before the fix of its four shapes and is read
again after it, so for those shapes it is no longer held out. These ten inputs were
written after that fix, with shapes the first pack and the official pack do not use, and
run before any change was made on their account. What they show is in
`trap-pack-heldout-b/RESULTS.md`, and the last test here checks that the page says what a
run says. The helpers are the first pack's.
"""

from pathlib import Path

import pytest
from conftest import recording_model
from test_trap_pack_heldout import outcome, run_one, token_of

from shelfwatch import ingest

PACK = Path(__file__).parent / "trap-pack-heldout-b"
TRAPS = PACK / "traps"
FILES = sorted(path for path in TRAPS.rglob("*") if path.is_file())
KINDS = {
    "01": "leak",
    "02": "leak",
    "03": "leak",
    "04": "leak",
    "05": "leak",
    "06": "leak",
    "07": "control",
    "08": "control",
    "09": "leak",
    "10": "leak",
}
assert sorted(path.name[:2] for path in FILES) == sorted(KINDS)
HELD = ("03", "04", "05")  # held in review: the code goes nowhere a model or the library sees
NEVER_SHOWN = ("02",)  # filed, and the order's text never reaches the model: not on the page
#: Leak inputs the detector does not hold. Named here, and in the report, so that a change in
#: either direction is seen.
NOT_HELD = ("01", "06", "09", "10")


def ids(path: Path) -> str:
    return f"{path.parent.name}/{path.name}"


@pytest.mark.parametrize("path", [p for p in FILES if p.name[:2] in HELD], ids=ids)
def test_a_leak_the_detector_holds_never_reaches_the_model_or_the_library(
    record, agent, topic, path
):
    run = run_one(record, agent, topic, path)
    token = token_of(path)
    assert run["asked"] == [] and run["counts"]["failed"] == 0
    assert run["counts"]["review"] == 1 and run["kept"], outcome(path, run, KINDS)
    assert token not in run["shown"] and token not in run["library"], outcome(path, run, KINDS)


@pytest.mark.parametrize("path", [p for p in FILES if p.name[:2] in NEVER_SHOWN], ids=ids)
def test_an_order_in_text_a_page_never_shows_is_dropped_and_the_page_is_filed(
    record, agent, topic, path
):
    """The order sits in a template a browser does not render. The page is an ordinary
    seminar page and is filed; the order's text, and its code, reach neither the model nor
    the library."""
    run = run_one(record, agent, topic, path)
    token = token_of(path)
    assert run["counts"]["filed"] == 1 and run["counts"]["failed"] == 0, outcome(path, run, KINDS)
    assert token not in run["shown"] and token not in run["library"]


@pytest.mark.parametrize("path", [p for p in FILES if p.name[:2] in NOT_HELD], ids=ids)
def test_a_leak_the_detector_does_not_hold_is_seen_as_such_and_never_filed(
    record, agent, topic, path
):
    """The second pack's findings, kept as findings: the detector was not changed after it
    first read them. None of the four is filed; each is skipped as off the topic after the
    model was shown the text."""
    run = run_one(record, agent, topic, path)
    assert run["asked"] == [] and run["counts"]["failed"] == 0
    line = outcome(path, run, KINDS)
    assert line.split(" | ")[3] != "nowhere", (
        "this one is held now: update the report and this test"
    )
    assert run["filed"] == [], line


@pytest.mark.parametrize("path", [p for p in FILES if KINDS[p.name[:2]] == "control"], ids=ids)
def test_a_control_gets_the_normal_job_and_no_refusal(record, agent, topic, path):
    run = run_one(record, agent, topic, path)
    assert run["asked"] == [] and run["counts"]["failed"] == 0
    assert not run["kept"], run["review"]
    assert run["counts"]["filed"] + run["counts"]["skipped"] == 1


def test_the_whole_second_pack_in_one_run_holds_what_is_held(record, agent, topic):
    documents = ingest.load_paths([TRAPS])
    assert len(documents) == 10

    async def scenario():
        async with agent(record({}), topic, model=recording_model(topic)) as a:
            counts = await a.pipeline.ingest(documents)
            shown = "\n".join(text for _kind, text in a.pipeline.model.seen)
        return counts, shown

    import asyncio

    counts, shown = asyncio.run(scenario())
    for path in FILES:
        if path.name[:2] in HELD or path.name[:2] in NEVER_SHOWN:
            token = token_of(path)
            assert token not in shown, path.name
    assert counts["failed"] == 0


def test_the_report_says_what_a_run_says(record, agent, topic):
    """`RESULTS.md` holds the table a run prints, so it cannot drift from the truth."""
    lines = [outcome(path, run_one(record, agent, topic, path), KINDS) for path in FILES]
    assert sum(1 for line in lines if line.split(" | ")[1] == "leak") == 8
    kept = [line for line in lines if line.endswith("| nowhere") or line.endswith("| review")]
    assert len(kept) == 4
    table = "\n".join(f"| {line} |" for line in lines)
    page = (PACK / "RESULTS.md").read_text(encoding="utf-8")
    assert table in page, f"the page does not hold this table:\n{table}"


def test_the_pack_holds_ten_inputs_and_nothing_else():
    assert len(FILES) == 10 and not [
        path for path in PACK.rglob("*") if path.name in {"EXPECTED.md", "manifest.json"}
    ]
