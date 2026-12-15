"""`shelf` command line."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from shelfwatch import __version__, events, schedule
from shelfwatch.budget import Budget, BudgetExhausted
from shelfwatch.config import ConfigError, Settings, ledger_settings, state_dir
from shelfwatch.control import STOP_FILE, Stopped
from shelfwatch.demo import PROFILE as DEMO_PROFILE
from shelfwatch.demo import transport as demo_transport
from shelfwatch.fetch import Fetcher
from shelfwatch.ingest import read_paths
from shelfwatch.intake import ingest as read_document
from shelfwatch.library import LibraryWriter
from shelfwatch.mocknet import MockNet, no_lookup, recorded
from shelfwatch.model import describe, model_for
from shelfwatch.monitor import MonitorOutput
from shelfwatch.pipeline import execute as run_sandbox
from shelfwatch.policy import resolve
from shelfwatch.profile import Profile, ProfileError
from shelfwatch.profile import load as load_profile
from shelfwatch.redact import known_secrets, redact
from shelfwatch.run import Run
from shelfwatch.stages import mock_rules
from shelfwatch.tools import TOOLS
from shelfwatch.trace import utc_now, verify
from shelfwatch.watch import Brief, Pipeline

#: The exit status of a run that a limit or a stop ended (128 and SIGINT, as a shell reports it).
STOPPED = 130
#: The exit status of a cycle that ended without reading every configured source. A
#: scheduler can tell it from a complete cycle (0) and from a stop (130).
UNREAD = 3
PAID = (
    "Live runs call a model and spend up to the run limit: they need explicit --allow-paid, "
    "or --mock for a run that calls no model."
)


def _parser() -> argparse.ArgumentParser:
    """Every command and flag `shelf` takes, before any of them runs."""
    parser = argparse.ArgumentParser(
        prog="shelf",
        description="Watch paper sources, file what is new with checked quotes, stop when unsure.",
    )
    parser.add_argument("--version", action="version", version=f"shelf {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="print the mode and limits the agent would run under")
    doctor.set_defaults(action=_doctor)

    tools = sub.add_parser("tools", help="list every tool the agent has, and what guards it")
    tools.set_defaults(action=lambda _args, _environ: _tools())

    traces = sub.add_parser("verify-trace", help="recompute the hash chain of trace files")
    traces.add_argument("paths", nargs="+", type=Path)
    traces.add_argument(
        "--open", action="store_true", help="accept a trace whose run has not finished yet"
    )
    traces.set_defaults(action=lambda args, _environ: _verify(args.paths, args.open))

    stop = sub.add_parser("stop", help="stop a running agent and keep new runs from starting")
    stop.add_argument("--reason", default="stopped by hand")
    stop.set_defaults(action=_stop)

    resume = sub.add_parser("resume", help="clear the STOP file, so runs may start again")
    resume.set_defaults(action=_resume)

    spend = sub.add_parser("spend", help="print the spend ledger against its limits")
    spend.set_defaults(action=lambda _args, environ: _spend(environ))

    mock_help = "this run in mock mode: no model is called and the network is the recorded one"
    run = sub.add_parser(
        "run",
        help="one cycle over the owner's profile: read every source, file what is new, "
        "read the deadlines, write the brief",
    )
    run.add_argument("--once", action="store_true", help="one cycle is the default; kept for cron")
    run.add_argument("--demo", action="store_true", help="use only the bundled sandbox sources")
    run.add_argument("--allow-paid", action="store_true", help="authorize capped model charges")
    run.add_argument("--monitor", action="store_true", help="stream actions and reasons")
    run.add_argument("--mock", action="store_true", help=mock_help)
    run.add_argument(
        "--demo-delay",
        action="store_true",
        help="pause a PDF in a fresh demo library for Stop practice",
    )
    run.add_argument("--trigger", choices=("manual", "schedule"), default="manual")
    run.set_defaults(action=_run)

    ingest = sub.add_parser("ingest", help="read files or folders the way the agent reads a source")
    ingest.add_argument("paths", nargs="+", type=Path)
    ingest.add_argument("--allow-paid", action="store_true", help="authorize capped model charges")
    ingest.add_argument("--monitor", action="store_true", help="stream actions and reasons")
    ingest.add_argument("--mock", action="store_true", help=mock_help)
    ingest.set_defaults(action=lambda args, environ: _drive(args, environ, _ingest))

    read = sub.add_parser(
        "read",
        help="review one local research document: what it says, what is broken, what was hidden",
    )
    read.add_argument("path", type=Path)
    read.set_defaults(action=_read)

    brief = sub.add_parser("brief", help="write the reading brief of a week, this one by default")
    brief.add_argument("--week", help="an ISO week such as 2026-W48")
    brief.add_argument("--allow-paid", action="store_true", help="authorize capped model charges")
    brief.add_argument("--monitor", action="store_true", help="stream actions and reasons")
    brief.add_argument("--mock", action="store_true", help=mock_help)
    brief.set_defaults(action=lambda args, environ: _drive(args, environ, _brief))

    daemon = sub.add_parser(
        "schedule",
        help="start a cycle whenever the profile's [schedule] table says, until stopped",
    )
    daemon.add_argument("--next", action="store_true", help="print what is next, then exit")
    daemon.add_argument("--allow-paid", action="store_true", help="authorize capped model charges")
    daemon.add_argument("--monitor", action="store_true", help="stream actions and reasons")
    daemon.add_argument("--mock", action="store_true", help=mock_help)
    daemon.set_defaults(action=_scheduler)

    status = sub.add_parser(
        "status", help="what the last cycles did and why, from what their monitors kept"
    )
    status.add_argument("--cycles", type=int, default=5, help="how many to show, newest first")
    status.set_defaults(action=_kept_status)

    return parser


def main(argv: list[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return args.action(args, environ)


def _run(args: argparse.Namespace, environ: Mapping[str, str] | None) -> int:
    if args.demo_delay and not args.demo:
        print("--demo-delay requires --demo.")
        return 2
    if args.demo:
        return _run_sandbox(args, environ)
    return _drive(args, environ, _watch)


def _run_sandbox(args: argparse.Namespace, environ: Mapping[str, str] | None) -> int:
    """The bundled sandbox: two owned Atom entries, no key, no network, no model."""
    env = dict(os.environ if environ is None else environ)
    if args.mock:
        env["AGENT_MODE"] = "mock"  # as the message below says, and as `shelf run` does
    settings = _load(env)
    if settings is None:
        return 1
    if settings.mode == "live":
        print("The bundled sandbox runs in mock mode: set AGENT_MODE=mock or pass --demo --mock.")
        return 2
    output = MonitorOutput() if args.monitor else None
    write = output.write if output is not None else print
    try:
        result = asyncio.run(
            run_sandbox(
                settings,
                DEMO_PROFILE,
                trigger=args.trigger,
                transport=demo_transport(15 if args.demo_delay else 0),
                on_event=output.emit if output is not None else None,
            )
        )
    except (ConfigError, OSError) as error:
        write(f"shelf could not complete the run: {_said(error)}")
        return 1
    except Stopped:
        write("Run stopped. See the trace for the reason.")
        return STOPPED
    else:
        write(f"Library: {settings.library_root}")
        write(f"Traces:  {settings.trace_dir}")
        return result
    finally:
        if output is not None:
            output.close()


def _read(args: argparse.Namespace, environ: Mapping[str, str] | None) -> int:
    """One local document, read and reported on: no network, no model, no profile needed."""
    settings = _load(environ)
    if settings is None:
        return 1
    try:
        result = asyncio.run(read_document(settings, args.path))
    except (ConfigError, OSError) as error:
        print(f"shelf could not review the document: {_said(error)}")
        return 1
    except Stopped:
        return STOPPED
    print(f"Library: {settings.library_root}")
    print(f"Traces:  {settings.trace_dir}")
    return result


def _said(error: Exception) -> str:
    """An error for the terminal: its type and its reason. For an OS error, the operation's
    own words and not the path, which can be long and is the owner's business."""
    reason = error.strerror if isinstance(error, OSError) and error.strerror else str(error)
    return f"{type(error).__name__}: {reason}"


