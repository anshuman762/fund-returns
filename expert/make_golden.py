"""Write the golden-set fixtures in tests/reference/ from expert.calc plus an independent second method.

    python -m expert.make_golden          # rewrite the fixtures
    python -m expert.make_golden --check  # exit 1 if the committed fixtures differ from a fresh run

Every expected number in the fixtures is produced here by running code; nothing is typed by hand. Each case carries
at least one independent check, computed by a different method from calc.py:

- ``fraction``: exact rational arithmetic (``fractions.Fraction``) where the answer is rational (absolute returns,
  CAGRs whose exponent 365/days makes the result rational, SIP units and final value).
- ``float_pow``: the CAGR closed form in binary floating point (``math.pow``), a separate implementation.
- ``float_newton``: XIRR by Newton's method on the analytic derivative in float, a different solver from calc.py's
  Decimal bisection.
- ``npv_at_rate``: the Decimal NPV at calc.py's rate, and the NPV sign change across ``rate ± 1e-9``.
- ``lateness_days``: for every SIP, each instalment's buy date found by a separate scan of the NAV list and the
  largest gap in days between a scheduled day and its buy date (the 7-day limit of METRICS.md §4, 1.3.0).
- ``cash_flow_dates``: for a SIP whose cash flows all fall on one date, the distinct dates found by that scan and the
  exact NPV in fractions, which is the same for every rate because every exponent is 0.

The Excel workbook (``python -m expert.build_workbench``) is a third check with Excel formulas.

The NAV series are synthetic (scheme codes 990001 to 990010 are not AMFI codes). Dates without a NAV model weekends
and market holidays; no claim is made about the real market calendar.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sys
from datetime import date, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any

from expert import calc

ROOT = Path(__file__).resolve().parents[1]
REF = ROOT / "tests" / "reference"
GOLDEN_DIR = REF / "golden"
NAVS_CSV = GOLDEN_DIR / "navs.csv"
CASES_JSON = GOLDEN_DIR / "cases.json"
GOLDEN_SET_CSV = REF / "golden_set.csv"
NAV_FILE_REL = "tests/reference/golden/navs.csv"

D = date.fromisoformat


def X(text: str) -> Decimal:  # noqa: N802 - short constructor for NAV literals (inputs, not expected values)
    return calc.parse_nav(text)


# --------------------------------------------------------------------------------------------------------------------
# Synthetic NAV series (inputs)
# --------------------------------------------------------------------------------------------------------------------


def _sip_series(gap: tuple[str, str] | None = None) -> list[tuple[date, Decimal]]:
    """Weekday NAVs from 2023-11-01 to 2024-12-16, with modelled holidays, from a fixed deterministic formula.

    ``gap`` (first and last day, inclusive) removes a run of days as well, to model a scheme that stopped publishing.
    """
    holidays = {D("2023-12-25"), D("2024-01-26"), D("2024-03-25"), D("2024-05-01"), D("2024-08-15"), D("2024-11-01")}
    out: list[tuple[date, Decimal]] = []
    d, k = D("2023-11-01"), 0
    while d <= D("2024-12-16"):
        in_gap = gap is not None and D(gap[0]) <= d <= D(gap[1])
        if d.weekday() < 5 and d not in holidays and not in_gap:
            # Trend plus a bounded zig-zag; quantised to 4 decimals like a published NAV.
            nav = Decimal(25) + Decimal(k) * Decimal("0.0123") + Decimal((k * 37) % 11 - 5) * Decimal("0.05")
            out.append((d, nav.quantize(Decimal("0.0001"))))
            k += 1
        d += timedelta(days=1)
    return out


SERIES: dict[int, dict[str, Any]] = {
    990001: {
        "title": "Exact anniversary, 365 days, no leap day inside",
        "navs": [
            ("2022-06-15", "100.0000"),
            ("2022-12-15", "104.1000"),
            ("2023-06-14", "111.9000"),
            ("2023-06-15", "112.5000"),
        ],
    },
    990002: {
        "title": "Anniversary on a day with no NAV (modelled holiday 2023-11-14)",
        "navs": [
            ("2023-11-10", "98.0000"),
            ("2023-11-13", "100.0000"),
            ("2023-11-15", "101.0000"),
            ("2024-11-14", "110.0000"),
        ],
    },
    990003: {
        "title": "Young scheme: sub-1-year returns, month-end clipping to 29 February",
        "navs": [
            ("2024-02-28", "49.0000"),
            ("2024-02-29", "50.0000"),
            ("2024-05-24", "52.0000"),
            ("2024-05-31", "53.1250"),
        ],
    },
    990004: {
        "title": "Three years of exactly 1,095 days",
        "navs": [("2020-03-02", "20.0000"), ("2023-03-02", "26.6200")],
    },
    990005: {
        "title": "METRICS.md section 2 worked example",
        "navs": [("2021-12-15", "100.0000"), ("2024-12-16", "150.0000")],
    },
    990006: {
        "title": "Stale-start boundary: last NAV exactly 7 and then 8 days before the anniversary",
        "navs": [("2023-11-07", "100.0000"), ("2024-11-14", "108.0000"), ("2024-11-15", "108.5000")],
    },
    990007: {
        "title": "Monthly SIP over 12 months, weekday NAVs with modelled holidays",
        "navs": None,  # generated by _sip_series
    },
    990008: {
        "title": "No NAV for a whole year: every SIP instalment buys on the as-of date",
        "navs": [("2023-06-09", "10.0000"), ("2024-06-14", "11.0000")],
    },
    990009: {
        "title": "As 990007 but no NAVs from 2024-04-01 to 2024-04-07: the April instalment buys exactly 7 days late",
        "navs": None,
        "gap": ("2024-04-01", "2024-04-07"),
    },
    990010: {
        "title": "As 990007 but no NAVs from 2024-04-01 to 2024-04-08: the April instalment buys 8 days late",
        "navs": None,
        "gap": ("2024-04-01", "2024-04-08"),
    },
}


def series_for(code: int) -> list[tuple[date, Decimal]]:
    spec = SERIES[code]["navs"]
    if spec is None:
        return _sip_series(SERIES[code].get("gap"))
    return [(D(d), X(n)) for d, n in spec]


# --------------------------------------------------------------------------------------------------------------------
# Independent methods
# --------------------------------------------------------------------------------------------------------------------


def frac(x: Decimal) -> Fraction:
    return Fraction(x)


def rel_diff(a: Decimal, b: Decimal) -> Decimal:
    with localcontext(calc.CTX):
        if b == 0:
            return abs(a)
        return abs(a - b) / abs(b)


def _int_root(n: int, k: int) -> int | None:
    """The integer k-th root of n if n is a perfect k-th power, else None (binary search on integers)."""
    lo, hi = 0, 1 << (n.bit_length() // k + 1)
    while lo < hi:
        mid = (lo + hi) // 2
        if mid**k < n:
            lo = mid + 1
        else:
            hi = mid
    return lo if lo**k == n else None


def exact_rational_root(ratio: Fraction, num: int, den: int) -> Fraction | None:
    """ratio ** (num/den) exactly when it is rational (num/den in lowest terms, ratio in lowest terms)."""
    top, bottom = _int_root(ratio.numerator, den), _int_root(ratio.denominator, den)
    if top is None or bottom is None:
        return None
    return Fraction(top, bottom) ** num


def float_newton_xirr(cashflows: list[tuple[date, Decimal]]) -> float:
    """XIRR by Newton's method in float: a different solver and arithmetic from calc.xirr."""
    d0 = cashflows[0][0]
    flows = [((d - d0).days / 365.0, float(cf)) for d, cf in cashflows]
    r = 0.1
    for _ in range(200):
        f = sum(cf * (1 + r) ** (-t) for t, cf in flows)
        df = sum(-t * cf * (1 + r) ** (-t - 1) for t, cf in flows)
        step = f / df
        r -= step
        if abs(step) < 1e-15:
            break
    return r


