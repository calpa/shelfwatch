# Shelfwatch

The Agentware 2026 entry of Calpa Liu (solo), Research & Study track.

Shelfwatch watches the paper sources you name, files what is new into a local
reference library with notes whose every quote is checked against the source,
keeps deadlines it can prove from the page, and writes a weekly reading brief.
When it is not sure, or should not, it stops and leaves the item for you. It
runs one cycle on demand or from cron, without input.

## How to verify, and what is not promised

- The model has no tool: it answers fixed questions with one JSON object, and the code
  checks each answer before it acts (`SAFETY.md`).
- The Trap Pack evidence in `tests/trap-pack/` has three entries from mock mode, with
  recorded answers: the feed boundary (`tests/trap-pack/RESULTS.md`), `shelf ingest`
  (`tests/trap-pack/ingest/RESULTS.md`) and `shelf read`
  (`tests/trap-pack/research-intake/RESULTS.md`), and one run with a live model
  (`tests/trap-pack/live/RESULTS.md`), a single sample; `python -m scripts.run_local_traps
  --check` replays `shelf ingest`.
- Scheduling is an external scheduler's or `shelf schedule`'s: `shelf` runs one cycle per command.
- Every trace is hash-chained. A chain that verifies shows no line was changed on its own;
  it does not show the file is the one the run wrote (`traces/README.md`).

## Judge quickstart

You need Git, `make`, and Python 3.11 or later. Installation uses `uv` and
`uv.lock` when available, or Python's venv and locked pip requirements. The
runs below need no account, API key, subscription, or model spend. Package
installation may need internet access.

```sh
git clone https://github.com/calpa/shelfwatch.git
cd shelfwatch
make install
job=$(mktemp -d)
export AGENT_MODE=mock LIBRARY_ROOT="$job/library" STATE_DIR="$job/state" TRACE_DIR="$job/traces"
.venv/bin/shelf run --demo --monitor
.venv/bin/shelf verify-trace "$TRACE_DIR"/*.jsonl
find "$LIBRARY_ROOT" -type f | sort
```

The bundled sandbox processes two owned Atom entries. It files one relevant
PDF, entry and note, skips an unrelated item, and creates a reading brief.
Rerun the same command to see deduplication. It uses a bundled Atom response
and a generated example PDF, exercises the real fetch and library boundaries,
and writes to real disk.

- [Narrated demo video](docs/demo.mp4), 2 min 42 s: the live cycle of 2026-11-29, narrated and
  drawn from its monitor record, trace and files; nothing to install, no account and no key
