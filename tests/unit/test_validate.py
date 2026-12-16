"""METRICS.md section 8 validation rules, one test group per rule, with values just under and just over each limit.

Rows are built by parsing small AMFI-format texts, so the tests exercise the same path as a real file.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from pipeline import amfi
from pipeline.validate import (
    CORRECT,
    INSERT,
    QUARANTINE,
    R_DAY_CHANGE,
    R_FUTURE,
    R_NO_CODE,
    R_NOT_POSITIVE,
    SKIPPED,
    UNCHANGED,
    hold_check,
    validate,
)

HEADER = "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date"
TODAY = date(2026, 12, 17)
DAY = date(2026, 12, 16)
PREV_DAY = date(2026, 12, 15)
CODE = 100001


def _parse(lines: list[tuple[str, str, date | str]]) -> amfi.ParseResult:
    body = []
    for code_text, nav_text, d in lines:
        dt = amfi.format_amfi_date(d) if isinstance(d, date) else d
        body.append(f"{code_text};-;-;Test Fund;Direct Plan;Growth;{nav_text};{dt}")
    text = HEADER + "\n\nOpen Ended Schemes(Equity Scheme - Large Cap Fund)\n\nTest Mutual Fund\n" + "\n".join(body)
    return amfi.parse(text.encode())


def _validate(
    lines: list[tuple[str, str, date | str]],
    category: str = "equity",
    existing: dict | None = None,
    previous: dict | None = None,
    today: date = TODAY,
):
    p = _parse(lines)
    codes = {r.scheme_code for r in p.rows if r.scheme_code}
    return validate(
        p.rows, p.skipped, p.malformed, {c: category for c in codes}, existing or {}, previous or {}, today
    ).decisions


def _one(lines, **kw):
    decisions = _validate(lines, **kw)
    assert len(decisions) == 1, decisions
    return decisions[0]


# --- NAV zero, negative, not a number -------------------------------------------------------------------------


@pytest.mark.parametrize("nav_text", ["0", "0.0000", "-1.5", "-0.0001"])
def test_zero_or_negative_nav_is_quarantined(nav_text):
    d = _one([(str(CODE), nav_text, DAY)])
    assert d.outcome == QUARANTINE
    assert d.reason == R_NOT_POSITIVE


def test_smallest_positive_nav_is_accepted():
    assert _one([(str(CODE), "0.0001", DAY)]).outcome == INSERT


@pytest.mark.parametrize("nav_text", ["N.A.", "-", "#DIV/0!", "#N/A", "B.C.", "1000(Div0.1817645)"])
def test_not_a_number_is_never_loaded(nav_text):
    d = _one([(str(CODE), nav_text, DAY)])
    assert d.outcome in (SKIPPED, QUARANTINE)
    assert d.outcome not in (INSERT, CORRECT)


# --- future date ----------------------------------------------------------------------------------------------


def test_future_date_is_quarantined():
    d = _one([(str(CODE), "10.0", TODAY + timedelta(days=1))])
    assert d.outcome == QUARANTINE
    assert d.reason == R_FUTURE


def test_today_is_not_future():
    assert _one([(str(CODE), "10.0", TODAY)]).outcome == INSERT


# --- day-on-day change by category ----------------------------------------------------------------------------

# (category, previous NAV, just under +limit, just over +limit, just under -limit, just over -limit, exactly at limit)
LIMIT_CASES = [
    ("equity", "100", "119.99", "120.01", "80.01", "79.99", "120"),
    ("hybrid", "100", "119.99", "120.01", "80.01", "79.99", "80"),
    ("index", "100", "119.99", "120.01", "80.01", "79.99", "120"),
    ("debt", "10", "10.4999", "10.5001", "9.5001", "9.4999", "10.5"),
    ("liquid_mm_overnight", "1000", "1009.99", "1010.01", "990.01", "989.99", "1010"),
]


def _with_prev(category: str, prev_nav: str, nav_text: str):
    previous = {(CODE, DAY): (PREV_DAY, Decimal(prev_nav))}
    return _one([(str(CODE), nav_text, DAY)], category=category, previous=previous)


@pytest.mark.parametrize("category, prev, up_ok, up_bad, down_ok, down_bad, at_limit", LIMIT_CASES)
def test_day_change_just_under_limit_is_accepted(category, prev, up_ok, up_bad, down_ok, down_bad, at_limit):
    assert _with_prev(category, prev, up_ok).outcome == INSERT
    assert _with_prev(category, prev, down_ok).outcome == INSERT


@pytest.mark.parametrize("category, prev, up_ok, up_bad, down_ok, down_bad, at_limit", LIMIT_CASES)
def test_day_change_just_over_limit_is_quarantined(category, prev, up_ok, up_bad, down_ok, down_bad, at_limit):
    for nav_text in (up_bad, down_bad):
        d = _with_prev(category, prev, nav_text)
        assert d.outcome == QUARANTINE, (category, nav_text)
        assert d.reason == R_DAY_CHANGE


@pytest.mark.parametrize("category, prev, up_ok, up_bad, down_ok, down_bad, at_limit", LIMIT_CASES)
def test_day_change_exactly_at_limit_does_not_exceed(category, prev, up_ok, up_bad, down_ok, down_bad, at_limit):
    # Section 8 quarantines a change that "exceeds" the limit; equal to the limit is allowed.
    assert _with_prev(category, prev, at_limit).outcome == INSERT


def test_debt_limit_is_tighter_than_equity():
    # +6% is fine for equity, too much for debt.
    assert _with_prev("equity", "100", "106").outcome == INSERT
    assert _with_prev("debt", "100", "106").outcome == QUARANTINE


def test_day_change_against_earlier_row_in_same_file():
    decisions = _validate([(str(CODE), "100", PREV_DAY), (str(CODE), "125", DAY)], category="equity")
    by_date = {d.row.nav_date: d for d in decisions}
    assert by_date[PREV_DAY].outcome == INSERT
    assert by_date[DAY].outcome == QUARANTINE
    assert by_date[DAY].reason == R_DAY_CHANGE


def test_first_nav_with_nothing_to_compare_is_accepted():
    assert _one([(str(CODE), "123.45", DAY)], category="liquid_mm_overnight").outcome == INSERT


# --- unusable scheme code -------------------------------------------------------------------------------------


@pytest.mark.parametrize("code_text", ["", "ABC", "0", "-5", "12.5", "99999999999"])
def test_unusable_scheme_code_is_quarantined(code_text):
    d = _one([(code_text, "10.0", DAY)])
    assert d.outcome == QUARANTINE
    assert d.reason == R_NO_CODE


# --- re-ingest behaviour ---------------------------------------------------------------------------------------


def test_same_nav_already_stored_is_unchanged():
    d = _one([(str(CODE), "10.50", DAY)], existing={(CODE, DAY): Decimal("10.5")})
    assert d.outcome == UNCHANGED


def test_different_nav_already_stored_is_a_correction():
    d = _one([(str(CODE), "10.51", DAY)], existing={(CODE, DAY): Decimal("10.50")})
    assert d.outcome == CORRECT
    assert d.old_nav == Decimal("10.50")


def test_identical_duplicate_line_loads_once():
    decisions = _validate([(str(CODE), "10.5", DAY), (str(CODE), "10.5", DAY)])
    outcomes = sorted(d.outcome for d in decisions)
    assert outcomes == sorted([INSERT, UNCHANGED])


# --- whole-load hold rule --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "previous, latest, held",
    [
        (1000, 1000, False),
        (1000, 901, False),  # 9.9% fewer
        (1000, 900, False),  # exactly 10% fewer: not "more than 10%"
        (1000, 899, True),  # 10.1% fewer
        (8800, 7921, False),
        (8800, 7919, True),
        (8800, 9500, False),  # more schemes is never a hold
    ],
)
def test_hold_rule(previous, latest, held):
    result = hold_check(DAY, latest, PREV_DAY, previous)
    assert result.held is held
    assert result.detail


def test_hold_rule_not_applied_without_previous_day():
    assert hold_check(DAY, 10, None, 0).held is False
