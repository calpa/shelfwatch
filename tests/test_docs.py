"""What the docs promise is what the build has: every command they show exists, and nothing
is promised that was never built."""

import contextlib
import io
import re
import shlex
import textwrap
from pathlib import Path

import pytest

from shelfwatch.cli import main

ROOT = Path(__file__).resolve().parents[1]
DOCS = ("README.md", "AGENT.md", "SAFETY.md", ".env.example", "profile.example.toml")


def shown_commands() -> set[str]:
    """Every `shelf <command>` the docs show in backticks."""
    named: set[str] = set()
    for name in DOCS:
        text = (ROOT / name).read_text(encoding="utf-8")
        named |= set(re.findall(r"`[^`\n]*\bshelf ([a-z][a-z-]*)", text))
    return named


def parser_commands() -> set[str]:
    """The commands the parser offers, read from what it says to a command it does not know."""
    said = io.StringIO()
    with contextlib.redirect_stderr(said), pytest.raises(SystemExit):
        main(["no-such-command"])
    return set(re.findall(r"[a-z-]+", said.getvalue().split("choose from")[1].rstrip(")")))


def promised_lines() -> dict[str, str]:
    """What the docs say, apart from the lines that say plainly what is not there yet."""
    said = {}
    for name in DOCS:
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        said[name] = "\n".join(line for line in lines if not line.startswith("Not yet"))
    return said


def test_every_command_the_docs_show_exists():
    assert shown_commands() <= parser_commands()


def test_nothing_is_promised_that_was_never_built():
    """The docs and `shelf doctor` advertised a dashboard on the loopback interface and a
    `shelf status` command. Neither existed: a judge who followed either hit a dead end.
    `shelf status` is built now (#9); the dashboard still is not."""
    for name, text in promised_lines().items():
        for promise in ("dashboard", "http://127.0.0.1:8787"):
            assert promise not in text.casefold(), (name, promise)


SHELL_FENCES = {"sh", "bash", "shell", "zsh", "cron"}


def shown_command_lines() -> list[tuple[str, str, bool]]:
    """Every `shelf …` the docs show with what follows: in backticks on one line, and
    inside a fenced block, a shell script or a cron entry. The last says whether the line
    is a command and nothing else, in a fence that says so: there a name the parser does
    not have is refused, not passed over as if it were prose."""
    lines: list[tuple[str, str, bool]] = []
    for name in DOCS:
        text = (ROOT / name).read_text(encoding="utf-8")
        for span in re.findall(r"`([^`\n]+)`", text):
            at = span.find("shelf ")
            if at >= 0:
                lines.append((name, span[at:], False))
        for language, block in re.findall(r"```([a-z]*)\n(.*?)```", text, re.S):
            for line in block.splitlines():
                at = line.find("shelf ")
                if at >= 0 and "`" not in line:
                    command = line[at:].strip().rstrip("\\")
                    lines.append((name, command, language in SHELL_FENCES))
    return lines


def test_every_command_line_the_docs_show_is_one_the_parser_takes():
    """The Judge quickstart and the cron entry were not looked at: a command misspelt, or
    a flag that does not exist, would have passed."""
    from shelfwatch.cli import _parser

    known = parser_commands()
    checked = 0
    for name, command, a_command in shown_command_lines():
        words = shlex.split(re.split(r"\s+#", command)[0])  # a shell comment is not the command
        if words[1] not in known:
            assert not a_command, (
                f"{name}: the docs show `shelf {words[1]}`, which is no command of the parser"
            )
            continue
        arguments = words[1:]
        try:
            _parser().parse_args(arguments)
        except SystemExit:
            if len(arguments) > 1:  # a bare name only names the command; the other test does
                raise AssertionError(
                    f"{name}: the parser refuses `shelf {' '.join(words)}`"
                ) from None
            continue
        checked += 1
    assert checked >= 6, checked


def test_a_command_misspelt_in_a_shell_fence_is_refused_by_name(tmp_path, monkeypatch):
    """The test above passed over a line whose command it did not know: `shelf rn` in a
    fence checked nothing. A shell fence is a command and nothing else."""
    import sys

    good = "```sh\n.venv/bin/shelf run --mock\n```\n\n"
    (tmp_path / "README.md").write_text(good * 6 + "```sh\n.venv/bin/shelf rn --once\n```\n")
    this = sys.modules[__name__]
    monkeypatch.setattr(this, "DOCS", ("README.md",))
    monkeypatch.setattr(this, "ROOT", tmp_path)
    with pytest.raises(AssertionError, match="shelf rn"):
        test_every_command_line_the_docs_show_is_one_the_parser_takes()


def test_the_first_readme_section_points_at_evidence_that_exists_and_stays_short():
    """The section a judge reads first promises only what is there: every file it names, in a
    link or in backticks, is in the repository, and every script it names to run is too."""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    section = text.split("## How to verify, and what is not promised\n", 1)[1]
    section = section.split("\n## ", 1)[0]
    named = re.findall(r"\]\(([^)]+)\)", section) + re.findall(r"`([^`\n]+)`", section)
    for name in named:
        if name.startswith("python -m "):
            name = name.split()[2].replace(".", "/") + ".py"
        if name.endswith((".md", ".py", ".toml")) or "/" in name:
            assert (ROOT / name).exists(), name
    assert named
    assert len(textwrap.wrap(section.strip(), width=88)) <= 12


EVIDENCE = (
    "tests/trap-pack/RESULTS.md",
    "tests/trap-pack/ingest/RESULTS.md",
    "tests/trap-pack/research-intake/RESULTS.md",
    "tests/trap-pack/live/RESULTS.md",
)


def test_every_link_in_the_evidence_pages_leads_to_a_file():
    """The live page linked its forty traces and records without the folder they are in."""
    for name in EVIDENCE:
        text = (ROOT / name).read_text(encoding="utf-8")
        links = [link for link in re.findall(r"\]\(([^)]+)\)", text) if not link.startswith("http")]
        assert links, name
        missing = [link for link in links if not (ROOT / name).parent.joinpath(link).is_file()]
        assert not missing, (name, missing[:3])
