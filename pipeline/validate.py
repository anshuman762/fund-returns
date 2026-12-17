"""METRICS.md section 8 (version 1.2.0) ingest validation. Pure functions: no I/O, no clock (``today`` is passed in).

What each rule does, by subsection:

- 8.1  A non-numeric NAV is skipped, counted in rows_skipped, and recorded already resolved 'skipped_non_numeric'.
- 8.2  Zero/negative NAV, future date and unusable scheme code are quarantined for a person. A new positive code is
       accepted (the master is refreshed from the same file). There is no launch-date check. Storage guards (bad date,
       NAV beyond NUMERIC(20,8), conflicting duplicates in one file, malformed lines) are quarantined as before.
- 8.3  Day-on-day check against the stored neighbours S (latest stored before the row) and N (earliest stored after
       it, only if at most 7 calendar days after the row: 8.3.3, new in 1.2.0), and Q (latest row of the scheme's
       open day-change item, if dated after S and before the row), with gap-scaled limits (8.3.2), a first-NAV floor
       of 1.0000 (8.3.4), and automatic confirmation or rejection of a quarantined jump by the next NAV (8.3.5). A row
       with no S, no N within 7 days and no Q is a first NAV, even when later NAVs are stored. Rows are decided per
       scheme in date order, and each decision counts before the next row is checked (a row loaded earlier in the run
       becomes S; a row quarantined becomes Q).
- 8.3.6 One open item per (scheme code, reason). A row with no usable code gets its own item.
- 8.3.7 The one-off re-check of rows held under 1.1.0 by a distant N is in pipeline.recheck (it uses this module).
- 8.4  Whole-load hold rule (daily file only): ``hold_check``.

Interpretations where the text leaves a choice:

- Q is used only when S exists ("dated after S" cannot be evaluated otherwise); a scheme with no stored NAV is on its
  first NAV (8.3.4) even if a legacy day-change item is open.
- A quarantined row already recorded in raw.quarantine (same reason, code, date and NAV text, or same line when there
  is no code) is a re-sighting: counted as quarantined, but it does not join or open an item again. This keeps a
  re-run of any file a no-op.
- A row whose (scheme_code, nav_date) is already stored with the same NAV is 'unchanged' and is not re-validated.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext

from pipeline.amfi import MalformedLine, NavRow

# METRICS.md v1.2.0 section 8. Do not change here; ask the fund expert to change METRICS.md first.
METRICS_VERSION = "1.2.0"
DAY_CHANGE_LIMITS: dict[str, Decimal] = {  # 8.3.1
    "equity": Decimal("0.20"),
    "hybrid": Decimal("0.20"),
    "index": Decimal("0.20"),
    "debt": Decimal("0.05"),
    "liquid_mm_overnight": Decimal("0.01"),
    "other": Decimal("0.20"),
}
GAP_PLAIN_DAYS = 7  # 8.3.2: gaps up to 7 days use the plain limit
GAP_LIMIT_CAP = Decimal("0.50")  # 8.3.2: scaled limit never above 50%
HALVING = Decimal("0.5")  # 8.3.2: NAV / ref <= 0.5 always fails; 8.3.5: confirm only if 0.5 < Q / S
DOUBLING = Decimal("2")  # 8.3.2: NAV / ref >= 2 always fails; 8.3.5: confirm only if Q / S < 2
FIRST_NAV_MIN = Decimal("1.0000")  # 8.3.4: a first NAV below this goes to review
N_MAX_DAYS = 7  # 8.3.3 (1.2.0): a stored NAV after the row is N only if at most 7 calendar days after it

HOLD_EXCLUDED_CLASS = "liquid_mm_overnight"  # 8.4: not counted in c(d)
HOLD_WINDOW_DAYS = 30  # 8.4: stored dates from today - 30 to today - 1
HOLD_BUSINESS_SHARE = Decimal("0.10")  # 8.4: business date = c(d) >= 10% of the largest c(d) in the window
HOLD_BASELINE_DATES = 10  # 8.4: median of the 10 most recent business dates
HOLD_MIN_BASELINE_DATES = 5  # 8.4: fewer -> hold rule not applied
HOLD_FILE_DATE_SHARE = Decimal("0.10")  # 8.4: file date D = latest date with c(d) >= 10% of B
HOLD_MIN_SHARE = Decimal("0.90")  # 8.4: held when c(D) < 90% of B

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
R_FIRST_NAV = "first_nav_implausible"
R_NO_CODE = "no_scheme_code"
R_BAD_DATE = "bad_date"
R_PRECISION = "nav_exceeds_storage_precision"
R_DUPLICATE = "conflicting_duplicate_in_file"
R_MALFORMED = "malformed_line"

# Resolution codes set by the pipeline (ref.quarantine_resolution)
SKIPPED_RESOLUTION = "skipped_non_numeric"
RES_CONFIRMED = "confirmed_by_next_nav"
RES_REJECTED = "rejected_reverted"

# Review marks on day-change items (8.3.5)
MARK_EXTREME = "extreme_move"
MARK_AMBIGUOUS = "ambiguous"

# Item events, applied by pipeline.db.apply_item_events (set-based, same result as applying them in order)
EV_OPEN = "open"
EV_ROW = "row"
EV_MARK = "mark"
EV_RESOLVE = "resolve"
EV_RELEASE = "release"

Key = tuple[int, date]
# Same columns as the raw.quarantine dedupe index; the raw line stands in for line_key when there is no scheme code.
QuarantineKey = tuple[str, int | None, date | None, str | None, str | None]


@dataclass
class Decision:
    outcome: str
    row: NavRow | None = None  # None only for malformed lines
    malformed: MalformedLine | None = None
    reason: str | None = None
    detail: str | None = None
    old_nav: Decimal | None = None
    item: int | None = None  # item this row is recorded in: existing item_id (> 0) or a new item (< 0)
    record: bool = False  # write a new raw.quarantine row for this decision
    released: bool = False  # quarantined earlier in this run, then loaded by a confirming next NAV (8.3.5)

    @property
    def raw_line(self) -> str:
        return self.row.raw_line if self.row else self.malformed.raw_line  # type: ignore[union-attr]


@dataclass(frozen=True)
class QRow:
    """A quarantined row that can serve as Q: from raw.quarantine (quarantine_id) or from this run (decision)."""

    nav_date: date
    nav: Decimal
    quarantine_id: int | None = None
    decision: int | None = None


@dataclass(frozen=True)
class OpenItem:
    item_id: int
    scheme_code: int
    reason: str
    mark: str | None
    latest: QRow | None  # latest-dated unloaded row (day-change items only)


@dataclass(frozen=True)
class ItemEvent:
    kind: str  # EV_OPEN, EV_ROW, EV_MARK, EV_RESOLVE, EV_RELEASE
    item: int
    scheme_code: int | None = None
    reason: str | None = None
    decision: int | None = None  # EV_ROW, or EV_RELEASE of a row from this run
    quarantine_id: int | None = None  # EV_RELEASE of a row from an earlier run
    value: str | None = None  # mark or resolution code
    detail: str | None = None


@dataclass(frozen=True)
class Release:
    """A row quarantined in an earlier run that this run loads into ts.nav (8.3.5 confirmation)."""

    scheme_code: int
    nav_date: date
    nav: Decimal
    quarantine_id: int


@dataclass
class ValidationResult:
    decisions: list[Decision] = field(default_factory=list)
    events: list[ItemEvent] = field(default_factory=list)
    releases: list[Release] = field(default_factory=list)

    def by_outcome(self, outcome: str) -> list[Decision]:
        return [d for d in self.decisions if d.outcome == outcome]

    def counts(self) -> dict[str, int]:
        c = {INSERT: 0, CORRECT: 0, UNCHANGED: 0, QUARANTINE: 0, SKIPPED: 0}
        for d in self.decisions:
            c[d.outcome] += 1
        return c


# ---------------------------------------------------------------------------------------------------------------
# 8.3.2 gap scaling
# ---------------------------------------------------------------------------------------------------------------


def effective_limit(limit: Decimal, gap_days: int) -> Decimal:
    """limit if gap <= 7 days, else min(limit * sqrt(gap / 7), 0.50). Decimal, 28 significant digits."""
    if gap_days <= GAP_PLAIN_DAYS:
        return limit
    with localcontext() as ctx:
        ctx.prec = 28
        scaled = limit * (Decimal(gap_days) / Decimal(GAP_PLAIN_DAYS)).sqrt()
    return min(scaled, GAP_LIMIT_CAP)


def change_fails(nav: Decimal, ref: Decimal, limit: Decimal, gap_days: int) -> bool:
    """|NAV / ref - 1| > limit_eff, or NAV / ref <= 0.5, or NAV / ref >= 2 (8.3.2)."""
    with localcontext() as ctx:
        ctx.prec = 28
        ratio = nav / ref
    return abs(ratio - 1) > effective_limit(limit, gap_days) or ratio <= HALVING or ratio >= DOUBLING


# ---------------------------------------------------------------------------------------------------------------
# 8.4 hold rule
# ---------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class HoldDecision:
    held: bool
    detail: str
    applied: bool = True
    file_date: date | None = None
    notes: tuple[str, ...] = ()


def _median(values: list[int]) -> Decimal:
    s = sorted(values)
    mid = len(s) // 2
    return Decimal(s[mid]) if len(s) % 2 else (Decimal(s[mid - 1]) + Decimal(s[mid])) / 2


def hold_check(file_counts: Mapping[date, int], stored_counts: Mapping[date, int], today: date) -> HoldDecision:
    """Whole-load hold rule (8.4).

    file_counts:   d -> distinct scheme codes outside the overnight/liquid/money-market class with a numeric NAV
                   dated d in the file (before row checks).
    stored_counts: d -> the same count from ts.nav (only dates from today - 30 to today - 1 are used).
    """
    lo, hi = today - timedelta(days=HOLD_WINDOW_DAYS), today - timedelta(days=1)
    window = {d: c for d, c in stored_counts.items() if lo <= d <= hi and c > 0}
    largest = max(window.values(), default=0)
    business = sorted((d for d, c in window.items() if Decimal(c) >= HOLD_BUSINESS_SHARE * largest), reverse=True)
    recent = business[:HOLD_BASELINE_DATES]
    if len(recent) < HOLD_MIN_BASELINE_DATES:
        detail = (
            f"hold rule not applied: {len(recent)} business date(s) stored between {lo} and {hi}, "
            f"needs {HOLD_MIN_BASELINE_DATES}"
        )
        return HoldDecision(False, detail, applied=False, notes=(detail,))

    baseline = _median([window[d] for d in recent])
    file_floor = HOLD_FILE_DATE_SHARE * baseline
    dated = {d: c for d, c in file_counts.items() if d <= today}
    business_in_file = [d for d, c in dated.items() if Decimal(c) >= file_floor]
    file_date = max(business_in_file, default=None)
    thin_after = sorted(
        (d, c) for d, c in dated.items() if Decimal(c) < file_floor and (file_date is None or d > file_date)
    )
    notes = [
        f"hold baseline B={baseline} (median of {len(recent)} business dates {recent[-1]}..{recent[0]}); "
        f"thin below {file_floor}"
    ]
    notes += [f"thin date {d} after file date: {c} schemes" for d, c in thin_after]

    hold_floor = HOLD_MIN_SHARE * baseline
    if file_date is None:
        detail = f"no file date: no date on or before {today} has at least {file_floor} schemes (B={baseline})"
        return HoldDecision(True, detail, file_date=None, notes=tuple(notes))
    count = dated[file_date]
    held = Decimal(count) < hold_floor
    detail = f"file date {file_date}: {count} schemes vs baseline {baseline} (hold if fewer than {hold_floor})"
    return HoldDecision(held, detail, file_date=file_date, notes=tuple([detail, *notes]))


# ---------------------------------------------------------------------------------------------------------------
# Row validation
# ---------------------------------------------------------------------------------------------------------------


def quarantine_key(d: Decision) -> QuarantineKey:
    r = d.row
    assert d.reason is not None
    if r is None:
        return (d.reason, None, None, None, d.raw_line)
    return (d.reason, r.scheme_code, r.nav_date, r.nav_text, r.raw_line if r.scheme_code is None else None)


def validate(
    rows: Iterable[NavRow],
    skipped: Iterable[NavRow],
    malformed: Iterable[MalformedLine],
    categories: Mapping[int, str],
    existing: Mapping[Key, Decimal],
    previous: Mapping[Key, tuple[date, Decimal]],
    today: date,
    *,
    following: Mapping[Key, tuple[date, Decimal]] | None = None,
    open_items: Mapping[tuple[int, str], OpenItem] | None = None,
    recorded: Iterable[QuarantineKey] | None = None,
) -> ValidationResult:
    """Decide what happens to every line of a parsed file.

    categories: scheme_code -> category_class (from the refreshed scheme master).
    existing:   (scheme_code, nav_date) -> NAV already stored in ts.nav.
    previous:   (scheme_code, nav_date) -> (date, NAV) of the latest stored NAV strictly before nav_date (S).
    today:      today's date in IST.
    following:  (scheme_code, nav_date) -> (date, NAV) of the earliest stored NAV strictly after nav_date. It is
                used as N only if dated at most N_MAX_DAYS after nav_date (8.3.3); a later one is ignored here even if
                the caller passes it (pipeline.db.nav_context already leaves it out).
    open_items: (scheme_code, reason) -> the open quarantine item for that pair.
    recorded:   quarantine keys already in raw.quarantine (re-sightings change nothing).
    """
    v = _Validator(categories, existing, previous, following or {}, open_items or {}, set(recorded or ()), today)
    return v.run(rows, skipped, malformed)


@dataclass
class _ItemState:
    item_id: int
    mark: str | None
    latest: QRow | None


class _Validator:
    def __init__(
        self,
        categories: Mapping[int, str],
        existing: Mapping[Key, Decimal],
        previous: Mapping[Key, tuple[date, Decimal]],
        following: Mapping[Key, tuple[date, Decimal]],
        open_items: Mapping[tuple[int, str], OpenItem],
        recorded: set[QuarantineKey],
        today: date,
    ) -> None:
        self.categories = categories
        self.existing = existing
        self.previous = previous
        self.following = following
        self.recorded = recorded
        self.today = today
        self.items = {k: _ItemState(i.item_id, i.mark, i.latest) for k, i in open_items.items()}
        self.stored_in_run: dict[int, tuple[date, Decimal]] = {}  # latest row stored by this run, per scheme
        self.next_new_item = -1
        self.result = ValidationResult()

    # -- bookkeeping ----------------------------------------------------------------------------------------------

    def _new_item(self, code: int | None, reason: str) -> int:
        ref = self.next_new_item
        self.next_new_item -= 1
        self.result.events.append(ItemEvent(EV_OPEN, ref, scheme_code=code, reason=reason))
        return ref

    def _quarantine(self, d: Decision) -> int:
        """Record a quarantined row and attach it to its item (8.3.6). Returns the decision index."""
        d.outcome = QUARANTINE
        out = self.result.decisions
        idx = len(out)
        out.append(d)
        key = quarantine_key(d)
        if key in self.recorded:
            return idx  # re-sighting: already recorded, changes nothing
        self.recorded.add(key)
        d.record = True
        assert d.reason is not None
        code = d.row.scheme_code if d.row else None
        if code is None:
            d.item = self._new_item(None, d.reason)
        else:
            st = self.items.get((code, d.reason))
            if st is None:
                st = _ItemState(self._new_item(code, d.reason), None, None)
                self.items[(code, d.reason)] = st
            d.item = st.item_id
            if d.reason == R_DAY_CHANGE and d.row is not None:
                r = d.row
                assert r.nav_date is not None and r.nav is not None
                if st.latest is None or r.nav_date >= st.latest.nav_date:
                    st.latest = QRow(r.nav_date, r.nav, decision=idx)
        self.result.events.append(ItemEvent(EV_ROW, d.item, decision=idx))
        return idx

    def _accept(self, r: NavRow, detail: str | None = None) -> None:
        assert r.scheme_code is not None and r.nav_date is not None and r.nav is not None
        stored = self.existing.get((r.scheme_code, r.nav_date))
        if stored is not None:
            was = f"was {stored.normalize():f}"
            self.result.decisions.append(
                Decision(CORRECT, row=r, old_nav=stored, detail=f"{was}; {detail}" if detail else was)
            )
        else:
            self.result.decisions.append(Decision(INSERT, row=r, detail=detail))
        self.stored_in_run[r.scheme_code] = (r.nav_date, r.nav)

    def _mark(self, code: int, st: _ItemState, mark: str, detail: str) -> None:
        if st.mark != mark:
            st.mark = mark
            self.result.events.append(ItemEvent(EV_MARK, st.item_id, scheme_code=code, value=mark, detail=detail))

    # -- the run --------------------------------------------------------------------------------------------------

    def run(
        self, rows: Iterable[NavRow], skipped: Iterable[NavRow], malformed: Iterable[MalformedLine]
    ) -> ValidationResult:
        out = self.result.decisions
        for m in malformed:
            self._quarantine(Decision(QUARANTINE, malformed=m, reason=R_MALFORMED, detail=m.reason))
        for r in skipped:
            out.append(Decision(SKIPPED, row=r, reason=R_NOT_A_NUMBER, detail=f"NAV text {r.nav_text!r}", record=True))

        rows = list(rows)

        # Same (code, date) more than once in one file: identical copies collapse; conflicting values are all held.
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
                self._quarantine(
                    Decision(QUARANTINE, row=r, reason=R_NO_CODE, detail=f"scheme code {r.scheme_code_text!r}")
                )
                continue
            if r.nav_date is None:
                self._quarantine(Decision(QUARANTINE, row=r, reason=R_BAD_DATE, detail=f"date {r.date_text!r}"))
                continue
            key = (r.scheme_code, r.nav_date)
            if key in conflicting:
                vals = ", ".join(sorted(str(v) for v in values_by_key[key]))
                self._quarantine(Decision(QUARANTINE, row=r, reason=R_DUPLICATE, detail=f"values in file: {vals}"))
                continue
            if key in seen:
                out.append(Decision(UNCHANGED, row=r, detail="identical duplicate line in file"))
                continue
            seen.add(key)
            stored = self.existing.get(key)
            if stored is not None and stored == r.nav:
                out.append(Decision(UNCHANGED, row=r))
                continue
            if r.nav <= 0:
                self._quarantine(Decision(QUARANTINE, row=r, reason=R_NOT_POSITIVE, detail=f"NAV {r.nav_text}"))
                continue
            if not _fits_storage(r.nav):
                self._quarantine(
                    Decision(QUARANTINE, row=r, reason=R_PRECISION, detail=f"NAV {r.nav_text} > NUMERIC(20,8)")
                )
                continue
            if r.nav_date > self.today:
                self._quarantine(
                    Decision(QUARANTINE, row=r, reason=R_FUTURE, detail=f"{r.nav_date} is after {self.today} (IST)")
                )
                continue
            candidates.append(r)

        candidates.sort(key=lambda r: (r.scheme_code, r.nav_date, r.line_no))
        for r in candidates:
            self._day_on_day(r)
        return self.result

    def _stored_before(self, code: int, d: date) -> tuple[date, Decimal] | None:
        db_prev = self.previous.get((code, d))
        in_run = self.stored_in_run.get(code)
        if in_run is not None and in_run[0] < d and (db_prev is None or in_run[0] >= db_prev[0]):
            return in_run
        return db_prev

    def _day_on_day(self, r: NavRow) -> None:
        assert r.scheme_code is not None and r.nav_date is not None and r.nav is not None
        code, d, nav = r.scheme_code, r.nav_date, r.nav
        cls = self.categories.get(code, "other")
        limit = DAY_CHANGE_LIMITS.get(cls, DAY_CHANGE_LIMITS["other"])

        s = self._stored_before(code, d)
        n = self.following.get((code, d))
        if n is not None and (n[0] - d).days > N_MAX_DAYS:
            n = None  # 8.3.3 (1.2.0): a stored NAV more than 7 days after the row is not a reference
        st = self.items.get((code, R_DAY_CHANGE))
        q = st.latest if st is not None and st.latest is not None else None
        if q is not None and not (s is not None and s[0] < q.nav_date < d):
            q = None

        def fails(ref: tuple[date, Decimal]) -> bool:
            return change_fails(nav, ref[1], limit, abs((d - ref[0]).days))

        def describe(label: str, ref: tuple[date, Decimal]) -> str:
            gap = abs((d - ref[0]).days)
            return (
                f"{_pct(nav / ref[1] - 1)} vs {label} {ref[1].normalize():f} on {ref[0]} "
                f"(limit {_pct(effective_limit(limit, gap), signed=False)}, gap {gap}d)"
            )

        def quarantine_day_change(parts: list[str]) -> int:
            detail = f"{r.nav_text}: " + "; ".join(parts) + f" ({cls})"
            return self._quarantine(Decision(QUARANTINE, row=r, reason=R_DAY_CHANGE, detail=detail))

        # Rule 1 / 8.3.4: first NAV.
        if s is None and n is None and q is None:
            if nav < FIRST_NAV_MIN:
                self._quarantine(
                    Decision(
                        QUARANTINE,
                        row=r,
                        reason=R_FIRST_NAV,
                        detail=f"first NAV {r.nav_text} is below {FIRST_NAV_MIN}",
                    )
                )
            else:
                self._accept(r)
            return

        # Rule 2: late row or correction, checked against both stored neighbours; Q not used.
        if n is not None:
            refs = ([("S", s)] if s is not None else []) + [("N", n)]
            failing = [describe(label, ref) for label, ref in refs if fails(ref)]
            if failing:
                quarantine_day_change(failing)
            else:
                self._accept(r)
            return

        assert s is not None
        # Rule 3: no open jump to compare with.
        if q is None:
            if fails(s):
                quarantine_day_change([describe("S", s)])
            else:
                self._accept(r)
            return

        # Rule 4 / 8.3.5: confirm or reject the open jump Q.
        assert st is not None
        qref = (q.nav_date, q.nav)
        pass_s, pass_q = not fails(s), not fails(qref)
        vs = f"{describe('S', s)}; {describe('Q', qref)}"
        if pass_s and not pass_q:
            self._accept(r, detail=f"rejected the quarantined {q.nav.normalize():f} on {q.nav_date}")
            self._resolve(code, st, RES_REJECTED, f"next NAV {r.nav_text} on {d} reverted: {vs}")
        elif not pass_s and pass_q:
            with localcontext() as ctx:
                ctx.prec = 28
                ratio = q.nav / s[1]
            if HALVING < ratio < DOUBLING:
                self._release(code, st, q)
                self._accept(r, detail=f"confirmed the quarantined {q.nav.normalize():f} on {q.nav_date}")
                self._resolve(code, st, RES_CONFIRMED, f"next NAV {r.nav_text} on {d} confirmed: {vs}")
            else:
                quarantine_day_change([describe("S", s), describe("Q", qref), f"Q / S = {ratio.normalize():f}"])
                self._mark(code, st, MARK_EXTREME, f"Q / S = {ratio.normalize():f} is not strictly between 0.5 and 2")
        elif pass_s and pass_q:
            self._accept(r, detail=f"passes against S and Q; item {st.item_id} left open")
            self._mark(code, st, MARK_AMBIGUOUS, f"next NAV {r.nav_text} on {d} passed against both: {vs}")
        else:
            quarantine_day_change([describe("S", s), describe("Q", qref)])

    def _release(self, code: int, st: _ItemState, q: QRow) -> None:
        """Load Q (8.3.5 confirmation). Nothing is stored on Q's date: Q is dated after S, the latest stored NAV."""
        if q.decision is not None:
            dq = self.result.decisions[q.decision]
            dq.outcome = INSERT
            dq.released = True
            dq.detail = f"{dq.detail}; loaded: confirmed by the next NAV"
            self.result.events.append(ItemEvent(EV_RELEASE, st.item_id, decision=q.decision))
        else:
            assert q.quarantine_id is not None
            self.result.releases.append(Release(code, q.nav_date, q.nav, q.quarantine_id))
            self.result.events.append(ItemEvent(EV_RELEASE, st.item_id, quarantine_id=q.quarantine_id))
        self.stored_in_run[code] = (q.nav_date, q.nav)

    def _resolve(self, code: int, st: _ItemState, resolution: str, detail: str) -> None:
        self.result.events.append(ItemEvent(EV_RESOLVE, st.item_id, scheme_code=code, value=resolution, detail=detail))
        del self.items[(code, R_DAY_CHANGE)]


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