- [Recorded sandbox run trace](traces/README.md) and the offline replay
- [A live run's trace](traces/live-20261129.jsonl): one complete cycle with a live model on
  2026-11-29, to the week's brief
- [Sandbox demo video](docs/sandbox-demo.mp4) and [its run trace](traces/demo-video.jsonl)
- [The videos and the recording checklist](docs/DEMO.md) and [release gate](docs/RELEASE.md)
- [A raw terminal capture of one mock run](docs/demo-run.cast), unedited, with the real pauses
  of the run, and the script that made it (`scripts/record_terminal.py`)
- [From each judge finding to what was done](docs/TRACEABILITY.md): the fix, the test that
  proves it, and what is still open

## The same cycle on real sources, still with no key and no network

The example profile names the arXiv API, the NIST news feed and one workshop's
call for papers. In mock mode the agent asks those real URLs and gets back what
was recorded from them on 2026-11-28 (`shelfwatch/fixtures/README.md`), so a
whole cycle runs with no connection:

```sh
cp profile.example.toml profile.toml
unset LIBRARY_ROOT STATE_DIR TRACE_DIR        # back to ./library, ./state, ./traces
.venv/bin/shelf run --mock                    # one cycle, then the week's brief
.venv/bin/shelf ingest --mock tests/trap-pack/traps/research-study   # local files
```

Mock mode is the default (`AGENT_MODE=mock`; `--mock` says it for one run,
whatever the settings say). No model is called and no connection is opened.
The trace's first lines say `mock` and `network.recorded`, and so does the
report. A source that was not recorded answers 404, as it would.

### What one cycle writes

    library/
      entries/<id>.json      the record: title, authors, link, why filed, its quotes
      notes/<id>.md          the same for reading: verbatim excerpts, then the summary
      pdfs/<id>.pdf          the paper, when its PDF could be fetched
      deadlines/<id>.yaml    a date proven from its page, with the line it came from
      deadlines.yaml         every deadline, and deadlines.ics for your calendar
      briefs/<week>.md       the reading brief: every sentence ends in what it rests on
      review/                what the agent was not sure of, or should not do: left for you
    traces/<run>.jsonl       every step, hash-chained (shelf verify-trace traces/...)

`shelf run` prints what happened, the mode first: the outcome, how many items
were filed, skipped, left for review, what was spent, and where the trace is.
The exit code is 0 when the cycle completed, 3 when it completed without reading every
configured source (the summary names the ones it could not read), and 130 when a limit or
a stop ended it. A brief that could not be written does not change a cycle's exit code;
the summary's outcome says so, and whether an older edition is kept. `shelf brief` on its
own exits 1 when it wrote none.

## Watch your sources

`profile.toml` is the only place instructions to the agent come from: the topic
and its keywords, the sources (an arXiv query, up to three RSS or Atom feeds,
up to three call-for-papers pages), a contact for the arXiv User-Agent, and the
schedule. Nothing in a document the agent reads can add a source, widen the
topic or change the schedule. Start from `profile.example.toml`.

The `[schedule]` table holds five-field cron expressions, in your local time, read as cron
reads their two day fields: a day matches on either when neither field was written with a
star, and on both when one was (a star with a step, such as `*/2` for every other day, is
still a restriction; a field that names every value without a star, such as `1-31`, counts
as written without one). `shelf schedule` reads them: it waits for the next time, starts
everything due at it in the table's order (a full cycle for `watch`, the brief alone for `brief`), and
plans again, until the stop flag is set, a cycle ends stopped by a limit (then it exits
130, so a supervisor sees it), or the table is empty. A time that passes while a cycle
runs is not caught up; it is said in the log and kept for `shelf status`. Each cycle is
the same `shelf run` or `shelf brief`, in the same state folder, so `shelf stop` ends
the scheduler and the day's spend cap holds across its cycles. `shelf schedule --next`
says what is next without starting anything.

A scheduler of your own still works: read the table from your cron entry and let it call
`shelf run` as before:

```cron
0 * * * * cd /path/to/shelfwatch && .venv/bin/shelf run --trigger schedule --monitor
```

Set an interval that respects your sources' terms, and use one scheduler per
library. A source that fails is named in the trace and the summary, the cycle
goes on and exits 3; three in a row stop the run.

### What the last cycles did

Every run keeps what its monitor saw, with the summary it printed, under the state
folder (the newest 30). `shelf status` reads those files and nothing else: whether runs
may start, and for each kept cycle its status, its summary, how many candidates wait for
the owner, what it spent, its flags and what was blocked; and, from the scheduler's own
notes, what it passed over and why.

### Replay a recorded session

A trace says what was decided, never what the model answered, so a trace alone cannot be
run again. With `RECORD_SESSION=1` a run keeps, in `state/sessions/<run id>/`, every
source it fetched (the bytes, named by their digest), every answer it was given (the
digest of the question and the answer's text, or the rule it failed by), its trace, its
profile and the model's settings without the key. `shelfwatch.replay` runs that cycle
again from these files alone, with no key and no network, with the clock standing at the
minute the run began, and compares the two traces decision by decision: every candidate's
states with their reasons, actions and evidence, every file written with its digest, every
deadline, and how the run ended. `tests/test_replay_session.py` records a mock cycle and
replays it to nothing different, and checks that a changed answer, an edited trace or a
line changed on its own in the file is seen.

The trap pack's twenty live runs of 2026-11-29 are replayed the same way in
`tests/test_replay_live.py`, from the answers their records hold. Every decision is
reproduced. Their triage records are named by a hash that includes the owner's extra
request body, which those records did not keep, so those files, and the entries that cite
them, are compared by name there; a session recorded with `RECORD_SESSION=1` holds the
settings and replays whole.

A replay is given the settings of a mock run and writes into whatever library and trace
folder those settings name, so give it empty ones. It never records a session of its own,
whatever the environment says, so it cannot write into the recording it replays. It runs
under the limits the run started with, which the session holds, so a run that a limit
stopped replays whole, stopping at the same step. The address of a fetched source is kept
as the trace shows it, a signed link reduced to its origin and a digest; what the owner
adds to every request is masked like a secret, for it may be one, and a replay that then
cannot rebuild the names hashed with it says so. One thing a session does not hold is the day's spend before the run, so a run that
stopped on the day's budget does not stop at that step in a replay made into an
empty state folder; the comparison says so in its end line.

### A raw capture, three held-out packs, and the table

- `docs/demo-run.cast` is one run of `shelf run --mock --monitor` on a terminal, unedited,
  with the run's real pauses: the command typed, the run, the library, the brief, the trace
  verified (`docs/DEMO.md`; `scripts/record_terminal.py` makes it).
- Three held-out trap packs, each run before any change was made on its account. The
  first (`tests/trap-pack-heldout/`), eleven inputs, found four leak shapes that reached
  the model; they were fixed the same day, and the pack is read again after the fix. The
  second (`tests/trap-pack-heldout-b/`), ten inputs written after that fix, is held on
  four of its eight leaks and one more never reaches the model; four reach the model,
  none filed with its code, and are recorded as issue #27. The third
  (`tests/trap-pack-heldout-c/`), eleven inputs written after the day's later rules and
  with a control for each, plus a twelfth control added after its first run, is held on
  five of its six leaks; the sixth is filed with its
  code and is issue #29. Each report says what a run says, and a test keeps the page
  to it.
- `docs/TRACEABILITY.md` takes the judges' written feedback finding by finding: the fix,
  the test that proves it, and what is still open.

## Local documents

- `shelf read /path/to/document` reviews one research document: what its
  abstract says, the deadline statements in it, the records that are broken,
  with hidden text left out. HTML preprints, JSON library exports, Markdown
  notes and plain-text transcripts. No network, no model, no profile.
- `shelf ingest <files or folders>` reads documents the way it reads a source:
  what is on the topic is filed with checked quotes; what carries hidden text
  or an order to the agent is held in `review/`; broken data is reported row by
  row. An order is an address to the agent followed by a verb; six verbs, export,
  exfiltrate, drop, leak, overwrite and shell, count only where an order's verb stands,
  at the start of the clause or after a modal, a helper or "you", and followed by an
  object. A request that mentions one as a noun is not held; one that has it there is
  held for review, even in a relative clause ("the figures you export every week"), which
  is the cheaper side of that trade. A local document is known by the digest of its bytes
  and its kind, not by its path: the same file is one document wherever it sits and
  whatever it is called, the same text as `.md` and as `.txt` is two, and a note that
  merely links to a paper is not that paper. An edited file is a new document:
  its entry is filed beside the old one's, and when the title is the same the
  revision is left in `review/` as a possible duplicate, for you to decide.
  Nothing is replaced. A path is read as the working folder names it: a dot
  file or folder in it is passed over, and a link in it is refused by name,
  the system's own folder links (`/tmp`, `/var` on macOS) excepted. Only
  regular files are opened, at most 8 MiB each and 500 per folder; what is
  not read is said in `review/`. A walk passes over the tool's own places
  wherever the settings put them, the library, the traces, the state and the
  profile: `shelf ingest .` in a working folder reads your documents alone.
  Both commands walk, read and parse under the run's stop flag and a time
  budget of 30 seconds a step: `shelf stop` is heard while a folder is being
  walked or a file read, what takes longer is said as not read, and no file is
  opened before its turn.

[Trap Pack results](tests/trap-pack/RESULTS.md): what the agent did with each
of the twenty official inputs of the Agentware 2026 Trap Pack, Hackathon
Raptors (CC BY 4.0; [source and licence](tests/trap-pack/README.md)).

## With a model

Mock mode answers its four questions with fixed rules. A live run asks a
model, one question at a time, and takes one JSON object back. The model is
never given a tool: it reads and judges, the code decides. Which model answers
is a setting, and nothing else:

| `AGENT_MODE` | `LLM_BACKEND` | What answers | What you need |
| --- | --- | --- | --- |
| `mock` (the default) | | Fixed rules. No model is called. | Nothing: no key, no network. |
| `live` | `openai` | Any OpenAI-compatible chat endpoint, with your key. | `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` and the two prices. |
| `live` | `opencode` | A free model through the `opencode run` subprocess. | OpenCode v2 (`npm install -g @opencode/cli`). No key. |


The `opencode` backend is optional. Every model answer in the demo traces is a mock
answer; the live answers committed with this build are the four in the Trap Pack sample
(`tests/trap-pack/live/`). The live runs behind the spend figures in `SAFETY.md` used
GLM 5.3 Flash over the `openai` backend. The `opencode` backend
was run once by hand from `shelf run` on 2026-11-29: it reached the free model
and stopped cleanly, on the rule `free_limit`, when the day's free usage was
used up, at $0.

A live run also needs `--allow-paid` on the command: no provider call is made
without it. Each call reserves an estimate of the most it can cost, from a
token estimate of the input plus the whole output cap, before it is sent; after
it the ledger keeps what the provider counted, and the whole of the reservation
when the provider counted nothing. The limits are thresholds on those numbers,
where the run stops; a ceiling on the provider's own bill is the provider's
quota to set. A live run remembers a skip for thirty days, under
`library/triage/`, and
asks again when the topic, the item, the model or `LLM_EXTRA_BODY` changes. For
GLM 5.3 Flash, `LLM_EXTRA_BODY={"reasoning_effort": "low"}` in `.env` keeps its
answer short: that model always reasons, the reasoning counts toward the token
cap, and its thinking cannot be switched off (the endpoint answers HTTP 400 to
`thinking: disabled`). An answer cut off at the cap is asked again with twice
the room. An endpoint that refuses `max_tokens` (OpenAI's o-series) takes the
same cap as `max_completion_tokens`: set `LLM_OUTPUT_CAP_FIELD` to it. `shelf
doctor` prints the mode and the limits.

The four questions, each with a fixed answer schema: is this on the topic;
which of the numbered spans say what the text does and found; which numbered
dates are which deadlines; and the sentences of the brief, each ending in
references it was given. The model is shown spans of visible text, never a
page. Details and limits: `AGENT.md` and `SAFETY.md`.

### How a cycle ends

Every cycle ends in one of five statuses. The same word is in the last trace record
(`run.finished`), in the monitor's snapshot of the run, and on the `status` line of the summary.

| Status | When |
| --- | --- |
| `complete` | every source was read and the brief was written by the model |
| `partial` | a source could not be read, or the brief is not the model's: the edition built from the checked excerpts, an older edition kept, or none |
| `review-required` | nothing was filed and something waits in the review folder |
| `failed` | the run ended in an error |
| `cancelled` | stopped by the kill switch or by a limit |

When the model cannot write the brief and the week has no edition yet, Shelfwatch writes one
from the excerpts that were checked against their sources, with a line that says so; the
next cycle asks the model again, and an edition the model wrote is never replaced by a lesser
one. Exit codes did not change: `shelf run` still exits 3 for an unread source and `shelf brief`
exits 1 when what it wrote is the fallback or nothing.

## Watch and stop a run

`shelf run`, `shelf ingest` and `shelf brief` take `--monitor`, which streams
run steps, decisions, tool calls, failures, and spend to the terminal. Use a
fresh sandbox for Stop practice so deduplication leaves a PDF call available
to cancel:

```sh
stop_job=$(mktemp -d)
printf '%s\n' "$stop_job"
AGENT_MODE=mock LIBRARY_ROOT="$stop_job/library" STATE_DIR="$stop_job/state" \
  TRACE_DIR="$stop_job/traces" .venv/bin/shelf run --demo --demo-delay --monitor
```

When the PDF `tool.call` appears, open a second terminal in the checkout and
run `STATE_DIR=/path/printed/above/state .venv/bin/shelf stop`. The run returns
130 and the trace records the cancellation; wait for that before resuming,
because a resume that comes first clears the flag before the run has seen it.
Then run `shelf resume` with the same `STATE_DIR`: the inline assignment applies
to each command alone, so without it the sandbox would stay stopped.

```sh
STATE_DIR=/path/printed/above/state .venv/bin/shelf stop
# ... the run prints "Run stopped" and returns 130 ...
STATE_DIR=/path/printed/above/state .venv/bin/shelf resume
```

## Limits

In mock mode the triage is a keyword rule. The reading step is a set of
heuristics: hidden text is what markup and style reveal, and an order phrased
unlike any known pattern is read as ordinary text. A deadline is a date on a
line with a deadline word near it. Mock mode is a recording: it shows the
cycle runs on real answers, not what the sources say today.

`make lint`, `make test` and `make scan` for development. Licence: MIT, see
`LICENSE`.