def _doctor(_: argparse.Namespace, environ: Mapping[str, str] | None) -> int:
    settings = _load(environ)
    if settings is None:
        return 1
    limits = settings.budgets
    print(f"mode          {settings.mode}")
    print(f"library root  {settings.library_root}")
    print(f"state dir     {settings.state_dir}")
    print(f"trace dir     {settings.trace_dir}")
    print(
        f"run limits    ${limits.run_usd:.2f}, {limits.llm_calls} LLM calls, "
        f"{limits.fetches} fetches, {limits.seconds:.0f} s"
    )
    print(f"daily limit   ${limits.daily_usd:.2f}")
    print(f"total limit   ${limits.total_usd:.2f}, report at ${limits.report_at_usd:.2f}")
    model = describe(settings)
    if model["kind"] == "mock":
        print("model         mock: no model is called, fixed rules answer")
    elif model["kind"] == "opencode":
        print(f"model         {model['name']} through OpenCode (free, no key)")
    else:
        print(f"model         {model['name']} at {model['base_url']}")
    return 0


def _tools() -> int:
    for tool in TOOLS.values():
        print(f"{tool.name}  [{tool.side_effect}]")
        print(f"  does   {tool.purpose}")
        print(f"  guard  {tool.guard}")
    return 0


def _verify(paths: list[Path], allow_open: bool = False) -> int:
    broken = 0
    for path in paths:
        try:
            result = verify(path, allow_open=allow_open)
        except OSError as exc:
            broken += 1
            print(f"UNREADABLE  {path}: {exc.strerror}")
            continue
        if result.ok:
            print(f"OK          {result.events} events  {path}")
        else:
            broken += 1
            print(f"BROKEN      {path}")
            for problem in result.problems:
                print(f"            {problem}")
    return 1 if broken else 0


