# AGENT.md

Shelfwatch, the Agentware 2026 entry of Calpa Liu (solo). Track: Research & Study.

## What it does

The owner names a topic and sources in `profile.toml`: an arXiv query, RSS or
Atom feeds, and call-for-papers pages. `shelf run` is one cycle, on demand or
from cron: it reads every source, files what is new with quotes checked
against the source, reads the deadlines it can prove, and writes the week's
brief. `shelf ingest` reads local documents the same way, and `shelf read`
reviews one document. What the agent is not sure of, or should not do, is left
in `library/review/` for the person. `shelf run --demo` runs the same kernel on
a bundled sandbox for judges: no key, no network, no model.

## Architecture

No agent framework. A run is an explicit state machine, and every step and
every tool goes through one object, `Run` (`shelfwatch/run.py`), which owns:

| Module | Role |
| --- | --- |
| `trace.py` | the audit trail: append-only, hash-chained JSONL, one file per run |
| `control.py` | the kill switch: one stop flag; every call is awaited through `Control.call` |
| `budget.py` | the hard limits: USD per run, per day and in total; calls; fetches; a ledger across runs |
| `policy.py` | what may be requested and what may be written, decided from configuration only |
| `tools.py` | the registry of every capability, with its side effect and its guard |
| `fetch.py` | the only way out to the network |
| `library.py` | the only way into the library: new files, atomically; three derived files and the week's brief may be replaced |
| `redact.py`, `logs.py` | secrets never reach a trace, a file or a log |
| `monitor.py` | what the run is doing and why; `--monitor` streams it to the terminal |
| `clock.py` | the one clock the pipeline reads for dates and stamps; a run's stands at the instant it began, so a replay can stand there too |
| `session.py` | with `RECORD_SESSION=1`, what a run was shown and answered, kept under the state folder |
| `replay.py` | runs a recorded session again from its sources and answers and says what differs |
| `schedule.py` | `shelf schedule`, which starts cycles at the profile's times, and `shelf status`, which reads what each cycle's monitor kept |
| `config.py` | settings and limits, from the environment and `.env`; nothing a document says reaches it |
| `profile.py` | `profile.toml`, the one place instructions come from: topic, sources, schedule. The hosts a run may reach come from it |
| `ingest.py` | the reading step: pages, feeds, mail, transcripts, CSV, JSON, PDF. Keeps what a person would have seen; flags the rest by channel |
| `papers.py` | candidates: what a source offered, carrying only visible text cut into numbered spans |
| `stages.py` | the four questions, each with its validator and its mock answer |
| `watch.py` | the owner's cycle: watch, dedupe, triage, acquire, excerpt, file, deadlines, brief. What it is not sure of goes to `review/` |
| `model.py` | the model step: one question, one JSON answer; mock, your own endpoint, or OpenCode's free model |
| `mocknet.py` | the recorded network of mock mode: real URLs answered from files, no connection |
| `pipeline.py`, `demo.py` | the bundled sandbox workflow that `shelf run --demo` runs, and its owned sources |
| `intake.py` | `shelf read`: a report on one local research document |
| `cli.py` | `shelf run`, `shelf ingest`, `shelf read`, `shelf brief`, `shelf schedule`, `shelf status`, and the commands around them |

The model is asked four kinds of question, each with a fixed answer schema: is
this on the topic; which of the numbered spans say what the text does and
found; which numbered dates are which deadlines; and the sentences of the brief,
each ending in references it was given. It is shown spans, never a page: no
markup, nothing from a hidden channel. It never chooses a tool, a path, a host,
an amount or the text of a quote. That is the division `SAFETY.md` describes:
the model proposes, the policy and the budget dispose.

## Models and stack

- Python 3.11 or newer. Dependencies: `httpx`, `feedparser`, `pypdf`. No agent
  framework.
- The model is asked through one interface (`shelfwatch/model.py`) and answers
  with one JSON object. Three backends, chosen by settings and by nothing a
  document says:
  - `mock` (the default, `AGENT_MODE=mock`): no model. A fixed rule per question
    answers from the data, so a run needs no key and no network. The trace's
    first lines say that the run is mock and that the network was recorded.
  - `openai` (`LLM_BACKEND=openai`, or when `LLM_MODEL` does not start with
    `opencode/`): any OpenAI-compatible chat endpoint with your own key, named by
    environment variables only: `LLM_BASE_URL` (no user name, password or
    fragment, and no query parameter but `api-version`), `LLM_MODEL`,
    `LLM_API_KEY`, and a price per million tokens above 0. `LLM_EXTRA_BODY` adds
    a JSON object to every request for what the endpoint needs beyond the
    standard fields. The cap on an answer's length is sent as `max_tokens`, or
    as `max_completion_tokens` when `LLM_OUTPUT_CAP_FIELD` says so (OpenAI's
    o-series); the agent sets it either way to what it has reserved.
  - `opencode` (`LLM_BACKEND=opencode`): a free model through the
    `opencode run` subprocess, with no key. OpenCode is used as a model and as
    nothing else: the subprocess runs in an empty folder with an agent that has
    one step and every permission denied, receives no credential-named variable
    of this process, and an event that shows a tool call is refused. The free
    model has a daily usage limit; when it is used up, the run stops and says so.
- A live run needs `--allow-paid`. Every call reserves its ceiling before it
  is made and settles to what the provider counted after it, traced before
  and after, and is cancelled by the kill switch, which also ends the
  subprocess. A model that cannot answer for a reason that will
  not change in the run (the free usage limit, a missing installation, a bad
  key or endpoint) stops the run; the run never switches to mock answers half
  way.
- Models used for the demo: the mock rules for the recorded run and for the
  sandbox (`shelf run --mock`, `shelf run --demo`); `glm-5.3-flash` over an
  OpenAI-compatible endpoint for a live run with a key; OpenCode's free model
  when its daily quota allows.
- Tools, permissions and the four safety mechanisms: `SAFETY.md`.
