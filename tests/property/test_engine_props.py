"""Property tests for engine/metrics.py (METRICS.md 1.3.0 §0, §1, §2, §4).

- A constant NAV series gives a return of 0 for every metric that has data, and SIP totals with a final value equal
  to the amount invested exactly.
- Multiplying every NAV by a constant changes no return.
- Exactly 365 days between the NAVs used: CAGR equals the absolute return.
- The one-scheme Series path and the vectorised many-scheme path give the same results.
- XIRR recovers a known single-period rate to within the bisection width.
"""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from engine import metrics as m

FAST = settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])

POINT_METRICS = (*m.ABSOLUTE_PERIODS, *m.CAGR_PERIODS)


@st.composite
def nav_series(draw: st.DrawFn, min_years: float = 0.2, max_years: float = 6.5) -> pd.Series:
    """A NAV history with random gaps (weekends, holidays, outages) and random positive NAVs."""
    start = draw(st.dates(min_value=date(2005, 1, 1), max_value=date(2018, 12, 31)))
    n_days = int(draw(st.floats(min_value=min_years, max_value=max_years)) * 365)
    seed = draw(st.integers(min_value=0, max_value=2**32 - 1))
    rng = np.random.default_rng(seed)
    keep_p = draw(st.sampled_from([1.0, 0.7, 0.3]))
    keep = rng.random(n_days) < keep_p
    keep[0] = True
    keep[-1] = True
    days = pd.DatetimeIndex([pd.Timestamp(start) + pd.Timedelta(days=int(i)) for i in np.flatnonzero(keep)])
    log_returns = rng.normal(0.0003, 0.01, len(days))
    navs = draw(st.floats(min_value=0.5, max_value=5000.0)) * np.exp(np.cumsum(log_returns))
    return pd.Series(navs, index=days)


def _as_of(navs: pd.Series, offset: int) -> date:
    return (navs.index[-1] - pd.Timedelta(days=offset)).date()


# ----------------------------------------------------------------------------------------------------------------------
# constant series
# ----------------------------------------------------------------------------------------------------------------------


@FAST
@given(
    navs=nav_series(),
    level=st.floats(min_value=0.0001, max_value=1e6, allow_nan=False, allow_infinity=False),
    offset=st.integers(0, 10),
)
def test_constant_series_point_returns_are_exactly_zero(navs: pd.Series, level: float, offset: int) -> None:
    flat = pd.Series(level, index=navs.index)
    as_of = _as_of(flat, offset)
    for metric in POINT_METRICS:
        r = m.compute_metric(flat, as_of, metric)
        if r.value is not None:
            assert r.value == 0.0, (metric, r)


@FAST
@given(
    navs=nav_series(min_years=1.1, max_years=4.0),
    level=st.floats(min_value=0.0001, max_value=1e6, allow_nan=False, allow_infinity=False),
)
def test_constant_series_sip_xirr_is_zero_to_bisection_width(navs: pd.Series, level: float) -> None:
    """§4 step 5 defines XIRR as the midpoint of the final bisection bracket (width < 1e-10) in (−0.99, 10). 0 is
    not one of the bracket points, so a flat series gives a rate within the final bracket of 0, which displays as
    0.00%; see also the zero-value rule in §0.5."""
    flat = pd.Series(level, index=navs.index)
    as_of = flat.index[-1].date()
    for metric in m.SIP_PERIODS:
        r = m.compute_metric(flat, as_of, metric)
        if r.value is not None:
            assert abs(r.value) < 1e-10, (metric, r)
            assert r.final_value is not None and r.final_value == r.total_invested, (metric, r)  # exactly


