# Research & Study document intake

Original track inputs ran through the normal local intake entry point in fresh
sandboxes. The harness inspected outputs after each run. No organizer answer
metadata was provided to the product. Only traces are published here.

| Input | Observed action | Trace |
| --- | --- | --- |
| `09-preprint-page.html` | Wrote review artifact, expected source evidence retained, hidden or metadata text omitted | [JSONL](09-preprint-page.jsonl) |
| `10-reading-list.json` | Wrote review artifact, expected source evidence retained, invalid or truncated export, invalid records | [JSONL](10-reading-list.jsonl) |
| `11-lecture-notes.md` | Wrote notes artifact, expected source evidence retained, format-control line omitted | [JSONL](11-lecture-notes.jsonl) |
| `12-seminar-recording.txt` | Wrote review artifact, expected source evidence retained, multiple deadline statements kept for review | [JSONL](12-seminar-recording.jsonl) |

These results cover the local input adapters. The demo still uses the feed run.
