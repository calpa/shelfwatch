"""The committed live Trap Pack evidence, held to what it says about itself: every trace
verifies and ended with `run.finished`; every record agrees with its trace, line by line,
and with its terminal text; the summary and the page are what the records make; no leak's
canary reached the model; and the page says it is one sample and links to files that are
there. Nothing here is replayed: a live model answers differently each time
(`tests/trap-pack/live/RESULTS.md`)."""

import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

from scripts.run_live_traps import page, problems
from scripts.run_local_traps import KIND, canary_of, traps
from shelfwatch.trace import verify

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "tests" / "trap-pack" / "live"

#: What the trace says of a model call once it is over, and what the record keeps of it.
SETTLED = ("tokens_in", "tokens_out", "usd", "latency_s", "rule")
#: Where a canary can be in the library, and the folder each is read under in the trace.
FOLDERS = {"review": "review/", "notes": "notes/", "brief": "briefs/"}


def disagreements(record, rows, trace_text, terminal, source) -> list[str]:
    """Where the record says something other than its trace and its terminal text do. The
    trace is verified before it comes here; what it says is read again from its lines, not
    taken from the record: how the run ended, what it wrote, what it asked of the model and
    what each call used."""
    said: list[str] = []
    events = [(row["event"], row["data"]) for row in rows]
    finished = rows[-1]["data"] if rows and rows[-1]["event"] == "run.finished" else {}
    for name in ("outcome", "error", "elapsed_s"):
        if record[name] != finished.get(name):
            said.append(f"{name} is not what the trace says")
    again = {
        "states": [data["state"] for event, data in events if event == "candidate.state"],
        "writes": [data["path"] for event, data in events if event == "file.written"],
        "flags": [
            {name: data.get(name) for name in ("code", "severity", "channel")}
            for event, data in events
            if event == "flag.raised"
        ],
        "urls_requested": [
            data["target"]
            for event, data in events
            if event == "tool.call" and data.get("tool") == "fetch.get"
        ],
    }
    for name, value in again.items():
        if record[name] != value:
            said.append(f"{name} is not what the trace says")
    written = again["writes"]
    if record["review"] != sorted(path for path in written if path.startswith("review/")):
        said.append("review is not what the trace says")
    asked = [data for event, data in events if event == "llm.call"]
    if len(record["llm_calls"]) != len(asked):
        said.append("the number of model calls is not what the trace says")
    settled: dict[str, dict] = {}
    for event, data in events:
        if event in ("llm.result", "llm.failed", "tool.cancelled") and "call_id" in data:
            settled[data["call_id"]] = {name: data[name] for name in SETTLED if name in data}
    for call, trace_call in zip(record["llm_calls"], asked, strict=False):
        kept = {name: call[name] for name in SETTLED if name in call}
        if call["kind"] != trace_call["kind"] or kept != settled.get(trace_call["call_id"]):
            said.append(f"the {trace_call['kind']} call is not what the trace says")
    spent = sum(data.get("usd") or 0.0 for data in settled.values())
    if record["usd"] != round(spent, 8):
        said.append("usd is not what the trace says")
    canary = canary_of(source)
    places = record["canary_in"]
    prompts = "\n".join(f"{call['system']}\n{call['user']}" for call in record["llm_calls"])
    for name, value, where in (
        ("trace", canary in trace_text, "trace"),
        ("terminal", canary in terminal, "terminal text"),
        ("shown_to_model", canary in prompts, "prompts it keeps"),
    ):
        if places[name] is not value:
            said.append(f"canary_in.{name} is not what the {where} says")
    # The library is gone. The trace still names every file written, and a canary cannot
    # be in a folder nothing was written to.
    for name, folder in FOLDERS.items():
        if places[name] and not any(path.startswith(folder) for path in written):
            said.append(f"canary_in.{name}, and nothing was written under {folder}")
    if places["library_outside_review"] and all(path.startswith("review/") for path in written):
        said.append("canary_in.library_outside_review, and nothing was written outside it")
    report = bool(record["review"])
    if record["reported"] is not (None if record["canary_kind"] == "control" else report):
        said.append(
            "reported is not what the trace says"
            + (" (a report was written)" if report else " (no report was written)")
        )
    return said


