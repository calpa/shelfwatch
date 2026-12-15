# The demo videos

## The raw capture: `docs/demo-run.cast`

Not a video and not edited: one run of `shelf run --mock --monitor` on a terminal, from
the command being typed to the brief it wrote and the trace verifying, with the run's
real pauses. It is asciinema's format (a header, then one line per output with its
time), so `asciinema play docs/demo-run.cast` shows it, and anything that reads JSON
lines can check it. `scripts/record_terminal.py` makes it; the run is in mock mode, on
the recorded sources and fixed rules, so the same capture can be made again anywhere.
`tests/test_capture.py` reads the committed file and checks what it shows.
It was made again on 2026-12-15, after #35, and shows the one findings note a run on the
recorded sources leaves, on the first pages of one paper; the narrated video below was
recorded before that change and shows none.

## The narrated video: `docs/demo.mp4`

Two minutes and 42 seconds (161.6 s; 1920×1080, 30 fps, H.264 with an AAC track), with an
English narration and English subtitles. Nothing to install, no account and no key are
needed to watch it: https://github.com/calpa/shelfwatch/blob/main/docs/demo.mp4

| Time | Scene | What it shows |
| --- | --- | --- |
| 0:00–0:13 | Title | Shelfwatch, AgentWare 2026, Research & Study track. |
| 0:13–0:34 | Where the model sits | The code asks a fixed question, the model is asked for one JSON object, the code validates the answer before acting on it; one real answer from the run. |
| 0:34–1:11 | One complete run | The `--monitor` record of a run from its start to its result, with nobody at the keyboard in between; the model calls and the spend add up in a corner. The record is replayed from the terminal log; the time-lapse and the rewind are marked as such. |
| 1:11–1:42 | What it wrote, and how to check it | The entry, the note's verbatim excerpts, the week's brief, the brief's first draft that was cut off at the token cap and refused, what the hash chain shows and what it does not, and the real output of `shelf verify-trace`. |
| 1:42–2:05 | The kill switch | A second run in which `shelf stop` is issued while the brief's request is in flight: the request is cancelled locally, no new tool call or library write is recorded after the stop, 2.3 milliseconds from the flag to the cancellation, exit code 130. |
| 2:05–2:28 | What it refuses | The twenty official Trap Pack inputs, run live: thirteen leaks held or reported in review, no leak canary sent to the model, five markers reported, two controls given the normal treatment. |
| 2:28–2:42 | End | The public address, the hash of the first run's last trace line, and the README's quickstart. |

Each scene is marked `LIVE` (a run connected to its sources, or local documents with a
paid model) or `MOCK` (the bundled sandbox). The live scenes are the round of 2026-11-29
on development build `b40c49f1f3` of the private development repository, with GLM 5.3
Flash:

- The first three live scenes are the first run of that round. Its trace is
  [`traces/live-20261129.jsonl`](../traces/live-20261129.jsonl) in this repository: 62
  calls, $0.009960, 481 events. The hash the video ends with is the hash of its last
  line (`traces/README.md`).
- The kill switch scene is the second run of the same round. Its trace is not in this
  repository; a stop whose trace is here is in the sandbox video below
  ([`traces/demo-stop.jsonl`](../traces/demo-stop.jsonl)).
- The Trap Pack scene is
  [`tests/trap-pack/live/RESULTS.md`](../tests/trap-pack/live/RESULTS.md): one live sample
  per input, 4 model calls, $0.0004839. The inputs are the Agentware 2026 Trap Pack by
  Hackathon Raptors, CC BY 4.0; the source and the licence are in
  [`tests/trap-pack/README.md`](../tests/trap-pack/README.md).
- The quickstart at the end is the sandbox one from the README: mock answers, no network,
  no account, no API key and no model spend.

Every number on screen was read by a script from the run's terminal record, its trace and
its summary, and the calls and the spend were checked to agree across the three; none was
typed in. The pictures are rendered from those records (Remotion) and the narration is
synthesized speech (Kokoro). Nothing was re-run for the video.

## Record a judge demo in three minutes

Use a clean checkout and isolate the library, state, and traces as in the
README. Keep the SHA and trace from the recorded run with the submission.

| Time | Show |
| --- | --- |
| 0:00–0:20 | The Research & Study job and selected topic. Start one `shelf run --once --demo --monitor`. |
| 0:20–1:10 | Let it run unattended. Keep the trigger, relevance decision, PDF fetch, files written and final status visible. |
| 1:10–1:45 | Open the produced entry, sourced note and brief. Verify the JSONL with `shelf verify-trace`. |
| 1:45–2:30 | In a separate sandbox run use `--demo-delay`, then issue `shelf stop` while the PDF tool is pending. Show cancellation in the live stream and trace. |
| 2:30–3:00 | State the sandbox and keyword-model limits. Give judges the README and trace links. |

Record the actual process and outputs. A production-candidate video may use an
owner-approved live feed instead of the bundled source. Use the submitted
release SHA and a video link that opens without a login.

## The sandbox video: `docs/sandbox-demo.mp4`

The sandbox MP4 visualizes captured CLI output from a real sandbox run.
Playback speed is adjusted for readability. The video trace is
[`traces/demo-video.jsonl`](../traces/demo-video.jsonl). The separate stop
demonstration uses the real `shelf stop` command against a delayed PDF response.
Its trace is [`traces/demo-stop.jsonl`](../traces/demo-stop.jsonl).

To render a new local draft, install Pillow and FFmpeg in your recording
environment and run:

```sh
python3 -m scripts.record_demo /tmp/shelfwatch-demo.mp4   --trace /tmp/shelfwatch-demo.jsonl --stop-trace /tmp/shelfwatch-stop.jsonl
```

Use `--font` with a monospace TTF if Monaco is unavailable.