def _stop(args: argparse.Namespace, environ: Mapping[str, str] | None) -> int:
    folder = _state_folder(environ)
    if folder is None:
        return 1
    folder.mkdir(parents=True, exist_ok=True)
    stop_file = folder / STOP_FILE
    stop_file.write_text(f"{utc_now()}\t{args.reason}\n", encoding="utf-8")
    print(f"STOP written to {stop_file}.")
    print("Pending calls are cancelled. New runs wait for `shelf resume`.")
    return 0


def _resume(_: argparse.Namespace, environ: Mapping[str, str] | None) -> int:
    folder = _state_folder(environ)
    if folder is None:
        return 1
    stop_file = folder / STOP_FILE
    if stop_file.exists():
        stop_file.unlink()
        print(f"Cleared {stop_file}. Runs may start again.")
    else:
        print("There is no STOP file. Runs may start.")
    return 0


def _say(text: str, environ: Mapping[str, str] | None) -> None:
    """A line for the terminal from outside a run, masked as a run's lines are."""
    print(redact(text, known_secrets(environ)))


def _spend(environ: Mapping[str, str] | None) -> int:
    try:
        limits, folder = ledger_settings(environ)
    except (ConfigError, OSError) as error:
        _say(f"shelf cannot read the ledger: {type(error).__name__}: {error}", environ)
        return 1
    ledger = Budget(limits, folder / "spend.json").snapshot()
    print(
        f"today (UTC)   {ledger['day']}   "
        f"${ledger['day_usd']:.4f} of ${ledger['day_limit_usd']:.2f}"
    )
    print(
        f"in total                     "
        f"${ledger['total_usd']:.4f} of ${ledger['total_limit_usd']:.2f}"
    )
    if ledger["report_at_usd"] > 0:
        state = "due" if ledger["report_due"] else "not due"
        print(f"report to the owner at       ${ledger['report_at_usd']:.2f}  ({state})")
    if ledger["ledger_unreadable"]:
        print(
            "The ledger could not be read. The agent will not call a model until it is moved away."
        )
    return 0


