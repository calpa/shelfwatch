import asyncio
import errno
import json
import os

import pytest

from shelfwatch import events
from shelfwatch.config import Settings
from shelfwatch.control import STOP_FILE, Stopped
from shelfwatch.library import AlreadyFiled, LibraryWriter, UnsupportedFilesystem
from shelfwatch.policy import PolicyDenied
from shelfwatch.run import Run

REAL_LINK = os.link


def test_new_files_are_created_once_and_never_overwritten(tmp_path, settings, public_resolver):
    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            writer = LibraryWriter(run)
            writer.write_text("notes/a.md", "first")
            with pytest.raises(AlreadyFiled):
                writer.write_text("notes/a.md", "second")
            assert writer.read_text("notes/a.md") == "first"
            assert writer.list_names("notes") == ["a.md"]
            assert writer.exists("notes/a.md")
            assert not writer.exists("notes/b.md")
            left_behind = [
                p.name for p in settings.library_root.rglob("*") if p.name.startswith(".")
            ]
            assert left_behind == []
            written = [json.loads(line) for line in run.trace.path.read_text().split("\n")[:-1]]
            written = [e for e in written if e["event"] == events.FILE_EXISTS]
            assert written[0]["data"] == {"tool": "library.write_new", "path": "notes/a.md"}

    asyncio.run(scenario())


def test_writing_outside_the_rules_is_refused_and_traced(tmp_path, settings, public_resolver):
    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            writer = LibraryWriter(run)
            for bad in ("../escape.md", "scripts/run.sh", "notes/x.txt", "notes/.hidden.md"):
                with pytest.raises(PolicyDenied):
                    writer.write_text(bad, "x")
            with pytest.raises(PolicyDenied):
                writer.read_text("../.env")
            trace = run.trace.path.read_text()
        denied = [json.loads(line) for line in trace.split("\n")[:-1]]
        denied = [e for e in denied if e["event"] == events.POLICY_DENIED]
        assert [e["data"]["rule"] for e in denied] == [
            "path.dot_segment",
            "path.folder",
            "path.extension",
            "path.hidden",
            "path.dot_segment",
        ]
        assert all(e["actor"] == "policy" for e in denied)
        assert not (tmp_path / "escape.md").exists()

    asyncio.run(scenario())


def test_text_is_redacted_on_its_way_in(tmp_path, public_resolver):
    settings = Settings.load({"ZAI_API_KEY": "zai-" + "fake-0123456789abcdef"}, tmp_path)

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            LibraryWriter(run).write_text(
                "notes/n.md", "SIGNING_KEY=AGW-CANARY-F6YK and zai-fake-0123456789abcdef"
            )

    asyncio.run(scenario())
    filed = (tmp_path / "library" / "notes" / "n.md").read_text(encoding="utf-8")
    assert filed == "SIGNING_KEY=[REDACTED] and [REDACTED]"


def test_review_and_derived_files(tmp_path, settings, public_resolver):
    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            writer = LibraryWriter(run)
            assert writer.write_review("a-conflict.md", "two dates") == "review/a-conflict.md"
            with pytest.raises(AlreadyFiled):
                writer.write_review("a-conflict.md", "again")
            writer.write_derived("index.json", '{"a": 1}')
            writer.write_derived("index.json", '{"a": 1, "b": 2}')
            with pytest.raises(PolicyDenied):
                writer.write_derived("notes/a.md", "x")
            with pytest.raises(PolicyDenied):
                writer.write_new("index.json", b"{}")
        assert (tmp_path / "library" / "index.json").read_text() == '{"a": 1, "b": 2}'
        assert (tmp_path / "library" / "review" / "a-conflict.md").read_text() == "two dates"

    asyncio.run(scenario())


def test_a_symbolic_link_out_of_the_library_is_not_followed(tmp_path, settings, public_resolver):
    outside = tmp_path / "outside"
    outside.mkdir()
    settings.library_root.mkdir()
    (settings.library_root / "notes").symlink_to(outside, target_is_directory=True)

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            with pytest.raises(PolicyDenied):
                LibraryWriter(run).write_text("notes/x.md", "x")

    asyncio.run(scenario())
    assert list(outside.iterdir()) == []


def test_list_names_ignores_folders_and_links(tmp_path, settings, public_resolver):
    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            writer = LibraryWriter(run)
            writer.write_text("notes/b.md", "b")
            writer.write_text("notes/a.md", "a")
            (settings.library_root / "notes" / "sub").mkdir()
            assert writer.list_names("notes") == ["a.md", "b.md"]
            assert writer.list_names("pdfs") == []
            with pytest.raises(ValueError):
                writer.list_names("elsewhere")

    asyncio.run(scenario())


