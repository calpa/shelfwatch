import datetime as dt
import json
import os
import time

import pytest

from shelfwatch.budget import (
    RESERVATION_TTL_S,
    Budget,
    BudgetExhausted,
    Reservation,
    estimate_tokens,
    to_usd,
)
from shelfwatch.config import Budgets, ConfigError, Settings

DAY = "2026-11-28"
PRICE_IN, PRICE_OUT = 0.15, 0.50


def limits(**overrides) -> Budgets:
    values = dict(
        run_usd=0.50,
        daily_usd=2.00,
        total_usd=5.00,
        report_at_usd=3.00,
        llm_calls=3,
        fetches=2,
        seconds=60,
    )
    return Budgets(**{**values, **overrides})


def budget(tmp_path, report=None, **overrides) -> Budget:
    return Budget(
        limits(**overrides), tmp_path / "spend.json", today=lambda: DAY, on_report_due=report
    )


def pay(ledger: Budget, tokens_in: int = 1000, tokens_out: int = 0) -> float:
    """One call from reserve to charge."""
    reserved = ledger.reserve_llm(tokens_in, tokens_out, PRICE_IN, PRICE_OUT)
    return ledger.commit_llm(reserved, tokens_in, tokens_out, PRICE_IN, PRICE_OUT)


def test_a_call_is_reserved_at_its_worst_case_and_charged_at_its_real_size(tmp_path):
    ledger = budget(tmp_path)
    reserved = ledger.reserve_llm(1000, 100, PRICE_IN, PRICE_OUT)
    assert reserved.usd == pytest.approx((1000 * PRICE_IN + 100 * PRICE_OUT) / 1_000_000)
    assert ledger.reserved_usd == pytest.approx(reserved.usd)  # on the books before it is paid
    spent = ledger.commit_llm(reserved, 900, 40, PRICE_IN, PRICE_OUT)
    assert spent == pytest.approx((900 * PRICE_IN + 40 * PRICE_OUT) / 1_000_000)
    assert ledger.reserved_usd == 0
    assert ledger.run_usd == pytest.approx(spent)
    assert ledger.llm_calls == 1
    saved = json.loads((tmp_path / "spend.json").read_text(encoding="utf-8"))
    assert saved["days"] == {DAY: pytest.approx(spent)}
    assert saved["total_usd"] == pytest.approx(spent)
    assert saved["reserved"] == {}


def test_the_call_limit_is_a_stop_not_a_warning(tmp_path):
    ledger = budget(tmp_path)
    for _ in range(3):
        pay(ledger, 10, 10)
    with pytest.raises(BudgetExhausted) as refused:
        ledger.reserve_llm(10, 10, PRICE_IN, PRICE_OUT)
    assert refused.value.rule == "llm_calls"


def test_the_run_limit_refuses_the_call_that_would_cross_it(tmp_path):
    ledger = budget(tmp_path, run_usd=0.001)
    with pytest.raises(BudgetExhausted) as refused:
        ledger.reserve_llm(10_000_000, 100, PRICE_IN, PRICE_OUT)
    assert refused.value.rule == "run_usd"
    assert "limit $0.00" in refused.value.detail


def test_day_and_total_limits_carry_over_from_the_ledger(tmp_path):
    (tmp_path / "spend.json").write_text(
        json.dumps({"days": {DAY: 1.9, "2026-11-27": 1.0}, "total_usd": 4.9, "report_due": True}),
        encoding="utf-8",
    )
    ledger = budget(tmp_path)
    assert ledger.day_usd == pytest.approx(1.9) and ledger.total_usd == pytest.approx(4.9)
    assert ledger.report_due is True
    with pytest.raises(BudgetExhausted) as refused:
        ledger.reserve_llm(1_000_000, 0, PRICE_IN, PRICE_OUT)  # $0.15 would cross the day's $2.00
    assert refused.value.rule == "daily_usd"
    other_day = Budget(limits(), tmp_path / "spend.json", today=lambda: "2026-11-29")
    with pytest.raises(BudgetExhausted) as refused:
        other_day.reserve_llm(
            1_000_000, 0, PRICE_IN, PRICE_OUT
        )  # $0.15 would cross the total $5.00
    assert refused.value.rule == "total_usd"


