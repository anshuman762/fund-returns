"""METRICS.md section 8 validation. Pure functions: no I/O, no clock (``today`` is passed in).

Section 8 (v1.0.0) quarantines a NAV row when:
- the NAV is zero, negative or not a number;
- the date is in the future or before the scheme's launch;
- the day-on-day change exceeds the category limit (20% equity/hybrid/index, 5% debt, 1% liquid/money market/
  overnight);
- the scheme code is not in the scheme master.
and holds the whole night's load when the number of schemes reported falls more than 10% below the previous trading
day.

Interpretations (open questions for the fund expert are in pipeline/QUESTIONS.md):
- "Not a number": the row is skipped and counted (rows_skipped), and recorded in raw.quarantine already resolved as
  'skipped_non_numeric' so it is visible but does not enter the daily review queue.
- "Not in the scheme master": the master is refreshed from the same file before validation, so this means "the row
  has no usable scheme code".
- "Before the scheme's launch": we have no launch-date source yet, so this check is not applied (Q3).
- "Previous NAV" = the latest stored NAV strictly before the row's date for that scheme, or a row accepted earlier
  in the same file if that is later.
- Category 'other' uses the 20% limit provisionally (Q2).
- A row whose (scheme_code, nav_date) is already stored with the same NAV is 'unchanged' and is not re-validated.

Two guards that are not in section 8 but protect the data: a row with an unparseable date is quarantined as
'bad_date' (it cannot be keyed), and a NAV with more than 8 decimals or 12 integer digits is quarantined as
'nav_exceeds_storage_precision' (NUMERIC(20,8) would otherwise round it silently).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from pipeline.amfi import MalformedLine, NavRow

# METRICS.md v1.0.0 section 8. Do not change here; ask the fund expert to change METRICS.md first.
METRICS_VERSION = "1.0.0"
DAY_CHANGE_LIMITS: dict[str, Decimal] = {
    "equity": Decimal("0.20"),
    "hybrid": Decimal("0.20"),
    "index": Decimal("0.20"),
    "debt": Decimal("0.05"),
    "liquid_mm_overnight": Decimal("0.01"),
    "other": Decimal("0.20"),  # PROVISIONAL: not specified by section 8; see pipeline/QUESTIONS.md Q2
}
HOLD_MAX_DROP = Decimal("0.10")  # more than 10% fewer schemes than the previous trading day -> hold

NAV_MAX_SCALE = 8  # NUMERIC(20,8)
NAV_MAX_INT_DIGITS = 12

# Outcomes
INSERT = "insert"
CORRECT = "correct"
UNCHANGED = "unchanged"
QUARANTINE = "quarantine"
SKIPPED = "skipped"

# Quarantine reasons
R_NOT_A_NUMBER = "nav_not_a_number"
R_NOT_POSITIVE = "nav_not_positive"
R_FUTURE = "future_date"
R_DAY_CHANGE = "day_change_exceeds_limit"
R_NO_CODE = "no_scheme_code"
R_BAD_DATE = "bad_date"
R_PRECISION = "nav_exceeds_storage_precision"
R_DUPLICATE = "conflicting_duplicate_in_file"
R_MALFORMED = "malformed_line"

SKIPPED_RESOLUTION = "skipped_non_numeric"

Key = tuple[int, date]


@dataclass(frozen=True)
class Decision:
    outcome: str
    row: NavRow | None = None  # None only for malformed lines
    malformed: MalformedLine | None = None
    reason: str | None = None
    detail: str | None = None
    old_nav: Decimal | None = None

    @property
    def raw_line(self) -> str:
        return self.row.raw_line if self.row else self.malformed.raw_line  # type: ignore[union-attr]


@dataclass
class ValidationResult:
    decisions: list[Decision] = field(default_factory=list)

    def by_outcome(self, outcome: str) -> list[Decision]:
        return [d for d in self.decisions if d.outcome == outcome]

    def counts(self) -> dict[str, int]:
        c = {INSERT: 0, CORRECT: 0, UNCHANGED: 0, QUARANTINE: 0, SKIPPED: 0}
        for d in self.decisions:
            c[d.outcome] += 1
        return c


@dataclass(frozen=True)
class HoldDecision:
    held: bool
    detail: str


def hold_check(
    latest_date: date | None, latest_count: int, previous_date: date | None, previous_count: int
) -> HoldDecision:
    """Whole-load hold rule: held when latest_count is more than 10% below previous_count."""
    if latest_date is None:
        return HoldDecision(False, "file has no dated NAV rows; hold rule not applicable")
    if previous_date is None or previous_count <= 0:
        return HoldDecision(False, f"no previous trading day in ts.nav before {latest_date}; hold rule not applied")
    floor = Decimal(previous_count) * (1 - HOLD_MAX_DROP)
    held = Decimal(latest_count) < floor
    detail = (
        f"{latest_count} schemes on {latest_date} vs {previous_count} on {previous_date} (hold if fewer than {floor})"
    )
    return HoldDecision(held, detail)


def validate(
    rows: Iterable[NavRow],
    skipped: Iterable[NavRow],
    malformed: Iterable[MalformedLine],
    categories: Mapping[int, str],
    existing: Mapping[Key, Decimal],
    previous: Mapping[Key, tuple[date, Decimal]],
    today: date,
) -> ValidationResult:
    """Decide what happens to every line of a parsed file.

    categories: scheme_code -> category_class (from the refreshed scheme master).
    existing:   (scheme_code, nav_date) -> NAV already stored in ts.nav.
    previous:   (scheme_code, nav_date) -> (date, NAV) of the latest stored NAV strictly before nav_date.
    today:      today's date in IST.
    """
    result = ValidationResult()
    out = result.decisions

    for m in malformed:
        out.append(Decision(QUARANTINE, malformed=m, reason=R_MALFORMED, detail=m.reason))
    for r in skipped:
        out.append(Decision(SKIPPED, row=r, reason=R_NOT_A_NUMBER, detail=f"NAV text {r.nav_text!r}"))

    rows = list(rows)

    # Same (code, date) more than once in one file: identical copies collapse; conflicting values are all held back.
    values_by_key: dict[Key, set[Decimal]] = {}
    for r in rows:
        if r.scheme_code is not None and r.nav_date is not None and r.nav is not None:
            values_by_key.setdefault((r.scheme_code, r.nav_date), set()).add(r.nav)
    conflicting = {k for k, v in values_by_key.items() if len(v) > 1}

    candidates: list[NavRow] = []
    seen: set[Key] = set()
    for r in rows:
        assert r.nav is not None
        if r.scheme_code is None:
            out.append(Decision(QUARANTINE, row=r, reason=R_NO_CODE, detail=f"scheme code {r.scheme_code_text!r}"))
            continue
        if r.nav_date is None:
            out.append(Decision(QUARANTINE, row=r, reason=R_BAD_DATE, detail=f"date {r.date_text!r}"))
            continue
        key = (r.scheme_code, r.nav_date)
        if key in conflicting:
            vals = ", ".join(sorted(str(v) for v in values_by_key[key]))
            out.append(Decision(QUARANTINE, row=r, reason=R_DUPLICATE, detail=f"values in file: {vals}"))
            continue
        if key in seen:
            out.append(Decision(UNCHANGED, row=r, detail="identical duplicate line in file"))
            continue
        seen.add(key)
        stored = existing.get(key)
        if stored is not None and stored == r.nav:
            out.append(Decision(UNCHANGED, row=r))
            continue
        if r.nav <= 0:
            out.append(Decision(QUARANTINE, row=r, reason=R_NOT_POSITIVE, detail=f"NAV {r.nav_text}"))
            continue
        if not _fits_storage(r.nav):
            out.append(Decision(QUARANTINE, row=r, reason=R_PRECISION, detail=f"NAV {r.nav_text} > NUMERIC(20,8)"))
            continue
        if r.nav_date > today:
            out.append(Decision(QUARANTINE, row=r, reason=R_FUTURE, detail=f"{r.nav_date} is after {today} (IST)"))
            continue
        candidates.append(r)

    # Day-on-day change, in date order per scheme so a row accepted earlier in this file can be the previous NAV.
    candidates.sort(key=lambda r: (r.scheme_code, r.nav_date, r.line_no))
    last_accepted: dict[int, tuple[date, Decimal]] = {}
    for r in candidates:
        assert r.scheme_code is not None and r.nav_date is not None and r.nav is not None
        key = (r.scheme_code, r.nav_date)
        prev = previous.get(key)
        in_file = last_accepted.get(r.scheme_code)
        if in_file is not None and (prev is None or in_file[0] >= prev[0]):
            prev = in_file
        if prev is not None:
            cls = categories.get(r.scheme_code, "other")
            limit = DAY_CHANGE_LIMITS.get(cls, DAY_CHANGE_LIMITS["other"])
            change = r.nav / prev[1] - 1
            if abs(change) > limit:
                detail = (
                    f"change {_pct(change)} from {prev[1].normalize():f} on {prev[0]} to {r.nav_text}; "
                    f"limit {_pct(limit, signed=False)} ({cls})"
                )
                out.append(Decision(QUARANTINE, row=r, reason=R_DAY_CHANGE, detail=detail))
                continue
        stored = existing.get(key)
        if stored is not None:
            out.append(Decision(CORRECT, row=r, old_nav=stored, detail=f"was {stored.normalize():f}"))
        else:
            out.append(Decision(INSERT, row=r))
        last_accepted[r.scheme_code] = (r.nav_date, r.nav)

    return result


def _fits_storage(nav: Decimal) -> bool:
    sign, digits, exponent = nav.as_tuple()
    assert isinstance(exponent, int)
    scale = max(0, -exponent)
    int_digits = max(0, len(digits) + exponent)
    return scale <= NAV_MAX_SCALE and int_digits <= NAV_MAX_INT_DIGITS


def _pct(x: Decimal, signed: bool = True) -> str:
    """Display-only percentage, 2 decimals, half-up (CLAUDE.md rounding rule)."""
    q = (x * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{q:+f}%" if signed else f"{q:f}%"