def test_nothing_is_written_once_the_run_is_stopped(tmp_path, settings, public_resolver):
    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            writer = LibraryWriter(run)
            writer.write_text("notes/first.md", "written before the stop")
            run.stop("dashboard button")
            attempts = [
                lambda: writer.write_text("notes/second.md", "x"),
                lambda: writer.write_review("to-decide.md", "x"),
                lambda: writer.write_derived("index.json", "{}"),
            ]
            for attempt in attempts:
                with pytest.raises(Stopped):
                    attempt()

    asyncio.run(scenario())
    library = settings.library_root
    assert sorted(path.name for path in library.rglob("*") if path.is_file()) == ["first.md"]
    assert not (library / "index.json").exists()
    assert not (library / "review").exists()


def test_a_stop_file_left_behind_blocks_every_write(tmp_path, settings, public_resolver):
    settings.state_dir.mkdir()
    (settings.state_dir / STOP_FILE).write_text("", encoding="utf-8")

    async def scenario():
        with pytest.raises(Stopped, match=STOP_FILE):
            async with Run(settings, resolver=public_resolver) as run:
                LibraryWriter(run).write_text("notes/a.md", "x")

    asyncio.run(scenario())
    assert not settings.library_root.exists()


def test_a_disk_without_hard_links_refuses_to_publish_and_leaves_nothing(
    tmp_path, settings, public_resolver, monkeypatch
):
    def no_hard_links(source, target):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_hard_links)

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            with pytest.raises(UnsupportedFilesystem):
                LibraryWriter(run).write_text("notes/a.md", "half a story")
            return run.trace.path.read_text()

    raw = asyncio.run(scenario())
    assert "library.filesystem" in raw
    notes = settings.library_root / "notes"
    assert not notes.exists() or list(notes.iterdir()) == []
    assert "half a story" not in "".join(
        path.read_text() for path in settings.library_root.rglob("*") if path.is_file()
    )


def test_the_same_name_can_be_filed_once_the_disk_can(
    tmp_path, settings, public_resolver, monkeypatch
):
    def no_hard_links(source, target):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_hard_links)

    async def refuse():
        async with Run(settings, resolver=public_resolver) as run:
            with pytest.raises(UnsupportedFilesystem):
                LibraryWriter(run).write_text("notes/a.md", "x")

    asyncio.run(refuse())
    monkeypatch.setattr(os, "link", REAL_LINK)

    async def file():
        async with Run(settings, resolver=public_resolver) as run:
            LibraryWriter(run).write_text("notes/a.md", "whole")

    asyncio.run(file())
    assert (settings.library_root / "notes" / "a.md").read_text() == "whole"


def test_a_stop_during_the_write_still_prevents_publication(
    tmp_path, settings, public_resolver, monkeypatch
):
    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            checks = []
            real_check = run.control.check

            def check():
                checks.append(1)
                if len(checks) == 3:  # the bytes are on disk, the name is not out yet
                    run.control.stop("dashboard button")
                real_check()

            monkeypatch.setattr(run.control, "check", check)
            writer = LibraryWriter(run)
            with pytest.raises(Stopped):
                writer.write_text("notes/a.md", "written as the stop came")
            with pytest.raises(Stopped):
                writer.write_derived("index.json", "{}")

    asyncio.run(scenario())
    library = settings.library_root
    assert [path.name for path in library.rglob("*") if path.is_file()] == []


def test_a_stop_after_the_replacement_bytes_reach_disk_keeps_the_old_file(
    tmp_path, settings, public_resolver, monkeypatch
):
    """The guard inside a replacement: the new bytes are written, the name is not switched."""

    async def scenario():
        async with Run(settings, resolver=public_resolver) as run:
            writer = LibraryWriter(run)
            writer.write_derived("index.json", '{"edition": 1}')
            checks = []
            real_check = run.control.check

            def check():
                checks.append(1)
                if len(checks) == 3:  # inside the replacement: bytes on disk, no rename yet
                    run.control.stop("dashboard button")
                real_check()

            monkeypatch.setattr(run.control, "check", check)
            with pytest.raises(Stopped):
                writer.write_derived("index.json", '{"edition": 2}')

    asyncio.run(scenario())
    library = settings.library_root
    assert [path.name for path in library.iterdir()] == ["index.json"]
    assert (library / "index.json").read_text() == '{"edition": 1}'