def test_crossing_the_report_point_says_so_once(tmp_path):
    told = []
    ledger = budget(tmp_path, report=told.append, report_at_usd=0.0001)
    pay(ledger, 1000, 100)  # $0.0002 crosses $0.0001
    pay(ledger, 1000, 100)
    assert len(told) == 1 and told[0] == pytest.approx(0.0002)
    again = budget(tmp_path, report=told.append, report_at_usd=0.0001)
    assert again.report_due is True
    pay(again, 1000, 100)
    assert len(told) == 1


def test_an_unreadable_ledger_stops_the_model(tmp_path):
    (tmp_path / "spend.json").write_text("{not json", encoding="utf-8")
    ledger = budget(tmp_path)
    assert ledger.ledger_unreadable is True
    with pytest.raises(BudgetExhausted) as refused:
        ledger.reserve_llm(10, 10, PRICE_IN, PRICE_OUT)
    assert refused.value.rule == "ledger"


def test_fetches_are_spent_when_their_first_request_goes_out(tmp_path):
    ledger = budget(tmp_path)
    ledger.reserve_fetch()
    ledger.fetch_started()
    ledger.fetch_bytes(1000)
    ledger.reserve_fetch()
    ledger.fetch_started()  # a second request, even one that brings nothing back
    ledger.fetch_bytes(500)
    with pytest.raises(BudgetExhausted) as refused:
        ledger.reserve_fetch()
    assert refused.value.rule == "fetches"
    assert ledger.fetches == 2 and ledger.bytes_fetched == 1500


def test_runs_that_share_a_ledger_cannot_both_spend_the_last_of_a_limit(tmp_path):
    path = tmp_path / "spend.json"
    first = Budget(limits(daily_usd=0.0025), path, today=lambda: DAY)
    second = Budget(
        limits(daily_usd=0.0025), path, today=lambda: DAY
    )  # opened before the first charged
    pay(first, 10_000)  # $0.0015
    with pytest.raises(BudgetExhausted) as refused:
        second.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)  # $0.0015 more would cross $0.0025
    assert refused.value.rule == "daily_usd"


def test_a_reservation_is_on_the_books_before_the_call_is_paid(tmp_path):
    path = tmp_path / "spend.json"
    first = Budget(limits(daily_usd=0.0025), path, today=lambda: DAY)
    second = Budget(limits(daily_usd=0.0025), path, today=lambda: DAY)
    first.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)  # $0.0015 asked for, not paid yet
    with pytest.raises(BudgetExhausted) as refused:
        second.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)  # as much again would cross $0.0025
    assert refused.value.rule == "daily_usd"
    assert "$0.0015 reserved" in refused.value.detail


def _run_out_of_time(path, only: str | None = None) -> None:
    """Every hold on the ledger, or one by id, is made older than its time, as a clock would."""
    saved = json.loads(path.read_text(encoding="utf-8"))
    for key, entry in saved["reserved"].items():
        if only is None or key == only:
            entry["until"] = time.time() - RESERVATION_TTL_S
    path.write_text(json.dumps(saved), encoding="utf-8")


def test_a_reservation_is_given_back_or_charged_when_it_runs_out_of_time(tmp_path):
    path = tmp_path / "spend.json"
    ledger = budget(tmp_path)
    reserved = ledger.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)
    ledger.release(reserved)  # the call did not happen
    assert ledger.reserved_usd == 0
    ledger.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)
    _run_out_of_time(path)
    after = budget(tmp_path)
    assert after.reserved_usd == 0
    # The run that held it may have died with the call out: it is charged in full, once.
    assert after.total_usd == pytest.approx(to_usd(10_000, PRICE_IN))
    assert budget(tmp_path).total_usd == pytest.approx(to_usd(10_000, PRICE_IN))


def test_a_late_settlement_frees_only_its_own_hold(tmp_path):
    """A hold was let go by its amount. One that ran out of time, settled late, took another
    run's hold of the same amount with it."""
    path = tmp_path / "spend.json"
    first = budget(tmp_path, total_usd=0.20)
    held = first.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)  # $0.0015
    _run_out_of_time(path)
    second = budget(tmp_path, total_usd=0.20)
    second.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)  # as much again, the first being gone
    assert second.reserved_usd == pytest.approx(held.usd)

    first.commit_llm(held, 0, 0, PRICE_IN, PRICE_OUT)  # the late call, with nothing used
    after = budget(tmp_path, total_usd=0.20)
    assert after.reserved_usd == pytest.approx(held.usd)  # the second run's hold is intact
    assert after.total_usd == pytest.approx(held.usd)  # the first, charged when it ran out