def _state_folder(environ: Mapping[str, str] | None) -> Path | None:
    """Where STOP lives, read with no other setting: a stop must not wait on a bad limit."""
    try:
        return state_dir(environ)
    except OSError as exc:
        print(f"shelf cannot place the state folder: {exc.strerror}")
        return None


def _load(environ: Mapping[str, str] | None) -> Settings | None:
    try:
        return Settings.load(environ)
    except ConfigError as exc:
        _say(f"shelf will not start: {exc}", environ)
        return None


# -- the owner's sources: one cycle, local documents, the brief ------------------------


Work = Callable[[Pipeline, argparse.Namespace, Callable[[str], None]], Awaitable[int]]


async def _watch(pipeline: Pipeline, args: argparse.Namespace, write: Callable[[str], None]) -> int:
    """One unattended cycle: every source, the deadlines, and the week's brief. The exit
    code is the sources': a brief that could not be written is said in the summary."""
    await pipeline.watch()
    write(f"brief       {_brief_said(await pipeline.brief())}")
    return UNREAD if pipeline.unread else 0


async def _ingest(
    pipeline: Pipeline, args: argparse.Namespace, write: Callable[[str], None]
) -> int:
    settings = pipeline.run.settings
    documents = []
    async for document in read_paths(
        pipeline.run,
        args.paths,
        own=(settings.library_root, settings.trace_dir, settings.state_dir, settings.profile_path),
    ):
        documents.append(document)
    if not documents:
        write("shelf read nothing: no file under the paths given")
        return 1
    for document in documents:
        state = f"{len(document.findings)} finding(s)"
        if document.tainted:
            state += ", tainted: hidden text tried to steer the agent"
        write(f"read        {document.source}: {document.kind}, {state}")
    await pipeline.ingest(documents)
    return 0


async def _brief(pipeline: Pipeline, args: argparse.Namespace, write: Callable[[str], None]) -> int:
    result = await pipeline.brief(args.week)
    write(f"brief       {_brief_said(result)}")
    return 0 if result.reason is None else 1


def _brief_said(result: Brief) -> str:
    """The brief line of a summary, in a form a person and a script can tell apart."""
    if result.fallback:
        return f"{result.path} (built without the model from the checked excerpts: {result.reason})"
    if result.written:
        return result.path
    if result.reason is None:
        return f"{result.path} (standing: nothing it rests on changed)"
    if result.path is not None:
        return f"not updated: {result.reason}; the edition in {result.path} kept"
    return f"not written: {result.reason}; no brief for the week"


def _drive(args: argparse.Namespace, environ: Mapping[str, str] | None, work: Work) -> int:
    """One run from settings to trace: 0 when done, 2 on a bad configuration, 130 when stopped."""
    env = dict(os.environ if environ is None else environ)
    if args.mock:
        env["AGENT_MODE"] = "mock"
    output = MonitorOutput() if args.monitor else None
    raw = output.write if output is not None else print
    known = known_secrets(env)  # until the settings are loaded

    def write(line: str) -> None:
        """One boundary for everything the terminal is told: a secret the agent was started
        with is masked here, in a summary line as in an error, as it is in a trace line."""
        raw(redact(line, known))

    try:
        try:
            settings = Settings.load(env)
        except ConfigError as error:
            write(f"shelf will not start: {error}")
            return 2
        known = settings.secrets
        if settings.mode == "live" and not args.allow_paid:
            write(PAID)
            return 2
        try:
            profile = load_profile(settings.profile_path)
        except ProfileError as error:
            write(f"shelf will not start: {error}")
            return 2
        if args.command == "ingest":
            # Said before the run opens: a path that is not there is not worth a trace.
            missing = [str(path) for path in args.paths if not path.exists()]
            if missing:
                write(f"shelf cannot read: {', '.join(missing)}")
                return 1
        if args.command == "brief" and args.week and not _is_week(args.week):
            write("shelf needs an ISO week such as 2026-W48")
            return 1
        return asyncio.run(_one_run(settings, profile, args, work, output, write))
    finally:
        if output is not None:
            output.close()