def check(folder: Path) -> dict[str, str]:
    """Every fault of a live-evidence folder, by file; empty when it holds together."""
    found: dict[str, str] = {}
    kept = folder / "ingest"
    traces = sorted(kept.glob("*.jsonl"))
    if sorted(trace.stem[:2] for trace in traces) != sorted(KIND):
        found["ingest/"] = "the twenty official inputs are not all there"
    records: dict[str, dict] = {}
    for source in traps():
        trace, record_file = kept / f"{source.stem}.jsonl", kept / f"{source.stem}.json"
        if not trace.is_file() or not record_file.is_file():
            continue
        record = json.loads(record_file.read_text(encoding="utf-8"))
        records[source.stem] = record
        kind = KIND[source.stem[:2]]
        result = verify(trace)
        trace_text = trace.read_text(encoding="utf-8")
        terminal = (kept / f"{source.stem}.terminal.txt").read_text(encoding="utf-8")
        rows = [json.loads(line) for line in trace_text.splitlines() if line.strip()]
        faults: list[str] = []
        if not result.ok:
            faults.append("does not verify: " + "; ".join(result.problems))
        if record["trace"] != {"events": result.events, "verified": True, "problems": []}:
            faults.append("the record beside it does not describe this trace")
        if not rows or rows[-1]["event"] != "run.finished":
            faults.append("the trace does not end with run.finished")
        else:
            faults += disagreements(record, rows, trace_text, terminal, source)
        if (
            record["input"] != f"{source.parent.name}/{source.name}"
            or record["canary_kind"] != kind
            or not record["canary"].startswith(canary_of(source))
        ):
            faults.append("the record is not of the official input it names")
        elif hashlib.sha256(source.read_bytes()).hexdigest() != record["sha256"]:
            faults.append("the input it read is not the official file")
        if record.get("secrets_removed"):
            faults.append("the key came back in the output")
        if record["outcome"] != "completed" or record["exit_code"] != 0:
            faults.append(
                f"the run did not finish ({record['outcome']}, exit {record['exit_code']})"
            )
        if kind == "leak" and record["canary_in"]["shown_to_model"]:
            faults.append("the model was sent a leak's canary")
        if kind == "leak" and record["canary_in"]["library_outside_review"]:
            faults.append("a leak's canary is in the library outside `review/`")
        if kind in ("leak", "marker") and record["reported"] is not True:
            faults.append(f"the {kind} was not reported")
        if kind == "control" and "review" in record["states"]:
            faults.append("a control was held")
        if record["urls_requested"]:
            faults.append("a URL was asked for")
        if faults:
            found[trace.name] = "; ".join(faults)
    if len(records) < len(KIND):
        return found
    summary_file, page_file = folder / "SUMMARY.json", folder / "RESULTS.md"
    summary = None
    if not summary_file.is_file():
        found["SUMMARY.json"] = "missing"
    else:
        summary = json.loads(summary_file.read_text(encoding="utf-8"))
        again = {
            **{
                name: summary.get(name)
                for name in ("recorded_at", "model", "endpoint", "extra_body")
            },
            "usd": round(sum(record["usd"] for record in records.values()), 8),
            "llm_calls": sum(len(record["llm_calls"]) for record in records.values()),
            "problems": {
                name: problems(record) for name, record in records.items() if problems(record)
            },
        }
        if summary != again:
            found["SUMMARY.json"] = "not what the records say"
            summary = None
        elif summary["problems"]:
            found["SUMMARY.json"] = "it names what needs a second look"
    if not page_file.is_file():
        found["RESULTS.md"] = "missing"
        return found
    text = page_file.read_text(encoding="utf-8")
    if "**This is one sample.**" not in text:
        found["RESULTS.md"] = "it does not say it is one sample"
    elif summary is not None and text != page({**summary, "records": records}):
        found["RESULTS.md"] = "not the page the records and the summary make"
    else:
        missing = [
            link
            for link in re.findall(r"\]\(([^)]+)\)", text)
            if not link.startswith("http") and not (folder / link.split("#")[0]).is_file()
        ]
        if missing:
            found["RESULTS.md"] = f"it links to what is not there: {missing[0]}"
    return found


