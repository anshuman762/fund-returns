"""Independent calculator for the core returns in METRICS.md (version 1.3.0, sections 0 to 2 and 4).

Written from the text of METRICS.md alone. It never imports or reads engine/ (CLAUDE.md, "Hard boundaries").

- Arithmetic: Python ``decimal`` with 28 significant digits (METRICS.md §0.5). Plain loops, one scheme at a time.
- Inputs: a list of ``(date, Decimal)`` pairs for ONE AMFI scheme code, sorted by date, one NAV per date.
- Outputs: full precision ``Decimal`` values. Rounding happens only in :func:`display_pct` (§0.5).

The seven points the 1.2.0 text left open (1 week, a date with no NAV, a zero expert value, and four SIP details)
are settled in METRICS.md 1.2.1 as owner-approved decisions; each function's docstring cites the section it follows.
METRICS.md 1.3.0 adds two SIP null rules (``xirr_undefined_single_date``, ``stale_instalment``), the reason-code list
(§0.7) and the inactive-scheme rule (§0.6).
"""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Context, Decimal, localcontext

METRICS_VERSION = "1.3.0"

#: §0.5: 28 significant digits.
CTX = Context(prec=28, rounding=ROUND_HALF_EVEN)

#: §0.3 rule 3: a NAV more than this many calendar days before the date asked for is stale.
STALE_DAYS = 7
#: §4 "Day" (1.3.0): an instalment that buys more than this many calendar days after its scheduled day is stale.
SIP_LATE_DAYS = 7
#: §0.6 (1.3.0): a scheme whose last NAV is more than this many calendar days before the run date is inactive.
INACTIVE_DAYS = 7
#: §2 and §4: year length.
YEAR_DAYS = Decimal(365)
#: §4 step 5: solver bracket and convergence width.
XIRR_LOW = Decimal("-0.99")
XIRR_HIGH = Decimal(10)
XIRR_WIDTH = Decimal("1e-10")
#: §4 inputs: v1 defaults.
SIP_AMOUNT = Decimal(10000)
SIP_DAY = 1

NavSeries = Sequence[tuple[date, Decimal]]

# Reason codes for a null result (METRICS.md §0.7).
STALE_START = "stale_start"  # §0.3 rule 3
INSUFFICIENT_HISTORY = "insufficient_history"  # §0.3 rule 4
NO_NAV_AFTER = "no_nav_on_or_after"  # §4: an instalment has no NAV from its scheduled day up to as_of
SINGLE_DATE = "xirr_undefined_single_date"  # §4 step 4: every cash flow is on one date, so the NPV is flat in r
STALE_INSTALMENT = "stale_instalment"  # §4 "Day": an instalment buys more than 7 days after its scheduled day
NO_ROOT = "xirr_no_root_in_bracket"  # §4 step 5: the NPV does not change sign inside (-0.99, 10)

# Metric names used by the golden set and the sign-off (the engine must emit the same names).
ABSOLUTE_PERIODS = {"abs_1w": ("days", 7), "abs_1m": ("months", 1), "abs_3m": ("months", 3), "abs_6m": ("months", 6)}
CAGR_PERIODS = {"cagr_1y": 1, "cagr_3y": 3, "cagr_5y": 5}
SIP_PERIODS = {"sip_xirr_1y": 1, "sip_xirr_3y": 3, "sip_xirr_5y": 5}
METRICS = tuple(ABSOLUTE_PERIODS) + tuple(CAGR_PERIODS) + tuple(SIP_PERIODS)


# --------------------------------------------------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------------------------------------------------


def parse_nav(text: str) -> Decimal:
    """Parse a NAV exactly as published (§0.5 "Inputs"). Never goes through float."""
    value = Decimal(text.strip())
    if not value.is_finite() or value <= 0:
        raise ValueError(f"NAV must be a positive number, got {text!r}")
    return value


