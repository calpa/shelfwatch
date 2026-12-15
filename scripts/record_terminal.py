"""Record one run of `shelf` as it happens on a terminal, unedited: an asciinema cast.

The point is a capture a judge can trust: the command typed, the run streaming with its
real pauses, then the library and the brief it wrote, all in one session with nothing cut.
The file is asciinema's format 2 (a header, then one line per output with its time), so
`asciinema play` shows it and anything that reads JSON lines can check it.

    .venv/bin/python -m scripts.record_terminal docs/demo-run.cast

It runs in mock mode: the recorded sources and fixed rules, no model and no network, so
the same capture can be made again on any machine.
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import select
import shutil
import struct
import sys
import tempfile
import termios
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 110, 32
#: What is typed, in order, and how long the terminal must be quiet after each before the
#: next is typed: the run's own pauses are kept, since nothing is typed while it writes.
SCRIPT: list[tuple[str, float]] = [
    ("export PROFILE=profile.toml\r", 0.4),
    ("shelf run --mock --monitor\r", 2.0),
    ("echo\r", 0.3),
    ("find library -type f | sort | sed -n '1,40p'\r", 1.0),
    ("echo\r", 0.3),
    ("cat library/briefs/*.md\r", 1.5),
    ("echo\r", 0.3),
    ("shelf verify-trace traces/*.jsonl\r", 1.0),
]


def record(path: Path) -> list[float]:
    """One session on a pseudo-terminal; returns the times of every output written."""
    folder = Path(tempfile.mkdtemp(prefix="shelfwatch-capture-"))
    shutil.copy(ROOT / "profile.example.toml", folder / "profile.toml")
    child, shell = pty.fork()
    if child == 0:  # the child: a login-less shell in a fresh folder, the venv on its path
        os.chdir(folder)
        os.environ.update(
            {
                "TERM": "xterm-256color",
                "PATH": f"{ROOT / '.venv' / 'bin'}:{os.environ.get('PATH', '')}",
                "PS1": "shelfwatch$ ",
                "HOME": str(folder),
            }
        )
        os.execv("/bin/sh", ["/bin/sh", "-i"])
    fcntl.ioctl(shell, termios.TIOCSWINSZ, struct.pack("HHHH", HEIGHT, WIDTH, 0, 0))
    started = time.monotonic()
    events: list[float] = []
    header = {
        "version": 2,
        "width": WIDTH,
        "height": HEIGHT,
        "timestamp": int(time.time()),
        "env": {"SHELL": "/bin/sh", "TERM": "xterm-256color"},
        "title": "shelf run --mock --monitor, then the library and the brief, unedited",
    }
    with path.open("w", encoding="utf-8") as out:
        out.write(json.dumps(header, ensure_ascii=False) + "\n")

        def keep(data: bytes) -> None:
            at = round(time.monotonic() - started, 6)
            out.write(json.dumps([at, "o", data.decode("utf-8", "replace")], ensure_ascii=False))
            out.write("\n")
            events.append(at)

        def quiet_for(seconds: float) -> None:
            """Read whatever comes until nothing has come for `seconds`, or the shell is gone.
            Reading while the run writes is the point: a terminal nobody reads fills up,
            and the run then waits or its lines are dropped."""
            idle = 0.0
            while idle < seconds:
                ready, _, _ = select.select([shell], [], [], 0.2)
                if not ready:
                    idle += 0.2
                    continue
                idle = 0.0
                try:
                    data = os.read(shell, 65536)
                except OSError:
                    return
                if not data:
                    return
                keep(data)

        time.sleep(0.6)
        os.write(shell, b"clear\r")
        quiet_for(1.0)
        gone = False
        for typed, quiet in SCRIPT:
            for byte in typed.encode():
                try:
                    os.write(shell, bytes([byte]))
                except OSError:  # the shell left on an earlier line; nothing more to type
                    gone = True
                    break
                time.sleep(0.02)
            if gone:
                break
            quiet_for(quiet)
    try:
        os.write(shell, b"exit\r")
    except OSError:
        pass  # already gone
    os.close(shell)
    shutil.rmtree(folder, ignore_errors=True)
    return events


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    path = Path(argv[1])
    events = record(path)
    print(f"{path}: {len(events)} outputs in {events[-1]:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
