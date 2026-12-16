"""METRICS.md section 8 (version 1.1.0) validation rules, written from the rulebook text.

Rows are built by parsing small AMFI-format texts, so the tests exercise the same path as a real file. Expected
boundary values were worked out by hand with Python `decimal` (28 digits), independently of pipeline/validate.py.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest

from pipeline import amfi
from pipeline.validate import (
    CORRECT,
    EV_MARK,
    EV_OPEN,
    EV_RESOLVE,
    INSERT,
    MARK_AMBIGUOUS,
    MARK_EXTREME,
    QUARANTINE,
    R_DAY_CHANGE,
    R_FIRST_NAV,
    R_FUTURE,
    R_NO_CODE,
    R_NOT_POSITIVE,
    RES_CONFIRMED,
    RES_REJECTED,
    SKIPPED,
    UNCHANGED,
    OpenItem,
    QRow,
    Release,
    ValidationResult,
    change_fails,
    effective_limit,
    hold_check,
    validate,
)

HEADER = "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date"
TODAY = date(2026, 12, 17)
DAY = date(2026, 12, 16)
PREV_DAY = date(2026, 12, 15)
CODE = 100001

D0 = date(2026, 12, 14)  # S: the stored NAV
D1 = date(2026, 12, 15)  # Q: the jump
D2 = date(2026, 12, 16)  # r: the next NAV
D3 = date(2026, 12, 17)

Line = tuple[str, str, "date | str"]


def _parse(lines: list[Line]) -> amfi.ParseResult:
    body = []
    for code_text, nav_text, d in lines:
        dt = amfi.format_amfi_date(d) if isinstance(d, date) else d
        body.append(f"{code_text};-;-;Test Fund;Direct Plan;Growth;{nav_text};{dt}")
    text = HEADER + "\n\nOpen Ended Schemes(Equity Scheme - Large Cap Fund)\n\nTest Mutual Fund\n" + "\n".join(body)
    return amfi.parse(text.encode())


def _run(
    lines: list[Line],
    category: str = "equity",
    existing: dict | None = None,
    previous: dict | None = None,
    following: dict | None = None,
    open_items: dict | None = None,
    today: date = TODAY,
) -> ValidationResult:
    p = _parse(lines)
    codes = {r.scheme_code for r in p.rows if r.scheme_code}
    return validate(
        p.rows,
        p.skipped,
        p.malformed,
        {c: category for c in codes},
        existing or {},
        previous or {},
        today,
        following=following or {},
        open_items=open_items or {},
    )


def _validate(lines: list[Line], **kw):
    return _run(lines, **kw).decisions


def _one(lines, **kw):
    decisions = _validate(lines, **kw)
    assert len(decisions) == 1, decisions
    return decisions[0]


def _by_date(result: ValidationResult) -> dict[date, object]:
    return {d.row.nav_date: d for d in result.decisions}


def _events(result: ValidationResult, kind: str) -> list:
    return [e for e in result.events if e.kind == kind]


def _s(nav: str, d: date = D0) -> dict:
    """`previous` mapping giving S for every later date used in these tests."""
    return {(CODE, x): (d, Decimal(nav)) for x in (D1, D2, D3) if x > d}


# --- 8.1 / 8.2: rows quarantined or skipped on their own content -----------------------------------------------


@pytest.mark.parametrize("nav_text", ["0", "0.0000", "-1.5", "-0.0001"])
def test_zero_or_negative_nav_is_quarantined(nav_text):
    d = _one([(str(CODE), nav_text, DAY)])
    assert d.outcome == QUARANTINE
    assert d.reason == R_NOT_POSITIVE


@pytest.mark.parametrize("nav_text", ["N.A.", "-", "#DIV/0!", "#N/A", "B.C.", "1000(Div0.1817645)"])
def test_not_a_number_is_skipped_not_reviewed(nav_text):
    result = _run([(str(CODE), nav_text, DAY)])
    (d,) = result.decisions
    assert d.outcome == SKIPPED
    assert _events(result, EV_OPEN) == []  # never enters the review queue


def test_future_date_is_quarantined():
    d = _one([(str(CODE), "10.0", TODAY + timedelta(days=1))])
    assert d.outcome == QUARANTINE
    assert d.reason == R_FUTURE


def test_today_is_not_future():
    assert _one([(str(CODE), "10.0", TODAY)]).outcome == INSERT


@pytest.mark.parametrize("code_text", ["", "ABC", "0", "-5", "12.5", "99999999999"])
def test_unusable_scheme_code_is_quarantined(code_text):
    d = _one([(code_text, "10.0", DAY)])
    assert d.outcome == QUARANTINE
    assert d.reason == R_NO_CODE


def test_new_positive_scheme_code_is_accepted():
    assert _one([("987654", "15.25", DAY)]).outcome == INSERT


# --- 8.3.1 category limits (plain, gap of 1 day) ----------------------------------------------------------------

# (category, previous NAV, just under +limit, just over +limit, just under -limit, just over -limit, exactly at limit)
LIMIT_CASES = [
    ("equity", "100", "119.99", "120.01", "80.01", "79.99", "120"),
    ("hybrid", "100", "119.99", "120.01", "80.01", "79.99", "80"),
    ("index", "100", "119.99", "120.01", "80.01", "79.99", "120"),
    ("other", "100", "119.99", "120.01", "80.01", "79.99", "120"),
    ("debt", "10", "10.4999", "10.5001", "9.5001", "9.4999", "10.5"),
    ("liquid_mm_overnight", "1000", "1009.99", "1010.01", "990.01", "989.99", "1010"),
]


def _with_prev(category: str, prev_nav: str, nav_text: str, gap: int = 1):
    previous = {(CODE, DAY): (DAY - timedelta(days=gap), Decimal(prev_nav))}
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
    assert _with_prev(category, prev, at_limit).outcome == INSERT


def test_debt_limit_is_tighter_than_equity():
    assert _with_prev("equity", "100", "106").outcome == INSERT
    assert _with_prev("debt", "100", "106").outcome == QUARANTINE


def test_day_change_against_earlier_row_in_same_file():
    result = _run([(str(CODE), "100", PREV_DAY), (str(CODE), "125", DAY)], category="equity")
    by_date = _by_date(result)
    assert by_date[PREV_DAY].outcome == INSERT
    assert by_date[DAY].outcome == QUARANTINE
    assert by_date[DAY].reason == R_DAY_CHANGE


def test_rows_are_decided_in_date_order_not_file_order():
    result = _run([(str(CODE), "125", DAY), (str(CODE), "100", PREV_DAY)], category="equity")
    by_date = _by_date(result)
    assert by_date[PREV_DAY].outcome == INSERT
    assert by_date[DAY].outcome == QUARANTINE


# --- 8.3.2 gap scaling --------------------------------------------------------------------------------------------


def _pct2(x: Decimal) -> Decimal:
    return (x * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@pytest.mark.parametrize(
    "limit, gap, expected_pct",
    [  # the worked-example table in METRICS.md 8.3.2
        ("0.05", 3, "5.00"),
        ("0.05", 28, "10.00"),
        ("0.20", 8, "21.38"),
        ("0.20", 63, "50.00"),
        ("0.01", 365, "7.22"),
        ("0.05", 120, "20.70"),
        ("0.20", 7, "20.00"),  # a gap of exactly 7 days keeps the plain limit
        ("0.20", 62, "50.00"),  # 0.2 x sqrt(62/7) is above the cap
    ],
)
def test_effective_limit_matches_rulebook_table(limit, gap, expected_pct):
    assert _pct2(effective_limit(Decimal(limit), gap)) == Decimal(expected_pct)


def test_debt_resuming_after_120_days_loads():
    # METRICS.md 8.3.2: 54.5000 against 50.0000 after 120 days is +9.00% against a limit of 20.70%.
    assert _with_prev("debt", "50.0000", "54.5000", gap=120).outcome == INSERT


@pytest.mark.parametrize(
    "nav_text, ok",
    [  # equity, 63-day gap, last NAV 40.0000: the boundary table in METRICS.md 8.3.2
        ("20.0000", False),  # exact halving
        ("20.0001", True),
        ("60.0000", True),  # +50.00%, not above the cap
        ("60.0001", False),  # above the cap
        ("80.0000", False),  # exact doubling
    ],
)
def test_equity_63_day_gap_boundaries(nav_text, ok):
    d = _with_prev("equity", "40.0000", nav_text, gap=63)
    assert (d.outcome == INSERT) is ok, d.detail


@pytest.mark.parametrize(
    "category, prev, gap, ok_text, bad_text",
    [
        ("equity", "100", 8, "121.38", "121.39"),  # limit 21.3809%
        ("equity", "100", 7, "120", "120.01"),  # 7 days: plain 20%
        ("debt", "100", 28, "110", "110.01"),  # limit exactly 10%
        ("debt", "100", 8, "105.34", "105.35"),  # limit 5.3452%
        ("liquid_mm_overnight", "1000", 365, "1072.2", "1072.3"),  # limit 7.2210%
    ],
)
def test_gap_scaled_limit_just_under_and_over(category, prev, gap, ok_text, bad_text):
    assert _with_prev(category, prev, ok_text, gap=gap).outcome == INSERT
    d = _with_prev(category, prev, bad_text, gap=gap)
    assert d.outcome == QUARANTINE and d.reason == R_DAY_CHANGE


@pytest.mark.parametrize(
    "nav, ref, limit, gap, fails",
    [
        # With a limit wide enough that the percentage test alone would pass, an exact halving or doubling still fails.
        ("1.0", "2.0", "0.60", 1, True),  # NAV / ref = 0.5 exactly
        ("1.0001", "2.0", "0.60", 1, False),
        ("2.0", "1.0", "1.50", 1, True),  # NAV / ref = 2 exactly
        ("1.9999", "1.0", "1.50", 1, False),
        ("0.4", "1.0", "0.70", 1, True),  # beyond a halving
        ("2.5", "1.0", "2.00", 1, True),  # beyond a doubling
    ],
)
def test_halving_or_doubling_always_fails(nav, ref, limit, gap, fails):
    assert change_fails(Decimal(nav), Decimal(ref), Decimal(limit), gap) is fails


# --- 8.3.4 first NAV ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("nav_text", ["0.0001", "0.5", "0.9999"])
def test_first_nav_below_one_goes_to_review(nav_text):
    result = _run([(str(CODE), nav_text, DAY)])
    (d,) = result.decisions
    assert d.outcome == QUARANTINE
    assert d.reason == R_FIRST_NAV
    assert len(_events(result, EV_OPEN)) == 1


@pytest.mark.parametrize("nav_text", ["1.0000", "1", "10.0000"])
def test_first_nav_at_or_above_one_loads(nav_text):
    assert _one([(str(CODE), nav_text, DAY)]).outcome == INSERT


def test_low_nav_with_a_stored_previous_is_not_a_first_nav():
    d = _with_prev("equity", "0.5000", "0.5010")
    assert d.outcome == INSERT


def test_next_row_after_implausible_first_nav_is_again_a_first_nav():
    result = _run([(str(CODE), "0.0001", D1), (str(CODE), "10.0000", D2)])
    by_date = _by_date(result)
    assert by_date[D1].reason == R_FIRST_NAV
    assert by_date[D2].outcome == INSERT  # judged as a first NAV, not as a +10,000,000% move
    assert _events(result, EV_RESOLVE) == []  # a first-NAV item is never released automatically


def test_open_first_nav_item_from_earlier_run():
    item = OpenItem(5, CODE, R_FIRST_NAV, None, None)
    result = _run([(str(CODE), "0.2000", DAY)], open_items={(CODE, R_FIRST_NAV): item})
    (d,) = result.decisions
    assert d.reason == R_FIRST_NAV
    assert d.item == 5  # joins the open item
    assert _events(result, EV_OPEN) == []

    result = _run([(str(CODE), "12.0000", DAY)], open_items={(CODE, R_FIRST_NAV): item})
    assert result.decisions[0].outcome == INSERT
    assert _events(result, EV_RESOLVE) == []


# --- 8.3.3 late rows: checked against both stored neighbours ------------------------------------------------------


def _late(nav_text: str, s: str | None, n: str, **kw):
    previous = {(CODE, D1): (D0, Decimal(s))} if s is not None else {}
    following = {(CODE, D1): (D2, Decimal(n))}
    return _run([(str(CODE), nav_text, D1)], previous=previous, following=following, **kw)


def test_late_row_passing_both_neighbours_loads():
    assert _late("115", "100", "100").decisions[0].outcome == INSERT


def test_late_row_failing_previous_is_quarantined():
    d = _late("125", "100", "100").decisions[0]
    assert d.outcome == QUARANTINE and d.reason == R_DAY_CHANGE


def test_late_row_failing_next_is_quarantined():
    # +10% against S passes; -21.43% against N fails.
    d = _late("110", "100", "140").decisions[0]
    assert d.outcome == QUARANTINE and d.reason == R_DAY_CHANGE


def test_late_row_with_only_a_next_neighbour_is_not_a_first_nav():
    d = _late("0.5", None, "100").decisions[0]
    assert d.outcome == QUARANTINE and d.reason == R_DAY_CHANGE
    assert _late("99", None, "100").decisions[0].outcome == INSERT


def test_late_row_ignores_open_jump_q():
    # S on D0 = 100, open jump Q = 150 dated between S and the row, N on D3 = 100. The row passes S and N but fails
    # against Q. Rule 2 does not use Q, so the row loads and the item is neither resolved nor marked.
    item = OpenItem(42, CODE, R_DAY_CHANGE, None, QRow(D1, Decimal("150"), quarantine_id=900))
    result = _run(
        [(str(CODE), "101", D2)],
        previous={(CODE, D2): (D0, Decimal("100"))},
        following={(CODE, D2): (D3, Decimal("100"))},
        open_items={(CODE, R_DAY_CHANGE): item},
    )
    assert result.decisions[0].outcome == INSERT
    assert _events(result, EV_RESOLVE) == [] and _events(result, EV_MARK) == []
    assert result.releases == []


def test_amfi_correction_is_checked_against_both_neighbours():
    kw = {
        "existing": {(CODE, D1): Decimal("100")},
        "previous": {(CODE, D1): (D0, Decimal("100"))},
        "following": {(CODE, D1): (D2, Decimal("100"))},
    }
    d = _run([(str(CODE), "101", D1)], **kw).decisions[0]
    assert d.outcome == CORRECT and d.old_nav == Decimal("100")
    d = _run([(str(CODE), "130", D1)], **kw).decisions[0]
    assert d.outcome == QUARANTINE and d.reason == R_DAY_CHANGE


# --- 8.3.5 confirming or rejecting a jump (worked examples, in one run) -------------------------------------------


def _cascade(category: str, s: str, navs: list[str]) -> ValidationResult:
    dates = [D1, D2, D3][: len(navs)]
    return _run([(str(CODE), n, d) for n, d in zip(navs, dates, strict=True)], category=category, previous=_s(s))


def _resolutions(result: ValidationResult) -> list[str]:
    return [e.value for e in _events(result, EV_RESOLVE)]


def _marks(result: ValidationResult) -> list[str]:
    return [e.value for e in _events(result, EV_MARK)]


def test_debt_level_shift_is_confirmed():
    result = _cascade("debt", "100.0000", ["92.0000", "92.1000"])
    by_date = _by_date(result)
    assert by_date[D1].outcome == INSERT  # Q loads
    assert by_date[D2].outcome == INSERT  # r loads
    assert _resolutions(result) == [RES_CONFIRMED]


def test_liquid_spike_is_rejected():
    result = _cascade("liquid_mm_overnight", "1000.0000", ["1100.0000", "1000.2000"])
    by_date = _by_date(result)
    assert by_date[D1].outcome == QUARANTINE  # never loaded
    assert by_date[D2].outcome == INSERT
    assert _resolutions(result) == [RES_REJECTED]


def test_unit_error_waits_for_a_person():
    result = _cascade("equity", "25.5000", ["255.0000", "256.1000"])
    by_date = _by_date(result)
    assert by_date[D1].outcome == QUARANTINE and by_date[D2].outcome == QUARANTINE
    assert by_date[D1].item == by_date[D2].item  # r joins the item
    assert _resolutions(result) == []
    assert _marks(result) == [MARK_EXTREME]


def test_exact_doubling_waits_as_extreme_move():
    result = _cascade("equity", "25.0000", ["50.0000", "50.1000"])
    by_date = _by_date(result)
    assert by_date[D1].outcome == QUARANTINE and by_date[D2].outcome == QUARANTINE
    assert by_date[D1].item == by_date[D2].item
    assert _resolutions(result) == []
    assert _marks(result) == [MARK_EXTREME]


def test_exact_halving_waits_as_extreme_move():
    result = _cascade("equity", "40.0000", ["20.0000", "20.0200"])
    assert [d.outcome for d in result.decisions] == [QUARANTINE, QUARANTINE]
    assert _resolutions(result) == []
    assert _marks(result) == [MARK_EXTREME]


@pytest.mark.parametrize(
    "s, q, r",
    [
        ("40.0000", "20.0040", "20.0100"),  # Q / S = 0.5001
        ("25.0000", "49.7500", "49.8000"),  # Q / S = 1.99
    ],
)
def test_jump_strictly_inside_half_and_double_is_confirmed(s, q, r):
    result = _cascade("equity", s, [q, r])
    assert [d.outcome for d in result.decisions] == [INSERT, INSERT]
    assert _resolutions(result) == [RES_CONFIRMED]


def test_next_nav_passing_both_leaves_item_open_as_ambiguous():
    # S 100, Q 121 (+21% fails); r 110 is +10% against S and -9.09% against Q: passes both.
    result = _cascade("equity", "100", ["121", "110"])
    by_date = _by_date(result)
    assert by_date[D1].outcome == QUARANTINE  # Q is not loaded
    assert by_date[D2].outcome == INSERT
    assert _resolutions(result) == []
    assert _marks(result) == [MARK_AMBIGUOUS]


def test_failing_both_becomes_new_q_and_earlier_rows_stay_unloaded():
    # S 100; 130 fails (Q); 170 fails against S and against Q (+30.77%) so it becomes the new Q; 171 fails against S,
    # passes against 170, and 170 / 100 = 1.7, so 170 and 171 load while 130 stays unloaded.
    result = _cascade("equity", "100", ["130", "170", "171"])
    by_date = _by_date(result)
    assert by_date[D1].outcome == QUARANTINE
    assert by_date[D2].outcome == INSERT
    assert by_date[D3].outcome == INSERT
    assert by_date[D1].item == by_date[D2].item
    assert _resolutions(result) == [RES_CONFIRMED]


# --- 8.3.5 across runs: Q comes from an open item recorded earlier -------------------------------------------------


def _open_q(nav: str, q_date: date = D1) -> dict:
    return {(CODE, R_DAY_CHANGE): OpenItem(42, CODE, R_DAY_CHANGE, None, QRow(q_date, Decimal(nav), quarantine_id=900))}


def test_confirmation_releases_row_from_earlier_run():
    result = _run([(str(CODE), "92.1000", D2)], category="debt", previous=_s("100.0000"), open_items=_open_q("92.0000"))
    assert result.decisions[0].outcome == INSERT
    assert result.releases == [Release(CODE, D1, Decimal("92.0000"), 900)]
    resolves = _events(result, EV_RESOLVE)
    assert [(e.item, e.value) for e in resolves] == [(42, RES_CONFIRMED)]


def test_rejection_of_row_from_earlier_run():
    result = _run(
        [(str(CODE), "1000.2000", D2)],
        category="liquid_mm_overnight",
        previous=_s("1000.0000"),
        open_items=_open_q("1100.0000"),
    )
    assert result.decisions[0].outcome == INSERT
    assert result.releases == []
    assert [(e.item, e.value) for e in _events(result, EV_RESOLVE)] == [(42, RES_REJECTED)]


def test_extreme_move_from_earlier_run_joins_item():
    result = _run([(str(CODE), "50.1000", D2)], category="equity", previous=_s("25.0000"), open_items=_open_q("50"))
    (d,) = result.decisions
    assert d.outcome == QUARANTINE and d.item == 42
    assert result.releases == []
    assert _marks(result) == [MARK_EXTREME]


def test_q_dated_before_s_is_not_used():
    # Q on D0 is older than S on D1, so the row is judged against S alone (rule 3).
    result = _run(
        [(str(CODE), "92.1000", D2)],
        category="debt",
        previous={(CODE, D2): (D1, Decimal("100"))},
        open_items=_open_q("92.0000", q_date=D0),
    )
    (d,) = result.decisions
    assert d.outcome == QUARANTINE and d.reason == R_DAY_CHANGE and d.item == 42
    assert result.releases == [] and _resolutions(result) == []


# --- 8.3.6 one open item per scheme and reason -------------------------------------------------------------------


def test_second_quarantined_row_joins_the_same_item():
    result = _run([(str(CODE), "0", D1), (str(CODE), "-1", D2)])
    a, b = result.decisions
    assert a.reason == b.reason == R_NOT_POSITIVE
    assert a.item is not None and a.item == b.item
    assert len(_events(result, EV_OPEN)) == 1


def test_quarantined_row_joins_item_open_from_earlier_run():
    item = OpenItem(77, CODE, R_NOT_POSITIVE, None, None)
    result = _run([(str(CODE), "0", DAY)], open_items={(CODE, R_NOT_POSITIVE): item})
    assert result.decisions[0].item == 77
    assert _events(result, EV_OPEN) == []


def test_different_reasons_open_different_items():
    result = _run([(str(CODE), "0", D1), (str(CODE), "10", TODAY + timedelta(days=1))])
    a, b = result.decisions
    assert {a.reason, b.reason} == {R_NOT_POSITIVE, R_FUTURE}
    assert a.item != b.item
    assert len(_events(result, EV_OPEN)) == 2


def test_rows_without_a_code_get_one_item_per_distinct_line():
    result = _run([("ABC", "10", DAY), ("XYZ", "10", DAY)])
    a, b = result.decisions
    assert a.reason == b.reason == R_NO_CODE
    assert a.item != b.item
    assert len(_events(result, EV_OPEN)) == 2


def test_day_change_rows_of_one_scheme_share_an_item():
    result = _cascade("equity", "100", ["130", "170"])
    a, b = result.decisions
    assert a.item == b.item
    assert len(_events(result, EV_OPEN)) == 1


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
    assert sorted(d.outcome for d in decisions) == sorted([INSERT, UNCHANGED])


# --- 8.4 whole-load hold rule ----------------------------------------------------------------------------------


def _weekdays_before(day: date, n: int) -> list[date]:
    out, d = [], day - timedelta(days=1)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out


WORKED_COUNTS = [7790, 7802, 7795, 7810, 7801, 7798, 7805, 7812, 7807, 7800]  # METRICS.md 8.4, B = 7801.5


def _worked_stored(today: date = TODAY, file_day: date = DAY) -> dict[date, int]:
    stored = dict(zip(_weekdays_before(file_day, 10), WORKED_COUNTS, strict=True))
    for d in (today - timedelta(days=k) for k in range(1, 31)):  # weekends in the window: liquid funds only
        if d.weekday() >= 5:
            stored[d] = 0
    return stored


@pytest.mark.parametrize(
    "count, held",
    [
        (7795, False),  # worked example: loads
        (6900, True),  # worked example: held
        (7022, False),  # threshold 7021.35
        (7021, True),
        (9000, False),
    ],
)
def test_hold_rule_worked_example(count, held):
    result = hold_check({DAY: count}, _worked_stored(), TODAY)
    assert result.applied is True
    assert result.held is held
    assert result.file_date == DAY


def _flat(n_business: int, count: int = 1000, before: date = DAY) -> dict[date, int]:
    return dict.fromkeys(_weekdays_before(before, n_business), count)


@pytest.mark.parametrize("count, held", [(900, False), (899, True)])
def test_hold_rule_at_90_percent_of_baseline(count, held):
    assert hold_check({DAY: count}, _flat(10), TODAY).held is held


def test_hold_baseline_uses_only_the_10_most_recent_business_dates():
    stored = _flat(10, 1000)  # most recent 10 business dates
    older = _weekdays_before(min(stored), 8)
    stored.update(dict.fromkeys(older, 400))  # still business dates, but older than the 10 most recent
    assert hold_check({DAY: 899}, stored, TODAY).held is True  # B = 1000, not a median that includes 400s
    assert hold_check({DAY: 900}, stored, TODAY).held is False


def test_thin_weekend_and_holiday_dates_do_not_lower_the_baseline():
    # The six most recent stored dates are thin (a holiday week): only liquid funds, plus 20 others.
    thin = [TODAY - timedelta(days=k) for k in range(1, 7)]
    stored = dict.fromkeys(thin, 20)
    stored.update(dict.fromkeys(_weekdays_before(min(thin), 10), 1000))
    result = hold_check({TODAY: 899}, stored, TODAY)
    assert result.applied is True
    assert result.held is True  # B is 1000: thin dates are not business dates


def test_hold_rule_not_applied_with_fewer_than_5_business_dates():
    stored = _flat(4)
    stored.update({TODAY - timedelta(days=k): 3 for k in range(1, 31) if (TODAY - timedelta(days=k)) not in stored})
    result = hold_check({DAY: 10}, stored, TODAY)  # 10 schemes would be held if the rule applied
    assert result.applied is False
    assert result.held is False
    assert result.notes  # the run records why


def test_hold_rule_applies_with_exactly_5_business_dates():
    result = hold_check({DAY: 10}, _flat(5), TODAY)
    assert result.applied is True
    assert result.held is True


def test_hold_rule_not_applied_without_stored_history():
    result = hold_check({DAY: 10}, {}, TODAY)
    assert result.applied is False and result.held is False


def test_hold_window_is_today_minus_30_to_today_minus_1():
    stored = _flat(4, before=TODAY)
    stored[TODAY - timedelta(days=31)] = 1000  # outside the window
    stored[TODAY] = 1000  # today is outside the window
    assert hold_check({DAY: 10}, stored, TODAY).applied is False
    stored[TODAY - timedelta(days=30)] = 1000  # the window's first day
    assert hold_check({DAY: 10}, stored, TODAY).applied is True


def test_weekend_night_uses_previous_business_date():
    sunday = date(2026, 12, 20)
    friday, saturday = date(2026, 12, 18), date(2026, 12, 19)
    assert (sunday.weekday(), friday.weekday(), saturday.weekday()) == (6, 4, 5)
    stored = _flat(10, 1000, before=saturday)  # includes Friday, already stored
    result = hold_check({friday: 1000, saturday: 3}, stored, sunday)
    assert result.held is False
    assert result.file_date == friday
    assert any(str(saturday) in n and "3" in n for n in result.notes)  # thin date after D recorded with its count


def test_file_with_only_thin_dates_is_held():
    result = hold_check({DAY: 50, PREV_DAY: 20}, _flat(10, 1000, before=PREV_DAY), TODAY)
    assert result.file_date is None
    assert result.held is True


def test_future_dates_in_file_are_ignored_by_hold_rule():
    result = hold_check({TODAY + timedelta(days=1): 1000, DAY: 850}, _flat(10, 1000), TODAY)
    assert result.file_date == DAY
    assert result.held is True


def test_partial_upload_with_full_previous_date_is_not_held():
    # METRICS.md 8.5.1: fewer than 10% of schemes on the newest date -> thin; the previous business date is D.
    result = hold_check({DAY: 60, PREV_DAY: 1000}, _flat(10, 1000, before=PREV_DAY), TODAY)
    assert result.file_date == PREV_DAY
    assert result.held is False


def test_file_business_counts_exclude_liquid_and_money_market(samples_dir):
    from pipeline.load import file_business_counts

    parsed = amfi.parse((samples_dir / "navall_sample.txt").read_bytes())
    counts = file_business_counts(parsed)
    # 16-Dec-2026 rows outside the liquid class: 4 children's, 5 large cap, 2 index, 2 ELSS. The 2 liquid rows are out.
    assert counts[DAY] == 13
    assert counts.get(date(2008, 10, 2), 0) == 0  # only a liquid scheme on that date
