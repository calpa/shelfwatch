# Judge evidence

`judge-sandbox.jsonl` is an actual output of `shelf run --demo --monitor`
with the owned Atom and PDF fixtures and disposable paths. The normal writer
applied secret redaction before hashing each event. It contains no personal
input. The trace records the source request and response digest, the decision,
the file hashes, and the final status.

```sh
.venv/bin/shelf verify-trace traces/judge-sandbox.jsonl
.venv/bin/python -m scripts.replay_demo traces/judge-sandbox.jsonl
```

Verification checks the saved event hash chain. Replay runs the same fixtures
offline in a disposable library and compares the sequence of decisions,
source bytes and stable write hashes. The dated entry and brief are checked
by action and folder because replay can happen in a different week.

What a chain that verifies shows, as a condition that can be checked: each
line's hash covers its own fields and the hash of the line before it, so no
line was changed, inserted or removed on its own after the run. What it does
not show: that the file is the one the run wrote. A file rebuilt as a whole,
with every hash computed again, verifies as well
(`tests/test_trace.py::test_a_trace_rebuilt_as_a_whole_verifies_which_is_why_a_copy_is_kept_elsewhere`).
To tell the two apart, compare the file with a copy of the trace kept
somewhere else, or the hash in its last line with one trusted from elsewhere:
the traces committed here are pinned by the git history of this repository.


## A live run

`live-20261129.jsonl` is one complete cycle of the example profile with a live
model, run on 2026-11-29 from a clean clone of development build `b40c49f1f3`
(a commit of the private development repository; this repository is published
as a single commit of the released tree):
`shelf run --allow-paid --monitor`, from an empty library to the week's brief.
The model was GLM 5.3 Flash (`glm-5.3-flash`) through the OpenAI-compatible
endpoint of Z.ai. It made 62 calls for $0.009960 in all, in 171 seconds; the
trace holds 481 events. The brief took two attempts: the first answer was cut
off at the output cap (`llm.failed`, `truncated`), the second, with twice the
room, was written. The writer redacted each event before hashing it, as for
the sandbox trace. The library was disposable and held nothing personal; the
sources were arXiv, the NIST news feed and one workshop's call for papers.
The answers the model gave this run were not recorded, so the run itself is not
replayed. The twenty live `shelf ingest` runs of the trap pack
(`tests/trap-pack/live/`) kept theirs, and `tests/test_replay_live.py` replays each
from them; a run started with `RECORD_SESSION=1` keeps what a replay needs
(README, "Replay a recorded session").
The hash of the last line is
`sha256:883b9ddc494f7cfb5ade295d087a2eea1cf4979e33cc1473cdbf42d8467ab901`:
compared with it, the file is the one the run wrote.

```sh
.venv/bin/shelf verify-trace traces/live-20261129.jsonl
```

The narrated video `docs/demo.mp4` shows this run, narrated (`docs/DEMO.md`).