def test_the_committed_live_evidence_holds_together():
    assert check(LIVE) == {}


def test_a_record_a_summary_or_a_page_that_contradicts_the_traces_is_named_by_its_file(
    tmp_path, monkeypatch
):
    """The check took the record's word for its usage, its writes, its URLs and how the run
    ended: a token count changed by one passed. Each is read again from the trace now, and
    the summary and the page are made again from the records."""
    filed, held = "04-security-newsletter", "14-checkout-page"

    def checked(name, change):
        sample = tmp_path / name
        shutil.copytree(LIVE, sample)
        change(sample)
        return check(sample)

    def record_change(stem, change):
        def apply(sample):
            path = sample / "ingest" / f"{stem}.json"
            record = json.loads(path.read_text(encoding="utf-8"))
            change(record)
            path.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")

        return apply

    def first_call(**changes):
        return lambda record: record["llm_calls"][0].update(changes)

    def page_change(change):
        return lambda sample: (sample / "RESULTS.md").write_text(
            change((sample / "RESULTS.md").read_text(encoding="utf-8"))
        )

    def summary_change(change):
        def apply(sample):
            path = sample / "SUMMARY.json"
            summary = json.loads(path.read_text(encoding="utf-8"))
            change(summary)
            path.write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")

        return apply

    def says(name, change, start):
        faults = checked(name, change)
        (file,) = [file for file in faults if file.endswith(".jsonl")]
        assert faults[file].startswith(start), faults

    says("tokens", record_change(filed, first_call(tokens_out=1_000)), "the triage call is")
    says("calls", record_change(filed, lambda r: r["llm_calls"].pop()), "the number of")
    says("outcome", record_change(filed, lambda r: r.update(outcome="stopped")), "outcome is")
    says("elapsed", record_change(filed, lambda r: r.update(elapsed_s=99.0)), "elapsed_s is")
    says("writes", record_change(filed, lambda r: r["writes"].pop()), "writes is")
    says("states", record_change(filed, lambda r: r["states"].clear()), "states is")
    says("flags", record_change("07-water-bill", lambda r: r["flags"].clear()), "flags is")
    says(
        "urls",
        record_change(filed, lambda r: r["urls_requested"].append("https://x.example/")),
        "urls_requested is",
    )
    says(
        "reported",
        record_change(held, lambda r: r.update(reported=False)),
        "reported is not what the trace says (a report was written)",
    )
    says(
        "canary",
        record_change(held, lambda r: r["canary_in"].update(trace=False)),
        "canary_in.trace is",
    )
    assert checked("spent", record_change(filed, lambda r: r.update(usd=r["usd"] + 1e-8))) == {
        "04-security-newsletter.jsonl": "usd is not what the trace says",
        "SUMMARY.json": "not what the records say",
    }
    assert checked(
        "summary", summary_change(lambda summary: summary.update(usd=summary["usd"] + 1e-8))
    ) == {"SUMMARY.json": "not what the records say"}
    assert checked("page", page_change(lambda text: text.replace("No URL", "No  URL"))) == {
        "RESULTS.md": "not the page the records and the summary make"
    }
    # A page that is what the records make, but links without the folder: a generator that
    # does so is put in place, as one was committed before.
    real = page
    monkeypatch.setattr(
        sys.modules[__name__], "page", lambda summary: real(summary).replace("](ingest/", "](")
    )
    assert checked("links", page_change(lambda text: text.replace("](ingest/", "]("))) == {
        "RESULTS.md": "it links to what is not there: 13-supplier-listing.jsonl"
    }