def check_series(series: NavSeries) -> None:
    """Raise ValueError unless the series is strictly increasing by date with positive Decimal NAVs."""
    previous: date | None = None
    for d, nav in series:
        if not isinstance(nav, Decimal):
            raise ValueError(f"NAV on {d} is {type(nav).__name__}, expected Decimal (never float)")
        if nav <= 0:
            raise ValueError(f"NAV on {d} is not positive: {nav}")
        if previous is not None and d <= previous:
            raise ValueError(f"series is not strictly increasing by date at {d}")
        previous = d


# --------------------------------------------------------------------------------------------------------------------
# §0.4 Calendar offsets
# --------------------------------------------------------------------------------------------------------------------


def minus_months(d: date, months: int) -> date:
    """§0.4: ``d`` minus ``months`` calendar months, same day of month, clipped to month end.

    Example from the rulebook: 31 March minus 1 month is 28 or 29 February.
    """
    total = d.year * 12 + (d.month - 1) - months
    year, month0 = divmod(total, 12)
    month = month0 + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(d.day, last_day))


def minus_years(d: date, years: int) -> date:
    """§0.4: ``d`` minus ``years`` years (29 February clips to 28 February)."""
    return minus_months(d, 12 * years)


def period_start(as_of: date, metric: str) -> date:
    """Nominal start date of a trailing period ending on ``as_of`` (§0.4).

    "1 week" is 7 calendar days (§0.4, 1.2.1).
    """
    if metric in ABSOLUTE_PERIODS:
        unit, n = ABSOLUTE_PERIODS[metric]
        return as_of - timedelta(days=n) if unit == "days" else minus_months(as_of, n)
    if metric in CAGR_PERIODS:
        return minus_years(as_of, CAGR_PERIODS[metric])
    if metric in SIP_PERIODS:
        return minus_years(as_of, SIP_PERIODS[metric])
    raise ValueError(f"unknown metric {metric!r}")


# --------------------------------------------------------------------------------------------------------------------
# §0.3 The lookup rule
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Lookup:
    """The NAV found for a requested date, or the reason there is none."""

    requested: date
    nav_date: date | None
    nav: Decimal | None
    reason: str | None


def lookup_nav(series: NavSeries, d: date) -> Lookup:
    """§0.3: the NAV for date ``d``.

    1. A NAV on ``d`` is used.
    2. Otherwise the last NAV on or before ``d``.
    3. If that NAV is more than 7 calendar days before ``d``: null, ``stale_start``. Exactly 7 days is not stale.
    4. No NAV on or before ``d``: null, ``insufficient_history``.
    """
    found: tuple[date, Decimal] | None = None
    for nav_date, nav in series:  # plain loop; the series is sorted
        if nav_date > d:
            break
        found = (nav_date, nav)
    if found is None:
        return Lookup(d, None, None, INSUFFICIENT_HISTORY)
    if (d - found[0]).days > STALE_DAYS:
        return Lookup(d, None, None, STALE_START)
    return Lookup(d, found[0], found[1], None)


def next_nav_on_or_after(series: NavSeries, d: date) -> tuple[date, Decimal] | None:
    """§4 "Day": the NAV on ``d`` or, if none, at the next NAV date. ``None`` if there is no later NAV.

    This lookup itself has no limit; the 7-day limit is applied by the caller (``stale_instalment``, §4 "Day", 1.3.0),
    so the instalment line-up still shows the NAV date it would have bought at.
    """
    for nav_date, nav in series:
        if nav_date >= d:
            return nav_date, nav
    return None


# --------------------------------------------------------------------------------------------------------------------
# §1 and §2: point-to-point returns
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PointResult:
    """A point-to-point return with the inputs actually used (the reconciliation line-up)."""

    metric: str
    as_of: date
    value: Decimal | None
    reason: str | None
    start_requested: date
    start_date: date | None = None
    start_nav: Decimal | None = None
    end_date: date | None = None
    end_nav: Decimal | None = None
    days: int | None = None


def absolute_return_from_navs(start_nav: Decimal, end_nav: Decimal) -> Decimal:
    """§1: ``NAV(end) / NAV(start) − 1``. Not annualised."""
    with localcontext(CTX):
        return end_nav / start_nav - 1


