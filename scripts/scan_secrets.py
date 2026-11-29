#!/usr/bin/env python3
"""Scan a repository for secrets. Exit 1 when one is found.

Two things are looked for:

- credentials by shape (provider keys, JWTs, AWS, Google and GitHub keys, `Bearer`
  headers, `?key=` in a query string, user information in a URL, `name=value`
  lines, private key blocks), and
- the exact values of the credentials in the scanner's own environment, since
  every seat that builds here has API keys in its shell.

Two places are looked at:

- the worktree, by default: every file git does not ignore;
- the index, with `--staged`: what a commit would record. A credential that was
  staged and then cleaned out of the worktree is still in that commit.

Folders listed in `FAKE_SECRETS_ALLOWED_IN` are test fixtures that hold fake
credentials on purpose; shapes are not reported there, real values still are.

Used by `make scan`, by `.githooks/pre-commit` and by the test suite. Needs only
the standard library and `shelfwatch/redact.py`.

    python3 scripts/scan_secrets.py [--staged] [ROOT]
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from shelfwatch.redact import credential_variables, findings  # noqa: E402

FAKE_SECRETS_ALLOWED_IN = ("tests/fixtures/", "tests/trap-pack/traps/")
MAX_BYTES = 2_000_000


class Hit:
    """One secret found: where, and by which rule. Never the value itself."""

    def __init__(self, path: str, line: int, rule: str) -> None:
        self.path = path
        self.line = line
        self.rule = rule

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}"

    def __repr__(self) -> str:
        return f"Hit({self.path!r}, {self.line}, {self.rule!r})"


def git(root: Path, *arguments: str | bytes) -> subprocess.CompletedObject[bytes]:
    return subprocess.run(["git", *arguments], cwd=root, capture_output=True, check=False)


def worktree_files(root: Path) -> Iterator[tuple[str, bytes]]:
    """(path, bytes) of every file git lists as tracked or not ignored. Else every file."""
    listed = git(root, "ls-files", "-co", "--exclude-standard", "-z")
    if listed.returncode == 0:
        names = sorted(set(listed.stdout.decode("utf-8", "replace").split("\0")) - {""})
        files = (root / name for name in names)
    else:
        files = (path for path in sorted(root.rglob("*")) if ".git/" not in str(path))
    for path in files:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
            continue
        yield path.relative_to(root).as_posix(), path.read_bytes()


def staged_files(root: Path) -> Iterator[tuple[str, bytes]]:
    """(path, bytes) of every file in the index: what a commit would record.

    Paths are handled as the bytes git stores them, so a name that is not UTF-8
    is read like any other.
    """
    listed = git(root, "ls-files", "-s", "-z")
    if listed.returncode != 0:
        return
    for entry in sorted(set(listed.stdout.split(b"\0")) - {b""}):
        if b"\t" not in entry:
            continue
        meta, name = entry.split(b"\t", 1)
        fields = meta.split()
        if len(fields) != 3:
            continue
        mode, _sha, stage = fields
        if stage != b"0" or mode == b"160000":
            continue  # a path in conflict, or a submodule: nothing of ours to read
        blob = git(root, "show", b":" + name)
        if blob.returncode == 0 and len(blob.stdout) <= MAX_BYTES:
            yield name.decode("utf-8", "replace"), blob.stdout


def scan(root: Path, environ: dict[str, str] | None = None, *, staged: bool = False) -> list[Hit]:
    env = dict(os.environ if environ is None else environ)
    secrets = [(name, value.encode("utf-8")) for name, value in credential_variables(env)]
    hits: list[Hit] = []
    for relative, data in staged_files(root) if staged else worktree_files(root):
        for name, secret in secrets:
            if secret in data:
                hits.append(Hit(relative, 0, f"the value of {name} from the environment"))
        if any(relative.startswith(prefix) for prefix in FAKE_SECRETS_ALLOWED_IN):
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for rule, offset in findings(text):
            hits.append(Hit(relative, text.count("\n", 0, offset) + 1, rule))
    return hits


def main(argv: list[str]) -> int:
    staged = "--staged" in argv
    rest = [argument for argument in argv if argument != "--staged"]
    root = Path(rest[1]).resolve() if len(rest) > 1 else Path.cwd()
    hits = scan(root, staged=staged)
    where = "the index" if staged else "the worktree"
    if not hits:
        print(f"no secrets found in {where} under {root}")
        return 0
    print(f"secrets found in {where} under {root}:")
    for hit in hits:
        print(f"  {hit}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
