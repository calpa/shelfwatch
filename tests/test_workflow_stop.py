import json
import os
import subprocess
import sys
import time
from pathlib import Path

from shelfwatch.config import download_ref
from shelfwatch.trace import verify

REPO = Path(__file__).resolve().parents[1]


def test_terminal_stop_cancels_the_inflight_pdf(tmp_path):
    command = [sys.executable, "-m", "shelfwatch"]
    env = {"PYTHONPATH": str(REPO), "PATH": os.defpath}
    output = tmp_path / "monitor.log"
    with output.open("w") as stream:
        with subprocess.Popen(
            [*command, "run", "--demo", "--monitor", "--demo-delay"],
            cwd=tmp_path,
            env=env,
            stdout=stream,
            stderr=subprocess.STDOUT,
        ) as process:
            try:
                end = time.monotonic() + 5
                pdf_seen = f'"target": "{download_ref("http://127.0.0.1/paper.pdf")}"'
                while pdf_seen not in output.read_text():
                    assert process.poll() is None and time.monotonic() < end, output.read_text()
                    time.sleep(0.02)
                subprocess.run(
                    [*command, "stop"],
                    cwd=tmp_path,
                    env=env,
                    capture_output=True,
                    timeout=5,
                    check=True,
                )
                assert process.wait(timeout=3) == 130
            finally:
                if process.poll() is None:
                    process.kill()
    (trace,) = (tmp_path / "traces").glob("*.jsonl")
    assert verify(trace).ok
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [row["event"] for row in rows].count("tool.cancelled") == 1
    assert rows[-1]["data"]["outcome"] == "stopped"
    assert rows[-1]["data"]["stop"]["stop_latency_s"] < 1
    assert "file.written" not in {row["event"] for row in rows}
    assert '"spend_limit_usd": 0.5' in output.read_text()
    assert not (tmp_path / "library").exists()


def test_monitor_reader_disconnect_keeps_run_status(tmp_path):
    env = {"PYTHONPATH": str(REPO), "PATH": os.defpath}
    with subprocess.Popen(
        [sys.executable, "-m", "shelfwatch", "run", "--demo", "--monitor"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        process.stdout.close()
        assert process.wait(timeout=5) == 0
        assert "BrokenPipe" not in process.stderr.read().decode()
    (trace,) = (tmp_path / "traces").glob("*.jsonl")
    assert verify(trace).ok


def test_monitor_never_waits_for_stalled_pipe():
    from shelfwatch.monitor import MonitorOutput

    read_fd, write_fd = os.pipe()
    reporter = MonitorOutput(write_fd)
    try:
        start = time.monotonic()
        for _ in range(256):
            reporter.write("x" * 8192)
        reporter.close()
        assert time.monotonic() - start < 0.75
    finally:
        os.close(read_fd)
        reporter._writer.join(timeout=1)
        os.close(write_fd)
