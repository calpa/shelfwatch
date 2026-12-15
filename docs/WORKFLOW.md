# Run the paper watcher

After `make install`, run `.venv/bin/shelf run --once --demo` to try the bundled
sandbox. The watcher writes a PDF, note, entry, weekly brief, and JSONL trace.
Use an empty, disposable library when trying it for the first time.

To watch your sources, copy `profile.example.toml` to `profile.toml` and set
the feed URLs, topic words, and approved PDF hosts. An hourly cron command
can call `.venv/bin/shelf run --once --trigger schedule` from the checkout,
or `.venv/bin/shelf schedule` can follow the `[schedule]` table itself.
The watcher takes one entry from each feed in turn, up to its candidate limit,
so a short feed leaves what it does not use to the others. It reuses a filed
paper by its stable identity: an article's own URL when the feed gives no ID,
so a paper two feeds share is filed once. Each typed PDF link of an entry is
tried in turn; a host the owner did not approve is refused before any request.
A paper that could not be filed yet is listed in `library/index.json` under
`pending`, a list rebuilt on every run, so it cannot outlive the filing.

The run exits 0 only when every source was read, and 1 when any of them
failed, so a scheduler that reads the exit code can tell partial coverage
from a healthy run.

Every source is read before any paper is acquired, and every fetch counts
against `RUN_MAX_FETCHES`: a cap of 2 with two feeds leaves nothing for a PDF.
One fetch is one `fetch.get` call; the hops of a redirect and the attempts on
another approved address inside it share that one unit, and each hop is
checked by the policy again before it is made.

Over a real network the connection goes to one of the addresses the policy
approved when it looked the host up, with the host's name in the Host header
and in the TLS handshake: a host that answers with a public address and then
with a private one is never reached. An address that cannot be connected to is
followed by the next approved one (the retry is traced); no proxy, cookie or
credential is taken from the environment. The owner's `SSL_CERT_FILE` and
`SSL_CERT_DIR` are honoured for real connections; the offline sandbox reads
neither. A bundle or directory that cannot be read is read when the first
request is made, not before: it stops every HTTPS request of that run with the
rule `tls`. As a first hop such a request sends nothing and spends no fetch
unit; after a redirect it is refused like any hop that failed, the unit having
gone to the request before it. No other source is stopped, and no certificate
is ever checked against another store.

For the Stop exercise, use a fresh library and add `--monitor --demo-delay`.
