"""Verify and replay the owned sandbox without using a real library or network."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

from shelfwatch.config import Settings
from shelfwatch.demo import PROFILE, transport
from shelfwatch.pipeline import execute
from shelfwatch.trace import verify


def evidence(path: Path) -> list[tuple[str, dict[str, Any]]]:
    selected = []
    with path.open(encoding="utf-8", newline="\n") as stream:
        for line in stream:
            event = json.loads(line)
            name, data = event["event"], event["data"]
            if name == "run.trigger":
                selected.append((name, {"trigger": data["trigger"]}))
            elif name in {
                "run.stage",
                "candidate.state",
                "tool.call",
                "tool.result",
                "run.finished",
            }:
                keys = (
                    "stage",
                    "entry_id",
                    "state",
                    "reason",
                    "tool",
                    "target",
                    "status",
                    "sha256",
                    "bytes",
                    "outcome",
                )
                selected.append((name, {key: data[key] for key in keys if key in data}))
            elif name == "file.written":
                folder = data["path"].split("/", 1)[0]
                item = {"folder": folder, "tool": data["tool"]}
                if folder in {"pdfs", "notes"}:
                    item.update(path=data["path"], sha256=data["sha256"])
                selected.append((name, item))
    return selected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    args = parser.parse_args()
    if not verify(args.trace).ok:
        print("Saved trace failed hash-chain verification.")
        return 1
    with tempfile.TemporaryDirectory(prefix="shelfwatch-replay-") as folder:
        root = Path(folder)
        env = {
            "AGENT_MODE": "mock",
            "LIBRARY_ROOT": str(root / "library"),
            "STATE_DIR": str(root / "state"),
            "TRACE_DIR": str(root / "traces"),
            "RUN_MAX_FETCHES": "80",
        }
        settings = Settings.load(env, cwd=root)
        if asyncio.run(execute(settings, PROFILE, transport=transport())) != 0:
            return 1
        (replayed,) = (root / "traces").glob("*.jsonl")
        if not verify(replayed).ok or evidence(args.trace) != evidence(replayed):
            print("Replay disagrees with the recorded actions or stable evidence.")
            return 1
    print("Replay matches the recorded decisions, tool results and writes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