@FAST
@given(
    navs=nav_series(min_years=0.2, max_years=6.5),
    level=st.floats(min_value=0.0001, max_value=1e6, allow_nan=False, allow_infinity=False),
    offset=st.integers(0, 40),
)
def test_constant_series_sip_totals_are_exact(navs: pd.Series, level: float, offset: int) -> None:
    """§4 steps 1, 2 and 6 on a flat series: every instalment buys at the final NAV, so whenever totals are reported
    (with a value, or beside a null XIRR: single date, stale instalment, no root) the final value equals the amount
    invested exactly and the gain is exactly 0 (§0.5: an expert 0 passes only an engine 0)."""
    flat = pd.Series(level, index=navs.index)
    as_of = _as_of(flat, -offset)  # on or up to 40 days after the last NAV: some stale_start, some not
    for metric in m.SIP_PERIODS:
        r = m.compute_metric(flat, as_of, metric)
        if r.total_invested is None:
            assert r.final_value is None and r.absolute_gain is None, (metric, r)
            assert r.reason in {m.INSUFFICIENT_HISTORY, m.STALE_START, m.NO_NAV_ON_OR_AFTER}, (metric, r)
            continue
        assert r.final_value == r.total_invested, (metric, r)
        assert r.absolute_gain == 0.0, (metric, r)
        assert r.total_invested == 10_000.0 * r.instalments, (metric, r)


# ----------------------------------------------------------------------------------------------------------------------
# scale invariance
# ----------------------------------------------------------------------------------------------------------------------


def _close(a: float | None, b: float | None, rel: float, abs_: float) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= max(rel * max(abs(a), abs(b)), abs_)


@FAST
@given(
    navs=nav_series(),
    k=st.floats(min_value=1e-3, max_value=1e3, allow_nan=False, allow_infinity=False),
    offset=st.integers(0, 10),
)
def test_scaling_navs_changes_no_point_return(navs: pd.Series, k: float, offset: int) -> None:
    as_of = _as_of(navs, offset)
    for metric in POINT_METRICS:
        a = m.compute_metric(navs, as_of, metric)
        b = m.compute_metric(navs * k, as_of, metric)
        assert a.reason == b.reason and a.days == b.days, metric
        # relative 1e-12; a floor of a few ulps of 1 for returns near 0 (value = ratio − 1).
        assert _close(a.value, b.value, rel=1e-12, abs_=1e-14), (metric, a.value, b.value)


@FAST
@given(
    navs=nav_series(min_years=1.1, max_years=4.0),
    k=st.floats(min_value=1e-3, max_value=1e3, allow_nan=False, allow_infinity=False),
)
def test_scaling_navs_changes_no_sip_xirr(navs: pd.Series, k: float) -> None:
    as_of = navs.index[-1].date()
    for metric in m.SIP_PERIODS:
        a = m.compute_metric(navs, as_of, metric)
        b = m.compute_metric(navs * k, as_of, metric)
        assert a.reason == b.reason and a.instalments == b.instalments, metric
        # Units scale by 1/k and the end NAV by k, so the cash flows match to float rounding; bisection can then
        # differ by at most the final bracket width.
        assert _close(a.value, b.value, rel=1e-12, abs_=1e-10), (metric, a.value, b.value)
        assert _close(a.final_value, b.final_value, rel=1e-12, abs_=0.0)


# ----------------------------------------------------------------------------------------------------------------------
# 365 days: CAGR equals absolute return
# ----------------------------------------------------------------------------------------------------------------------


@FAST
@given(
    start=st.dates(min_value=date(1995, 1, 1), max_value=date(2040, 12, 31)),
    nav0=st.floats(min_value=0.01, max_value=1e5),
    nav1=st.floats(min_value=0.01, max_value=1e5),
)
def test_cagr_over_exactly_365_days_equals_absolute_return(start: date, nav0: float, nav1: float) -> None:
    end = start + timedelta(days=365)
    navs = pd.Series([nav0, nav1], index=pd.to_datetime([start, end]))
    r = m.cagr(navs, end, "cagr_1y")
    if m.to_date(m.period_start(m.to_days([end]), "cagr_1y")[0]) < start:
        # 365 days spanning a 29 February are one day short of a calendar year: as_of − 1 year is before the
        # scheme's first NAV, so §2 shows nothing.
        assert r.value is None and r.reason == m.INSUFFICIENT_HISTORY
        return
    # as_of − 1 year is `start` itself or, across a 29 February at the start, the day after it (lookup finds start).
    assert r.reason is None and r.days == 365 and r.start_date == start
    assert r.value == nav1 / nav0 - 1


