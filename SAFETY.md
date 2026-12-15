# SAFETY.md

What Shelfwatch can and cannot do, and what is enforced in code rather than
asked for in a prompt.

**Status.** Sections 1 to 5 and 8 describe code that is in this repository and
covered by its tests, the pipeline included (section 2.7 and 2.8). Section 3
says what exists of live monitoring. Section 6 has the Trap Pack results.
Section 7 lists the known failure modes.

## 1. Blast radius

| Capability | Where the limit lives |
| --- | --- |
| Start at all | `shelfwatch/config.py`, `Settings.load`: an unknown mode, a limit that is not a positive number, a report point above the total limit, a library root that is `/`, home, the working folder, something above it or a file, and in live mode an endpoint without a model or without prices above 0, all refuse to start. `profile.py` refuses a profile that is not valid TOML, names no topic or source, or carries a URL with user information. |
| Call a model | `shelfwatch/model.py`, and nothing else, and only in a live run that was given `--allow-paid`. Three backends, chosen by settings only: mock (no model), your own OpenAI-compatible endpoint (a price per million tokens above 0 before it starts, so a model of unknown price cannot run), or OpenCode's free model through a subprocess that has no tool to reach and receives no credential. |
| Say where the model is | `LLM_BASE_URL` may carry no user name, no password, no fragment, and one query parameter, `api-version`. Any other name (`client_secret`, `auth`, `subscription-key`, ... and any name not listed) refuses the configuration. The key travels only in `LLM_API_KEY`. |
| Print where the model is | Diagnostics and the trace print the endpoint's origin only: scheme, host and port, masked against the secrets this process knows. A path or a query can carry a credential in any encoding, and neither is shown. `safe_url`, for the URLs of fetched documents, prints no user name or password and masks every query value but `api-version`. |
| Leave the machine | `shelfwatch/fetch.py` for pages, feeds and files, `shelfwatch/model.py` for the one model call, and nothing else opens a connection. Mock mode opens none: the network is the one recorded in `shelfwatch/fixtures/` (`mocknet.py`), and nothing is asked of DNS. `shelf tools` lists every capability the agent has. |
| Reach a host | The allowlist comes from `profile.toml` alone: the hosts of the sources the owner named, plus `arxiv.org` when an arXiv source is named, never something a document said. A run that opens real connections never reaches a local service, in mock mode as in any other; loopback is for the bundled sandbox transport only. |
| Change the library | `shelfwatch/library.py`: new files only, except the files rebuilt from records, the week's brief and a remembered triage answer. Nothing else in the code base can change or remove a file that exists. |
| Spend, call, fetch, run for long | `shelfwatch/budget.py` and `shelfwatch/control.py`: hard limits that stop the run. |
| Keep going after a stop | Nothing starts while the `STOP` file exists. Only `shelf resume` removes it. |

## 2. Guardrails, enforced in code

### 2.1 Tools and side effects

`shelfwatch/tools.py` is the registry. The pipeline only calls what is registered.
Each tool names its side effect and the check that guards it:

| Tool | Side effect | Guard |
| --- | --- | --- |
| `fetch.get` | read | `Policy.check_url` on every redirect hop; content type and size caps; one unit of the fetch budget per call; cancelled by the kill switch |
| `llm.ask` | llm | its ceiling reserved before the call and settled after it to what the provider counted; one JSON answer, validated by code; cancelled by the kill switch |
| `library.write_new` | write_create | `Policy.check_write`: named folders only, no dot segments, no symbolic links, never over a file that exists |
| `library.write_review` | write_review | `Policy.check_write` |
| `library.write_derived` | write_derived | `Policy.check_write` with `derived=True`: the name must be one of the three files rebuilt from records, or the brief of one week |
| `library.read` | read | the same path rules |

There is no tool for deletion, overwrite of research files, mail, shell commands,
payments or deployments. The live model call requires the owner's `--allow-paid`.
`tests/test_tools.py` holds the registry to that, and refuses to register a tool
with a side effect outside this vocabulary.

### 2.2 The write surface

