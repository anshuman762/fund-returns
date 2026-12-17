"""Unit tests for engine/metrics.py, written from METRICS.md 1.2.1 §0, §1, §2 and §4 with hand-sized examples.

Expected values are either exact dates and counts read off the rulebook, the rulebook's own worked examples, or
closed-form cases (a single cash flow held 365 days). Nothing here imports expert/.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from engine import metrics as m


def d(text: str) -> int:
    """ISO date as an engine day number."""
    return int(m.to_days([text])[0])


def iso(day: int | np.integer) -> str:
    return m.to_date(int(day)).isoformat()


def series(points: dict[str, float]) -> pd.Series:
    return pd.Series(list(points.values()), index=pd.to_datetime(list(points.keys())), dtype=float)


def npv(rate: float, dates: list[date], amounts: list[float]) -> float:
    """§4 step 4, written out directly: Σ CFₖ / (1 + r) ^ ((dₖ − d₀) / 365)."""
    d0 = dates[0]
    return sum(a / (1.0 + rate) ** ((x - d0).days / 365) for x, a in zip(dates, amounts, strict=True))


# ----------------------------------------------------------------------------------------------------------------------
# §0.4 calendar offsets
# ----------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "months", "expected"),
    [
        ("2024-03-31", 1, "2024-02-29"),  # leap year: clipped to 29 Feb
        ("2023-03-31", 1, "2023-02-28"),  # common year: clipped to 28 Feb
        ("2024-02-29", 12, "2023-02-28"),  # 29 Feb − 1 year
        ("2024-02-29", 48, "2020-02-29"),  # 29 Feb − 4 years: a leap day exists
        ("2024-05-31", 1, "2024-04-30"),
        ("2024-01-15", 1, "2023-12-15"),  # across a year boundary
        ("2024-12-31", 6, "2024-06-30"),
        ("2024-08-31", 6, "2024-02-29"),
        ("2024-03-01", 1, "2024-02-01"),
        ("2024-12-16", 36, "2021-12-16"),
    ],
)
def test_minus_months_same_day_clipped_to_month_end(start: str, months: int, expected: str) -> None:
    assert iso(m.minus_months(d(start), months)) == expected


def test_minus_months_vectorised_matches_scalar() -> None:
    starts = ["2024-03-31", "2023-03-31", "2024-02-29", "2024-01-15"]
    out = m.minus_months(m.to_days(starts), 1)
    assert [iso(x) for x in out] == ["2024-02-29", "2023-02-28", "2024-01-29", "2023-12-15"]


@pytest.mark.parametrize(
    ("metric", "as_of", "expected"),
    [
        ("abs_1w", "2024-03-10", "2024-03-03"),  # 1 week = 7 calendar days
        ("abs_1w", "2024-03-03", "2024-02-25"),
        ("abs_1m", "2024-03-31", "2024-02-29"),
        ("abs_3m", "2024-05-31", "2024-02-29"),
        ("abs_6m", "2024-08-31", "2024-02-29"),
        ("cagr_1y", "2024-02-29", "2023-02-28"),
        ("cagr_3y", "2024-12-16", "2021-12-16"),
        ("cagr_5y", "2024-02-29", "2019-02-28"),
        ("sip_xirr_1y", "2024-12-16", "2023-12-16"),
        ("sip_xirr_3y", "2024-02-29", "2021-02-28"),
    ],
)
def test_period_start(metric: str, as_of: str, expected: str) -> None:
    assert iso(m.period_start(np.array([d(as_of)]), metric)[0]) == expected


def test_period_start_unknown_metric_raises() -> None:
    with pytest.raises(ValueError):
        m.period_start(np.array([d("2024-01-01")]), "cagr_2y")


# ----------------------------------------------------------------------------------------------------------------------
# §0.3 the lookup rule
# ----------------------------------------------------------------------------------------------------------------------


def _panel_one(points: dict[str, float]) -> m.NavPanel:
    return m.NavPanel.from_series(series(points))


def test_lookup_rule_cases() -> None:
    panel = _panel_one({"2024-01-01": 100.0, "2024-01-15": 110.0})
    pos = np.zeros(6, np.int64)
    asked = m.to_days(["2024-01-15", "2024-01-08", "2024-01-09", "2023-12-31", "2024-01-01", "2024-01-22"])
    idx, reason = m.lookup(panel, pos, asked)
    # 1. a NAV on the day is used
    assert idx[0] == 1 and reason[0] is None
    # 2./3. exactly 7 days before is used (not stale)
    assert idx[1] == 0 and reason[1] is None
    # 3. 8 days before is stale
    assert idx[2] == -1 and reason[2] == m.STALE_START
    # 4. nothing on or before: insufficient history
    assert idx[3] == -1 and reason[3] == m.INSUFFICIENT_HISTORY
    assert idx[4] == 0 and reason[4] is None
    # 7 days after the last NAV: still usable
    assert idx[5] == 1 and reason[5] is None


def test_abs_1w_uses_nav_exactly_7_days_before() -> None:
    navs = series({"2024-01-01": 100.0, "2024-01-15": 110.0})
    # as_of 2024-01-08: start 2024-01-01 exactly (NAV on the day)
    r = m.absolute_return(series({"2024-01-01": 100.0, "2024-01-08": 105.0}), "2024-01-08", "abs_1w")
    assert r.value == pytest.approx(0.05, rel=1e-12) and r.start_date == date(2024, 1, 1) and r.days == 7
    # end NAV via lookup on a date with no NAV: as_of 2024-01-08 → end NAV 2024-01-01 → 0 return
    r = m.absolute_return(navs, "2024-01-08", "abs_1w")
    assert r.value == 0.0 and r.end_date == date(2024, 1, 1)


def test_start_exactly_7_days_stale_gap_is_used_8_is_stale() -> None:
    navs = series({"2023-12-25": 90.0, "2024-01-01": 100.0, "2024-01-15": 120.0, "2024-01-16": 121.0})
    # abs_1m on 2024-02-08 → start 2024-01-08; last NAV on or before is 2024-01-01 (7 days): used.
    navs2 = series({"2024-01-01": 100.0, "2024-02-08": 103.0, "2024-02-09": 104.0})
    r = m.absolute_return(navs2, "2024-02-08", "abs_1m")
    assert r.reason is None and r.start_date == date(2024, 1, 1) and r.start_requested == date(2024, 1, 8)
    assert r.value == pytest.approx(0.03, rel=1e-12)
    assert r.days == 38  # days between the NAV dates actually used
    # abs_1m on 2024-02-09 → start 2024-01-09; last NAV is 2024-01-01 (8 days): stale.
    r = m.absolute_return(navs2, "2024-02-09", "abs_1m")
    assert r.value is None and r.reason == m.STALE_START
    # abs_1w on 2024-01-15 → start 2024-01-08 → 2024-01-01 is exactly 7 days before: used, 20%.
    r = m.absolute_return(navs, "2024-01-15", "abs_1w")
    assert r.reason is None and r.value == pytest.approx(0.2, rel=1e-12)
    # abs_1w on 2024-01-16 → start 2024-01-09 → 2024-01-01 is 8 days before: stale.
    r = m.absolute_return(navs, "2024-01-16", "abs_1w")
    assert r.value is None and r.reason == m.STALE_START


def test_end_null_takes_precedence() -> None:
    navs = series({"2024-01-01": 100.0, "2024-03-01": 101.0})
    r = m.absolute_return(navs, "2024-02-20", "abs_1m")  # end lookup: 2024-01-01 is 50 days before 2024-02-20
    assert r.value is None and r.reason == m.STALE_START
    r = m.absolute_return(navs, "2023-12-01", "abs_1m")  # before the first NAV
    assert r.value is None and r.reason == m.INSUFFICIENT_HISTORY


# ----------------------------------------------------------------------------------------------------------------------
# §1 and §2 worked examples
# ----------------------------------------------------------------------------------------------------------------------


def test_absolute_return_worked_example() -> None:
    navs = series({"2024-01-01": 100.0, "2024-02-01": 104.25})
    r = m.absolute_return(navs, "2024-02-01", "abs_1m")
    assert r.value == pytest.approx(0.0425, rel=1e-12)
    assert (r.start_nav, r.end_nav) == (100.0, 104.25)


def test_cagr_worked_example_uses_actual_nav_dates() -> None:
    # §2: NAV 100 on 2021-12-15, 150 on 2024-12-16, days = 1097, 14.4432…%. cagr_3y from 2024-12-16 asks for
    # 2021-12-16, which has no NAV, so the lookup rule uses 2021-12-15.
    navs = series({"2021-12-15": 100.0, "2024-12-16": 150.0})
    r = m.cagr(navs, "2024-12-16", "cagr_3y")
    assert r.days == 1097
    assert r.start_date == date(2021, 12, 15) and r.start_requested == date(2021, 12, 16)
    assert r.value == pytest.approx(1.5 ** (365 / 1097) - 1, rel=1e-12)
    assert f"{r.value:.6f}" == "0.144432"


def test_cagr_scheme_under_one_year_is_insufficient_history() -> None:
    navs = series({"2024-01-02": 10.0, "2024-12-16": 12.0})
    for metric in m.CAGR_PERIODS:
        r = m.cagr(navs, "2024-12-16", metric)
        assert r.value is None and r.reason == m.INSUFFICIENT_HISTORY


def test_cagr_exactly_365_days_equals_absolute_return() -> None:
    navs = series({"2023-01-02": 100.0, "2024-01-02": 112.5})  # 2023 is not a leap year: 365 days
    r = m.cagr(navs, "2024-01-02", "cagr_1y")
    assert r.days == 365
    assert r.value == 112.5 / 100.0 - 1


def test_wrong_metric_family_raises() -> None:
    navs = series({"2024-01-01": 1.0})
    with pytest.raises(ValueError):
        m.absolute_return(navs, "2024-01-01", "cagr_1y")
    with pytest.raises(ValueError):
        m.cagr(navs, "2024-01-01", "abs_1m")
    with pytest.raises(ValueError):
        m.sip_xirr(navs, "2024-01-01", "cagr_1y")


def test_empty_series_is_insufficient_history() -> None:
    r = m.compute_metric(pd.Series([], dtype=float, index=pd.DatetimeIndex([])), "2024-01-01", "cagr_1y")
    assert r.value is None and r.reason == m.INSUFFICIENT_HISTORY


# ----------------------------------------------------------------------------------------------------------------------
# §4 SIP schedule
# ----------------------------------------------------------------------------------------------------------------------


def test_sip_schedule_13_instalments_when_as_of_is_the_first() -> None:
    sched, real = m.sip_schedule(np.array([d("2024-12-01")]), 1)
    got = [iso(x) for x, ok in zip(sched[0], real[0], strict=True) if ok]
    assert len(got) == 13
    assert got[0] == "2023-12-01" and got[-1] == "2024-12-01"
    assert got == [f"{y}-{mo:02d}-01" for y, mo in [(2023, 12)] + [(2024, k) for k in range(1, 13)]]


def test_sip_schedule_12_instalments_otherwise() -> None:
    sched, real = m.sip_schedule(np.array([d("2024-12-16"), d("2024-12-31"), d("2024-12-02")]), 1)
    for row_s, row_r in zip(sched, real, strict=True):
        got = [iso(x) for x, ok in zip(row_s, row_r, strict=True) if ok]
        assert len(got) == 12
        assert got[0] == "2024-01-01" and got[-1] == "2024-12-01"


def test_sip_schedule_3_years() -> None:
    _, real = m.sip_schedule(np.array([d("2024-03-01"), d("2024-03-02")]), 3)
    assert real[0].sum() == 37 and real[1].sum() == 36


def _business_days(start: str, end: str, growth: float = 0.0004, base: float = 10.0) -> pd.Series:
    """NAVs on weekdays only, compounding by ``growth`` per NAV."""
    days = pd.bdate_range(start, end)
    return pd.Series(base * (1 + growth) ** np.arange(len(days)), index=days)


def test_sip_cash_flows_dated_on_nav_date_bought_at() -> None:
    navs = _business_days("2023-06-01", "2024-12-16")
    as_of = "2024-12-16"  # a Monday
    r = m.sip_xirr(navs, as_of, "sip_xirr_1y")
    assert r.reason is None and r.instalments == 12

    # Rebuild the SIP by hand from §4: 1st of Jan..Dec 2024, buy at the NAV on that day or the next NAV date.
    scheduled = [date(2024, k, 1) for k in range(1, 13)]
    bought = [navs.index[navs.index >= pd.Timestamp(s)][0].date() for s in scheduled]
    assert any(b != s for b, s in zip(bought, scheduled, strict=True))  # some 1sts fall on weekends
    units = sum(10_000 / navs[pd.Timestamp(b)] for b in bought)
    final_value = units * navs[pd.Timestamp(as_of)]
    assert r.total_invested == 120_000
    assert r.final_value == pytest.approx(final_value, rel=1e-12)
    assert r.absolute_gain == pytest.approx(final_value - 120_000, rel=1e-9)
    assert r.start_date == bought[0]

    flows_dates = [*bought, date(2024, 12, 16)]
    flows = [-10_000.0] * 12 + [final_value]
    # The result is a root of §4 step 4 on the bought dates: the NPV changes sign within ±1e-10 of it.
    assert npv(r.value - 1e-10, flows_dates, flows) * npv(r.value + 1e-10, flows_dates, flows) < 0
    # ... and not a root on the scheduled dates (the rejected reading).
    sched_dates = [*scheduled, date(2024, 12, 16)]
    assert npv(r.value - 1e-10, sched_dates, flows) * npv(r.value + 1e-10, sched_dates, flows) > 0
    assert m.xirr(flows_dates, flows) == r.value


def test_sip_13_instalments_when_as_of_is_the_first() -> None:
    navs = _business_days("2023-06-01", "2024-12-02")
    r = m.sip_xirr(navs, "2024-11-01", "sip_xirr_1y")  # a Friday with a NAV
    assert r.reason is None and r.instalments == 13 and r.total_invested == 130_000


def test_sip_next_nav_has_no_staleness_limit() -> None:
    # The 2024-03-01 instalment buys at the next NAV, 20 days later.
    navs = _business_days("2023-06-01", "2024-12-16")
    navs = navs[(navs.index < "2024-03-01") | (navs.index > "2024-03-20")]
    r = m.sip_xirr(navs, "2024-12-16", "sip_xirr_1y")
    assert r.reason is None and r.instalments == 12


def test_sip_scheme_younger_than_period_is_insufficient_history() -> None:
    navs = _business_days("2023-12-18", "2024-12-16")  # first NAV after as_of − 1 year (2023-12-16)
    r = m.sip_xirr(navs, "2024-12-16", "sip_xirr_1y")
    assert r.value is None and r.reason == m.INSUFFICIENT_HISTORY
    # one NAV on or before as_of − 1 year is enough (a stale start does not matter for SIP)
    older = pd.concat([pd.Series([10.0], index=pd.to_datetime(["2023-11-01"])), navs])
    r = m.sip_xirr(older, "2024-12-16", "sip_xirr_1y")
    assert r.reason is None and r.value is not None
    r = m.sip_xirr(navs, "2024-12-16", "sip_xirr_3y")
    assert r.value is None and r.reason == m.INSUFFICIENT_HISTORY


def test_sip_no_root_in_bracket() -> None:
    # The NAV multiplies 10^6 times in a year: the SIP rate is far above the upper bracket end (1000%).
    days = pd.bdate_range("2023-11-01", "2024-12-16")
    navs = pd.Series(np.geomspace(1.0, 1e6, len(days)), index=days)
    r = m.sip_xirr(navs, "2024-12-16", "sip_xirr_1y")
    assert r.value is None and r.reason == m.XIRR_NO_ROOT


def test_sip_as_of_without_nav_beyond_7_days_is_stale() -> None:
    navs = _business_days("2023-06-01", "2024-11-29")
    r = m.sip_xirr(navs, "2024-12-16", "sip_xirr_1y")
    assert r.value is None and r.reason == m.STALE_START


# ----------------------------------------------------------------------------------------------------------------------
# §4 steps 4 and 5: XIRR
# ----------------------------------------------------------------------------------------------------------------------


def test_xirr_single_instalment_held_365_days_equals_period_return() -> None:
    rate = m.xirr(["2023-01-02", "2024-01-02"], [-10_000.0, 11_000.0])
    assert rate is not None and abs(rate - 0.1) < 1e-10
    rate = m.xirr(["2024-01-02", "2025-01-01"], [-10_000.0, 8_000.0])  # 365 days across 29 Feb
    assert rate is not None and abs(rate - (-0.2)) < 1e-10


def test_xirr_single_instalment_two_years() -> None:
    rate = m.xirr(["2021-01-01", "2022-12-31"], [-100.0, 121.0])  # 729 days, not exactly 2 years
    assert rate is not None and abs(rate - (1.21 ** (365 / 729) - 1)) < 1e-10


def test_xirr_worked_example() -> None:
    # §4 worked example: 24.07%.
    units = 10_000 / 10.0 + 10_000 / 11.0 + 10_000 / 9.5
    value = units * 10.5
    assert f"{value:.2f}" == "31098.09"
    rate = m.xirr(["2024-01-01", "2024-02-01", "2024-03-01", "2024-04-01"], [-10_000.0, -10_000.0, -10_000.0, value])
    assert rate is not None and f"{rate * 100:.2f}" == "24.07"


@pytest.mark.parametrize(
    "amounts",
    [
        [-100.0, -50.0],  # all outflows
        [100.0, 50.0],  # all inflows
        [-100.0, 100_000.0],  # 99900% in a year: above the bracket
        [-100.0, 0.5],  # −99.5%: below the bracket
    ],
)
def test_xirr_no_root_in_bracket(amounts: list[float]) -> None:
    assert m.xirr(["2023-01-02", "2024-01-02"], amounts) is None
    years = np.array([[0.0, 1.0]])
    assert np.isnan(m.xirr_matrix(years, np.array([amounts]))[0])


def test_xirr_all_flows_on_one_date_is_null() -> None:
    assert m.xirr(["2024-01-01", "2024-01-01"], [-100.0, 101.0]) is None


@pytest.mark.parametrize("root", [-0.5, -0.03, 0.0, 0.07, 0.1234567, 1.5, 8.0])
def test_xirr_matrix_within_bracket_width(root: float) -> None:
    years = np.array([[0.0, 1.0], [0.0, 2.0], [0.0, 0.5]])
    flows = np.array([[-1.0, (1 + root) ** t] for t in (1.0, 2.0, 0.5)])
    out = m.xirr_matrix(years, flows)
    assert np.all(np.abs(out - root) < 1e-10)


def test_xirr_matrix_rows_are_independent() -> None:
    years = np.array([[0.0, 1.0, 0.0], [0.0, 1.0, 2.0], [0.0, 1.0, 0.0]])
    flows = np.array([[-1.0, 1.1, 0.0], [-1.0, -1.0, 2.5], [-1.0, -1.0, 0.0]])
    together = m.xirr_matrix(years, flows)
    alone = np.array([m.xirr_matrix(years[i : i + 1], flows[i : i + 1])[0] for i in range(3)])
    np.testing.assert_array_equal(together, alone)
    assert abs(together[0] - 0.1) < 1e-10 and np.isnan(together[2])


def test_bisection_count_matches_width() -> None:
    span = 10.99
    assert span / 2**m._BISECTIONS < 1e-10 <= span / 2 ** (m._BISECTIONS - 1)


# ----------------------------------------------------------------------------------------------------------------------
# NavPanel input checks
# ----------------------------------------------------------------------------------------------------------------------


def test_duplicate_date_raises() -> None:
    with pytest.raises(ValueError, match="more than one NAV"):
        m.NavPanel.from_arrays([1, 1], m.to_days(["2024-01-01", "2024-01-01"]), [10.0, 10.0])
    with pytest.raises(ValueError, match="more than one NAV"):
        m.NavPanel.from_series(series({"2024-01-01": 1.0}).pipe(lambda s: pd.concat([s, s])))


def test_duplicate_date_raises_even_if_unsorted() -> None:
    with pytest.raises(ValueError, match="more than one NAV"):
        m.NavPanel.from_arrays(
            [2, 1, 2, 1], m.to_days(["2024-01-02", "2024-01-01", "2024-01-02", "2024-01-03"]), [1.0] * 4
        )


@pytest.mark.parametrize("bad", [0.0, -1.0, math.nan, math.inf])
def test_nav_not_positive_raises(bad: float) -> None:
    with pytest.raises(ValueError, match="greater than 0"):
        m.NavPanel.from_arrays([1, 1], m.to_days(["2024-01-01", "2024-01-02"]), [10.0, bad])


def test_same_date_in_two_schemes_is_fine() -> None:
    panel = m.NavPanel.from_arrays([2, 1], m.to_days(["2024-01-01", "2024-01-01"]), [2.0, 1.0])
    assert panel.codes.tolist() == [1, 2] and panel.navs.tolist() == [1.0, 2.0]


def test_unknown_scheme_raises() -> None:
    panel = m.NavPanel.from_arrays([1], m.to_days(["2024-01-01"]), [1.0])
    with pytest.raises(KeyError):
        m.compute_many(panel, [2], ["2024-01-01"], ["abs_1m"])


def test_compute_many_does_not_mix_schemes() -> None:
    # Scheme 1 starts after scheme 2's NAVs; its lookups must never land in scheme 2's rows.
    a = _business_days("2024-06-03", "2024-12-16", base=10.0)
    b = _business_days("2020-01-01", "2024-05-31", base=99.0)
    frame = pd.concat(
        [
            pd.DataFrame({"scheme_code": 1, "nav_date": a.index, "nav": a.to_numpy()}),
            pd.DataFrame({"scheme_code": 2, "nav_date": b.index, "nav": b.to_numpy()}),
        ]
    )
    panel = m.NavPanel.from_frame(frame)
    out = m.compute_many(panel, [1, 2], ["2024-12-16", "2024-12-16"], ["cagr_1y", "abs_1m"])
    by = {(r.scheme_code, r.metric): r for r in out.itertuples()}
    assert by[(1, "cagr_1y")].reason == m.INSUFFICIENT_HISTORY
    assert by[(2, "abs_1m")].reason == m.STALE_START  # scheme 2's last NAV is 2024-05-31
    ok = by[(1, "abs_1m")]
    assert not isinstance(ok.reason, str) and ok.value == pytest.approx(a.iloc[-1] / a["2024-11-15"] - 1, rel=1e-12)


def test_as_of_day_helpers_round_trip() -> None:
    for text in ["1970-01-01", "2000-02-29", "2024-12-16"]:
        assert iso(d(text)) == text
    assert m.to_date(d("2024-12-16") + 1) == date(2024, 12, 16) + timedelta(days=1)