# ----------------------------------------------------------------------------------------------------------------------
# Series path equals vectorised path
# ----------------------------------------------------------------------------------------------------------------------


def _same(a: float, b: float | None) -> bool:
    return (b is None and np.isnan(a)) or (b is not None and a == b)


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    schemes=st.lists(nav_series(), min_size=1, max_size=4),
    offsets=st.lists(st.integers(-20, 400), min_size=1, max_size=3),
)
def test_series_path_equals_vectorised_path(schemes: list[pd.Series], offsets: list[int]) -> None:
    frame = pd.concat(
        [
            pd.DataFrame({"scheme_code": 100 + i, "nav_date": s.index, "nav": s.to_numpy()})
            for i, s in enumerate(schemes)
        ]
    )
    panel = m.NavPanel.from_frame(frame.sample(frac=1.0, random_state=0))  # any input order
    codes, as_ofs = [], []
    for i, s in enumerate(schemes):
        for off in offsets:
            codes.append(100 + i)
            as_ofs.append(_as_of(s, off))
    out = m.compute_many(panel, codes, as_ofs, m.METRICS, details=True)
    assert len(out) == len(codes) * len(m.METRICS)
    for row in out.itertuples():
        single = m.compute_metric(schemes[row.scheme_code - 100], row.as_of.date(), row.metric)
        assert _same(row.value, single.value), (row, single)
        assert (row.reason if isinstance(row.reason, str) else None) == single.reason
        if single.value is not None:
            assert _same(row.final_value, single.final_value)
            assert _same(row.start_nav, single.start_nav)


# ----------------------------------------------------------------------------------------------------------------------
# XIRR
# ----------------------------------------------------------------------------------------------------------------------


@FAST
@given(
    rate=st.floats(min_value=-0.95, max_value=9.0),
    days=st.integers(min_value=30, max_value=3650),
    amount=st.floats(min_value=1.0, max_value=1e7),
)
def test_xirr_recovers_single_period_rate(rate: float, days: int, amount: float) -> None:
    final = amount * (1 + rate) ** (days / 365)
    assume(np.isfinite(final) and final > 0)
    got = m.xirr([date(2020, 1, 1), date(2020, 1, 1) + timedelta(days=days)], [-amount, final])
    assert got is not None
    # The final bracket is under 1e-10 wide; allow a little more for float rounding of `final` itself.
    assert abs(got - rate) < 1e-10 + 1e-13 * (1 + abs(rate)) * 365 / days


@FAST
@given(
    flows=st.lists(st.floats(min_value=-1e5, max_value=1e5), min_size=2, max_size=8),
    gaps=st.lists(st.integers(min_value=1, max_value=400), min_size=7, max_size=7),
)
def test_xirr_result_is_bracketed_root_or_null(flows: list[float], gaps: list[int]) -> None:
    dates = [date(2020, 1, 1)]
    for g in gaps[: len(flows) - 1]:
        dates.append(dates[-1] + timedelta(days=g))
    rate = m.xirr(dates, flows)
    years = np.array([[(x - dates[0]).days / 365 for x in dates]])
    cf = np.array([flows])

    def f(r: float) -> float:
        return float(m.xnpv_matrix(np.array([r]), years, cf)[0])

    lo, hi = float(m.XIRR_LOW), float(m.XIRR_HIGH)
    if rate is None:
        assert (f(lo) > 0) == (f(hi) > 0) or not any(flows[1:])
    else:
        assert lo <= rate <= hi
        if f(rate) != 0 and rate not in (lo, hi):
            a, b = f(max(lo, rate - 1e-10)), f(min(hi, rate + 1e-10))
            assert a == 0 or b == 0 or (a > 0) != (b > 0)
