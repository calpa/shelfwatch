"""Hard limits, enforced in code.

A tool asks the budget before it acts. When a limit is reached the budget refuses
and the run stops: it is not a warning. Spend is kept per run, per day and in
total in a small ledger file, so each run starts from what was already spent.
Runs that share a state folder take turns on that ledger through a lock file,
and each one re-reads it before it decides. A reservation is written down too,
so two runs cannot both pass a shared cap before either has paid. A ledger
that cannot be read stops the agent: spend nobody can count is not allowed.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from shelfwatch.config import Budgets

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock; runs there must not overlap
    fcntl = None  # type: ignore[assignment]

USD_EPSILON = 1e-9
FILE_MODE = 0o644
#: A reservation older than this was never settled: the run that made it may have died with
#: the call out. It is charged in full when the ledger is next read, and not simply dropped.
RESERVATION_TTL_S = 900.0
#: How long a settled hold is remembered, so that a settlement sent again adds nothing: a
#: day, since no call can be out that long. Nothing prunes them sooner: a record taken away
#: early turned a settlement sent again into a second payment.
SETTLED_TTL_S = 86400.0


class Reservation(NamedTuple):
    """A hold on the ledger: its id, and what it holds. The id is what settles it. An amount
    is not: two runs can hold the same one, and one of them settling must not free the other."""

    id: str
    usd: float


class BudgetExhausted(Exception):
    """A limit is reached. `rule` names it."""

    def __init__(self, rule: str, detail: str) -> None:
        super().__init__(f"{rule}: {detail}")
        self.rule = rule
        self.detail = detail


def estimate_tokens(text: str) -> int:
    """A deliberate over-estimate, one token per three bytes, so a reserve is never too low."""
    return max(1, (len(text.encode("utf-8")) + 2) // 3)


def to_usd(tokens: float, price_per_mtok: float) -> float:
    return tokens * price_per_mtok / 1_000_000


class UnknownHold(Exception):
    """A settlement arrived for a hold the ledger knows nothing about: it is not out, and
    it was never charged. Nothing moves for it."""


class Budget:
    """One run's counters, on top of the day and total spend in the ledger."""

    def __init__(
        self,
        limits: Budgets,
        ledger_path: Path | None = None,
        *,
        today: Callable[[], str] | None = None,
        on_report_due: Callable[[float], None] | None = None,
    ) -> None:
        self.limits = limits
        self._path = ledger_path
        self._lock_path = (
            ledger_path.with_name(f"{ledger_path.stem}.lock") if ledger_path is not None else None
        )
        self._today = today or (lambda: dt.datetime.now(dt.UTC).date().isoformat())
        self._on_report_due = on_report_due
        self.run_usd = 0.0
        self.llm_calls = 0
        self.fetches = 0
        self.bytes_fetched = 0
        self.day = self._today()
        self.days: dict[str, float] = {}
        self.total_usd = 0.0
        self.report_due = False
        self.ledger_unreadable = False
        self.reserved: dict[str, dict[str, Any]] = {}
        #: Holds already settled, by id, kept for a day, far longer than any call can be
        #: out, and nothing prunes them sooner. A settlement sent again for one adds nothing.
        self.settled: dict[str, dict[str, Any]] = {}
        #: Holds that ran out of time and were charged in full when the ledger was read, by
        #: id, kept as long. Their one late settlement is charged at what the provider
        #: counted, as it always was; it is not taken for a payment never made.
        self.expired: dict[str, dict[str, Any]] = {}
        #: Set when reading the ledger charged a hold that ran out of time across the report
        #: line. The report goes out once a run has started, and not before it.
        self._expired_crossed = False
        with self._locked():
            self._reload()

    @property
    def day_usd(self) -> float:
        return self.days.get(self.day, 0.0)

    @property
    def reserved_usd(self) -> float:
        """What runs have asked for and not paid yet."""
        return sum(float(entry["usd"]) for entry in self.reserved.values())

    def reserve_llm(
        self, tokens_in: int, tokens_out: int, price_in: float, price_out: float
    ) -> Reservation:
        """Reserve the most one call can cost, against the day it is made. Returns the hold,
        to settle it by; raises at a limit."""
        with self._locked():
            self._reload()
            self._publish_expired_report()
            self.day = self._today()
            if self.ledger_unreadable:
                raise BudgetExhausted(
                    "ledger", "the spend ledger could not be read; move it away by hand"
                )
            if self.llm_calls >= self.limits.llm_calls:
                raise BudgetExhausted(
                    "llm_calls", f"{self.llm_calls} of {self.limits.llm_calls} used"
                )
            estimate = to_usd(tokens_in, price_in) + to_usd(tokens_out, price_out)
            self._reserve(estimate)
            reservation = Reservation(uuid.uuid4().hex, estimate)
            self.reserved[reservation.id] = {
                "usd": estimate,
                "until": time.time() + RESERVATION_TTL_S,
                "day": self.day,  # the day a hold that runs out of time is charged to
            }
            self._save()
        return reservation

    def commit_llm(
        self,
        reservation: Reservation,
        tokens_in: int,
        tokens_out: int,
        price_in: float,
        price_out: float,
    ) -> float:
        """Settle the call under its own hold and charge what the call really used.

        Only the hold with this id is let go, whatever another run holds. A settlement sent
        again for a hold already settled adds nothing, to the ledger or to this run's
        count. A hold that ran out of time while the call was still out has been charged in
        full already, and this, its one late settlement, is charged all the same at what
        the provider counted: spend nobody can count is not allowed, and a count that comes
        twice is the safer wrong.

        Raises `BudgetExhausted` with the rule `ledger` when the ledger cannot be read
        at this point. The call is over and was paid for; its cost is counted for this
        run alone, and the run ends here: nothing more is spent on the word of a record
        that is not there.
        """
        spent = to_usd(tokens_in, price_in) + to_usd(tokens_out, price_out)
        with self._locked():
            self._reload()
            if self.ledger_unreadable:
                # Counted for this run alone, as a review asked: the call is over
                # and was paid for, so its cost is this run's whatever the ledger says.
                self.llm_calls += 1
                self.run_usd += spent
                raise BudgetExhausted(
                    "ledger", "the spend ledger could not be read after the call; move it away"
                )
            self._publish_expired_report()
            done = self.settled.get(reservation.id)
            if done is not None:
                return float(done["usd"])  # settled already, by this run or by another
            if reservation.id not in self.reserved and reservation.id not in self.expired:
                # Neither out nor ever charged: the ledger has nothing to do with this
                # settlement, and nothing moves for it.
                raise UnknownHold(reservation.id)
            # Counted before anything is written, for the same reason as above.
            self.llm_calls += 1
            self.run_usd += spent
            self.day = self._today()  # a call that crossed midnight is paid the day it ended
            self._release(reservation)
            crossed = self._apply_debit(spent)
            self.settled[reservation.id] = {"usd": spent, "at": time.time()}
            self.expired.pop(reservation.id, None)
            self._save()
        self._notify_debit(crossed)
        return spent

    def _apply_debit(self, spent: float) -> bool:
        """Write the spend against today and the total. Says whether the report line was
        crossed. Counting the call and saving are the caller's."""
        self.days[self.day] = self.day_usd + spent
        self.total_usd += spent
        return self._crossed()

    def _crossed(self) -> bool:
        """Whether the total has reached the report line, for the first time."""
        if (
            not self.report_due
            and self.limits.report_at_usd > 0
            and self.total_usd >= self.limits.report_at_usd
        ):
            self.report_due = True
            return True
        return False

    def _notify_debit(self, crossed: bool) -> None:
        if crossed and self._on_report_due is not None:
            self._on_report_due(self.total_usd)

    def _publish_expired_report(self) -> None:
        """A hold charged while the ledger was read may have taken the total across the
        report line. Inside a run the report goes out now, after the run has started;
        before one, `take_expired_report` hands it to the run when it starts."""
        if self._expired_crossed:
            self._expired_crossed = False
            self._notify_debit(True)

    def take_expired_report(self) -> bool:
        """Whether reading the ledger crossed the report line before a run started, once."""
        crossed, self._expired_crossed = self._expired_crossed, False
        return crossed

    def release(self, reservation: Reservation) -> None:
        """Give back a hold: the call that asked for it did not happen. Only that one."""
        with self._locked():
            self._reload()
            self._publish_expired_report()
            self._release(reservation)
            self._save()

    def over_limit(self) -> BudgetExhausted | None:
        """The first limit the spend already paid is over, or None. For after a call that
        cost more than it reserved: the money is spent, and the run must know.

        No hold still out is counted here. A hold is the most a call can cost, and a call
        another run has out is not spent yet: counting it stopped runs whose own spend was
        under the limit. The check before a call counts every hold, as it always did.
        """
        for rule, spent, limit in (
            ("run_usd", self.run_usd, self.limits.run_usd),
            ("daily_usd", self.day_usd, self.limits.daily_usd),
            ("total_usd", self.total_usd, self.limits.total_usd),
        ):
            if spent > limit + USD_EPSILON:
                return BudgetExhausted(rule, f"${spent:.4f} spent, limit ${limit:.2f}")
        return None

    def reserve_fetch(self) -> None:
        if self.fetches >= self.limits.fetches:
            raise BudgetExhausted("fetches", f"{self.fetches} of {self.limits.fetches} used")

    def fetch_started(self) -> None:
        """The first request of a fetch is out. Its unit is spent, whatever comes back."""
        self.fetches += 1

    def fetch_bytes(self, size: int) -> None:
        self.bytes_fetched += size

    def snapshot(self) -> dict[str, Any]:
        limits = self.limits
        return {
            "run_usd": round(self.run_usd, 6),
            "run_limit_usd": limits.run_usd,
            "day": self.day,
            "day_usd": round(self.day_usd, 6),
            "day_limit_usd": limits.daily_usd,
            "total_usd": round(self.total_usd, 6),
            "total_limit_usd": limits.total_usd,
            "reserved_usd": round(self.reserved_usd, 6),
            "report_due": self.report_due,
            "report_at_usd": limits.report_at_usd,
            "llm_calls": self.llm_calls,
            "llm_call_limit": limits.llm_calls,
            "fetches": self.fetches,
            "fetch_limit": limits.fetches,
            "bytes_fetched": self.bytes_fetched,
            "ledger_unreadable": self.ledger_unreadable,
        }

    def _reserve(self, estimate: float) -> None:
        if self.run_usd + estimate > self.limits.run_usd + USD_EPSILON:
            raise BudgetExhausted(
                "run_usd",
                f"${self.run_usd:.4f} spent, ${estimate:.4f} more needed, "
                f"limit ${self.limits.run_usd:.2f}",
            )
        held = self.reserved_usd
        if self.day_usd + held + estimate > self.limits.daily_usd + USD_EPSILON:
            raise BudgetExhausted(
                "daily_usd",
                f"${self.day_usd:.4f} spent today and ${held:.4f} reserved, "
                f"${estimate:.4f} more needed, limit ${self.limits.daily_usd:.2f}",
            )
        if self.total_usd + held + estimate > self.limits.total_usd + USD_EPSILON:
            raise BudgetExhausted(
                "total_usd",
                f"${self.total_usd:.4f} spent in total and ${held:.4f} reserved, "
                f"${estimate:.4f} more needed, limit ${self.limits.total_usd:.2f}",
            )

    def _release(self, reservation: Reservation) -> None:
        self.reserved.pop(reservation.id, None)

    def _reload(self) -> None:
        """Take the ledger as it is on disk now. Without a ledger, memory is the record.

        A hold that ran out of time is charged in full, to the day it was made, here in
        memory: it was never settled, and the call may have been made. Nothing is written
        by a read. The charge goes to the file with the next write, and until then every
        reader computes the same from the file, so a write that fails cannot lose a call
        that was just counted, and a reader that cannot write (`shelf spend`) leaves the
        report to the run that follows. The charge can take the total across the report
        line.
        """
        if self._path is None:
            return
        saved = _read_ledger(self._path)
        self.days = saved["days"]
        self.total_usd = saved["total_usd"]
        self.report_due = saved["report_due"]
        self.ledger_unreadable = saved["unreadable"]
        now = time.time()
        live: dict[str, dict[str, Any]] = {}
        settled: dict[str, dict[str, Any]] = {}
        expired: dict[str, dict[str, Any]] = {}
        ran_out: dict[str, float] = {}
        for key, entry in saved["reserved"].items():
            if float(entry.get("until") or 0) > now:
                live[key] = entry
            else:
                day = str(entry.get("day") or _day_of_hold(entry) or self._today())
                ran_out[day] = ran_out.get(day, 0.0) + float(entry.get("usd") or 0)
                # Charged in full here, and remembered: its one late settlement is then
                # known for what it is, and not taken for a payment never made.
                expired[key] = {"usd": float(entry.get("usd") or 0), "at": now}
        for key, entry in saved["settled"].items():
            if float(entry.get("at") or 0) > now - SETTLED_TTL_S:
                settled[key] = entry
        for key, entry in saved["expired"].items():
            if float(entry.get("at") or 0) > now - SETTLED_TTL_S:
                expired[key] = entry
        self.reserved = live
        self.settled = settled
        self.expired = expired
        for day, usd in ran_out.items():
            self.days[day] = float(self.days.get(day, 0.0)) + usd
            self.total_usd += usd
        if ran_out:
            # The flag is set on every read that crosses the line: a short-circuit here left
            # it false on a second read, and the write after that stored it false.
            crossed = self._crossed()
            self._expired_crossed = self._expired_crossed or crossed

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the ledger's lock, so runs that share a state folder take turns."""
        if self._lock_path is None or fcntl is None:
            yield
            return
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, FILE_MODE)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(handle)

    def _save(self) -> None:
        # A ledger that could not be read is never written over. What it holds stays there
        # for the person to look at, and the model stays stopped until they move it away.
        if self._path is None or self.ledger_unreadable:
            return
        try:
            self._write()
        except OSError as exc:
            # A charge that cannot be written is a charge nobody can see afterwards. The run
            # stops for it as it does for a ledger that cannot be read, and the trace says why.
            raise BudgetExhausted(
                "ledger", f"the spend ledger could not be written: {exc.strerror or exc}"
            ) from exc

    def _write(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "days": self.days,
            "total_usd": self.total_usd,
            "report_due": self.report_due,
            "reserved": self.reserved,
            "settled": self.settled,
            "expired": self.expired,
        }
        handle, temporary = tempfile.mkstemp(
            prefix=f".{self._path.name}.", suffix=".tmp", dir=self._path.parent
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=1, sort_keys=True)
                stream.write("\n")
            os.chmod(temporary, FILE_MODE)
            os.replace(temporary, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise


def _read_ledger(path: Path | None) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "days": {},
        "total_usd": 0.0,
        "report_due": False,
        "reserved": {},
        "settled": {},
        "expired": {},
        "unreadable": False,
    }
    if path is None or not path.is_file():
        return empty
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        reserved = {}
        for key, entry in (saved.get("reserved") or {}).items():
            hold = {"usd": float(entry["usd"]), "until": float(entry["until"])}
            if entry.get("day"):
                hold["day"] = str(entry["day"])
            reserved[str(key)] = hold
        settled = {}
        for key, entry in (saved.get("settled") or {}).items():
            if "at" in entry:
                done = {"usd": float(entry["usd"]), "at": float(entry["at"])}
            else:
                # A ledger from when a settled hold was remembered by its `until`: the hold
                # was settled fifteen minutes before that.
                done = {
                    "usd": float(entry["usd"]),
                    "at": float(entry["until"]) - RESERVATION_TTL_S,
                }
            settled[str(key)] = done
        expired = {
            str(key): {"usd": float(entry["usd"]), "at": float(entry["at"])}
            for key, entry in (saved.get("expired") or {}).items()
        }
        return {
            "days": {str(day): float(usd) for day, usd in saved["days"].items()},
            "total_usd": float(saved["total_usd"]),
            "report_due": bool(saved.get("report_due", False)),
            "reserved": reserved,
            "settled": settled,
            "expired": expired,
            "unreadable": False,
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {**empty, "unreadable": True}


def _day_of_hold(entry: dict[str, Any]) -> str | None:
    """The day a hold was made, for a ledger written before the day was kept with it."""
    try:
        made = float(entry["until"]) - RESERVATION_TTL_S
        return dt.datetime.fromtimestamp(made, dt.UTC).date().isoformat()
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return None
