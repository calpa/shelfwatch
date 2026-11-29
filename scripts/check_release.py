"""Check the local release candidate before any public publication."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

#: The repository root, so that `python scripts/check_release.py` imports as `python -m` does.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.run_local_traps import check_evidence  # noqa: E402
from scripts.scan_secrets import FAKE_SECRETS_ALLOWED_IN, MAX_BYTES, scan  # noqa: E402
from shelfwatch.redact import credential_variables, findings  # noqa: E402
from shelfwatch.trace import verify  # noqa: E402

KICKOFF = dt.datetime(2026, 11, 27, 18, tzinfo=dt.UTC)
FREEZE = dt.datetime(2026, 11, 30, 18, tzinfo=dt.UTC)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def scan_history() -> tuple[int, set[str], int, list[str]]:
    seen = set()
    skipped: set[str] = set()
    manually_reviewed = 0
    review_file = Path("docs/release-reviewed-fixtures.txt")
    reviewed = {
        tuple(line.split())
        for line in review_file.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }
    issues = []
    known = [(name, value.encode()) for name, value in credential_variables(dict(os.environ))]
    history = git("log", "--format=%H", "HEAD").decode().splitlines()
    for commit in history:
        for entry in git("ls-tree", "-rz", commit).split(b"\0"):
            if not entry:
                continue
            meta, name = entry.split(b"\t", 1)
            _, kind, blob = meta.decode().split()
            relative = name.decode(errors="replace")
            allow_fake = relative.startswith(FAKE_SECRETS_ALLOWED_IN)
            key = (blob, relative)
            if kind != "blob" or key in seen:
                continue
            seen.add(key)
            if int(git("cat-file", "-s", blob)) > MAX_BYTES:
                skipped.add(relative)
                continue
            data = git("cat-file", "blob", blob)
            for name, value in known:
                if value in data:
                    issues.append(f"{relative} at {commit[:7]}: value of {name}")
            if allow_fake:
                continue
            try:
                content = data.decode()
                if "\0" in content:
                    skipped.add(relative)
                    continue
            except UnicodeDecodeError:
                skipped.add(relative)
                continue
            for rule, offset in findings(content):
                start = content.rfind("\n", 0, offset) + 1
                line = content[start:].split("\n", 1)[0]
                digest = hashlib.sha256(line.encode()).hexdigest()
                if (relative, rule, digest) in reviewed:
                    manually_reviewed += 1
                else:
                    issues.append(f"{relative} at {commit[:7]}: {rule}")
    return len(history), skipped, manually_reviewed, sorted(set(issues))


ROW = re.compile(
    r"^\|\s*`([^`]+)`\s*\|\s*`([0-9a-f]{12})`\s*\|.*\[JSONL\]\(([^()\r\n]+\.jsonl)\)\s*\|\s*$",
    re.MULTILINE,
)
RECORDED = re.compile(r"trap-pack:sha256:([0-9a-f]{64})")


def recorded_input(trace: Path) -> str | None:
    """The SHA-256 of the input a trace says it was run for: the one in its `run.trigger`
    event, not a matching text anywhere else in the file."""
    with trace.open(encoding="utf-8", newline="\n") as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("event") == "run.trigger":
                recorded = RECORDED.fullmatch(str(event.get("data", {}).get("trigger", "")))
                return recorded.group(1) if recorded else None
    return None


def trace_manifest(report: Path, expected: int) -> list[Path]:
    """Read the evidence paths a report declares, and check that each one is the trace of its row.

    A row names an input and the first twelve characters of its SHA-256; the trace it links
    records the full digest. Two valid links that were swapped would still verify on their
    own, so the gate reads each trace and refuses a prefix that does not match.
    """
    try:
        content = report.read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"Cannot read trace manifest {report}") from error
    links = re.findall(r"\[JSONL\]\(([^()\r\n]+\.jsonl)\)", content)
    paths = [Path(link) for link in links]
    if (
        len(paths) != expected
        or len(set(paths)) != expected
        or any(path.is_absolute() or ".." in path.parts for path in paths)
    ):
        raise ValueError(f"{report} must list {expected} distinct, local JSONL evidence paths")
    for name, prefix, link in ROW.findall(content):
        trace = report.parent / link
        try:
            recorded = recorded_input(trace)
        except OSError as error:
            raise ValueError(f"Cannot read evidence trace {trace}") from error
        if recorded is None or not recorded.startswith(prefix):
            raise ValueError(
                f"{report}: the trace linked for {name} does not record that input's SHA-256"
            )
    return [report.parent / path for path in paths]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    if git("status", "--porcelain").strip():
        print("Use a clean release checkout.", file=sys.stderr)
        return 1
    missing = [
        str(path)
        for path in map(
            Path,
            (
                "README.md",
                "AGENT.md",
                "SAFETY.md",
                ".env.example",
                ".agentware.toml",
                "LICENSE",
                "traces/judge-sandbox.jsonl",
                "traces/demo-video.jsonl",
                "traces/demo-stop.jsonl",
                "traces/live-20261129.jsonl",
                "docs/sandbox-demo.mp4",
                "docs/demo.mp4",
                "tests/trap-pack/RESULTS.md",
            ),
        )
        if not path.is_file()
    ]
    problems = [f"Required release evidence missing: {path}" for path in missing]
    for line in (
        git(
            "log",
            "--format=%H%x09%aI%x09%cI",
            "HEAD",
            "--",
            "shelfwatch",
            "scripts",
            "tests",
            "Makefile",
            "pyproject.toml",
            ".githooks",
        )
        .decode()
        .splitlines()
    ):
        sha, author, commit = line.split("\t")
        if not all(KICKOFF <= dt.datetime.fromisoformat(ts) <= FREEZE for ts in (author, commit)):
            problems.append(f"Review New Code Only provenance for {sha[:7]}")
    verified = [
        Path("traces/judge-sandbox.jsonl"),
        Path("traces/demo-video.jsonl"),
        Path("traces/demo-stop.jsonl"),
        Path("traces/live-20261129.jsonl"),
    ]
    evidence_reports = [(Path("tests/trap-pack/RESULTS.md"), 20)]
    ingested = Path("tests/trap-pack/ingest/RESULTS.md")
    if ingested.parent.exists():
        evidence_reports.append((ingested, 20))
        # The hash chain says each committed trace is as it was written. Only a replay says
        # the code still does what the traces say.
        if check_evidence():
            problems.append("A committed trap trace does not match what the code does now")
    research = Path("tests/trap-pack/research-intake/RESULTS.md")
    if research.parent.exists():
        evidence_reports.append((research, 4))
    for report, expected in evidence_reports:
        try:
            verified.extend(trace_manifest(report, expected))
        except ValueError as error:
            problems.append(str(error))
    for path in verified:
        if not path.is_file() or not verify(path).ok:
            problems.append(f"Trace verification failed: {path}")
    problems.extend(str(hit) for hit in scan(Path.cwd(), staged=True))
    commits, skipped, reviewed, historical = scan_history()
    problems.extend(historical)
    print(f"Candidate {git('rev-parse', 'HEAD').decode().strip()}")
    print(f"Checked {commits} commits and {len(verified)} traces.")
    if reviewed:
        print(f"{reviewed} historical shape matches correspond to reviewed fake test fixtures.")
    for path in sorted(skipped):
        print(f"Manually inspect binary or oversized history: {path}")
    if problems:
        print("\n".join(problems))
        return 1
    print("Automated release checks passed. Human release checklist still applies.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