def test_a_hold_that_ran_out_of_time_blocks_a_second_one_of_the_same_money(tmp_path):
    """A run that died with a call out may have paid for it: nobody spends that money twice."""
    path = tmp_path / "spend.json"
    first = budget(tmp_path, total_usd=0.0015)
    first.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)
    _run_out_of_time(path)
    second = budget(tmp_path, total_usd=0.0015)
    with pytest.raises(BudgetExhausted, match="total_usd"):
        second.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)


def test_the_stop_after_a_settlement_counts_no_hold_another_run_still_has_out(tmp_path):
    """That check counted the holds other runs had out, and stopped a run whose own spend
    was under the limit. A day's limit of $1: one run holds $0.40 and another $0.50; the
    first settles at $0.60 with the second still out, and the second settles at $0.10."""
    wide = dict(run_usd=5.0, daily_usd=1.0, total_usd=5.0, llm_calls=10)
    first = budget(tmp_path, **wide)
    held_by_first = first.reserve_llm(400_000, 0, 1.0, 0.0)
    second = budget(tmp_path, **wide)
    held_by_second = second.reserve_llm(500_000, 0, 1.0, 0.0)

    assert first.commit_llm(held_by_first, 600_000, 0, 1.0, 0.0) == pytest.approx(0.60)
    assert first.over_limit() is None  # $0.60 paid; the $0.50 is a call still out
    # Before a call, every hold is counted: a third run cannot take $0.40 now.
    third = budget(tmp_path, **wide)
    with pytest.raises(BudgetExhausted, match="daily_usd"):
        third.reserve_llm(400_000, 0, 1.0, 0.0)
    assert third.over_limit() is None

    assert second.commit_llm(held_by_second, 100_000, 0, 1.0, 0.0) == pytest.approx(0.10)
    assert second.over_limit() is None
    after = budget(tmp_path, **wide)
    assert after.day_usd == pytest.approx(0.70) and after.reserved_usd == 0
    # Paid spend alone over the limit is a stop, holds or no holds: a call that reserved
    # $0.20 and cost $0.40 takes the day to $1.10.
    over = after.reserve_llm(200_000, 0, 1.0, 0.0)
    after.commit_llm(over, 400_000, 0, 1.0, 0.0)
    assert after.over_limit() is not None and after.over_limit().rule == "daily_usd"


def test_two_runs_charges_add_up_in_the_ledger(tmp_path):
    path = tmp_path / "spend.json"
    first = Budget(limits(), path, today=lambda: DAY)
    second = Budget(limits(), path, today=lambda: DAY)
    for ledger in (first, second, first):
        pay(ledger)  # $0.00015 each
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["total_usd"] == pytest.approx(0.00045)
    assert first.run_usd == pytest.approx(0.0003) and second.run_usd == pytest.approx(0.00015)


def test_without_a_ledger_the_run_keeps_its_own_count():
    ledger = Budget(limits(), None, today=lambda: DAY)
    pay(ledger, 10_000)
    pay(ledger, 10_000)
    assert ledger.day_usd == pytest.approx(0.003)
    assert ledger.total_usd == pytest.approx(0.003)
    assert ledger.run_usd == pytest.approx(0.003)


def test_report_point_cannot_be_above_the_total(tmp_path):
    with pytest.raises(ConfigError, match="REPORT_SPEND_AT_USD"):
        Settings.load({"REPORT_SPEND_AT_USD": "9"}, tmp_path)


@pytest.mark.parametrize("value", ["nan", "NaN", "inf", "-inf", "infinity"])
@pytest.mark.parametrize(
    "name",
    [
        "RUN_MAX_SECONDS",
        "RUN_BUDGET_USD",
        "DAILY_BUDGET_USD",
        "TOTAL_BUDGET_USD",
        "REPORT_SPEND_AT_USD",
    ],
)
def test_a_limit_that_is_not_a_finite_number_refuses_to_start(tmp_path, name, value):
    with pytest.raises(ConfigError, match="finite"):
        Settings.load({name: value}, tmp_path)


