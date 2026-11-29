import asyncio
import time

import pytest

from shelfwatch.control import STOP_FILE, Control, Stopped


async def never_finishes():
    await asyncio.sleep(30)


def test_a_stop_cancels_the_call_in_flight_and_times_it(tmp_path):
    async def scenario():
        control = Control(tmp_path)
        control.start()
        try:
            cleaned = []
            started = time.monotonic()
            task = asyncio.create_task(
                control.call(never_finishes(), on_cancel=lambda: cleaned.append(True))
            )
            await asyncio.sleep(0.05)
            assert control.stop("dashboard button")
            with pytest.raises(Stopped, match="dashboard button"):
                await task
            assert time.monotonic() - started < 2
            assert cleaned == [True]
            assert control.stop_latency is not None and control.stop_latency < 1.0
            with pytest.raises(Stopped):
                await control.call(asyncio.sleep(0))
        finally:
            control.close()

    asyncio.run(scenario())


def test_a_call_that_finished_before_the_stop_is_reported_as_done(tmp_path):
    async def scenario():
        control = Control(tmp_path)
        control.start()
        try:
            assert await control.call(asyncio.sleep(0, result="written")) == "written"
        finally:
            control.close()

    asyncio.run(scenario())


def test_the_first_reason_wins(tmp_path):
    async def scenario():
        control = Control(tmp_path)
        control.start()
        try:
            assert control.stop("dashboard button")
            assert not control.stop("something later")
            assert control.reason == "dashboard button"
        finally:
            control.close()

    asyncio.run(scenario())


def test_a_stop_file_stops_a_running_call(tmp_path):
    async def scenario():
        control = Control(tmp_path)
        control.start()
        try:
            task = asyncio.create_task(control.call(never_finishes()))
            await asyncio.sleep(0.05)
            (tmp_path / STOP_FILE).write_text("stopped by hand\n", encoding="utf-8")
            with pytest.raises(Stopped, match=STOP_FILE):
                await asyncio.wait_for(task, 2)
            assert control.reason == f"{STOP_FILE} file"
        finally:
            control.close()

    asyncio.run(scenario())


def test_a_stop_file_left_behind_stops_the_next_run_at_once(tmp_path):
    async def scenario():
        (tmp_path / STOP_FILE).write_text("", encoding="utf-8")
        control = Control(tmp_path)
        control.start()
        try:
            with pytest.raises(Stopped, match=STOP_FILE):
                await control.call(asyncio.sleep(0))
        finally:
            control.close()

    asyncio.run(scenario())


def test_the_wall_clock_limit_stops_a_run_even_while_it_is_idle(tmp_path):
    async def scenario():
        control = Control(tmp_path)
        control.start()
        try:
            control.set_deadline(0.1)
            watchdog = asyncio.create_task(control.watchdog(0.05))
            await asyncio.sleep(0.4)
            watchdog.cancel()
            assert control.stopped and control.reason == "wall clock limit"
        finally:
            control.close()

    asyncio.run(scenario())


def test_the_wall_clock_limit_is_also_checked_by_hand(tmp_path):
    async def scenario():
        control = Control(tmp_path)
        control.start()
        try:
            control.set_deadline(0.05)
            await asyncio.sleep(0.1)
            with pytest.raises(Stopped, match="wall clock"):
                control.check()
        finally:
            control.close()

    asyncio.run(scenario())


def test_sigint_stops_the_run_instead_of_killing_the_process(tmp_path):
    async def scenario():
        control = Control(tmp_path)
        control.start()
        try:
            if not control.handles_signals:
                pytest.skip("signal handlers are not available on this loop")
            import os
            import signal

            os.kill(os.getpid(), signal.SIGINT)
            await asyncio.sleep(0.1)
            assert control.reason == "signal SIGINT"
        finally:
            control.close()

    asyncio.run(scenario())