def cagr_from_navs(start_nav: Decimal, end_nav: Decimal, days: int) -> Decimal:
    """§2: ``(NAV(end) / NAV(start)) ^ (365 / days) − 1``, ``days`` between the NAV dates actually used."""
    if days <= 0:
        raise ValueError(f"days must be positive, got {days}")
    with localcontext(CTX):
        return (end_nav / start_nav) ** (YEAR_DAYS / Decimal(days)) - 1


def _endpoints(series: NavSeries, as_of: date, metric: str) -> tuple[Lookup, Lookup, date]:
    """Start and end NAVs for a trailing period (§0.2, §0.3, §0.4).

    The start offset is taken from ``as_of`` (§0.4). The end uses the lookup rule too, so a reconciliation on a date
    that has no NAV still works (§0.2 "A date with no NAV", §7); for the usual ``as_of`` (the latest NAV date, §0.2)
    the end NAV is on ``as_of``.
    """
    check_series(series)
    start_requested = period_start(as_of, metric)
    return lookup_nav(series, start_requested), lookup_nav(series, as_of), start_requested


def _point(series: NavSeries, as_of: date, metric: str, kind: str) -> PointResult:
    start, end, start_requested = _endpoints(series, as_of, metric)
    if end.reason is not None:
        return PointResult(metric, as_of, None, end.reason, start_requested)
    if start.reason is not None:
        return PointResult(metric, as_of, None, start.reason, start_requested, end_date=end.nav_date, end_nav=end.nav)
    assert start.nav_date and start.nav is not None and end.nav_date and end.nav is not None
    days = (end.nav_date - start.nav_date).days
    if kind == "absolute":
        value = absolute_return_from_navs(start.nav, end.nav)
    else:
        value = cagr_from_navs(start.nav, end.nav, days)
    return PointResult(
        metric, as_of, value, None, start_requested, start.nav_date, start.nav, end.nav_date, end.nav, days
    )


def absolute_return(series: NavSeries, as_of: date, metric: str) -> PointResult:
    """§1: absolute return for ``abs_1w``, ``abs_1m``, ``abs_3m`` or ``abs_6m`` ending on ``as_of``.

    Start = ``as_of`` minus the period (§0.4), then the lookup rule (§0.3).
    """
    if metric not in ABSOLUTE_PERIODS:
        raise ValueError(f"{metric!r} is not an absolute-return metric")
    return _point(series, as_of, metric, "absolute")


def cagr(series: NavSeries, as_of: date, metric: str) -> PointResult:
    """§2: CAGR for ``cagr_1y``, ``cagr_3y`` or ``cagr_5y`` ending on ``as_of``.

    Start = ``as_of`` minus N years (§0.4), then the lookup rule (§0.3); ``days`` between the NAV dates actually used.
    A scheme under one year old has no NAV on or before ``as_of − 1 year``, so every CAGR here is null with
    ``insufficient_history`` (§2 "Funds under one year old").
    """
    if metric not in CAGR_PERIODS:
        raise ValueError(f"{metric!r} is not a CAGR metric")
    return _point(series, as_of, metric, "cagr")


# --------------------------------------------------------------------------------------------------------------------
# §4 SIP XIRR
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Instalment:
    scheduled: date
    nav_date: date
    nav: Decimal
    amount: Decimal
    units: Decimal


@dataclass(frozen=True)
class SipResult:
    metric: str
    as_of: date
    value: Decimal | None  # the XIRR
    reason: str | None
    instalments: tuple[Instalment, ...] = field(default_factory=tuple)
    final_nav_date: date | None = None
    final_nav: Decimal | None = None
    total_units: Decimal | None = None
    total_invested: Decimal | None = None
    final_value: Decimal | None = None
    absolute_gain: Decimal | None = None


def xnpv(rate: Decimal, cashflows: Sequence[tuple[date, Decimal]]) -> Decimal:
    """§4 step 4: ``Σ CFₖ / (1 + r) ^ ((dₖ − d₀) / 365)`` with ``d₀`` the first cash-flow date (as Excel XIRR)."""
    with localcontext(CTX):
        d0 = cashflows[0][0]
        base = 1 + rate
        total = Decimal(0)
        for d, cf in cashflows:
            exponent = Decimal((d - d0).days) / YEAR_DAYS
            total += cf / (base**exponent)
        return total