def test_model_prices_must_be_finite_numbers(tmp_path):
    live = {
        "AGENT_MODE": "live",
        "LLM_BASE_URL": "https://llm.example/v1",
        "LLM_MODEL": "m",
        "LLM_PRICE_IN_USD_PER_MTOK": "0.15",
        "LLM_PRICE_OUT_USD_PER_MTOK": "0.50",
    }
    for name in ("LLM_PRICE_IN_USD_PER_MTOK", "LLM_PRICE_OUT_USD_PER_MTOK"):
        with pytest.raises(ConfigError, match="finite"):
            Settings.load({**live, name: "nan"}, tmp_path)


def test_the_token_estimate_is_never_low():
    assert estimate_tokens("abcd" * 100) == 134
    assert estimate_tokens("") == 1


def test_an_unreadable_ledger_is_never_written_over(tmp_path):
    """Giving a reservation back, or paying a call, must not replace a history that is
    there and could not be read: both used to save the empty fallback over it."""
    path = tmp_path / "spend.json"
    path.write_text('{"days": {"2026-11-28": 1.5}, "total_usd"', encoding="utf-8")  # cut off
    broken = path.read_text(encoding="utf-8")
    ledger = budget(tmp_path)
    assert ledger.ledger_unreadable is True
    ledger.release(Reservation("never-made", 0.01))  # the cleanup of a hold, with nothing known
    assert path.read_text(encoding="utf-8") == broken
    assert ledger.total_usd == 0.0

    path.write_text(json.dumps({"days": {}, "total_usd": 0.0}), encoding="utf-8")
    ledger = budget(tmp_path)
    reserved = ledger.reserve_llm(1000, 0, PRICE_IN, PRICE_OUT)
    path.write_text(broken, encoding="utf-8")  # damaged while the call was in flight
    with pytest.raises(BudgetExhausted) as refused:
        ledger.commit_llm(reserved, 1000, 0, PRICE_IN, PRICE_OUT)
    assert refused.value.rule == "ledger"
    assert path.read_text(encoding="utf-8") == broken
    assert ledger.ledger_unreadable is True and ledger.llm_calls == 1
    assert ledger.run_usd == pytest.approx(to_usd(1000, PRICE_IN))


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0,
    reason="root can write in read-only ledger directories",
)
def test_a_ledger_that_cannot_be_written_is_the_same_failure(tmp_path):
    """A charge nobody can write down is not an I/O error out of the blue: it is the rule
    `ledger`, so the run stops with a reason instead of failing without one."""
    ledger = budget(tmp_path)
    reserved = ledger.reserve_llm(1000, 0, PRICE_IN, PRICE_OUT)
    tmp_path.chmod(0o500)  # the folder that holds the ledger can no longer be written
    try:
        with pytest.raises(BudgetExhausted) as refused:
            ledger.commit_llm(reserved, 1000, 0, PRICE_IN, PRICE_OUT)
        with pytest.raises(BudgetExhausted) as refused_again:
            ledger.reserve_llm(10, 10, PRICE_IN, PRICE_OUT)
    finally:
        tmp_path.chmod(0o700)
    assert refused.value.rule == refused_again.value.rule == "ledger"


def test_a_settlement_sent_again_adds_nothing(tmp_path):
    """The hold was let go by id, but the charge and the count were not: a settlement sent
    again, by another ledger instance, charged a second time."""
    first = budget(tmp_path)
    held = first.reserve_llm(1000, 0, PRICE_IN, PRICE_OUT)
    paid = to_usd(40, PRICE_IN)
    assert first.commit_llm(held, 40, 0, PRICE_IN, PRICE_OUT) == pytest.approx(paid)
    assert first.commit_llm(held, 40, 0, PRICE_IN, PRICE_OUT) == pytest.approx(paid)  # retried
    assert first.llm_calls == 1 and first.run_usd == pytest.approx(paid)

    other = budget(tmp_path)
    assert other.commit_llm(held, 40, 0, PRICE_IN, PRICE_OUT) == pytest.approx(paid)
    assert other.llm_calls == 0 and other.run_usd == 0.0
    assert budget(tmp_path).total_usd == pytest.approx(paid)


def test_the_one_late_settlement_of_a_hold_that_ran_out_of_time_is_charged_once(tmp_path):
    """The trade-off: a call that outlived its hold is charged in full at the time, then
    once more at what the provider counted, and never again."""
    path = tmp_path / "spend.json"
    first = budget(tmp_path)
    held = first.reserve_llm(10_000, 0, 1.0, 0.0)  # $0.01
    _run_out_of_time(path)
    assert budget(tmp_path).total_usd == pytest.approx(0.01)
    assert first.commit_llm(held, 4_000, 0, 1.0, 0.0) == pytest.approx(0.004)
    assert first.commit_llm(held, 4_000, 0, 1.0, 0.0) == pytest.approx(0.004)  # sent again
    assert budget(tmp_path).total_usd == pytest.approx(0.014)
    assert first.llm_calls == 1


