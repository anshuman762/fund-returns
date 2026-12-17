"""Core returns: absolute return, CAGR and SIP XIRR, exactly as METRICS.md §0, §1, §2 and §4 define them.

Two entry points share one implementation:

- Pure functions over one scheme's NAVs (:func:`absolute_return`, :func:`cagr`, :func:`sip_xirr`,
  :func:`compute_metric`): a pandas Series of NAVs indexed by date.
- A vectorised path for the nightly batch (:class:`NavPanel`, :func:`evaluate`, :func:`compute_many`): many schemes
  in one long array, every lookup done with one ``searchsorted``.

No database, network or file access in this module. Arithmetic is float64 (METRICS.md §0.5); results are fractions
(0.125 for 12.50%), never rounded here (rounding is for display only, §0.5).

Readings settled by the owner on 2026-12-17 (METRICS.md 1.2.1 and 1.3.0) are marked **[owner 2026-12-17]**.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from fractions import Fraction

import numpy as np
import pandas as pd

#: The METRICS.md version these formulas implement. Stored on every output row.
METRICS_VERSION = "1.3.0"

#: METRICS.md §0.3 rule 3: a NAV more than this many calendar days before the date asked for is stale.
STALE_DAYS = 7
#: METRICS.md §2 and §4: year length in days.
YEAR_DAYS = 365
#: METRICS.md §4 "Inputs": v1 defaults.
SIP_AMOUNT = 10_000.0
SIP_DAY = 1
#: METRICS.md §4 step 5: bracket (-0.99, 10) and convergence width 1e-10, held as exact fractions.
XIRR_LOW = Fraction(-99, 100)
XIRR_HIGH = Fraction(10)
XIRR_WIDTH = Fraction(1, 10**10)

# Reason codes for a null value. The first two are METRICS.md §0.3 rules 3 and 4.
STALE_START = "stale_start"
INSUFFICIENT_HISTORY = "insufficient_history"
#: §4: an instalment has no NAV on or after its scheduled day (only possible when as_of itself has no NAV).
NO_NAV_ON_OR_AFTER = "no_nav_on_or_after"
#: §4 step 5: the net present value has the same sign at both ends of the bracket, so no root is bracketed.
XIRR_NO_ROOT = "xirr_no_root_in_bracket"
#: §4 (1.3.0): an instalment buys more than STALE_DAYS calendar days after its scheduled day **[owner 2026-12-17]**.
STALE_INSTALMENT = "stale_instalment"
#: §4 (1.3.0): every cash flow falls on one date, so no rate solves step 4; detected before solving
#: **[owner 2026-12-17]**.
XIRR_UNDEFINED_SINGLE_DATE = "xirr_undefined_single_date"

#: §1 periods: ("days", n) or ("months", n). 1 week = 7 calendar days **[owner 2026-12-17]**.
ABSOLUTE_PERIODS: dict[str, tuple[str, int]] = {
    "abs_1w": ("days", 7),
    "abs_1m": ("months", 1),
    "abs_3m": ("months", 3),
    "abs_6m": ("months", 6),
}
#: §2 periods in years.
CAGR_PERIODS: dict[str, int] = {"cagr_1y": 1, "cagr_3y": 3, "cagr_5y": 5}
#: §4 periods in years.
SIP_PERIODS: dict[str, int] = {"sip_xirr_1y": 1, "sip_xirr_3y": 3, "sip_xirr_5y": 5}
#: Every metric name the engine emits (the expert sign-off reads these names).
METRICS: tuple[str, ...] = (*ABSOLUTE_PERIODS, *CAGR_PERIODS, *SIP_PERIODS)

# Day numbers are int64 days since 1970-01-01. Panel keys pack (scheme position, day) into one sortable int64.
_SHIFT = 1 << 19  # days in [-524288, 524288): years 534 to 3405
_STRIDE = 1 << 20

# §4 step 5 bisection on exact dyadic points. Bisecting (-0.99, 10) j times leaves a bracket of 10.99 / 2^j; the
# loop runs while that width is at least 1e-10. Every point visited is LOW + k * (HIGH - LOW) / 2^(J+1) for an
# integer k, so it is tracked as k and turned into a float by one correctly rounded division.
_BISECTIONS = next(j for j in range(200) if (XIRR_HIGH - XIRR_LOW) / 2**j < XIRR_WIDTH)
_UNITS = 2 ** (_BISECTIONS + 1)  # the bracket (LOW, HIGH) is (0, _UNITS) in units of (HIGH - LOW) / _UNITS
_SPAN = XIRR_HIGH - XIRR_LOW
_DEN = math.lcm(XIRR_LOW.denominator, _SPAN.denominator)
_LOW_NUM = int(XIRR_LOW * _DEN) * _UNITS
_SPAN_NUM = int(_SPAN * _DEN)
if max(abs(_LOW_NUM), abs(_LOW_NUM + _SPAN_NUM * _UNITS), _DEN * _UNITS) >= 2**53:  # pragma: no cover
    raise RuntimeError("XIRR bracket points are not exact in float64")


def _rate_from_units(k: np.ndarray) -> np.ndarray:
    """Rate at bracket point ``k`` (units of (HIGH − LOW) / U), correctly rounded to float64.

    rate = LOW + k × SPAN / U = (LOW × D × U + k × SPAN × D) / (D × U), with D the common denominator of LOW and
    SPAN. Numerator and denominator are integers below 2^53, exact in float64, so the one division rounds once.
    """
    numerator = _LOW_NUM + np.asarray(k, dtype=np.int64) * _SPAN_NUM
    return numerator.astype(np.float64) / float(_DEN * _UNITS)


# ----------------------------------------------------------------------------------------------------------------------
# Dates
# ----------------------------------------------------------------------------------------------------------------------


def to_days(values: object) -> np.ndarray:
    """Dates (date, Timestamp, ISO text, datetime64, or arrays of them) as int64 days since 1970-01-01."""
    arr = pd.to_datetime(pd.Index(np.atleast_1d(np.asarray(values, dtype=object)))).values
    return arr.astype("datetime64[D]").astype(np.int64)


def to_date(day: int) -> date:
    """One day number back to a ``datetime.date``."""
    return date.fromordinal(int(day) + 719163)  # 719163 = date(1970, 1, 1).toordinal()


def minus_months(days: np.ndarray | int, months: int) -> np.ndarray:
    """METRICS.md §0.4: ``d − N months``, same day of month, clipped to month end (31 March − 1 month = 28/29 Feb).

    Years are 12 months, so ``d − N years`` is ``minus_months(d, 12 N)`` (29 February − 1 year = 28 February).
    """
    d = np.asarray(days, dtype=np.int64).astype("datetime64[D]")
    month = d.astype("datetime64[M]")
    day0 = (d - month.astype("datetime64[D]")).astype(np.int64)  # 0-based day of month
    target = month - np.timedelta64(months, "M")
    target_start = target.astype("datetime64[D]")
    length = ((target + np.timedelta64(1, "M")).astype("datetime64[D]") - target_start).astype(np.int64)
    return target_start.astype(np.int64) + np.minimum(day0, length - 1)


def period_start(as_of: np.ndarray, metric: str) -> np.ndarray:
    """METRICS.md §0.4 and §1: the nominal start of a trailing period ending on ``as_of`` (day numbers).

    ``abs_1w`` is ``as_of − 7`` calendar days **[owner 2026-12-17]**; months and years are calendar offsets (§0.4).
    """
    as_of = np.asarray(as_of, dtype=np.int64)
    if metric in ABSOLUTE_PERIODS:
        unit, n = ABSOLUTE_PERIODS[metric]
        return as_of - n if unit == "days" else minus_months(as_of, n)
    if metric in CAGR_PERIODS:
        return minus_months(as_of, 12 * CAGR_PERIODS[metric])
    if metric in SIP_PERIODS:
        return minus_months(as_of, 12 * SIP_PERIODS[metric])
    raise ValueError(f"unknown metric {metric!r}; expected one of {', '.join(METRICS)}")


# ----------------------------------------------------------------------------------------------------------------------
# The NAV panel: many schemes in one sorted array
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class NavPanel:
    """NAVs of many schemes in one long array, sorted by (scheme, date), one NAV per scheme and date.

    ``codes[p]`` is the scheme at position ``p``; its rows are ``first[p]`` to ``stop[p] − 1``.
    """

    codes: np.ndarray  # int64, sorted, unique
    first: np.ndarray  # int64
    stop: np.ndarray  # int64
    days: np.ndarray  # int64 day numbers
    navs: np.ndarray  # float64, positive
    keys: np.ndarray  # int64, strictly increasing: position * _STRIDE + day + _SHIFT

    @classmethod
    def from_arrays(cls, codes: Iterable[int], days: Iterable[int], navs: Iterable[float]) -> NavPanel:
        """Build from parallel arrays (any order). Raises ValueError on a duplicate date or a NAV that is not > 0."""
        codes = np.asarray(codes, dtype=np.int64)
        days = np.asarray(days, dtype=np.int64)
        navs = np.asarray(navs, dtype=np.float64)
        if not (len(codes) == len(days) == len(navs)):
            raise ValueError("codes, days and navs must have the same length")
        if len(navs) and not (np.all(np.isfinite(navs)) and np.all(navs > 0)):
            raise ValueError("every NAV must be a finite number greater than 0 (METRICS.md §0.5, §8.2)")
        if len(days) and (days.min() < -_SHIFT or days.max() >= _SHIFT):
            raise ValueError("NAV date out of the supported range")
        if len(codes) > 1 and not np.all((np.diff(codes) > 0) | ((np.diff(codes) == 0) & (np.diff(days) > 0))):
            order = np.lexsort((days, codes))
            codes, days, navs = codes[order], days[order], navs[order]
        uniq, first = np.unique(codes, return_index=True)
        stop = np.append(first[1:], len(codes)).astype(np.int64)
        pos = np.repeat(np.arange(len(uniq), dtype=np.int64), stop - first)
        keys = pos * _STRIDE + days + _SHIFT
        if len(keys) > 1 and not np.all(np.diff(keys) > 0):
            bad = int(np.flatnonzero(np.diff(keys) <= 0)[0])
            raise ValueError(f"scheme {codes[bad]} has more than one NAV on {to_date(days[bad])}")
        return cls(uniq.astype(np.int64), first.astype(np.int64), stop, days, navs, keys)

    @classmethod
    def from_frame(cls, frame: pd.DataFrame) -> NavPanel:
        """Build from a frame with columns ``scheme_code``, ``nav_date``, ``nav``."""
        return cls.from_arrays(
            frame["scheme_code"].to_numpy(np.int64),
            to_days(frame["nav_date"].to_numpy()) if len(frame) else np.empty(0, np.int64),
            frame["nav"].to_numpy(np.float64),
        )

    @classmethod
    def from_series(cls, navs: pd.Series, scheme_code: int = 0) -> NavPanel:
        """Build from one scheme's NAVs: a Series of floats indexed by date."""
        days = to_days(navs.index.to_numpy()) if len(navs) else np.empty(0, np.int64)
        return cls.from_arrays(np.full(len(navs), scheme_code, np.int64), days, navs.to_numpy(np.float64))

    def positions(self, codes: Iterable[int]) -> np.ndarray:
        """Panel positions of scheme codes. Raises KeyError for a code with no NAVs."""
        codes = np.asarray(codes, dtype=np.int64)
        pos = np.searchsorted(self.codes, codes)
        ok = (pos < len(self.codes)) & (self.codes[np.minimum(pos, len(self.codes) - 1)] == codes)
        if len(codes) and not np.all(ok):
            raise KeyError(f"no NAVs for scheme(s) {sorted(set(codes[~ok].tolist()))[:10]}")
        return pos.astype(np.int64)

    def last_on_or_before(self, pos: np.ndarray, day: np.ndarray) -> np.ndarray:
        """Row index of the last NAV of scheme ``pos`` dated on or before ``day``, or −1 if there is none."""
        i = np.searchsorted(self.keys, pos * _STRIDE + day + _SHIFT, side="right") - 1
        return np.where(i >= self.first[pos], i, -1)

    def first_on_or_after(self, pos: np.ndarray, day: np.ndarray) -> np.ndarray:
        """Row index of the first NAV of scheme ``pos`` dated on or after ``day``, or −1 if there is none."""
        i = np.searchsorted(self.keys, pos * _STRIDE + day + _SHIFT, side="left")
        return np.where(i < self.stop[pos], i, -1)

    def latest_on_or_before(self, day: int) -> tuple[np.ndarray, np.ndarray]:
        """METRICS.md §0.2: per scheme, the latest NAV date on or before ``day``. Returns (positions, as_of days)."""
        pos = np.arange(len(self.codes), dtype=np.int64)
        i = self.last_on_or_before(pos, np.full(len(pos), day, np.int64))
        has = i >= 0
        return pos[has], self.days[i[has]]