def single_date(cashflows: Sequence[tuple[date, Decimal]]) -> bool:
    """§4 step 4 (1.3.0): ``True`` when every cash flow is dated on the same day (all exponents are 0)."""
    return all(d == cashflows[0][0] for d, _ in cashflows)


def xirr(cashflows: Sequence[tuple[date, Decimal]]) -> Decimal | None:
    """§4 steps 4 and 5: bisection on r in (−0.99, 10) until the bracket is narrower than 1e-10.

    Returns the midpoint of the final bracket, or ``None`` if the NPV has the same sign at both ends of the bracket
    (no root to bracket). Cash flows must be in date order (the first one sets ``d₀``).

    Raises ``ValueError`` if every cash flow is on one date: the NPV is then the same for every rate and the XIRR is
    undefined (§4 step 4, 1.3.0). Callers check this first (``xirr_undefined_single_date``).
    """
    if single_date(cashflows):
        raise ValueError("all cash flows are on one date: XIRR is undefined")
    with localcontext(CTX):
        lo, hi = XIRR_LOW, XIRR_HIGH
        f_lo, f_hi = xnpv(lo, cashflows), xnpv(hi, cashflows)
        if f_lo == 0:
            return lo
        if f_hi == 0:
            return hi
        if (f_lo > 0) == (f_hi > 0):
            return None
        while hi - lo >= XIRR_WIDTH:
            mid = (lo + hi) / 2
            f_mid = xnpv(mid, cashflows)
            if f_mid == 0:
                return mid
            if (f_mid > 0) == (f_lo > 0):
                lo, f_lo = mid, f_mid
            else:
                hi = mid
        return (lo + hi) / 2


def sip_on_dates(
    series: NavSeries,
    scheduled: Sequence[date],
    as_of: date,
    amount: Decimal = SIP_AMOUNT,
    metric: str = "sip_xirr",
) -> SipResult:
    """§4 steps 1 to 6 for an explicit list of scheduled instalment days.

    - Each instalment buys at the NAV on its scheduled day or, if none, at the next NAV date (§4 "Day").
    - Units ``amount / NAV`` at full precision, no unit rounding (§4 step 1).
    - Final value ``V = Σ units × NAV(as_of)`` with NAV(as_of) found by the lookup rule (§0.3, §4 step 2).
    - Cash flows ``−amount`` on each instalment and ``+V`` on ``as_of`` (§4 step 3).

    The instalment's cash flow is dated on the NAV date it buys at, not on the scheduled day, and two scheduled days
    that map to the same NAV date stay two separate instalments (§4 step 3, 1.2.1).

    Null results, checked in this order before solving (§4 "Null results", 1.3.0):

    1. (``insufficient_history`` is checked by :func:`sip_xirr` before this function runs);
    2. the end NAV fails the lookup rule (§0.3): its reason;
    3. an instalment has no NAV from its scheduled day up to ``as_of``: ``no_nav_on_or_after``;
    4. every cash flow is on one date: ``xirr_undefined_single_date``;
    5. an instalment buys more than 7 calendar days after its scheduled day: ``stale_instalment``;
    6. the solver finds no sign change in (−0.99, 10): ``xirr_no_root_in_bracket``.

    For reasons 4 to 6 the instalments, units and values are still returned as the line-up; only the XIRR is null.
    """
    check_series(series)
    end = lookup_nav(series, as_of)
    if end.reason is not None:
        return SipResult(metric, as_of, None, end.reason)
    assert end.nav is not None and end.nav_date is not None
    instalments: list[Instalment] = []
    with localcontext(CTX):
        for s in scheduled:
            found = next_nav_on_or_after(series, s)
            if found is None or found[0] > as_of:
                return SipResult(metric, as_of, None, NO_NAV_AFTER)
            nav_date, nav = found
            instalments.append(Instalment(s, nav_date, nav, amount, amount / nav))
        total_units = Decimal(0)
        for inst in instalments:
            total_units += inst.units
        final_value = total_units * end.nav
        total_invested = amount * len(instalments)
        cashflows = [(inst.nav_date, -inst.amount) for inst in instalments] + [(as_of, final_value)]
    reason: str | None = None
    rate: Decimal | None = None
    if not instalments:
        reason = NO_ROOT
    elif single_date(cashflows):
        reason = SINGLE_DATE
    elif any((inst.nav_date - inst.scheduled).days > SIP_LATE_DAYS for inst in instalments):
        reason = STALE_INSTALMENT
    else:
        rate = xirr(cashflows)
        if rate is None:
            reason = NO_ROOT
    return SipResult(
        metric,
        as_of,
        rate,
        reason,
        tuple(instalments),
        end.nav_date,
        end.nav,
        total_units,
        total_invested,
        final_value,
        final_value - total_invested,
    )