def test_a_hold_charged_when_it_ran_out_of_time_can_cross_the_report_line(tmp_path):
    """That charge did not look at the report line: the flag stayed down, and `shelf spend`
    said the line was not reached."""
    path = tmp_path / "spend.json"
    reports: list[float] = []
    running = budget(tmp_path, report=reports.append, report_at_usd=0.0001)
    running.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)  # $0.0015 held
    assert reports == []
    _run_out_of_time(path)
    running.reserve_llm(10, 0, PRICE_IN, PRICE_OUT)  # the next read charges the old hold
    assert reports == [pytest.approx(0.0015)]  # said inside the run, with the charge
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["report_due"] is True and stored["total_usd"] == pytest.approx(0.0015)
    assert budget(tmp_path, report_at_usd=0.0001).report_due is True


def test_a_hold_that_ran_out_of_time_is_charged_to_the_day_it_was_made(tmp_path):
    """Charged to the day it was read, an old hold drained the budget of a later day."""
    path = tmp_path / "spend.json"
    day = ["2026-11-28"]
    ledger = Budget(limits(), path, today=lambda: day[0])
    ledger.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)  # $0.0015 on the 28th
    day[0] = "2026-12-01"
    _run_out_of_time(path)
    later = Budget(limits(), path, today=lambda: day[0])
    assert later.days == {"2026-11-28": pytest.approx(0.0015)}
    assert later.day_usd == 0.0 and later.total_usd == pytest.approx(0.0015)

    # A ledger from before the day was kept with a hold: the day is read off its time.
    until = time.time() - 60
    path.write_text(
        json.dumps(
            {"days": {}, "total_usd": 0.0, "reserved": {"old": {"usd": 0.002, "until": until}}}
        ),
        encoding="utf-8",
    )
    made = dt.datetime.fromtimestamp(until - RESERVATION_TTL_S, dt.UTC).date().isoformat()
    oldest = Budget(limits(), path, today=lambda: day[0])
    assert oldest.days == {made: pytest.approx(0.002)}


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0,
    reason="root can write in read-only ledger directories",
)
def test_a_call_is_counted_even_when_the_ledger_cannot_take_its_settlement(tmp_path):
    """Another run's hold ran out of time while this call was out, and writing its charge
    to the ledger failed, as on a full disk. That failure came before this call was
    counted, and the audit showed no call and no spend for a call that was paid for."""
    path = tmp_path / "spend.json"
    other = budget(tmp_path)
    stale = other.reserve_llm(10_000, 0, 1.0, 0.0)  # another run's hold, $0.01
    ledger = budget(tmp_path)
    held = ledger.reserve_llm(4_000, 0, 1.0, 0.0)  # this call, $0.004, out now
    _run_out_of_time(path, only=stale.id)
    tmp_path.chmod(0o500)  # the folder that holds the ledger can no longer be written
    try:
        with pytest.raises(BudgetExhausted) as refused:
            ledger.commit_llm(held, 4_000, 0, 1.0, 0.0)
    finally:
        tmp_path.chmod(0o700)
    assert refused.value.rule == "ledger"
    assert ledger.llm_calls == 1 and ledger.run_usd == pytest.approx(0.004)
    # The call is settled once the ledger can be written again, and never twice.
    assert ledger.commit_llm(held, 4_000, 0, 1.0, 0.0) == pytest.approx(0.004)
    assert ledger.llm_calls == 2 and ledger.run_usd == pytest.approx(0.008)
    assert budget(tmp_path).total_usd == pytest.approx(0.01 + 0.004)


def test_a_report_line_crossed_stays_crossed_on_the_next_read_of_the_same_ledger(tmp_path):
    """The first read of a ledger crossed the line and said so in memory. A second read by
    the same object loaded the flag as false and did not set it again, and the write that
    followed stored the charge with the flag down."""
    path = tmp_path / "spend.json"
    first = budget(tmp_path, report_at_usd=0.0001)
    held = first.reserve_llm(10_000, 0, PRICE_IN, PRICE_OUT)  # $0.0015 held
    _run_out_of_time(path)

    reader = budget(tmp_path, report_at_usd=0.0001)
    assert reader.report_due is True  # its first read charged the hold across the line
    reader.release(held)  # a second read by the same object, then a write
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["total_usd"] == pytest.approx(0.0015) and stored["report_due"] is True
    assert budget(tmp_path, report_at_usd=0.0001).report_due is True