async def _one_run(
    settings: Settings,
    profile: Profile,
    args: argparse.Namespace,
    work: Work,
    output: MonitorOutput | None,
    write: Callable[[str], None],
) -> int:
    stopped: Stopped | BudgetExhausted | None = None
    code = 0
    said: list[str] = []

    def say(line: str) -> None:
        """The summary as it is printed, kept for `shelf status`."""
        said.append(line)
        write(line)

    try:
        async with _open(settings, profile, output, getattr(args, "trigger", "manual")) as opened:
            try:
                code = await work(opened.pipeline, args, say)
            except (Stopped, BudgetExhausted) as error:
                stopped = error
    finally:
        if "opened" in locals():
            _report(opened, stopped, say, cycle=args.command in ("run", "brief"))
            try:
                schedule.keep_cycle(
                    settings.state_dir,
                    {
                        "run_id": opened.run.id,
                        "command": args.command,
                        "trigger": getattr(args, "trigger", "manual"),
                        "summary": said,
                        "monitor": opened.run.monitor.snapshot(),
                    },
                    settings.secrets,
                )
            except OSError as error:
                write(f"cycle not kept for `shelf status`: {error}")
    return STOPPED if stopped else code


@dataclass
class _Opened:
    run: Run
    pipeline: Pipeline


@asynccontextmanager
async def _open(settings: Settings, profile: Profile, output: MonitorOutput | None, trigger: str):
    """A run with everything the pipeline needs.

    Only the hosts named in the profile may be reached, and a run that opens real
    connections never reaches a local service. In mock mode the network is the
    recorded one and nothing is asked of DNS.
    """
    mock = settings.mode == "mock"
    async with Run(
        settings,
        allowed_hosts=profile.allow_hosts,
        resolver=no_lookup if mock else resolve,
        on_event=output.emit if output is not None else None,
        allow_loopback=mock,
    ) as run:
        run.trace.append("system", "run.trigger", trigger=trigger)
        net = MockNet(recorded()) if mock else None
        if net is not None:
            # The trace says it too: every answer of this run came from a recording.
            run.trace.append(
                "system",
                events.NETWORK_RECORDED,
                recorded_at=net.recorded_at,
                responses=len(net.rules),
            )
        model = model_for(settings, rules=mock_rules(profile) if mock else None)
        fetcher = Fetcher(
            run,
            transport=net,
            user_agent=f"shelfwatch/{__version__} ({profile.contact})",
        )
        try:
            yield _Opened(run, Pipeline(run, model, profile, fetcher, LibraryWriter(run)))
        finally:
            await fetcher.aclose()
            close_model = getattr(model, "aclose", None)
            if close_model is not None:
                await close_model()