def scan_buy_dates(series: list[tuple[date, Decimal]], scheduled: list[date]) -> list[tuple[date, date | None]]:
    """For each scheduled day, the first NAV date on or after it, by a fresh scan (not calc.next_nav_on_or_after)."""
    nav_dates = sorted(d for d, _ in series)
    out: list[tuple[date, date | None]] = []
    for sd in scheduled:
        later = [d for d in nav_dates if d >= sd]
        out.append((sd, later[0] if later else None))
    return out


def lateness_check(series: list[tuple[date, Decimal]], scheduled: list[date]) -> dict[str, Any]:
    buys = scan_buy_dates(series, scheduled)
    gaps = [((b - sd).days, sd, b) for sd, b in buys if b is not None]
    worst = max(gaps, key=lambda g: g[0])
    return {
        "method": "lateness_days",
        "max_days_late": worst[0],
        "worst_scheduled": worst[1].isoformat(),
        "worst_buy_date": worst[2].isoformat(),
        "stale": worst[0] > 7,
    }


# --------------------------------------------------------------------------------------------------------------------
# Cases
# --------------------------------------------------------------------------------------------------------------------


def s(x: Decimal | None) -> str | None:
    return None if x is None else str(x)


def point_case(case_id: str, title: str, code: int, metric: str, as_of: str, rulebook: str) -> dict[str, Any]:
    series = series_for(code)
    r = calc.compute(series, metric, D(as_of))
    assert isinstance(r, calc.PointResult)
    case: dict[str, Any] = {
        "id": case_id,
        "kind": "metric",
        "title": title,
        "scheme_code": code,
        "metric": metric,
        "as_of": as_of,
        "rulebook": rulebook,
        "expected": {"value": s(r.value), "reason": r.reason, "display": calc.display_pct(r.value)},
        "inputs_used": {
            "start_requested": r.start_requested.isoformat(),
            "start_date": r.start_date.isoformat() if r.start_date else None,
            "start_nav": s(r.start_nav),
            "end_date": r.end_date.isoformat() if r.end_date else None,
            "end_nav": s(r.end_nav),
            "days": r.days,
        },
        "independent_checks": [],
    }
    if r.value is None:
        last_before = [d for d, _ in series if d <= r.start_requested]
        if r.reason == calc.STALE_START:
            gap = (r.start_requested - last_before[-1]).days
            case["hand_check"] = (
                f"Start requested {r.start_requested} (as_of minus the period, section 0.4). The last NAV on or before "
                f"it is on {last_before[-1]}, {gap} days earlier, which is more than 7: null, stale_start (0.3 rule 3)."
            )
            case["independent_checks"].append({"method": "day_count", "gap_days": gap, "stale": gap > calc.STALE_DAYS})
        else:
            case["hand_check"] = (
                f"Start requested {r.start_requested}. The first NAV is on {series[0][0]}, after it: null, "
                "insufficient_history (0.3 rule 4)."
            )
            case["independent_checks"].append(
                {"method": "first_nav_date", "first_nav_date": series[0][0].isoformat(), "after_start": True}
            )
        return case

    assert r.start_nav is not None and r.end_nav is not None and r.days is not None
    ratio = frac(r.end_nav) / frac(r.start_nav)
    lookup_note = (
        f"NAV on {r.start_requested} used"
        if r.start_date == r.start_requested
        else f"no NAV on {r.start_requested}; last NAV on or before it is on {r.start_date} (0.3 rule 2)"
    )
    if metric in calc.ABSOLUTE_PERIODS:
        exact = ratio - 1
        case["independent_checks"].append(
            {
                "method": "fraction",
                "value": s(_fd(exact)),
                "exact": f"{exact.numerator}/{exact.denominator}",
                "rel_diff": s(rel_diff(r.value, _fd(exact))),
            }
        )
        case["hand_check"] = (
            f"{lookup_note}. {r.end_nav} / {r.start_nav} - 1 = {_fd(exact)} (not annualised, section 1)."
        )
    else:
        fl = math.pow(float(r.end_nav) / float(r.start_nav), 365.0 / r.days) - 1  # float on purpose
        case["independent_checks"].append(
            {"method": "float_pow", "value": repr(fl), "rel_diff": s(rel_diff(r.value, Decimal(repr(fl))))}
        )
        g = math.gcd(365, r.days)
        root = exact_rational_root(ratio, 365 // g, r.days // g)
        if root is not None:
            exact = root - 1
            case["independent_checks"].append(
                {
                    "method": "fraction",
                    "value": s(_fd(exact)),
                    "exact": f"{exact.numerator}/{exact.denominator}",
                    "rel_diff": s(rel_diff(r.value, _fd(exact))),
                }
            )
        case["hand_check"] = (
            f"{lookup_note}. days = {r.end_date} - {r.start_date} = {r.days}. "
            f"({r.end_nav} / {r.start_nav}) ^ (365 / {r.days}) - 1 = {r.value}"
            + (
                "."
                if root is None
                else f", exactly {_fd(root - 1)}: days = 365, so the exponent is 1 and CAGR equals the absolute return."
                if r.days == 365
                else f", exactly {_fd(root - 1)} because {_fd(root)} ^ {r.days // g} = {_fd(ratio)} ^ {365 // g}."
            )
        )
    return case


def _fd(x: Fraction) -> Decimal:
    with localcontext(calc.CTX):
        return Decimal(x.numerator) / Decimal(x.denominator)


def sip_case(
    case_id: str,
    title: str,
    code: int | None,
    metric: str,
    as_of: str,
    rulebook: str,
    series: list[tuple[date, Decimal]] | None = None,
    scheduled: list[str] | None = None,
) -> dict[str, Any]:
    if series is None:
        assert code is not None
        series = series_for(code)
    if scheduled is None:
        r = calc.sip_xirr(series, D(as_of), metric)
    else:
        r = calc.sip_on_dates(series, [D(x) for x in scheduled], D(as_of), metric=metric)
    if r.value is None:
        return null_sip_case(case_id, title, code, metric, as_of, rulebook, series, r, scheduled is not None)
    assert r.final_value is not None and r.total_units is not None
    cashflows = [(i.nav_date, -i.amount) for i in r.instalments] + [(r.as_of, r.final_value)]
    # Exact units and final value with fractions.
    units_exact = sum((Fraction(i.amount) / Fraction(i.nav) for i in r.instalments), Fraction(0))
    value_exact = units_exact * Fraction(r.final_nav)
    newton = float_newton_xirr(cashflows)
    with localcontext(calc.CTX):
        eps = Decimal("1e-9")
        npv = calc.xnpv(r.value, cashflows)
        npv_lo, npv_hi = calc.xnpv(r.value - eps, cashflows), calc.xnpv(r.value + eps, cashflows)
        # The same SIP with each cash flow dated on its scheduled day instead (the other reading of section 4).
        alt = calc.xirr([(i.scheduled, -i.amount) for i in r.instalments] + [(r.as_of, r.final_value)])
    moved = [i for i in r.instalments if i.nav_date != i.scheduled]
    case = {
        "id": case_id,
        "kind": "metric" if scheduled is None else "worked_example",
        "title": title,
        "scheme_code": code,
        "metric": metric,
        "as_of": as_of,
        "rulebook": rulebook,
        "expected": {
            "value": s(r.value),
            "reason": r.reason,
            "display": calc.display_pct(r.value),
            "total_invested": s(r.total_invested),
            "total_units": s(r.total_units),
            "final_value": s(r.final_value),
            "absolute_gain": s(r.absolute_gain),
        },
        "inputs_used": {
            "instalments": [
                {
                    "scheduled": i.scheduled.isoformat(),
                    "nav_date": i.nav_date.isoformat(),
                    "nav": str(i.nav),
                    "amount": str(i.amount),
                    "units": str(i.units),
                }
                for i in r.instalments
            ],
            "final_nav_date": r.final_nav_date.isoformat() if r.final_nav_date else None,
            "final_nav": s(r.final_nav),
        },
        "independent_checks": [
            {
                "method": "fraction",
                "what": "total_units",
                "value": s(_fd(units_exact)),
                "rel_diff": s(rel_diff(r.total_units, _fd(units_exact))),
            },
            {
                "method": "fraction",
                "what": "final_value",
                "value": s(_fd(value_exact)),
                "rel_diff": s(rel_diff(r.final_value, _fd(value_exact))),
            },
            {
                "method": "float_newton",
                "what": "xirr",
                "value": repr(newton),
                "rel_diff": s(rel_diff(r.value, Decimal(repr(newton)))),
            },
            {
                "method": "npv_at_rate",
                "what": "xirr",
                "npv": s(npv),
                "npv_at_rate_minus_1e-9": s(npv_lo),
                "npv_at_rate_plus_1e-9": s(npv_hi),
                "sign_change": (npv_lo > 0) != (npv_hi > 0),
            },
            lateness_check(series, [i.scheduled for i in r.instalments]),
        ],
        "hand_check": (
            f"{len(r.instalments)} instalments of {calc.SIP_AMOUNT}. "
            + (
                "Scheduled days without a NAV buy at the next NAV date: "
                + ", ".join(f"{i.scheduled} -> {i.nav_date}" for i in moved)
                + ". "
                if moved
                else ""
            )
            + f"Units = sum of amount / NAV = {r.total_units}; value on {r.as_of} = units x {r.final_nav} = "
            f"{r.final_value}. XIRR solves sum CF / (1 + r) ^ (days / 365) = 0: r = {r.value}."
        ),
        "sensitivity": {
            "note": "Not an expected value. XIRR if each cash flow were dated on its scheduled day instead of the "
            "NAV date it buys at (the reading METRICS.md section 4 step 3 did not adopt in 1.2.1).",
            "xirr_cash_flows_on_scheduled_days": s(alt),
        },
    }
    return case


def null_sip_case(
    case_id: str,
    title: str,
    code: int | None,
    metric: str,
    as_of: str,
    rulebook: str,
    series: list[tuple[date, Decimal]],
    r: calc.SipResult,
    explicit: bool,
) -> dict[str, Any]:
    """A SIP whose XIRR is null (METRICS.md §4 "Null results"): the reason, the line-up and independent checks."""
    scheduled = [i.scheduled for i in r.instalments]
    late = lateness_check(series, scheduled)
    checks: list[dict[str, Any]] = [late]
    sensitivity: dict[str, Any] | None = None
    buys = scan_buy_dates(series, scheduled)
    dates = sorted({b.isoformat() for _, b in buys if b is not None} | {as_of})
    if r.reason == calc.SINGLE_DATE:
        assert r.final_nav is not None
        units = sum((Fraction(i.amount) / Fraction(i.nav) for i in r.instalments), Fraction(0))
        npv = units * Fraction(r.final_nav) - sum((Fraction(i.amount) for i in r.instalments), Fraction(0))
        checks.append(
            {
                "method": "cash_flow_dates",
                "distinct_dates": dates,
                "single_date": len(dates) == 1,
                "npv_every_rate": f"{npv.numerator}/{npv.denominator}",
            }
        )
        hand = (
            f"{len(r.instalments)} instalment(s), scheduled {scheduled[0]} to {scheduled[-1]}. Each buys at the first "
            f"NAV on or after its scheduled day, which is {dates[0]} for every one (up to {late['max_days_late']} days "
            f"late), the same date as the final value. Every exponent (d - d0) / 365 is 0, so the NPV is "
            f"{npv.numerator}/{npv.denominator} for every rate and no rate solves it: null, xirr_undefined_single_date "
            "(section 4; checked before stale_instalment)."
        )
    elif r.reason == calc.STALE_INSTALMENT:
        assert r.final_value is not None
        with localcontext(calc.CTX):
            would_be = calc.xirr([(i.nav_date, -i.amount) for i in r.instalments] + [(r.as_of, r.final_value)])
        sensitivity = {
            "note": "Not an expected value. The XIRR these cash flows would give without the 7-day limit (the "
            "METRICS.md 1.2.1 reading, reversed in 1.3.0).",
            "xirr_without_limit": s(would_be),
        }
        hand = (
            f"{len(r.instalments)} instalments. The instalment scheduled on {late['worst_scheduled']} has no NAV until "
            f"{late['worst_buy_date']}, {late['max_days_late']} days later, which is more than 7: null, "
            "stale_instalment (section 4)."
        )
    else:  # pragma: no cover - no golden case yet
        hand = f"null, {r.reason}."
    case: dict[str, Any] = {
        "id": case_id,
        "kind": "worked_example" if explicit else "metric",
        "title": title,
        "scheme_code": code,
        "metric": metric,
        "as_of": as_of,
        "rulebook": rulebook,
        "expected": {"value": None, "reason": r.reason, "display": calc.display_pct(None)},
        "inputs_used": {
            "instalments": [
                {"scheduled": i.scheduled.isoformat(), "nav_date": i.nav_date.isoformat(), "nav": str(i.nav)}
                for i in r.instalments
            ],
            "final_nav_date": r.final_nav_date.isoformat() if r.final_nav_date else None,
            "final_nav": s(r.final_nav),
        },
        "independent_checks": checks,
        "hand_check": hand,
    }
    if sensitivity is not None:
        case["sensitivity"] = sensitivity
    return case


def build_cases() -> list[dict[str, Any]]:
    t = {code: spec["title"] for code, spec in SERIES.items()}
    worked_series = [
        (D("2024-01-01"), X("10.00")),
        (D("2024-02-01"), X("11.00")),
        (D("2024-03-01"), X("9.50")),
        (D("2024-04-01"), X("10.50")),
    ]
    return [
        point_case(
            "G01",
            "1-year CAGR, NAV on the exact anniversary. " + t[990001],
            990001,
            "cagr_1y",
            "2023-06-15",
            "2, 0.3 rule 1, 0.4",
        ),
        point_case(
            "G02",
            "1-year CAGR, anniversary has no NAV, lookup rule. " + t[990002],
            990002,
            "cagr_1y",
            "2024-11-14",
            "2, 0.3 rule 2",
        ),
        point_case(
            "G03",
            "3-month absolute return from 31 May, start clipped to 29 February. " + t[990003],
            990003,
            "abs_3m",
            "2024-05-31",
            "1, 0.4",
        ),
        point_case("G04", "1-week absolute return. " + t[990003], 990003, "abs_1w", "2024-05-31", "1, 0.4"),
        point_case(
            "G05",
            "1-year CAGR of a scheme under one year old. " + t[990003],
            990003,
            "cagr_1y",
            "2024-05-31",
            "2 (under one year old), 0.3 rule 4",
        ),
        point_case(
            "G06", "3-year CAGR over exactly 1,095 days. " + t[990004], 990004, "cagr_3y", "2023-03-02", "2, 0.3 rule 1"
        ),
        point_case(
            "G07",
            "5-year CAGR with only 3 years of history. " + t[990004],
            990004,
            "cagr_5y",
            "2023-03-02",
            "2, 0.3 rule 4",
        ),
        point_case(
            "G08",
            "3-year CAGR, the rulebook's worked example (start falls back one day). " + t[990005],
            990005,
            "cagr_3y",
            "2024-12-16",
            "2 worked example, 0.3 rule 2",
        ),
        point_case(
            "G09",
            "1-year CAGR, last NAV exactly 7 days before the anniversary (not stale). " + t[990006],
            990006,
            "cagr_1y",
            "2024-11-14",
            "2, 0.3 rule 3",
        ),
        point_case(
            "G10",
            "1-year CAGR, last NAV 8 days before the anniversary (stale). " + t[990006],
            990006,
            "cagr_1y",
            "2024-11-15",
            "2, 0.3 rule 3",
        ),
        sip_case(
            "G11",
            "SIP XIRR over 12 months; 1sts on weekends and modelled holidays buy at the next NAV. " + t[990007],
            990007,
            "sip_xirr_1y",
            "2024-12-16",
            "4",
        ),
        sip_case(
            "W01",
            "METRICS.md section 4 worked example (three explicit instalments, not a trailing period)",
            None,
            "sip_xirr",
            "2024-04-01",
            "4 worked example",
            series=worked_series,
            scheduled=["2024-01-01", "2024-02-01", "2024-03-01"],
        ),
        sip_case(
            "G12",
            "1-year SIP where every instalment buys on the as-of date (cash flows on one date). " + t[990008],
            990008,
            "sip_xirr_1y",
            "2024-06-14",
            "4 null results (xirr_undefined_single_date, checked before stale_instalment)",
        ),
        sip_case(
            "G13",
            "1-year SIP with one instalment exactly 7 days late (still counts). " + t[990009],
            990009,
            "sip_xirr_1y",
            "2024-12-16",
            "4 Day (7-day limit, boundary)",
        ),
        sip_case(
            "G14",
            "1-year SIP with one instalment 8 days late (stale). " + t[990010],
            990010,
            "sip_xirr_1y",
            "2024-12-16",
            "4 Day (stale_instalment)",
        ),
        sip_case(
            "W02",
            "One instalment on the as-of date itself: cash flows on one date (explicit date, not a trailing period)",
            None,
            "sip_xirr",
            "2024-04-01",
            "4 null results (xirr_undefined_single_date)",
            series=worked_series,
            scheduled=["2024-04-01"],
        ),
    ]


# --------------------------------------------------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------------------------------------------------


def render() -> dict[Path, str]:
    cases = build_cases()
    navs = io.StringIO()
    w = csv.writer(navs, lineterminator="\n")
    w.writerow(["scheme_code", "nav_date", "nav"])
    for code in SERIES:
        for d, nav in series_for(code):
            w.writerow([code, d.isoformat(), str(nav)])
    golden = io.StringIO()
    w = csv.writer(golden, lineterminator="\n")
    w.writerow(["case_id", "scheme_code", "metric", "as_of", "expected_value", "expected_reason", "nav_file"])
    for c in cases:
        if c["kind"] == "metric":
            w.writerow(
                [
                    c["id"],
                    c["scheme_code"],
                    c["metric"],
                    c["as_of"],
                    c["expected"]["value"] or "",
                    c["expected"]["reason"] or "",
                    NAV_FILE_REL,
                ]
            )
    doc = {
        "metrics_version": calc.METRICS_VERSION,
        "generated_by": "python -m expert.make_golden",
        "about": "Synthetic golden cases for the core returns. Scheme codes 990001-990010 are not AMFI codes. "
        "Expected values are expert.calc output at 28 significant digits; each case has an independent check by a "
        "different method. Values are fractions (0.125 = 12.50%). 'display' is the half-up 2-decimal percentage.",
        "series": {str(k): v["title"] for k, v in SERIES.items()},
        "cases": cases,
    }
    return {
        NAVS_CSV: navs.getvalue(),
        GOLDEN_SET_CSV: golden.getvalue(),
        CASES_JSON: json.dumps(doc, indent=2, ensure_ascii=False) + "\n",
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--check", action="store_true", help="compare with the committed fixtures, write nothing")
    args = p.parse_args(argv)
    out = render()
    if args.check:
        stale = [
            str(path.relative_to(ROOT))
            for path, text in out.items()
            if not path.exists() or path.read_text(encoding="utf-8") != text
        ]
        if stale:
            print("Fixtures differ from a fresh run: " + ", ".join(stale))
            return 1
        print("Fixtures match a fresh run.")
        return 0
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    for path, text in out.items():
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