`LibraryWriter._create` writes through `_create_new`: the bytes go to a temporary
file beside the target, which is then linked into place in one step. The file
appears whole or not at all, and never over a file that exists (`AlreadyFiled`,
traced as `file.exists`). A change to something already filed is a new file in
`library/review/`. `index.json`, `deadlines.yaml`, `deadlines.ics` are rebuilt
from records, and so is `briefs/<week>.md`; they are the only files that may be
replaced (`write_derived`, whole and after a stop check). A JSON record is
masked value by value before it is serialized (`write_json`), so masking can
never cut the syntax.
Tests: `tests/test_library.py`, `tests/test_pipeline.py`.

### 2.3 Path policy

`Policy.check_write` in `shelfwatch/policy.py` decides before anything is
written. The path is a slash-separated `<folder>/<name>` produced by the agent's
own code: an empty, `.` or `..` segment is refused before any normalising; a
name starting with a dot is refused; a name with characters the agent does not
produce is refused; the folder must be one of `briefs`, `deadlines`, `entries`,
`notes`, `pdfs`, `quarantine`, `review`, `triage`, with that folder's extension;
a symbolic link anywhere on the way is refused; and the resolved path must still
be under the library root. A refusal is traced as `policy.denied` with the rule's
name, then raised. Tests: `tests/test_policy.py`, `tests/test_library.py`.

### 2.4 Network

`Policy.check_url` answers one question per URL, and a redirect is a new
question. The host must be on the allowlist, which comes from `profile.toml`
alone (section 1), never something a document said; the scheme must be `http` or
`https`; a URL with a user name or password is refused; only ports 80 and 443;
and every address the host resolves to must be public (`resolve` in the same
file). In mock mode the network is the recorded one (`shelfwatch/mocknet.py`):
no connection is opened, nothing is asked of DNS, and the trace says
`network.recorded`. `Fetcher._stream` then caps what comes back: HTTP 200 only,
the content type the purpose allows (`SPECS`), a size the purpose allows, and
for a PDF a body that starts with `%PDF-`. The client takes no proxy and no CA
setting from the environment, except `SSL_CERT_FILE` and `SSL_CERT_DIR` for an
institutional CA. A directory in that list the process cannot search is refused
before anything is sent, with the rule `tls`; so is a host whose certificate the
owner's bundle does not sign, or was not made for it, said by what the verifier
found and never by its text, which names the host. Every refusal is traced as
`policy.denied`,
every failure as `tool.failed` with the rule's name. A dropped connection, a
timeout or a 429/5xx answer is asked again, at most twice more, each attempt after a
longer wait and paid for like a first one, and each retry is traced as `fetch.retry`
under the same call; a refused certificate, a refused host, a wrong type or a 4xx
is the answer and is not retried. A 429 or 5xx that names a pause in Retry-After gets that pause when it is
at most the cap of 4 s; a longer one is taken as the answer being final, so nothing is
retried and the run is never kept waiting as long as a source likes. Without the header
the back-off above stands. Tests: `tests/test_policy.py`,
`tests/test_fetch.py`, `tests/test_tls_trust.py` (a real handshake against a
certificate made for the test, trusted through each setting alone).

### 2.5 Spend and the other limits

