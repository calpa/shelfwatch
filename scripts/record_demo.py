"""Render a short video from the real sandbox CLI and cancellation output."""

from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FONT = Path("/System/Library/Fonts/Monaco.ttf")
COMMAND = ["run", "--once", "--demo", "--monitor"]


def run(command: list[str], folder: Path, env: dict[str, str]) -> str:
    return subprocess.check_output(command, cwd=folder, env=env, text=True, timeout=30)


def capture(python: str, root: Path) -> tuple[list[tuple[str, str, float]], bytes, bytes]:
    normal, stop = root / "unattended", root / "cancellation"
    normal.mkdir()
    stop.mkdir()
    env = {"PATH": os.defpath, "PYTHONPATH": str(ROOT), "AGENT_MODE": "mock"}
    shelf = [python, "-m", "shelfwatch"]
    log = run([*shelf, *COMMAND], normal, env).splitlines()
    (trace,) = (normal / "traces").glob("*.jsonl")
    audit = run([*shelf, "verify-trace", str(trace)], normal, env)
    (note,) = (normal / "library" / "notes").glob("*.md")
    (brief,) = (normal / "library" / "briefs").glob("*.md")
    notes = [line for line in note.read_text().splitlines() if line.startswith((">", "# "))]
    stop_log = []
    with subprocess.Popen(
        [*shelf, *COMMAND, "--demo-delay"],
        cwd=stop,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as process:
        try:
            fetches = 0
            for line in process.stdout:
                stop_log.append(line.strip())
                if '"tool": "fetch.get"' in line:
                    fetches += 1
                    if fetches == 2:  # the feed first, then the PDF the stop lands on
                        stop_log.append("$ shelf stop")
                        stop_log.extend(run([*shelf, "stop"], stop, env).splitlines())
            if process.wait(timeout=5) != 130:
                raise RuntimeError("stop demonstration did not cancel")
        finally:
            if process.poll() is None:
                process.kill()
    (stopped_trace,) = (stop / "traces").glob("*.jsonl")
    stop_audit = run([*shelf, "verify-trace", str(stopped_trace)], stop, env)
    if (stop / "library").exists():
        raise RuntimeError("cancellation run had unexpected library output")

    def lines(sequence: list[str]) -> str:
        # Hide harness-specific path prefixes and group applications' actual output.
        return "\n".join(
            line.replace(str(root.resolve()), "[sandbox]").replace(str(root), "[sandbox]")
            for line in sequence
        )

    slides = [
        ("01 / Trigger", lines(["$ shelf " + " ".join(COMMAND), *log[:5]]), 8),
        ("02 / Decide and fetch", lines(log[5:9]), 8),
        ("03 / File the paper and finish", lines(log[9:18]), 12),
        (
            "04 / Read the outputs",
            lines([*notes, "", f"Reading brief: {brief.name}", audit.strip()]),
            9,
        ),
        (
            "05 / Cancel a pending download",
            lines([*stop_log[-7:], stop_audit.strip(), "Library writes in stop run: 0"]),
            11,
        ),
    ]
    return slides, trace.read_bytes(), stopped_trace.read_bytes()


def frame(path: Path, heading: str, payload: str, font: str) -> None:
    # Pillow draws the slides and nothing else: the checks before the recording, and the
    # agent itself, do not need it.
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as error:
        raise SystemExit(
            "Pillow is needed to render the demo video: pip install Pillow. "
            "It is not a dependency of the agent."
        ) from error
    image = Image.new("RGB", (1600, 900), "#10151d")
    draw = ImageDraw.Draw(image)
    draw.rectangle((68, 195, 1532, 800), fill="#18222d", outline="#33485b", width=2)
    draw.text(
        (70, 46),
        "SHELFWATCH   /   AGENTWARE 2026",
        fill="#80ded6",
        font=ImageFont.truetype(font, 24),
    )
    draw.text((70, 102), heading, fill="#eff6fd", font=ImageFont.truetype(font, 44))
    mono = ImageFont.truetype(font, 22)
    wrapped = []
    for line in payload.split("\n"):
        wrapped.extend(textwrap.wrap(line, 101, subsequent_indent="    ") or [""])
    draw.multiline_text((94, 226), "\n".join(wrapped), fill="#e1eef9", font=mono, spacing=6)
    draw.text(
        (70, 830),
        "Research & Study   |   Actual sandbox run   |   Playback paced for readability",
        fill="#94abc1",
        font=ImageFont.truetype(font, 21),
    )
    image.save(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--trace", type=Path)
    parser.add_argument("--stop-trace", type=Path)
    parser.add_argument("--python", default=".venv/bin/python")
    parser.add_argument("--font", type=Path, default=FONT)
    args = parser.parse_args()
    output = args.output.resolve()
    exports = [path.resolve() for path in (args.trace, args.stop_trace) if path is not None]
    if len(set(exports + [output])) != len(exports) + 1 or any(path.exists() for path in exports):
        parser.error("trace output paths must be distinct new files")
    # Every destination is checked before anything is written, so a failure leaves no
    # video or trace behind to block a second try with the same names.
    for path in [output, *exports]:
        if not path.parent.is_dir():
            parser.error(f"the folder of {path} does not exist: create it first")
    # Preserve the venv entry path even when its executable is a symlink.
    python = str(Path(args.python).absolute())
    with tempfile.TemporaryDirectory(prefix="shelfwatch-recording-") as folder:
        root = Path(folder)
        slides, trace, stopped = capture(python, root)
        playlist = []
        for index, (heading, payload, seconds) in enumerate(slides):
            name = f"frame-{index}.png"
            frame(root / name, heading, payload, str(args.font))
            playlist.extend((f"file {name}", f"duration {seconds}"))
        playlist.append(f"file frame-{len(slides) - 1}.png")
        path = root / "frames.txt"
        path.write_text("\n".join(playlist) + "\n")
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-n",
                "-f",
                "concat",
                "-i",
                str(path),
                "-r",
                "24",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(output),
            ],
            check=True,
        )
    if args.trace:
        with args.trace.open("xb") as stream:
            stream.write(trace)
    if args.stop_trace:
        with args.stop_trace.open("xb") as stream:
            stream.write(stopped)
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
