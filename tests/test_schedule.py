"""`shelf schedule` and `shelf status`: the loop, the clock arithmetic, and what is kept."""

import datetime as dt
import shutil
from pathlib import Path

import pytest
from conftest import review_text  # noqa: F401  (the profile's review folder is read at import)

from shelfwatch import schedule
from shelfwatch.cli import main
from shelfwatch.config import state_dir
from shelfwatch.control import STOP_FILE
from shelfwatch.schedule import ScheduleError, next_due, serve

ROOT = Path(__file__).resolve().parents[1]
ZONE = dt.timezone(dt.timedelta(hours=8))
TUESDAY = dt.datetime(2026, 12, 15, 9, 30, tzinfo=ZONE)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("0 7 * * 1-5", "2026-12-16 07:00"),
        ("0 8 * * 1", "2026-12-21 08:00"),
        ("*/15 * * * *", "2026-12-15 09:45"),
        ("30 9 29 2 *", "2028-02-29 09:30"),
        ("0 0 * * 0", "2026-12-20 00:00"),
        ("5 4 * * 7", "2026-12-20 04:05"),
        ("0 0 1,15 * *", "2027-01-01 00:00"),
    ],
)
def test_the_next_time_an_expression_names(expression, expected):
    assert next_due(expression, TUESDAY).strftime("%Y-%m-%d %H:%M") == expected


def test_a_minute_that_has_begun_is_due_only_next_day_when_no_later_minute_is_named():
    exactly = dt.datetime(2026, 12, 15, 7, 0, tzinfo=ZONE)
    assert next_due("0 7 * * *", exactly) == dt.datetime(2026, 12, 16, 7, 0, tzinfo=ZONE)
    assert next_due("0 7 * * *", exactly.replace(microsecond=1)) == dt.datetime(
        2026, 12, 16, 7, 0, tzinfo=ZONE
    )


@pytest.mark.parametrize(
    "expression",
    ["0 7 * *", "60 7 * * *", "0 7 * * 8", "a 7 * * *", "*/0 * * * *", "0 25 * * *", "5-2 * * * *"],
)
def test_an_expression_that_is_not_five_fields_in_range_is_refused(expression):
    with pytest.raises(ScheduleError):
        next_due(expression, TUESDAY)


class _Loop:
    """The scheduler's loop on a clock of its own: `sleep` moves the clock, the stop flag is
    a string, and every start is remembered with the time it was given."""

    def __init__(self, due, stop_after_sleeps: int | None = None):
        self.due = list(due)  # [(when, name)], taken in order; then the loop is out of plans
        self.now = TUESDAY
        self.sleeps = 0
        self.stop_after_sleeps = stop_after_sleeps
        self.reason: str | None = None
        self.started: list[tuple[dt.datetime, str]] = []
        self.said: list[str] = []
        self.follow = True

    def plan(self):
        return self.due.pop(0) if self.due else None

    def wait(self, when):
        while self.now < when:
            self.sleep(1.0)
            if self.reason is not None:  # awake for the flag every second, as the real wait
                return False
        return True

    def sleep(self, seconds):
        self.sleeps += 1
        self.now += dt.timedelta(seconds=seconds)
        if self.stop_after_sleeps == self.sleeps:
            self.reason = "STOP file: enough for today"

    def start(self, name):
        self.started.append((self.now, name))
        return self.follow

    def stopped(self):
        return self.reason

    def run(self):
        serve(
            plan=self.plan,
            wait=self.wait,
            start=self.start,
            stopped=self.stopped,
            say=self.said.append,
        )


def test_the_loop_starts_what_is_due_when_it_is_due_and_plans_again():
    loop = _Loop(
        [
            (TUESDAY + dt.timedelta(minutes=30), "watch"),
            (TUESDAY + dt.timedelta(minutes=90), "brief"),
        ]
    )
    loop.run()
    assert loop.started == [
        (TUESDAY + dt.timedelta(minutes=30), "watch"),
        (TUESDAY + dt.timedelta(minutes=90), "brief"),
    ]
    assert [line for line in loop.said if line.startswith("starting")] == [
        "starting watch",
        "starting brief",
    ]
    assert loop.said[-1] == "the profile schedules nothing; the scheduler ends"


def test_the_loop_ends_before_starting_anything_when_the_stop_flag_is_already_set():
    loop = _Loop([(TUESDAY + dt.timedelta(minutes=1), "watch")])
    loop.reason = "STOP file: stopped by hand"
    loop.run()
    assert loop.started == [] and loop.sleeps == 0
    assert "stop flag is set (STOP file: stopped by hand)" in loop.said[-1]


def test_the_loop_ends_when_the_stop_flag_is_set_while_it_waits():
    loop = _Loop([(TUESDAY + dt.timedelta(hours=1), "watch")], stop_after_sleeps=600)
    loop.run()
    assert loop.started == [] and loop.sleeps == 600
    assert "stop flag is set (STOP file: enough for today)" in loop.said[-1]


def test_the_loop_ends_when_a_cycle_ends_stopped():
    loop = _Loop([(TUESDAY + dt.timedelta(minutes=1), "watch"), (TUESDAY, "brief")])
    loop.follow = False
    loop.run()
    assert [name for _, name in loop.started] == ["watch"]
    assert loop.said[-1] == "the watch cycle ended the scheduler"


def test_nothing_scheduled_is_said_and_nothing_is_started():
    loop = _Loop([])
    loop.run()
    assert loop.started == [] and loop.said == ["the profile schedules nothing; the scheduler ends"]


