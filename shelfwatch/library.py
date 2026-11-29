"""Writes into the library: new files only, in named folders, atomically.

There is no way here to change or remove a file that exists. A proposed change
to something already filed is written as a new file in `review/` instead. Text
passes `redact` on its way in, so a secret cannot be filed. Nothing is written
once the run is stopped: the stop flag is checked where every write starts and
again right before the file is put in place.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from shelfwatch import events
from shelfwatch.policy import LIBRARY_FOLDERS, PolicyDenied
from shelfwatch.redact import redact

if TYPE_CHECKING:
    from shelfwatch.run import Run

FILE_MODE = 0o644


class AlreadyFiled(Exception):
    """A file with that name is in the library already. Nothing was written."""


class UnsupportedFilesystem(Exception):
    """This disk cannot take a new file whole without replacing. Nothing was written."""


class LibraryWriter:
    """The agent's hand in the library, limited to creating files."""

    def __init__(self, run: Run) -> None:
        self._run = run
        self.root = run.settings.library_root

    def write_new(self, relative: str, data: bytes) -> str:
        """Create `relative` with `data`. Raises `AlreadyFiled` if it exists."""
        return self._create("library.write_new", relative, data)

    def write_text(self, relative: str, text: str) -> str:
        return self.write_new(relative, self._bytes(text))

    def write_json(self, relative: str, record: dict[str, Any]) -> str:
        """Redact values before serialization so masking cannot cut JSON syntax."""
        clean = redact(record, self._run.known)
        data = (json.dumps(clean, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        return self.write_new(relative, data)

    def write_review(self, name: str, text: str) -> str:
        """Create `review/<name>` for the person to decide."""
        return self._create("library.write_review", f"review/{name}", self._bytes(text))

    def write_derived(self, name: str, text: str) -> str:
        """Replace one of the three files rebuilt from records."""
        relative = self._check("library.write_derived", name, derived=True)
        data = self._bytes(text)
        path = self._path_of(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._run.control.check()
        _replace(path, data, self._run.control.check)
        self._recorded("library.write_derived", relative, data)
        return relative

    def exists(self, relative: str, *, derived: bool = False) -> bool:
        self._check("library.read", relative, derived=derived)
        return self._path_of(relative).exists()

    def read_bytes(self, relative: str, *, derived: bool = False) -> bytes:
        self._check("library.read", relative, derived=derived)
        return self._path_of(relative).read_bytes()

    def read_text(self, relative: str, *, derived: bool = False) -> str:
        return self.read_bytes(relative, derived=derived).decode("utf-8")

    def list_names(self, folder: str) -> list[str]:
        """File names directly inside a library folder, sorted. No folders, no symbolic links."""
        if folder not in LIBRARY_FOLDERS:
            raise ValueError(f"{folder!r} is not a library folder")
        self._run.control.check()
        path = self.root / folder
        if path.is_symlink() or not path.is_dir():
            return []
        return sorted(
            entry.name for entry in path.iterdir() if entry.is_file() and not entry.is_symlink()
        )

    def list_entries(self, folder: str = "entries") -> list[dict]:
        """Every JSON record in a library folder, read through the same path rules."""
        return [
            json.loads(self.read_text(f"{folder}/{name}"))
            for name in self.list_names(folder)
            if name.endswith(".json")
        ]

    def _create(self, tool: str, relative: str, data: bytes) -> str:
        relative = self._check(tool, relative)
        path = self._path_of(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._run.control.check()
            _create_new(path, data, self._run.control.check)
        except FileExistsError as exc:
            self._run.trace.append("agent", events.FILE_EXISTS, tool=tool, path=relative)
            raise AlreadyFiled(relative) from exc
        except UnsupportedFilesystem as exc:
            self._run.trace.append(
                "tool",
                events.TOOL_FAILED,
                tool=tool,
                rule="library.filesystem",
                detail=str(exc),
                path=relative,
            )
            raise
        self._recorded(tool, relative, data)
        return relative

    def _check(self, tool: str, relative: str, *, derived: bool = False) -> str:
        self._run.control.check()
        decision = self._run.policy.check_write(self.root, relative, derived=derived)
        if not decision.allowed:
            self._run.trace.append(
                "policy",
                events.POLICY_DENIED,
                tool=tool,
                target=relative,
                rule=decision.rule,
                detail=decision.detail,
            )
            raise PolicyDenied(decision)
        return relative

    def _path_of(self, relative: str) -> Path:
        return self.root.joinpath(*relative.split("/"))

    def _bytes(self, text: str) -> bytes:
        return redact(text, self._run.known).encode("utf-8")

    def _recorded(self, tool: str, relative: str, data: bytes) -> None:
        self._run.trace.append(
            "tool",
            events.FILE_WRITTEN,
            tool=tool,
            path=relative,
            bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )


def _create_new(path: Path, data: bytes, before_publish: Callable[[], None]) -> None:
    """Write `data` to a new file at `path`: whole or not at all, and never over a file.

    `before_publish` runs once the bytes are on disk and right before the name
    appears: a stop that came while they were being written still stops it.
    """
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, FILE_MODE)
        before_publish()
        try:
            os.link(temporary, path)
        except FileExistsError:
            raise
        except OSError as exc:
            # No hard links on this file system. Creating the name first and filling it
            # after could leave a half-written file that blocks the name for good, so
            # the write is refused instead.
            raise UnsupportedFilesystem(
                f"{path.parent} cannot take a new file whole and without replacing "
                f"({exc.strerror or exc}); move the library to a disk that can"
            ) from exc
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def _replace(path: Path, data: bytes, before_publish: Callable[[], None]) -> None:
    """Replace a derived file whole: write beside it, check the stop flag, rename over it."""
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, FILE_MODE)
        before_publish()
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