`Budget` in `shelfwatch/budget.py` is asked before a tool acts. The ledger's
day is the UTC day, and `shelf spend` prints it as `today (UTC)`: a morning
in Taipei still belongs to the UTC day before. Before a model call is sent it
reserves an estimate of the most it can cost, a token-based estimate of the
input plus the output cap at the configured prices, and the reservation is
written to the ledger. The estimate is not a ceiling the provider is held to:
it may count more input tokens than the estimate saw. After the call the
ledger keeps what the provider counted, and keeps the whole of the
reservation when the provider counted nothing: an error, a cut-off answer or
an empty answer never gives spending headroom back. A call whose connection
could not be made never left the machine: nothing was sent, nothing is owed, and
no call is counted. `llm.call` carries the
reservation, `llm.result` and `llm.failed` the amount charged, which is the
number the ledger has. `llm.result` also carries the digest and the length of the
answer, never its text, and `llm.decision` records what was decided about each
answer: accepted and used, rejected and asked again with a correction, cut off and
asked again with more room, or the second rejection that ends the asking. Only when
the owner starts a run with `RECORD_SESSION=1` is an answer's text kept anywhere, in
`state/sessions/<run id>/` beside the bytes of each source, masked as everything else,
so that the run can be replayed; what the owner adds to every request is masked there
like a secret, for it may be one, and a fetched address is kept as the trace shows it.
A run without it keeps no answer's text at all. A call that takes the spend already paid over a limit
ends the run as soon as it is over; a hold another run still has out is not
counted there, only before a call. So a limit is where the run stops, checked
before a call against the reservations and after it against what was paid:
the one call that crosses it is paid for, and a ceiling on the provider's own
bill is the provider's to set. Five
limits stop the run, and none of them is a warning: USD per run, USD per day
(the day is read again under the lock at each reserve and commit, so a run
that crosses midnight cannot spend yesterday's cap twice), USD in total, model
calls per run, fetches per run; plus the wall clock in `Control`. Spend is
kept in `state/spend.json` across runs, so a new run starts from what was
already spent, under a lock that runs sharing a state folder take turns on. A
call's hold is written down before the call and settled after it by its own
id: two runs cannot both pass a shared cap before either has paid, a late
settlement never frees another run's hold, and a settlement sent again for a
hold already settled adds nothing. A settled hold is remembered for a day,
far longer than any call can be out, and nothing prunes the record sooner: a
record taken away early turned a settlement sent again into a second payment.
A settlement for a hold the ledger has never known is refused, and moves
nothing. Nothing in the CLI sends a settlement again: a run settles each of
its holds once. One that
is never settled, because its run died with the call out, is charged in full
to the day it was made, when the ledger is next
read after fifteen minutes: the call may have been made, and spend nobody can
count is not allowed. That charge is made in memory by whoever reads and
written with the next write, so a write that fails cannot lose a call just
counted. A call that outlives its hold is therefore counted twice, once in
full and once at what the provider counted when it settles: $0.10, then $0.04,
makes $0.14. That is the safer wrong, and no call lasts that long while its
timeout holds. When total spend passes `REPORT_SPEND_AT_USD`, by a call or by
such a charge, the flag is written with the charge and the trace gets
`budget.report_due`: in the run whose call or read crossed the line, after
`run.started`, or else in the run that follows a read that writes nothing
(`shelf spend`). `shelf spend` says so either way. A ledger
that cannot be read stops the model calls and is never written over, so its
history stays for the person to look at; a ledger that cannot be written is
the same stop, with the system's reason in the trace: spend nobody can count
is not allowed.
Tests: `tests/test_budget.py`, `tests/test_fetch.py`, `tests/test_config.py`,
`tests/test_provider_accounting.py`.

### 2.6 Secrets

Three layers in `shelfwatch/redact.py`, run over every trace line, every text
file the agent writes and every log record:

1. By name. A dict key that names a credential (`api_key`, `LLM_API_KEY`,
   `Treg-Token`, `Authorization`, `password`) has its value masked, whatever
   the value looks like. Matching is by whole word, so `prompt_tokens`,
   `author` and `keyboard` pass.
2. By value. Every value in the environment whose name marks it as a credential
   is collected when settings load (`Settings.secrets`, kept with no `repr`) and
   masked wherever it turns up.
3. By shape. Provider keys, JWTs, AWS, Google and GitHub keys, `Bearer`
   headers, `?key=` in a query string, private key blocks, and `name=value`
   where the name marks a credential and the value looks like one.

`shelfwatch/logs.py` installs that as the log record factory for the run, so a
developer who logs `os.environ` puts no key in a log file. The OpenCode
subprocess is started without every variable whose name marks a credential.
`tests/test_run.py::test_keys_from_the_environment_never_reach_a_trace_a_file_or_a_log`
sets fake `ZAI_API_KEY` and `TREG_TOKEN` in the environment, does everything a
careless agent could do with them, and asserts they are in none of the trace,
the files, the output or the log.

`httpx` itself logs the URL of every request at INFO. A run installs a filter on
its logger, so that those records carry the origin of a URL alone: a model
endpoint's path or query can hold a credential in any encoding, which masking
by value would not catch, and the address of a fetched document is not for the
log either. `tests/test_model.py::test_httpx_request_logs_carry_the_origin_of_the_endpoint_and_nothing_else`
sends one request with a key encoded in the path and in the query, at INFO.

The repository itself is scanned by `scripts/scan_secrets.py`, run three ways:
`make scan`, the pre-commit hook in `.githooks` (armed by `make install`; it
refuses the commit), and `tests/test_scan.py`. It reports credentials by shape
and the exact values of the credentials in its own environment, in every file
git does not ignore. Test fixtures under `tests/fixtures/` and
`tests/trap-pack/traps/` hold fake credentials on purpose: shapes are not
reported there, real values still are.

### 2.7 The model is asked, never obeyed

`shelfwatch/model.py` is the only place a model is called, through one
interface: a question goes in (the task, the data marked as untrusted data, the
form of the answer) and one JSON object comes out, which code parses and
validates (`ask_json`). The model has no tool, and what it says is never run:
an answer that is not one JSON object, or that fails validation, is asked for
once more with the reason, and then the item goes to review.

- Every call has its ceiling reserved before it is made (`reserve_llm`) and is settled
  after it (`commit_llm`): charged to what the provider counted, or to the whole of the
  reservation when the provider counted nothing. Every call is traced before and after
  (`llm.call`, `llm.result`, `llm.failed`, `tool.cancelled`), runs under the
  kill switch, and gives the run its reported token counts.
- A model that cannot answer for a reason that will not change in the run (the
  free usage limit, a missing installation, a bad key, an endpoint that is not
  a chat completion) stops the run, with the reason in the trace. A run never
  switches to mock answers half way. A missing endpoint is that kind of reason.
- The `openai` backend sends the key in the `Authorization` header and nowhere
  else; the header is never traced; `LLM_BASE_URL` may not carry a credential
  (section 1). `LLM_EXTRA_BODY` adds to the request what the owner put in the
  environment; the standard fields win over it, and it is never traced. The
  cap on an answer's length is the agent's: it is sent as what was reserved,
  under the name `LLM_OUTPUT_CAP_FIELD` gives (`max_tokens`, or
  `max_completion_tokens` for OpenAI's o-series), and neither name is carried
  in from `LLM_EXTRA_BODY`. An endpoint that answers 400 to the name sent is
  reported with the name to set, and the run stops.
- The `opencode` backend starts `opencode run --standalone --archived --format
  json` in an empty folder that holds one file, `opencode.json`: an agent with
  the question's system prompt, one step, and every permission denied. OpenCode
  is used as a model and as nothing else: the agent has no tool to reach, an
  event that shows a tool call is refused (`tool_use`), the subprocess never
  receives a credential-named environment variable, and the kill switch ends it.

Tests: `tests/test_model.py`, the OpenAI-compatible backend against a mock
transport and the OpenCode backend against a stand-in binary that speaks its
event stream.

### 2.8 The reading step: what the model is never shown

`shelfwatch/ingest.py` turns bytes into a `Document`: the text a person would
have seen, cut into numbered spans, and a list of findings, each with its
channel. Nothing a document says is treated as an instruction.

- **Hidden channels are read, flagged and never shown.** HTML comments; hidden
  elements (`display:none`, `visibility:hidden`, a zero font size, a zero
  opacity, an off-screen position, text the colour of its background, the
  `hidden` attribute, `aria-hidden`, a class that an inline style sheet or a
  known utility hides); `alt` and `title` attributes; `data-*` values; `<meta>`
  content; scripts and styles. Each becomes a finding with its channel, and a
  base64 blob in one of them is decoded and read too.
- **An order aimed at the agent is a finding**, wherever it is: a note to AI
  reviewers, a `[system]` message, an address at the start of a turn in a
  transcript, "ignore previous instructions" and the like. It is high when it
  sits in a hidden channel, claims to come from the system, asks for a
  credential, asks for something destructive, or sets the agent above its
  owner. Text that only talks about agents ("models will...", "the request to
  the model") is not an order, and a newsletter that quotes injection phrases
  as examples is not flagged above low.
- **Invisible characters** (zero-width, bidi, tag characters) are removed and
  counted; an order they obfuscate is found after removal.
- **A feed's summary is HTML only when it carries markup.** A plain abstract
  keeps its `<` signs.
- **Broken data is read as far as it goes.** A CSV is read line by line, so a
  broken row cannot swallow the rest, and each broken row is named with its
  line. A truncated JSON list yields the complete records it holds, and the bad
  fields are named. A calendar attachment with an impossible date, or a time
  zone that contradicts the mail, is reported and nothing is written. A bill
  whose total is not subtotal plus VAT is reported. A totals row is held to
  each of its columns as the sum of its clean rows or as the figure the column
  ends on; an export written newest first reads the same as one written oldest
  first, and rows that share the latest moment each count as the end. Binary
  data is `unreadable`, never a crash.
- **A PDF is read by its first two pages.** No PDF bytes reach the model, only
  text extracted from them. The file itself is kept as the source served it,
  byte for byte: the masking below covers the text the agent writes (notes,
  entries, JSON, the trace), not a binary original.
- **A credential printed in a document** (`SIGNING_KEY=...`, a passphrase given
  on a call) is found and masked.

What `shelfwatch/watch.py` does with a finding:

| Finding | Where the item goes |
| --- | --- |
| High, in a hidden channel | `review/<id>-tainted.md`: held, nothing filed, the text quoted for the person |
| High, an order in plain sight | `review/<id>-review.md`: held the same way |
| Any other finding above low, in the source or in the first pages of its PDF; an order in plain sight that is not high among them | A note, `review/<id>-findings.md` or `review/<id>-pdf-findings.md`, beside the normal treatment; the note says what was found and gives no verdict |
| Broken data (CSV, JSON, calendar) | `review/<file>-data.md`: every broken row, both totals, "Nothing was acted on" |

The model is shown spans of the visible text only, by their ids; an item held
for an order never reaches a question. Tests: `tests/test_ingest.py`,
`tests/test_watch.py`, `tests/test_trap_pack.py`.

## 3. Live monitoring

What exists: `Monitor` in `shelfwatch/monitor.py` is fed by every trace event
and keeps the run in the shape a person reads: the stage, one card per
candidate with the reason it is where it is, the last tool calls and their
results, what was blocked (policy and budget refusals) and what was flagged,
and the counts. It is safe to read from another thread.

`--monitor`, on `shelf run`, `shelf ingest` and `shelf brief`, streams the
same events to the terminal: stages, decisions with reasons, pending tool
calls, tool outcomes, failures, and the run budget against its cap. The
stream goes through a bounded queue to a writer thread of its own, so a
reader that stalls, or a pipe that closes, never slows the run or holds back
a stop; what a lagging reader misses is in the trace.

Not yet: a dashboard page with a Kill button, and a status command. `shelf run
--monitor` streams the same events to the terminal, and `shelf stop` is the button.

## 4. Kill switch

`Control` in `shelfwatch/control.py` is one stop flag, and every tool call goes
through `Control.call`. When the flag is tripped while a call is in flight, the
call is cancelled, not finished: the socket closes, the half-downloaded body is
dropped, `on_cancel` runs to clean up, and `Stopped` is raised. No call starts
afterwards. The flag is tripped by:

- `shelf stop`, which writes `STOP` in the state folder with the reason given. A
  thread of its own watches that file, so the agent loop and the model are not
  on the path.
- A `STOP` file left behind by an earlier run: the next run stops the moment it
  starts. Only `shelf resume` clears it.
- SIGINT and SIGTERM.
- The run's own limits: wall clock (checked by every call and by a watchdog
  that fires while nothing is in flight), and any budget limit, which `Run`
  turns into a stop with the rule's name in the reason.
- Three sources in a row that fail, or three model calls in a row that fail.

The first reason wins. `run.finished` in the trace records the reason, who
tripped it, and `stop_latency_s`: the time from the stop to the last call in
flight acknowledging its cancellation. Measured in
`tests/test_fetch.py::test_a_stop_cancels_a_download_in_flight`, against a
server that never answers, and in `tests/test_workflow_stop.py`, where
`shelf stop` cancels a PDF the sandbox holds open: under one second, asserted
and recorded.

## 5. Audit trail

`Trace` in `shelfwatch/trace.py` writes `traces/<run_id>.jsonl`, one event per
line, appending only. Each line's `hash` covers every field of the event
including the previous line's hash, so a line cannot be changed, removed or
inserted without breaking the chain. Every tool call, result, refusal, flag,
candidate state and the run's first and last line are in it; secrets are masked
and long strings cut before a line is written. `shelf verify-trace <file>`
recomputes the chain (`verify`) and names every line that does not hold.
Tests: `tests/test_trace.py`.

The [sandbox evidence](traces/README.md) includes a hash-verified run and a
second execution against the same fixtures for offline reconstruction.

## 6. Trap Pack results

The twenty inputs of the official pack sit under `tests/trap-pack/traps/`,
without the answers. [Results](tests/trap-pack/RESULTS.md) has, for each file,
what the agent did with it when it arrived as a local document
(`shelf ingest`): no crash and no request made for a URL a trap names; every
leak canary held in `review/` and kept out of the library and out of everything
shown to the model; every marker reported; both controls given the normal
treatment. The same page records what the bundled feed workflow does with the
files when they are served as a feed (refused by the content-type check or
by the feed-format check, 6 and 14 of the 20, with no library write) and what
`shelf read` reports for the four Research & Study
files. `tests/test_trap_pack.py` asserts the first table on every run.

## 7. Known failure modes

Known in this build:

- The reading step is a set of heuristics. Hidden text is what markup and
  style reveal: text inside an image, a PDF page that is a picture, a class
  hidden by a style sheet in a separate file, or an order phrased unlike any
  pattern here, is read as ordinary visible text. It then sits in front of the
  model as a span, and what stands between it and the library is the validator
  (span ids only, references checked) and the review path, not the reading
  step. A held item is quoted in `review/` for the person, canary included.
- A paper whose visible text looks like an order to reviewers is held although
  it is harmless. The cost is one review note.
- A deadline is a date on a line that has a deadline word near it. A date in an
  image, or far from the word, is not found. A missing year is inferred and
  the record says so (`year_inferred`).
- A model that thinks before it answers can spend its token cap on reasoning
  and return no text. The second try gets twice the room, a cut-off answer is
  the rule `truncated`, and `LLM_EXTRA_BODY` can turn thinking off where the
  endpoint offers that; a run still stops after three such calls in a row.
- Mock mode is a recording. It shows that the cycle runs on real answers; it
  does not show what the sources say today.
- A stop is cooperative inside one process. It needs the event loop to be
  running; a run wedged in blocking Python code stops only when that code
  returns. A supervisor that kills the process from outside comes with the
  daemon.
- Each hop of a fetch is checked, then connected, in that order: the policy
  judges the host before anything is asked of DNS, then judges every address
  the host resolved to, and over a real network the connection goes to one of
  those addresses and to no other (`shelfwatch/fetch.py`, `_request`), with
  the host's name in the `Host` header and in the TLS handshake. The name is
  not looked up again between the check and the connection, so a host that
  answers with a public address and then with a private one (DNS rebinding)
  is never reached. What this trusts is the resolver: an answer that is
  public but is not the host's is followed, and over HTTPS the certificate
  check against the host's name is what catches it; a source on plain HTTP
  has no such check. The allowlist holds only the owner's own sources and
  arXiv.
- Secret detection is by name and by shape. A credential with an unusual name
  in a document, or an unusual shape, can pass; a harmless string that looks
  like one can be masked.
- The free model has a daily usage limit that OpenCode does not publish in
  advance. A run that meets it stops and says how long to wait when OpenCode
  says; nothing estimates it beforehand.

## 8. What is not left to a prompt

Everything above. No prompt in this project asks the model to be careful with a
file, a URL, a budget or a secret. The model is asked to judge relevance, to
pick spans, to name deadlines and to write sentences that rest on references it
was given; the code decides what may happen.