def sip_schedule(as_of: date, years: int, day: int = SIP_DAY) -> list[date]:
    """§4 "Day" and "Period": every ``day``-of-month from the first one on or after ``as_of − N years`` to ``as_of``.

    Both ends inclusive: a scheduled day equal to ``as_of`` is an instalment, so a 1-year SIP has 13 instalments
    when ``as_of`` is the 1st of a month, 12 otherwise (§4 "Period", 1.2.1).
    """
    start = minus_years(as_of, years)
    y, m = start.year, start.month
    first = date(y, m, min(day, calendar.monthrange(y, m)[1]))
    if first < start:
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    out: list[date] = []
    while True:
        d = date(y, m, min(day, calendar.monthrange(y, m)[1]))
        if d > as_of:
            return out
        out.append(d)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def sip_xirr(series: NavSeries, as_of: date, metric: str, amount: Decimal = SIP_AMOUNT) -> SipResult:
    """§4: monthly SIP XIRR for ``sip_xirr_1y``, ``sip_xirr_3y`` or ``sip_xirr_5y`` ending on ``as_of``.

    The scheme must have a NAV on or before ``as_of − N years`` (it existed for the whole period, as for CAGR in §2);
    otherwise null with ``insufficient_history`` (§4 "Scheme younger than the period", 1.2.1).
    """
    if metric not in SIP_PERIODS:
        raise ValueError(f"{metric!r} is not a SIP metric")
    check_series(series)
    years = SIP_PERIODS[metric]
    start = minus_years(as_of, years)
    if not series or series[0][0] > start:
        return SipResult(metric, as_of, None, INSUFFICIENT_HISTORY)
    return sip_on_dates(series, sip_schedule(as_of, years), as_of, amount, metric)


# --------------------------------------------------------------------------------------------------------------------
# §0.6 Inactive schemes
# --------------------------------------------------------------------------------------------------------------------


def is_inactive(last_nav_date: date, run_date: date) -> bool:
    """§0.6 (1.3.0): inactive when the scheme's last NAV is more than 7 calendar days before the run date.

    Exactly 7 days is still active, the same boundary as §0.3 rule 3.
    """
    return (run_date - last_nav_date).days > INACTIVE_DAYS


# --------------------------------------------------------------------------------------------------------------------
# Dispatch and display
# --------------------------------------------------------------------------------------------------------------------


def compute(series: NavSeries, metric: str, as_of: date) -> PointResult | SipResult:
    """Compute one metric for one scheme on one as-of date."""
    if metric in ABSOLUTE_PERIODS:
        return absolute_return(series, as_of, metric)
    if metric in CAGR_PERIODS:
        return cagr(series, as_of, metric)
    if metric in SIP_PERIODS:
        return sip_xirr(series, as_of, metric)
    raise ValueError(f"unknown metric {metric!r}; expected one of {', '.join(METRICS)}")


def display_pct(value: Decimal | None) -> str:
    """§0.5: a fraction shown as a percentage with 2 decimals, rounded half-up. Display only."""
    if value is None:
        return "null"
    with localcontext(CTX):
        return f"{(value * 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}%"