def test_a_settlement_sent_again_long_after_the_first_one_still_adds_nothing(tmp_path):
    """A settled hold was remembered for fifteen minutes only. A settlement sent again
    after that was charged again, and counted as another call."""
    path = tmp_path / "spend.json"
    first = budget(tmp_path)
    held = first.reserve_llm(10_000, 100, PRICE_IN, PRICE_OUT)
    paid = first.commit_llm(held, 1_000, 100, PRICE_IN, PRICE_OUT)
    # The ledger as it stood when a settled hold was remembered by its `until`: settled
    # sixteen minutes ago, so that time has passed.
    saved = json.loads(path.read_text(encoding="utf-8"))
    (entry,) = saved["settled"].values()
    entry.pop("at", None)
    entry["until"] = time.time() - 60
    path.write_text(json.dumps(saved), encoding="utf-8")

    later = budget(tmp_path)
    again = later.commit_llm(held, 1_000, 100, PRICE_IN, PRICE_OUT)
    assert again == pytest.approx(paid)
    assert later.llm_calls == 0 and later.total_usd == pytest.approx(paid)
    assert budget(tmp_path).total_usd == pytest.approx(paid)


def test_a_settlement_sent_again_after_a_thousand_newer_ones_still_adds_nothing(tmp_path):
    """A review found that settled holds were kept for a day but only the thousand most
    recent, and that pruning took a paid hold's record away early. Sent again, it was
    counted a second time: the day, the total, the calls and the report line all moved."""
    path = tmp_path / "spend.json"
    reports: list[float] = []
    first = budget(tmp_path, report=reports.append, report_at_usd=0.0001)
    held = first.reserve_llm(10_000, 100, PRICE_IN, PRICE_OUT)
    paid = first.commit_llm(held, 1_000, 100, PRICE_IN, PRICE_OUT)
    assert reports == [pytest.approx(paid)]  # the first payment crossed the line
    saved = json.loads(path.read_text(encoding="utf-8"))
    now = time.time()
    # A thousand and one newer settlements the same day, and then a write.
    saved["settled"].update(
        {f"later{number}": {"usd": 0.0, "at": now + number} for number in range(1001)}
    )
    path.write_text(json.dumps(saved), encoding="utf-8")
    budget(tmp_path).release(Reservation("nothing-held", 0.0))

    again = budget(tmp_path, report=reports.append, report_at_usd=0.0001)
    assert again.commit_llm(held, 1_000, 100, PRICE_IN, PRICE_OUT) == pytest.approx(paid)
    assert again.llm_calls == 0 and again.total_usd == pytest.approx(paid)
    assert again.day_usd == pytest.approx(paid) and reports == [pytest.approx(paid)]
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert len(stored["settled"]) == 1002 and stored["total_usd"] == pytest.approx(paid)


def test_a_settlement_for_a_hold_the_ledger_never_knew_moves_nothing(tmp_path):
    """A settlement whose id is neither out nor ever charged: the ledger has nothing to do
    with it. It was counted as a payment."""
    from shelfwatch.budget import UnknownHold

    path = tmp_path / "spend.json"
    reports: list[float] = []
    first = budget(tmp_path, report=reports.append, report_at_usd=0.0001)
    held = first.reserve_llm(10_000, 100, PRICE_IN, PRICE_OUT)
    paid = first.commit_llm(held, 1_000, 100, PRICE_IN, PRICE_OUT)
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["settled"].clear()  # as a pruning that took the record away would leave it
    path.write_text(json.dumps(saved), encoding="utf-8")
    before = path.read_text(encoding="utf-8")

    later = budget(tmp_path, report=reports.append, report_at_usd=0.0001)
    with pytest.raises(UnknownHold):
        later.commit_llm(held, 1_000, 100, PRICE_IN, PRICE_OUT)
    assert later.llm_calls == 0 and later.total_usd == pytest.approx(paid)
    assert later.day_usd == pytest.approx(paid) and reports == [pytest.approx(paid)]
    assert path.read_text(encoding="utf-8") == before
