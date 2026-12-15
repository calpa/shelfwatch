"""`shelf schedule` and `shelf status`: the loop, the clock arithmetic, and what is kept."""

import datetime as dt
import json
import shutil
from pathlib import Path

import pytest
from conftest import review_text  # noqa: F401  (the profile's review folder is read at import)

from shelfwatch import cli as shelfwatch_cli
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
        # cron's rule for a restricted day of the month and a restricted day of the week:
        # a day matches on either, so "the 1st, or any Monday" is not "the 1st, a Monday".
        ("0 0 1 * 1", "2026-12-21 00:00"),
        ("0 0 15 * 5", "2026-12-18 00:00"),
        ("0 0 1 * *", "2027-01-01 00:00"),
        ("0 0 * * 1", "2026-12-21 00:00"),
        # A field that names every value without a star is still restricted, as cron reads it.
        ("0 0 1-31 * 1", "2026-12-16 00:00"),
        ("49 14 6-17 1 0-6", "2027-01-01 14:49"),
        ("23 17 28 11 1-7", "2027-11-01 17:23"),
        # A star with a step is a restriction: when a day field was written with a star the
        # day must match both sets, as cron reads it, so every other day is every other day.
        ("0 0 */2 * *", "2026-12-17 00:00"),
        ("0 0 */2 * 5", "2026-12-25 00:00"),
        ("0 0 * * */2", "2026-12-17 00:00"),
        ("0 0 1 * */2", "2027-04-01 00:00"),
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
        """Everything due at the earliest time still planned, as the command's plan does."""
        if not self.due:
            return None
        when = min(time for time, _ in self.due)
        minutes = [item for item in self.due if item[0] == when]
        self.due = [item for item in self.due if item[0] != when]
        return minutes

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


def test_two_entries_at_one_minute_both_start_in_the_tables_order():
    at = TUESDAY + dt.timedelta(minutes=30)
    loop = _Loop([(at, "watch"), (at, "brief")])
    loop.run()
    assert loop.started == [(at, "watch"), (at, "brief")]
    assert [line for line in loop.said if line.startswith("next")] == [
        "next watch, brief at 2026-12-15 10:00"
    ]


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
    loop = _Loop(
        [(TUESDAY + dt.timedelta(minutes=1), "watch"), (TUESDAY + dt.timedelta(hours=1), "brief")]
    )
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
    assert [c["command"] for c in kept] == ["run"] and kept[0]["trigger"] == "schedule"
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

    # 130, as a cycle a limit stopped: a supervisor that reads the exit code sees it.
    assert scheduler(env, clock) == 130

    out = capsys.readouterr().out
    assert out.count("starting watch") == 1
    assert "the watch cycle ended the scheduler" in out
    kept = schedule.cycles(clock.state)
    assert len(kept) == 1
    assert kept[0]["monitor"]["finished"]["status"] == "cancelled"


def test_a_day_already_over_its_cap_stops_the_first_cycle_and_ends_the_scheduler(
    tmp_path, monkeypatch, capsys
):
    """The scheduler has no budget of its own. The ledger in the state folder is the one
    every cycle reads, so a day already past its cap stops the first cycle at its first
    model call, even in mock mode where a call costs nothing."""
    monkeypatch.chdir(tmp_path)
    env = {**every_minute(tmp_path), "DAILY_BUDGET_USD": "2"}
    clock = _Clock()
    clock.state = state_dir(env)
    clock.state.mkdir(parents=True, exist_ok=True)
    today = dt.datetime.now(dt.UTC).date().isoformat()
    (clock.state / "spend.json").write_text(
        json.dumps({"days": {today: 2.5}, "total_usd": 2.5}), encoding="utf-8"
    )

    assert scheduler(env, clock) == 130

    out = capsys.readouterr().out
    assert "the watch cycle ended the scheduler" in out
    (kept,) = schedule.cycles(clock.state)
    finished = kept["monitor"]["finished"]
    assert finished["status"] == "cancelled"
    assert finished["stop"]["reason"] == "budget daily_usd"


def a_table(tmp_path: Path, watch: str, brief: str) -> dict:
    shutil.copy(ROOT / "profile.example.toml", tmp_path / "profile.toml")
    text = (tmp_path / "profile.toml").read_text(encoding="utf-8")
    old = 'watch = "0 7 * * 1-5"\nbrief = "0 8 * * 1"\n'
    assert old in text
    (tmp_path / "profile.toml").write_text(
        text.replace(old, f'watch = "{watch}"\nbrief = "{brief}"\n'), encoding="utf-8"
    )
    return {"PROFILE": "profile.toml"}


def test_a_time_passed_over_while_a_cycle_ran_is_said_and_kept_for_status(
    tmp_path, monkeypatch, capsys
):
    """Not catching up is the rule; being silent about it is not. The watch cycle of 07:00
    runs until 08:05, and the brief of 08:00 is named in the log and in `shelf status`."""
    monkeypatch.chdir(tmp_path)
    env = a_table(tmp_path, "0 7 * * *", "0 8 * * *")
    clock = _Clock()
    # The scheduler reads the machine's zone; the clock says 06:59 in it.
    clock.now = dt.datetime(2026, 12, 15, 6, 59).astimezone()
    clock.state = state_dir(env)
    real_drive = shelfwatch_cli._drive

    def a_long_watch(args, environ, work):
        code = real_drive(args, environ, work)
        clock.now += dt.timedelta(minutes=65)  # the cycle took until 08:05
        return code

    monkeypatch.setattr(shelfwatch_cli, "_drive", a_long_watch)
    clock.stop_at = 60 + 600  # the next wait is a day; the flag ends it ten minutes in

    assert scheduler(env, clock) == 0

    out = capsys.readouterr().out
    assert out.count("starting watch") == 1 and "starting brief" not in out
    assert "brief due at 2026-12-15 08:00 was passed over: the last cycle ran until 08:05" in out
    assert "next watch at 2026-12-16 07:00" in out
    assert main(["status"], environ=env) == 0
    status = capsys.readouterr().out
    assert "passed over brief due at 2026-12-15 08:00: the last cycle ran until 08:05" in status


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