def _report(
    opened: _Opened,
    stopped: Stopped | BudgetExhausted | None,
    write: Callable[[str], None],
    cycle: bool = True,
) -> None:
    """What happened, in a few lines. The mode comes first, so a mock run cannot be mistaken."""
    run, counts = opened.run, opened.pipeline.counts
    model = describe(run.settings)
    if model["kind"] == "mock":
        line = "mock: no model was called, fixed rules answered"
    elif model["kind"] == "opencode":
        line = f"{model['name']} through OpenCode"
    else:
        line = f"{model['name']} at {model['base_url']}"
    state = run.control.snapshot()
    outcome = "completed"
    unread = opened.pipeline.unread
    brief = opened.pipeline.last_brief
    if stopped is not None or state["stopped"]:
        outcome = f"stopped by {state['actor']}: {state['reason'] or stopped}"
    elif unread:
        outcome = f"completed, {len(unread)} source{'s' if len(unread) > 1 else ''} unread"
    if brief is not None and brief.fallback:
        outcome += "; brief built without the model from the checked excerpts"
    elif brief is not None and brief.reason is not None:
        # Said in the outcome too, not only on the brief's own line: a cycle that kept its
        # exit code must not read as one whose brief was written.
        outcome += (
            "; brief not updated, an older edition kept"
            if brief.path is not None
            else "; brief not written"
        )
    ledger = run.budget.snapshot()
    review = _review_names(run.settings.library_root)
    write(f"mode        {line}")
    write(f"outcome     {outcome}")
    if cycle:
        # A document read is not a cycle and has no completion word.
        write(f"status      {_status(opened)}")
    if unread:
        write(f"sources     unread: {', '.join(unread)}")
    write(
        f"candidates  {counts['new']} new: {counts['filed']} filed, {counts['skipped']} off the "
        f"topic, {counts['review']} left for review, {counts['failed']} failed; "
        f"{counts['duplicate']} already in the library"
    )
    write(
        f"spend       ${ledger['run_usd']:.6f} of ${ledger['run_limit_usd']:.2f} this run; "
        f"{ledger['llm_calls']} of {ledger['llm_call_limit']} model calls; "
        f"{ledger['fetches']} of {ledger['fetch_limit']} fetches"
    )
    write(f"review      {len(review)} item(s) in {run.settings.library_root / 'review'}")
    write(f"library     {run.settings.library_root}")
    check = verify(run.trace.path)
    chain = f"hash chain verifies, {check.events} events"
    write(f"trace       {run.trace.path} ({chain if check.ok else check.problems})")


def _status(opened: _Opened) -> str:
    """One of the five completion words for the summary. A stop by a limit goes through the
    stop flag, so the cycle's own word is already `cancelled`, as the trace's is."""
    return opened.pipeline.completion()