def lookup(panel: NavPanel, pos: np.ndarray, day: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """METRICS.md §0.3, the lookup rule, for many (scheme, date) pairs at once.

    1. A NAV on ``day`` is used. 2. Otherwise the last NAV on or before ``day``. 3. If that NAV is more than 7
    calendar days before ``day``: null, ``stale_start`` (exactly 7 days is not stale). 4. No NAV on or before
    ``day``: null, ``insufficient_history``.

    Returns (row index or −1, reason or None).
    """
    i = panel.last_on_or_before(pos, day)
    none = i < 0
    gap = day - panel.days[np.where(none, 0, i)] if len(panel.days) else np.zeros(len(day), np.int64)
    stale = ~none & (gap > STALE_DAYS)
    reason = np.full(len(day), None, dtype=object)
    reason[none] = INSUFFICIENT_HISTORY
    reason[stale] = STALE_START
    return np.where(none | stale, -1, i), reason


# ----------------------------------------------------------------------------------------------------------------------
# §1 and §2: point-to-point returns
# ----------------------------------------------------------------------------------------------------------------------


def _point(panel: NavPanel, pos: np.ndarray, as_of: np.ndarray, metric: str) -> dict[str, np.ndarray]:
    """METRICS.md §1 (absolute) and §2 (CAGR) for many (scheme, as_of) pairs.

    Start = ``as_of`` minus the period (§0.4), then the lookup rule (§0.3). The end NAV is found with the lookup rule
    on ``as_of`` too: for the usual as_of (the scheme's latest NAV date, §0.2) it is the NAV on as_of; on a fixed
    date such as an AMFI comparison date it follows §0.3 **[owner 2026-12-17]**. A null end takes precedence.

    - §1: ``NAV(end) / NAV(start) − 1``, not annualised.
    - §2: ``(NAV(end) / NAV(start)) ^ (365 / days) − 1``, ``days`` between the NAV dates actually used. A scheme
      under one year old has no NAV on or before ``as_of − 1 year``, so its CAGRs are ``insufficient_history``.
    """
    n = len(pos)
    start_req = period_start(as_of, metric)
    e, e_reason = lookup(panel, pos, as_of)
    s, s_reason = lookup(panel, pos, start_req)
    reason = s_reason.copy()
    end_null = e < 0
    reason[end_null] = e_reason[end_null]
    ok = (e >= 0) & (s >= 0)
    value = np.full(n, np.nan)
    start_nav, end_nav = panel.navs[s[ok]], panel.navs[e[ok]]
    days = np.full(n, -1, np.int64)
    days[ok] = panel.days[e[ok]] - panel.days[s[ok]]
    ratio = end_nav / start_nav
    if metric in ABSOLUTE_PERIODS:
        value[ok] = ratio - 1.0
    elif metric in CAGR_PERIODS:
        value[ok] = np.power(ratio, YEAR_DAYS / days[ok].astype(np.float64)) - 1.0
    else:
        raise ValueError(f"{metric!r} is not a point-to-point metric")
    out = _details(n)
    out["value"], out["reason"], out["days"] = value, reason, days
    out["start_requested"] = start_req
    out["start_date"][ok], out["start_nav"][ok] = panel.days[s[ok]], start_nav
    out["end_date"][ok], out["end_nav"][ok] = panel.days[e[ok]], end_nav
    return out


def _details(n: int) -> dict[str, np.ndarray]:
    nan, missing = np.full(n, np.nan), np.full(n, -(1 << 62), np.int64)
    return {
        "value": nan.copy(),
        "reason": np.full(n, None, dtype=object),
        "start_requested": missing.copy(),
        "start_date": missing.copy(),
        "start_nav": nan.copy(),
        "end_date": missing.copy(),
        "end_nav": nan.copy(),
        "days": np.full(n, -1, np.int64),
        "instalments": np.zeros(n, np.int64),
        "total_invested": nan.copy(),
        "final_value": nan.copy(),
        "absolute_gain": nan.copy(),
    }


# ----------------------------------------------------------------------------------------------------------------------
# §4: SIP XIRR
# ----------------------------------------------------------------------------------------------------------------------


def xnpv_matrix(rate: np.ndarray, years: np.ndarray, cashflows: np.ndarray) -> np.ndarray:
    """METRICS.md §4 step 4: ``Σ CFₖ / (1 + r) ^ ((dₖ − d₀) / 365)`` for each row (padding cash flows are 0)."""
    return np.sum(cashflows / np.power((1.0 + rate)[:, None], years), axis=1)


def xirr_matrix(years: np.ndarray, cashflows: np.ndarray) -> np.ndarray:
    """METRICS.md §4 steps 4 and 5 for many cash-flow rows at once: bisection on r in (−0.99, 10).

    ``years[i, k]`` is ``(dₖ − d₀) / 365`` and ``cashflows[i, k]`` the amount (0 for padding). Every row is bisected
    in lockstep: the loop halves the bracket while it is at least 1e-10 wide (37 halvings), then returns the
    midpoint of the final bracket. A bracket end where the NPV is exactly 0 is returned as is, a midpoint where it is
    exactly 0 stops that row. Returns NaN for a row whose NPV has the same sign at both ends (no bracketed root), and
    for a row whose cash flows all fall on d₀ (the NPV is then the same for every r, so there is no single root).

    Bisection, not Newton: it cannot diverge on odd cash flows, and its result is set by the bracket sequence alone.
    The points are exact dyadic fractions of the bracket (see ``_rate_from_units``), so a row whose root lies within
    the final bracket comes out the same, to float rounding, under any arithmetic that follows §4 step 5.
    """
    n = years.shape[0]
    lo = np.zeros(n, np.int64)
    hi = np.full(n, _UNITS, np.int64)
    f_lo = xnpv_matrix(_rate_from_units(lo), years, cashflows)
    f_hi = xnpv_matrix(_rate_from_units(hi), years, cashflows)
    result = np.full(n, np.nan)
    done = np.zeros(n, bool)
    hit_lo, hit_hi = f_lo == 0, (f_hi == 0) & (f_lo != 0)
    result[hit_lo], result[hit_hi] = float(XIRR_LOW), float(XIRR_HIGH)
    done |= hit_lo | hit_hi | ((f_lo > 0) == (f_hi > 0))
    # Every cash flow on d₀: the NPV does not depend on r, so no single rate solves step 4, whatever float rounding
    # does to the sum. :func:`_sip` reports this case as ``xirr_undefined_single_date`` before calling here (§4, 1.3.0);
    # this guard keeps :func:`xirr` on arbitrary cash flows from returning a meaningless rate.
    one_date = ~np.any((years != 0) & (cashflows != 0), axis=1)
    result[one_date] = np.nan
    done |= one_date
    lo_positive = f_lo > 0
    for _ in range(_BISECTIONS):
        active = ~done
        if not active.any():
            break
        mid = (lo + hi) // 2  # exact: lo + hi is even until the bracket is 2 units wide
        f_mid = np.full(n, np.nan)
        f_mid[active] = xnpv_matrix(_rate_from_units(mid[active]), years[active], cashflows[active])
        zero = active & (f_mid == 0)
        result[zero] = _rate_from_units(mid[zero])
        done |= zero
        active = ~done
        same = active & ((f_mid > 0) == lo_positive)
        lo = np.where(same, mid, lo)
        hi = np.where(active & ~same, mid, hi)
    final = ~done
    result[final] = _rate_from_units((lo[final] + hi[final]) // 2)
    return result


def xirr(dates: Sequence[object], amounts: Sequence[float]) -> float | None:
    """METRICS.md §4 steps 4 and 5 for one list of dated cash flows (Excel ``XIRR`` convention, 365-day year).

    ``d₀`` is the first date in the list, as in §4 step 4. Returns None when no root is bracketed in (−0.99, 10).
    """
    days = to_days(list(dates))
    years = ((days - days[0]) / YEAR_DAYS)[None, :]
    rate = xirr_matrix(years, np.asarray(amounts, np.float64)[None, :])[0]
    return None if np.isnan(rate) else float(rate)


def sip_schedule(as_of: np.ndarray, years: int, day: int = SIP_DAY) -> tuple[np.ndarray, np.ndarray]:
    """METRICS.md §4 "Day" and "Period": scheduled instalment days for each as_of (day numbers).

    The first instalment is the first scheduled day (the ``day``-th, clipped to month end) on or after
    ``as_of − N years`` (§0.4); then one a month up to ``as_of``. A scheduled day equal to ``as_of`` is an
    instalment **[owner 2026-12-17]**, so a 1-year SIP has 13 instalments when as_of is the 1st, 12 otherwise.

    Returns (days of shape (n, 12N + 1), mask of the real instalments).
    """
    as_of = np.asarray(as_of, dtype=np.int64)
    start = minus_months(as_of, 12 * years).astype("datetime64[D]")
    month0 = start.astype("datetime64[M]")
    width = 12 * years + 1
    months = month0[:, None] + np.arange(width + 1).astype("timedelta64[M]")[None, :]
    starts = months.astype("datetime64[D]")
    lengths = ((months + np.timedelta64(1, "M")).astype("datetime64[D]") - starts).astype(np.int64)
    sched = starts.astype(np.int64) + np.minimum(day, lengths) - 1
    before = sched[:, 0] < start.astype(np.int64)  # the scheduled day of the start month is before the start
    sched = np.where(before[:, None], sched[:, 1:], sched[:, :-1])
    return sched, sched <= as_of[:, None]


def _sip(panel: NavPanel, pos: np.ndarray, as_of: np.ndarray, metric: str) -> dict[str, np.ndarray]:
    """METRICS.md §4 for many (scheme, as_of) pairs: monthly SIP of ₹10,000 on the 1st, XIRR with a 365-day year.

    - The scheme must have a NAV on or before ``as_of − N years``; a younger scheme is null with
      ``insufficient_history`` **[owner 2026-12-17]**.
    - Final NAV: the lookup rule on as_of (§0.3); a null there gives its reason.
    - Each instalment buys at the NAV on its scheduled day or, if none, at the next NAV date. If that next NAV is
      after as_of (only when as_of has no NAV), the result is null ``no_nav_on_or_after``.
    - If every cash flow falls on one date, the result is null ``xirr_undefined_single_date``, detected before
      solving (1.3.0) **[owner 2026-12-17]**.
    - If any instalment buys more than 7 calendar days after its scheduled day, the result is null
      ``stale_instalment``; exactly 7 days late still counts (1.3.0, reverses 1.2.1's "no limit")
      **[owner 2026-12-17]**.
    - Null reasons are checked in this order (§4 "Null results", 1.3.0): insufficient_history, the as_of lookup's
      own reason (§0.3), no_nav_on_or_after, xirr_undefined_single_date, stale_instalment, then the solve
      (xirr_no_root_in_bracket). Single-date comes before stale because a fund with no NAVs for a whole year
      (every instalment buying on as_of, so also late) is "undefined" by the owner's answer.
    - Units = 10,000 / NAV at full precision (step 1); V = Σ units × NAV(as_of) (step 2).
    - Cash flows: −10,000 on the NAV date each instalment bought at **[owner 2026-12-17]**, +V on as_of (step 3).
    - XIRR by :func:`xirr_matrix` (steps 4 and 5); also total invested, final value and gain (step 6).
    - Totals beside a null XIRR (§4 "Totals when the XIRR is null", 1.3.0) **[owner 2026-12-17]**: total invested,
      final value and gain (with the instalment count and the dates and NAVs used) are reported for
      ``xirr_undefined_single_date``, ``stale_instalment`` and ``xirr_no_root_in_bracket``, and left empty for
      ``insufficient_history``, ``stale_start`` and ``no_nav_on_or_after``.
    """
    n = len(pos)
    years = SIP_PERIODS[metric]
    out = _details(n)
    start_req = period_start(as_of, metric)
    out["start_requested"] = start_req
    first_day = panel.days[panel.first[pos]] if n else np.empty(0, np.int64)
    young = first_day > start_req
    e, e_reason = lookup(panel, pos, as_of)
    reason = e_reason.copy()
    reason[young] = INSUFFICIENT_HISTORY
    null = young | (e < 0)

    sched, real = sip_schedule(as_of, years)
    fwd = panel.first_on_or_after(np.repeat(pos, sched.shape[1]).reshape(sched.shape), sched)
    bought_day = np.where(fwd >= 0, panel.days[np.maximum(fwd, 0)], np.iinfo(np.int64).max)
    missing = ~null & (real & ((fwd < 0) | (bought_day > as_of[:, None]))).any(axis=1)
    reason[missing] = NO_NAV_ON_OR_AFTER
    null |= missing
    # §4 "Totals when the XIRR is null" (1.3.0): every instalment has a NAV and NAV(as_of) passes the lookup rule, so
    # total invested, final value and gain are reported even if a later rule (4 to 6) makes the rate null.
    totals = ~null

    # Every instalment bought on or before as_of (checked above) and the final flow is on as_of, so all cash flows
    # share one date exactly when the earliest instalment (the first) buys on as_of.
    single = ~null & (bought_day[:, 0] == as_of)  # the first instalment is always real
    reason[single] = XIRR_UNDEFINED_SINGLE_DATE
    null |= single

    late = ~null & (real & (bought_day - sched > STALE_DAYS)).any(axis=1)
    reason[late] = STALE_INSTALMENT
    null |= late

    idx = np.flatnonzero(totals)
    if len(idx):
        real_ok = real[idx]
        nav_bought = np.where(real_ok, panel.navs[np.maximum(fwd[idx], 0)], 1.0)
        end_nav = panel.navs[e[idx]]
        # Steps 1 and 2, V = (Σ amount / nᵢ) × NAV(as_of), evaluated as Σ amount × (NAV(as_of) / nᵢ): the same value
        # in exact arithmetic, and exact in float64 when nᵢ = NAV(as_of), so a SIP whose every instalment buys at the
        # final NAV (a flat series, or every cash flow on as_of) has a final value of exactly the amount invested and a
        # gain of exactly 0, as §4 says it does (§0.5: an expert value of 0 passes only an engine value of exactly 0).
        growth = np.where(real_ok, end_nav[:, None] / nav_bought, 0.0)
        final_value = (SIP_AMOUNT * growth).sum(axis=1)
        count = real_ok.sum(axis=1)
        d0 = bought_day[idx, 0]  # the first instalment is always real and the earliest cash flow
        out["start_date"][idx], out["start_nav"][idx] = d0, nav_bought[:, 0]
        out["end_date"][idx], out["end_nav"][idx] = panel.days[e[idx]], end_nav
        out["instalments"][idx] = count
        out["total_invested"][idx] = SIP_AMOUNT * count
        out["final_value"][idx] = final_value
        out["absolute_gain"][idx] = final_value - SIP_AMOUNT * count
        # Steps 4 and 5 only where rules 4 and 5 did not already make the rate null.
        solve = ~null[idx]
        if solve.any():
            sub = idx[solve]
            flow_days = np.column_stack([np.where(real_ok[solve], bought_day[sub], d0[solve, None]), as_of[sub]])
            flows = np.column_stack([np.where(real_ok[solve], -SIP_AMOUNT, 0.0), final_value[solve]])
            rate = xirr_matrix((flow_days - d0[solve, None]) / YEAR_DAYS, flows)
            out["value"][sub] = rate
            reason[sub[np.isnan(rate)]] = XIRR_NO_ROOT
    out["reason"] = reason
    return out


# ----------------------------------------------------------------------------------------------------------------------
# Batch entry points
# ----------------------------------------------------------------------------------------------------------------------


def evaluate(panel: NavPanel, pos: np.ndarray, as_of: np.ndarray, metric: str) -> dict[str, np.ndarray]:
    """One metric for many (scheme position, as_of day) pairs. Dispatches to §1, §2 or §4."""
    pos = np.asarray(pos, dtype=np.int64)
    as_of = np.asarray(as_of, dtype=np.int64)
    if metric in ABSOLUTE_PERIODS or metric in CAGR_PERIODS:
        return _point(panel, pos, as_of, metric)
    if metric in SIP_PERIODS:
        return _sip(panel, pos, as_of, metric)
    raise ValueError(f"unknown metric {metric!r}; expected one of {', '.join(METRICS)}")


def compute_many(
    panel: NavPanel,
    scheme_codes: Iterable[int],
    as_of: Iterable[object],
    metrics: Iterable[str] = METRICS,
    details: bool = False,
) -> pd.DataFrame:
    """Every metric in ``metrics`` for each (scheme_code, as_of) pair. One row per pair and metric.

    Columns: ``scheme_code, metric, as_of, value, reason`` (value is a fraction, NaN when null), plus the inputs
    actually used (the reconciliation line-up) and the SIP totals (§4 step 6: ``total_invested, final_value,
    absolute_gain``, NaN where not reported) when ``details`` is true.
    """
    codes = np.asarray(list(scheme_codes), dtype=np.int64)
    as_of_list = list(as_of)
    days = to_days(as_of_list) if len(as_of_list) else np.empty(0, np.int64)
    pos = panel.positions(codes)
    frames = []
    for metric in metrics:
        res = evaluate(panel, pos, days, metric)
        frame = pd.DataFrame(
            {
                "scheme_code": codes,
                "metric": metric,
                "as_of": days.astype("datetime64[D]"),
                "value": res["value"],
                "reason": res["reason"],
            }
        )
        if details:
            for key in ("start_requested", "start_date", "end_date"):
                col = res[key]
                frame[key] = np.where(col > -(1 << 61), col, np.iinfo(np.int64).min).astype("datetime64[D]")
            for key in ("start_nav", "end_nav", "days", "instalments", "total_invested", "final_value"):
                frame[key] = res[key]
            frame["absolute_gain"] = res["absolute_gain"]
        frames.append(frame)
    if not frames:
        return pd.DataFrame(columns=["scheme_code", "metric", "as_of", "value", "reason"])
    out = pd.concat(frames, ignore_index=True)
    # A null reason is always None, never NaN (pandas may turn an all-None object column into NaN).
    out["reason"] = out["reason"].astype(object).where(out["reason"].notna(), None)
    return out


# ----------------------------------------------------------------------------------------------------------------------
# Pure functions over one scheme's Series
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricResult:
    """One metric for one scheme and as_of. ``value`` is a fraction, or None with a ``reason``."""

    metric: str
    as_of: date
    value: float | None
    reason: str | None
    start_requested: date | None = None
    start_date: date | None = None
    start_nav: float | None = None
    end_date: date | None = None
    end_nav: float | None = None
    days: int | None = None
    instalments: int | None = None
    total_invested: float | None = None
    final_value: float | None = None
    absolute_gain: float | None = None


def compute_metric(navs: pd.Series, as_of: object, metric: str) -> MetricResult:
    """One metric for one scheme: ``navs`` is a Series of NAVs (float) indexed by date. METRICS.md §0 to §2, §4."""
    as_of_day = to_days([as_of])
    if len(navs) == 0:
        return MetricResult(metric, to_date(as_of_day[0]), None, INSUFFICIENT_HISTORY)
    panel = NavPanel.from_series(navs)
    res = evaluate(panel, np.zeros(1, np.int64), as_of_day, metric)

    def day(key: str) -> date | None:
        v = int(res[key][0])
        return to_date(v) if v > -(1 << 61) else None

    def num(key: str) -> float | None:
        v = float(res[key][0])
        return None if np.isnan(v) else v

    value = num("value")
    sip = metric in SIP_PERIODS
    return MetricResult(
        metric=metric,
        as_of=to_date(as_of_day[0]),
        value=value,
        reason=res["reason"][0],
        start_requested=day("start_requested"),
        start_date=day("start_date"),
        start_nav=num("start_nav"),
        end_date=day("end_date"),
        end_nav=num("end_nav"),
        days=int(res["days"][0]) if value is not None and not sip else None,
        # A SIP reports its instalment count whenever it reports totals (§4, 1.3.0), even with a null XIRR.
        instalments=int(res["instalments"][0]) if sip and not np.isnan(res["total_invested"][0]) else None,
        total_invested=num("total_invested"),
        final_value=num("final_value"),
        absolute_gain=num("absolute_gain"),
    )


def absolute_return(navs: pd.Series, as_of: object, metric: str) -> MetricResult:
    """METRICS.md §1: ``NAV(end) / NAV(start) − 1`` for abs_1w, abs_1m, abs_3m or abs_6m ending on ``as_of``."""
    if metric not in ABSOLUTE_PERIODS:
        raise ValueError(f"{metric!r} is not an absolute-return metric")
    return compute_metric(navs, as_of, metric)


def cagr(navs: pd.Series, as_of: object, metric: str) -> MetricResult:
    """METRICS.md §2: ``(NAV(end) / NAV(start)) ^ (365 / days) − 1`` for cagr_1y, cagr_3y or cagr_5y."""
    if metric not in CAGR_PERIODS:
        raise ValueError(f"{metric!r} is not a CAGR metric")
    return compute_metric(navs, as_of, metric)


def sip_xirr(navs: pd.Series, as_of: object, metric: str) -> MetricResult:
    """METRICS.md §4: monthly SIP XIRR for sip_xirr_1y, sip_xirr_3y or sip_xirr_5y ending on ``as_of``."""
    if metric not in SIP_PERIODS:
        raise ValueError(f"{metric!r} is not a SIP metric")
    return compute_metric(navs, as_of, metric)