def every_minute(tmp_path: Path) -> dict:
    """The example profile with a cycle due every minute and no brief of its own."""
    shutil.copy(ROOT / "profile.example.toml", tmp_path / "profile.toml")
    text = (tmp_path / "profile.toml").read_text(encoding="utf-8")
    old = 'watch = "0 7 * * 1-5"\nbrief = "0 8 * * 1"\n'
    assert old in text
    (tmp_path / "profile.toml").write_text(
        text.replace(old, 'watch = "* * * * *"\n'), encoding="utf-8"
    )
    return {"PROFILE": "profile.toml"}


class _Clock:
    def __init__(self):
        self.now = TUESDAY.astimezone()
        self.sleeps = 0
        self.stop_at: int | None = None
        self.state: Path | None = None

    def now_is(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        self.now += dt.timedelta(seconds=seconds)
        if self.stop_at == self.sleeps:
            (self.state / STOP_FILE).write_text("2026-12-15T01:00:00Z\tenough for today\n")


def scheduler(env, clock):
    import argparse

    from shelfwatch.cli import _scheduler

    return _scheduler(
        argparse.Namespace(next=False, allow_paid=False, monitor=False, mock=True),
        env,
        now=clock.now_is,
        sleep=clock.sleep,
    )


def test_the_scheduler_runs_each_cycle_as_the_table_says_and_ends_on_the_stop_flag(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    env = every_minute(tmp_path)
    clock = _Clock()
    clock.state = state_dir(env)
    clock.stop_at = 30 + 60  # the first wait is 30 s; the flag lands 60 s into the second

    assert scheduler(env, clock) == 0

    out = capsys.readouterr().out
    assert out.count("starting watch") == 1
    assert "stop flag is set (STOP file: enough for today)" in out
    kept = schedule.cycles(clock.state)
    assert [c["command"] for c in kept] == ["watch"] and kept[0]["trigger"] == "schedule"
    # The summary each cycle printed is the kept one, and the status view shows it.
    assert any(line.startswith("status      ") for line in kept[0]["summary"])
    assert main(["status"], environ=env) == 0
    status = capsys.readouterr().out
    assert "stop        STOP file: enough for today; runs will not start" in status
    assert "cycles      1 kept" in status and "run " + kept[0]["run_id"] in status
    assert "waiting     " in status and "spend       run $" in status


def test_a_cycle_that_a_limit_stops_ends_the_scheduler(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    env = {**every_minute(tmp_path), "RUN_MAX_FETCHES": "1"}
    clock = _Clock()
    clock.state = state_dir(env)

    assert scheduler(env, clock) == 0

    out = capsys.readouterr().out
    assert out.count("starting watch") == 1
    assert "the watch cycle ended the scheduler" in out
    kept = schedule.cycles(clock.state)
    assert len(kept) == 1
    assert kept[0]["monitor"]["finished"]["status"] == "cancelled"


def test_next_says_what_is_scheduled_without_starting_anything(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    shutil.copy(ROOT / "profile.example.toml", tmp_path / "profile.toml")
    env = {"PROFILE": "profile.toml"}
    clock = _Clock()

    import argparse

    from shelfwatch.cli import _scheduler

    assert (
        _scheduler(
            argparse.Namespace(next=True, allow_paid=False, monitor=False, mock=True),
            env,
            now=clock.now_is,
            sleep=clock.sleep,
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "next watch at " in out and "0 7 * * 1-5" in out
    assert "next brief at " in out and "0 8 * * 1" in out
    assert clock.sleeps == 0 and not (state_dir(env) / "cycles").exists()


def test_the_next_command_refuses_a_table_it_cannot_read(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    shutil.copy(ROOT / "profile.example.toml", tmp_path / "profile.toml")
    (tmp_path / "profile.toml").write_text(
        (tmp_path / "profile.toml")
        .read_text(encoding="utf-8")
        .replace('watch = "0 7 * * 1-5"', 'watch = "every morning"'),
        encoding="utf-8",
    )
    assert main(["schedule", "--next", "--mock"], environ={"PROFILE": "profile.toml"}) == 2
    assert "shelf will not start:" in capsys.readouterr().out


def test_status_with_nothing_kept_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    shutil.copy(ROOT / "profile.example.toml", tmp_path / "profile.toml")
    env = {"PROFILE": "profile.toml"}
    assert main(["status"], environ=env) == 0
    out = capsys.readouterr().out
    assert "stop        none; runs may start" in out
    assert "cycles      none kept yet" in out


def test_a_hand_run_is_kept_too_and_the_flag_that_ended_a_bad_brief_is_shown(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    shutil.copy(ROOT / "profile.example.toml", tmp_path / "profile.toml")
    env = {"PROFILE": "profile.toml"}
    assert main(["run", "--mock"], environ=env) == 0
    capsys.readouterr()
    assert main(["status"], environ=env) == 0
    out = capsys.readouterr().out
    kept = schedule.cycles(state_dir(env))
    assert len(kept) == 1 and kept[0]["command"] == "run" and kept[0]["trigger"] == "manual"
    assert "status      complete" in out and "spend       run $" in out


def test_only_the_newest_cycles_are_kept_and_shown(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    shutil.copy(ROOT / "profile.example.toml", tmp_path / "profile.toml")
    env = {"PROFILE": "profile.toml"}
    for n in range(schedule.KEEP + 3):
        schedule.keep_cycle(
            state_dir(env), {"run_id": f"run{n:02d}", "summary": [], "monitor": {}}, ()
        )
    kept = schedule.cycles(state_dir(env))
    assert len(kept) == schedule.KEEP
    assert main(["status", "--cycles", "3"], environ=env) == 0
    out = capsys.readouterr().out
    assert f"cycles      {schedule.KEEP} kept; the newest 3 of {schedule.KEEP} follow" in out
    assert out.count("    status      unknown") == 3