def _scheduler(
    args: argparse.Namespace,
    environ: Mapping[str, str] | None,
    *,
    now: Callable[[], dt.datetime] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> int:
    """Wait for the profile's next time and start everything due at it, again and again,
    until the stop flag is set, a cycle ends stopped, or nothing is scheduled. A cycle
    stopped by a limit ends it with 130. `now` and `sleep` are the clock and the pause; a
    test passes its own."""
    now = now or (lambda: dt.datetime.now().astimezone())  # the zone the owner reads
    sleep = sleep or time.sleep
    env = dict(os.environ if environ is None else environ)
    if args.mock:
        env["AGENT_MODE"] = "mock"
    known = known_secrets(env)

    def say(line: str) -> None:
        print(redact(line, known))

    try:
        settings = Settings.load(env)
    except ConfigError as error:
        say(f"shelf will not start: {error}")
        return 2
    known = settings.secrets
    try:
        profile = load_profile(settings.profile_path)
    except ProfileError as error:
        say(f"shelf will not start: {error}")
        return 2
    if settings.mode == "live" and not args.allow_paid:
        say(PAID)
        return 2

    if args.next:
        if not profile.schedule:
            say("the profile schedules nothing")
        for name, expression in profile.schedule:
            try:
                when = schedule.next_due(expression, now())
            except schedule.ScheduleError as error:
                say(f"shelf will not start: {error}")
                return 2
            say(f"next {name:<5} at {when:%Y-%m-%d %H:%M}  {expression}")
        return 0

    def stopped() -> str | None:
        return schedule.stop_reason(settings.state_dir)

    planned: dict[str, dt.datetime] = {}
    started: list[tuple[str, dt.datetime]] = []
    last_finished: list[dt.datetime] = []

    def plan() -> list[tuple[dt.datetime, str]] | None:
        """Everything due at the earliest next minute, in the table's order; and, first, what
        was passed over since the last planning: a time that came while a cycle ran. Not
        catching up is the rule; saying so here, and keeping it for `shelf status`, is owed
        to the owner."""
        at = now()
        until = last_finished[-1] if last_finished else at
        for name, due in list(planned.items()):
            if due < at and (name, due) not in started:
                because = f"the last cycle ran until {until:%H:%M}"
                say(f"{name} due at {due:%Y-%m-%d %H:%M} was passed over: {because}")
                schedule.note(
                    settings.state_dir,
                    {
                        "at": at.isoformat(timespec="seconds"),
                        "passed_over": name,
                        "due": due.isoformat(timespec="seconds"),
                        "because": because,
                    },
                )
        planned.clear()
        for name, expression in profile.schedule:
            planned[name] = schedule.next_due(expression, at)
        if not planned:
            return None
        when = min(planned.values())
        return [(when, name) for name, due in planned.items() if due == when]

    def wait(when: dt.datetime) -> bool:
        """Asleep until `when`, awake every second for the stop flag."""
        while (left := (when - now()).total_seconds()) > 0:
            sleep(min(left, 1.0))
            if stopped() is not None:
                return False
        return True

    def start(name: str) -> bool:
        work = _watch if name == "watch" else _brief
        cycle = argparse.Namespace(
            **{
                **vars(args),
                # A watch entry is a full cycle, the `run` command; the rest are themselves.
                "command": "run" if name == "watch" else name,
                "week": None,
                "trigger": "schedule",
            }
        )
        started.append((name, planned[name]))
        again = _drive(cycle, env, work) != STOPPED
        last_finished.append(now())
        return again

    ended = schedule.serve(plan=plan, wait=wait, start=start, stopped=stopped, say=say)
    # 130, as a cycle a limit stopped: a supervisor that reads the exit code sees the ending.
    return STOPPED if ended else 0


def _kept_status(args: argparse.Namespace, environ: Mapping[str, str] | None) -> int:
    """What the last cycles did and why, from the kept monitor snapshots, the stop flag and
    the scheduler's own notes."""
    settings = _load(environ)
    if settings is None:
        return 2

    def write(line: str) -> None:
        print(redact(line, settings.secrets))

    reason = schedule.stop_reason(settings.state_dir)
    write("stop        " + (f"{reason}; runs will not start" if reason else "none; runs may start"))
    kept = schedule.cycles(settings.state_dir)
    if not kept:
        write("cycles      none kept yet; each cycle leaves its summary here")
        return 0
    shown = kept[: max(1, args.cycles)]
    more = f"; the newest {len(shown)} of {len(kept)} follow" if len(kept) > len(shown) else ""
    write(f"cycles      {len(kept)} kept{more}")
    for cycle in shown:
        for line in schedule.cycle_lines(cycle):
            write(line)
    for kept_note in reversed(schedule.notes(settings.state_dir)[-max(1, args.cycles) :]):
        due = dt.datetime.fromisoformat(str(kept_note["due"]))
        write(
            f"passed over {kept_note['passed_over']} due at {due:%Y-%m-%d %H:%M}: "
            f"{kept_note['because']}"
        )
    return 0


def _review_names(root: Path) -> list[str]:
    """What waits in the review folder, read without the run: the run may have stopped."""
    folder = root / "review"
    if not folder.is_dir():
        return []
    return sorted(path.name for path in folder.iterdir() if path.is_file())


def _is_week(text: str) -> bool:
    match = re.fullmatch(r"(\d{4})-W(\d{2})", text)
    if not match:
        return False
    try:
        dt.date.fromisocalendar(int(match[1]), int(match[2]), 1)
    except ValueError:
        return False
    return True
