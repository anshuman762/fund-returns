"""One-off re-check of rows held under rulebook 1.1.0 by a distant N (METRICS.md 1.2.0 section 8.3.7).

    python -m pipeline.recheck [--dry-run] [--batch-schemes 200]

Under 1.1.0 a stored NAV after a row was its reference N however far away it was. On 2026-12-17 the history backfill
ran after the 2026-12-16 daily file was stored, so 2006 rows were compared with 2026 NAVs and almost all failed. 1.2.0
bounds N to 7 days (8.3.3) and asks for those rows to be decided once more (8.3.7). This module does that.

Which rows (``CANDIDATE_CONDITION``): quarantine rows with reason day_change_exceeds_limit, not loaded, still open or
closed automatically by the pipeline (the row's code is automatic and its item was resolved by a run, not a person),
not yet re-checked, whose recorded 1.1.0 check names a failing N ("vs N <nav> on <date>") dated more than 7 days after
the row. 1.1.0 wrote every failing reference into the detail, so this is exactly the set of rows that a distant N held.
A row that failed only against S (its N, if any, passed and is not written down) was held by S, not by a distant N,
so 8.3.7 does not apply to it. Rows quarantined under 1.2.0 never name an N more than 7 days away, so the selection
cannot grow after the fix.

How they are decided (8.3.7.1 to 8.3.7.3): per scheme in date order with ``pipeline.validate`` (1.2.0) against the
NAVs stored now, as if they arrived now. The scheme's open items are used as they are, except that no row already in
an open day-change item is Q: Q is only a row that this re-check has already decided again and that failed (fund
expert). Results:

- loads (inserted, corrected, already stored with the same NAV, or confirmed by the next re-checked row): upserted
  into ts.nav with the same upsert and audit as every load; the quarantine row gets loaded_run_id and is resolved
  ``recheck_passed``;
- fails again as day_change_exceeds_limit: stays open (or is reopened, if it had been closed automatically) in the
  scheme's open day-change item, joining it or opening one; from then on the normal rules apply. If a later re-checked
  row confirms or rejects it under 8.3.5, the item is resolved as usual, with its other open rows (8.3.8: the current
  item-sharing behaviour is kept);
- is now a first NAV below 1.0000: a first_nav_implausible row is recorded in the scheme's first-NAV item (8.3.4) and
  the day-change row is resolved ``recheck_requeued``.

Then (8.3.7.4) every open day-change item touched by the re-check that has no open row left is closed:
``recheck_passed`` when all its rows are loaded, ``recheck_requeued`` when every row is loaded or was requeued (a
choice: the rulebook names no item code for that case; the problem moved to the first-NAV item). An item with an open
row stays open. No item is closed while one of its rows is open.

Every row this re-check decides gets a note appended to its detail starting with ``RECHECK_MARK``. The original 1.1.0
text is kept. The mark is what makes the re-check run once: marked rows are never selected again.

Writes are set-based (a fixed number of statements per batch of schemes, as in ``db.apply_item_events``). Each batch
is one transaction holding the ingest advisory lock; schemes are independent, so a failure leaves every finished
batch complete and the failed one untouched, and a re-run continues with the rest. The whole re-check is one
raw.ingest_runs row with job 'recheck' and its counts in notes. ``--dry-run`` decides everything in a transaction
that is rolled back (temporary tables only), writes no run row and prints the counts.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date

import psycopg

from pipeline import db
from pipeline.amfi import NavRow, parse_nav
from pipeline.load import error_text, record_failure, today_ist
from pipeline.validate import (
    CORRECT,
    EV_MARK,
    EV_OPEN,
    EV_RESOLVE,
    EV_ROW,
    INSERT,
    METRICS_VERSION,
    N_MAX_DAYS,
    QUARANTINE,
    R_DAY_CHANGE,
    R_FIRST_NAV,
    UNCHANGED,
    Decision,
    ValidationResult,
    validate,
)

log = logging.getLogger("pipeline.recheck")
JOB = "recheck"
RES_PASSED = "recheck_passed"
RES_REQUEUED = "recheck_requeued"
RECHECK_MARK = "[re-check 1.2.0"  # start of the note appended to every row this re-check decided
DEFAULT_BATCH_SCHEMES = 200

# The rows METRICS.md 8.3.7 asks to decide again. Aliases: q = raw.quarantine, i = its item (LEFT JOIN).
CANDIDATE_CONDITION = f"""
        q.reason = '{R_DAY_CHANGE}'
    AND q.scheme_code IS NOT NULL AND q.nav_date IS NOT NULL
    AND q.loaded_run_id IS NULL
    AND strpos(coalesce(q.detail, ''), '{RECHECK_MARK}') = 0
    AND (q.resolution IS NULL
         OR (i.resolved_run_id IS NOT NULL
             AND q.resolution IN (SELECT code FROM ref.quarantine_resolution
                                   WHERE automatic
                                     AND code NOT IN ('skipped_non_numeric', '{RES_PASSED}', '{RES_REQUEUED}'))))
    AND substring(q.detail FROM ' vs N [^ ]+ on ([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}) [(]')::date
            > q.nav_date + {N_MAX_DAYS}"""

_SELECT = f"""
SELECT q.id, q.scheme_code, q.nav_date, q.nav_text, q.raw_line, q.item_id, q.resolution, r.job
  FROM raw.quarantine q
  JOIN raw.ingest_runs r ON r.run_id = q.run_id
  LEFT JOIN raw.quarantine_item i ON i.item_id = q.item_id
 WHERE {CANDIDATE_CONDITION}"""


@dataclass(frozen=True)
class Candidate:
    id: int
    scheme_code: int
    nav_date: date
    nav_text: str
    raw_line: str
    item_id: int | None
    resolution: str | None
    source: str  # 'history' or 'daily': the job that recorded the row, used as ts.nav.source if it loads


@dataclass
class Report:
    rows: int = 0
    schemes: int = 0
    batches: int = 0
    c: Counter = field(default_factory=Counter)

    def add(self, other: Counter) -> None:
        self.c.update(other)

    def text(self) -> str:
        keys = (
            "passed",
            "passed_inserted",
            "passed_corrected",
            "passed_already_stored",
            "passed_confirmed_by_next_recheck_row",
            "requeued_first_nav",
            "failed_again_still_open",
            "failed_again_then_closed",
            "items_opened_day_change",
            "items_opened_first_nav",
            "items_marked",
            "items_resolved_8_3_5",
            "other_rows_closed_by_8_3_5",
            "items_closed_recheck_passed",
            "items_closed_recheck_requeued",
            "touched_items_left_open",
        )
        parts = [f"rows_rechecked={self.rows}", f"schemes={self.schemes}", f"batches={self.batches}"]
        parts += [f"{k}={self.c.get(k, 0)}" for k in keys]
        parts += [f"{k}={v}" for k, v in sorted(self.c.items()) if k not in keys]
        return f"METRICS.md {METRICS_VERSION} 8.3.7 re-check: " + ", ".join(parts)


# ---------------------------------------------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------------------------------------------


def _select(conn: psycopg.Connection, codes: Sequence[int] | None = None) -> list[Candidate]:
    q = _SELECT + (" AND q.scheme_code = ANY(%s)" if codes is not None else "") + " ORDER BY 2, 3, 1"
    rows = conn.execute(q, (list(codes),) if codes is not None else ()).fetchall()
    return [
        Candidate(i, code, d, text, line, item, res, "history" if job == "history" else "daily")
        for i, code, d, text, line, item, res, job in rows
    ]


def pending(conn: psycopg.Connection) -> tuple[int, int]:
    """(rows, schemes) still to re-check. One read-only query."""
    row = conn.execute(
        f"""SELECT count(*), count(DISTINCT q.scheme_code)
              FROM raw.quarantine q LEFT JOIN raw.quarantine_item i ON i.item_id = q.item_id
             WHERE {CANDIDATE_CONDITION}"""
    ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def _codes_ready(conn: psycopg.Connection) -> bool:
    row = conn.execute(
        "SELECT count(*) FROM ref.quarantine_resolution WHERE code IN (%s, %s)", (RES_PASSED, RES_REQUEUED)
    ).fetchone()
    return bool(row and row[0] == 2)


# ---------------------------------------------------------------------------------------------------------------
# Deciding one batch
# ---------------------------------------------------------------------------------------------------------------


def _nav_row(i: int, c: Candidate) -> NavRow:
    nav = parse_nav(c.nav_text)
    if nav is None or nav <= 0:
        raise RuntimeError(f"quarantine row {c.id}: NAV text {c.nav_text!r} is not a positive number")
    return NavRow(
        line_no=i,
        raw_line=c.raw_line,
        scheme_code=c.scheme_code,
        scheme_code_text=str(c.scheme_code),
        scheme_name="",
        amc_name=None,
        section_heading=None,
        scheme_type=None,
        category_raw=None,
        plan_raw=None,
        option_raw=None,
        isin_growth=None,
        isin_reinvest=None,
        nav_text=c.nav_text,
        nav=nav,
        nav_date=c.nav_date,
        date_text=c.nav_date.isoformat(),
    )


@dataclass
class _Batch:
    cands: list[Candidate]
    result: ValidationResult
    cand_of: dict[int, Candidate]  # decision index -> candidate (every decision is one candidate's)
    target: dict[int, int]  # decision index -> item ref of its EV_ROW (existing id > 0 or new ref < 0)


def _decide(conn: psycopg.Connection, cands: list[Candidate], today: date) -> _Batch:
    keys = [(c.scheme_code, c.nav_date) for c in cands]
    if len(set(keys)) != len(keys):
        dup = sorted(k for k, n in Counter(keys).items() if n > 1)[:5]
        raise RuntimeError(
            f"more than one held row to re-check for the same scheme and date (first: {dup}); the re-check cannot "
            "decide two values for one date as one arrival. Resolve the extra rows by hand, then re-run."
        )
    codes = sorted({c.scheme_code for c in cands})
    categories = db.scheme_categories(conn, codes)
    db.stage_keys(conn, keys)
    existing, previous, following = db.nav_context(conn)  # N bounded to 7 days (8.3.3)
    # Q only from rows this re-check decides again and that fail (8.3.7.1): no row already in an item is Q.
    items = {k: replace(v, latest=None) if k[1] == R_DAY_CHANGE else v for k, v in db.open_items(conn, codes).items()}
    own = {(R_DAY_CHANGE, c.scheme_code, c.nav_date, c.nav_text, None) for c in cands}
    # A candidate failing again is recorded (so it becomes Q), not treated as a re-sighting of itself.
    recorded = db.recorded_keys(conn, []) - own

    rows = [_nav_row(i, c) for i, c in enumerate(cands)]
    result = validate(rows, [], [], categories, existing, previous, today, following=following, open_items=items,
                      recorded=recorded)  # fmt: skip
    if result.releases:
        raise RuntimeError("re-check released a row from an earlier run; no such row can be Q in the re-check")
    if len(result.decisions) != len(cands):
        raise RuntimeError(f"re-check: {len(result.decisions)} decisions for {len(cands)} rows")
    cand_of: dict[int, Candidate] = {}
    for idx, d in enumerate(result.decisions):
        assert d.row is not None
        cand_of[idx] = cands[d.row.line_no]
        if d.outcome == QUARANTINE:
            if d.reason not in (R_DAY_CHANGE, R_FIRST_NAV):
                raise RuntimeError(f"re-check: unexpected quarantine reason {d.reason} for row {cand_of[idx].id}")
            if d.reason == R_DAY_CHANGE and not d.record:
                raise RuntimeError(f"re-check: row {cand_of[idx].id} failed again but was not recorded")
    target = {e.decision: e.item for e in result.events if e.kind == EV_ROW and e.decision is not None}
    return _Batch(cands, result, cand_of, target)


# ---------------------------------------------------------------------------------------------------------------
# Planning the end state (shared by --dry-run and the real run, which checks the database agrees)
# ---------------------------------------------------------------------------------------------------------------


@dataclass
class _RowPlan:
    cand: Candidate
    decision: Decision
    resolution: str | None  # end resolution of the candidate row
    loaded: bool
    item_ref: int | None  # item ref the row ends in (None: unchanged)
    new_first_nav: bool  # a first_nav_implausible row is inserted for it


def _row_plans(b: _Batch, plan: db._EventPlan) -> list[_RowPlan]:
    out = []
    for idx, d in enumerate(b.result.decisions):
        c = b.cand_of[idx]
        if d.outcome in (INSERT, CORRECT, UNCHANGED):  # includes rows confirmed by the next re-checked row
            out.append(_RowPlan(c, d, RES_PASSED, True, b.target.get(idx), False))
        elif d.reason == R_FIRST_NAV:
            out.append(_RowPlan(c, d, RES_REQUEUED, False, None, d.record))
        else:
            out.append(_RowPlan(c, d, plan.row_resolution.get(idx), False, b.target[idx], False))
    return out


def _item_id(ref: int, plan: db._EventPlan) -> int:
    return ref if ref > 0 else plan.item_ids[ref]


def _predict_closures(
    conn: psycopg.Connection, b: _Batch, plan: db._EventPlan, rps: list[_RowPlan]
) -> tuple[dict[int, str], int, int]:
    """What step 6 of _write will do, worked out before writing: the touched open day-change items it closes
    (item_id -> code), the touched items left open, and the rows outside the re-check that this batch's 8.3.5
    resolutions close with their item (8.3.8). One query: the rows of the touched open items that are not re-checked."""
    resolved_in_run = {i for i, st in plan.changed.items() if st.resolution is not None}
    touched = {c.item_id for c in b.cands if c.item_id is not None} | {t for t in b.target.values() if t > 0}
    rows = conn.execute(
        f"""SELECT i.item_id, q.id, q.loaded_run_id IS NOT NULL, q.resolution
              FROM raw.quarantine_item i
              LEFT JOIN raw.quarantine q ON q.item_id = i.item_id AND q.id <> ALL(%s)
             WHERE i.item_id = ANY(%s) AND i.resolution IS NULL AND i.reason = '{R_DAY_CHANGE}'""",
        ([c.id for c in b.cands], sorted(touched)),
    ).fetchall()
    existing_open = {r[0] for r in rows}
    states: dict[int, list[tuple[bool, str | None]]] = {iid: [] for iid in existing_open}
    other_closed = 0
    for iid, qid, loaded, res in rows:
        if qid is None:  # the item has no row outside the re-check
            continue
        if res is None and iid in resolved_in_run:
            other_closed += 1
        states[iid].append((loaded, res))
    for rp in rps:
        iid = _item_id(rp.item_ref, plan) if rp.item_ref is not None else rp.cand.item_id
        if iid is None:
            continue
        if iid in existing_open or (iid in plan.new_items and plan.new_items[iid][0].reason == R_DAY_CHANGE):
            states.setdefault(iid, []).append((rp.loaded, rp.resolution))
    closures: dict[int, str] = {}
    left_open = 0
    for iid, st in states.items():
        if iid in resolved_in_run:
            continue
        if not st or any(res is None for _, res in st):
            left_open += 1
        elif all(loaded for loaded, _ in st):
            closures[iid] = RES_PASSED
        elif all(loaded or res == RES_REQUEUED for loaded, res in st):
            closures[iid] = RES_REQUEUED
        else:
            left_open += 1
    return closures, left_open, other_closed


def _counts(b: _Batch, plan: db._EventPlan, rps: list[_RowPlan], closures: dict[int, str], left_open: int,
            other_closed: int) -> Counter:  # fmt: skip
    c: Counter = Counter()
    for rp in rps:
        d = rp.decision
        if rp.loaded:
            c["passed"] += 1
            if d.released:
                c["passed_confirmed_by_next_recheck_row"] += 1
            elif d.outcome == INSERT:
                c["passed_inserted"] += 1
            elif d.outcome == CORRECT:
                c["passed_corrected"] += 1
            else:
                c["passed_already_stored"] += 1
        elif rp.resolution == RES_REQUEUED:
            c["requeued_first_nav"] += 1
        elif rp.resolution is None:
            c["failed_again_still_open"] += 1
        else:
            c["failed_again_then_closed"] += 1
            c[f"failed_again_then_closed_{rp.resolution}"] += 1
    for e, _ in plan.new_items.values():
        c["items_opened_first_nav" if e.reason == R_FIRST_NAV else "items_opened_day_change"] += 1
    for e in b.result.events:
        if e.kind == EV_MARK:
            c["items_marked"] += 1
        elif e.kind == EV_RESOLVE:
            c["items_resolved_8_3_5"] += 1
            c[f"items_resolved_8_3_5_{e.value}"] += 1
    c["other_rows_closed_by_8_3_5"] += other_closed
    for code in closures.values():
        c[f"items_closed_{code}"] += 1
    c["touched_items_left_open"] += left_open
    return c


# ---------------------------------------------------------------------------------------------------------------
# Writing one batch
# ---------------------------------------------------------------------------------------------------------------


def _note(run_id: int | None, rp: _RowPlan, plan: db._EventPlan, first_nav_id: int | None) -> str:
    run = f"run {run_id}" if run_id is not None else "dry run"
    d = rp.decision
    if rp.loaded:
        what = d.detail or ("already stored with the same NAV" if d.outcome == UNCHANGED else "passes")
        body = f"loaded, resolved {RES_PASSED}: {what}"
    elif rp.resolution == RES_REQUEUED:
        where = f"quarantine row {first_nav_id}" if first_nav_id is not None else "already recorded"
        body = f"{d.detail}; recorded as {R_FIRST_NAV} ({where}), resolved {RES_REQUEUED}"
    else:
        iid = _item_id(rp.item_ref, plan) if rp.item_ref is not None else None
        tail = f"; then resolved {rp.resolution} in this re-check" if rp.resolution else ""
        body = f"fails again: {d.detail}; in item {iid}{tail}"
    return f" {RECHECK_MARK} ({run}): {body}]"


def _write(conn: psycopg.Connection, b: _Batch, run_id: int) -> tuple[Counter, dict[str, int]]:
    events = b.result.events
    opens = [e for e in events if e.kind == EV_OPEN]
    new_rows = [e for e in events if e.kind == EV_ROW and b.result.decisions[e.decision or 0].reason == R_FIRST_NAV]
    with conn.cursor() as cur:
        cur.execute(
            """SELECT ARRAY(SELECT nextval(pg_get_serial_sequence('raw.quarantine_item', 'item_id'))
                              FROM generate_series(1, %s)),
                      ARRAY(SELECT nextval(pg_get_serial_sequence('raw.quarantine', 'id'))
                              FROM generate_series(1, %s))""",
            (len(opens), len(new_rows)),
        )
        got = cur.fetchone()
        assert got is not None
        item_ids = {e.item: iid for e, iid in zip(opens, sorted(got[0]), strict=True)}
        new_ids = {e.decision: qid for e, qid in zip(new_rows, sorted(got[1]), strict=True)}
        row_ids = {
            e.decision: new_ids.get(e.decision, b.cand_of[e.decision].id)
            for e in events
            if e.kind == EV_ROW and e.decision is not None
        }
        plan = db._plan_item_events(events, item_ids, row_ids)
        rps = _row_plans(b, plan)
        closures, left_open, other_closed = _predict_closures(conn, b, plan, rps)
        counts = _counts(b, plan, rps, closures, left_open, other_closed)

        # 1. NAVs: same upsert and audit as every load, one call per source.
        by_source: dict[str, list[Decision]] = {}
        for rp in rps:
            if rp.decision.outcome in (INSERT, CORRECT):
                by_source.setdefault(rp.cand.source, []).append(rp.decision)
        for source, ds in sorted(by_source.items()):
            got_nav = db.apply_navs(conn, ds, [], run_id, source, temp_table=f"_nav_{source}")
            want = (sum(1 for d in ds if d.outcome == INSERT), sum(1 for d in ds if d.outcome == CORRECT))
            if got_nav != want:
                raise RuntimeError(f"re-check wrote {got_nav} new/corrected {source} NAVs, expected {want}")

        # 2. Items that already existed: 8.3.5 marks and resolutions, with their open rows outside the re-check.
        existing = [iid for iid in plan.changed if iid not in plan.new_items]
        if existing:
            sts = [plan.changed[i] for i in existing]
            cur.execute(
                """WITH t AS (
                       SELECT * FROM unnest(%s::bigint[], %s::text[], %s::text[], %s::text[])
                                  AS t(item_id, mark, detail, resolution)),
                   i AS (
                       UPDATE raw.quarantine_item i
                          SET review_mark = COALESCE(t.mark, i.review_mark), detail = t.detail,
                              resolution = t.resolution,
                              resolved_at = CASE WHEN t.resolution IS NULL THEN i.resolved_at ELSE now() END,
                              resolved_run_id = CASE WHEN t.resolution IS NULL THEN i.resolved_run_id
                                                     ELSE %s::bigint END,
                              updated_at = now()
                         FROM t
                        WHERE i.item_id = t.item_id AND i.resolution IS NULL
                       RETURNING i.item_id, i.resolution),
                   q AS (
                       UPDATE raw.quarantine q SET resolution = i.resolution, resolved_at = now()
                         FROM i
                        WHERE i.resolution IS NOT NULL AND q.item_id = i.item_id AND q.resolution IS NULL
                          AND q.id <> ALL(%s::bigint[])
                       RETURNING 1)
                   SELECT (SELECT count(*) FROM i), (SELECT count(*) FROM q)""",
                (
                    existing,
                    [s.mark for s in sts],
                    [s.detail for s in sts],
                    [s.resolution for s in sts],
                    run_id,
                    [c.id for c in b.cands],
                ),
            )
            n_items, n_other = cur.fetchone()  # type: ignore[misc]
            if n_items != len(existing):
                raise RuntimeError(f"re-check: {n_items} of {len(existing)} existing items were open to update")
            if n_other != other_closed:
                raise RuntimeError(f"re-check closed {n_other} other rows of resolved items, expected {other_closed}")

        # 3. New items, in their final state.
        if plan.new_items:
            ids = list(plan.new_items)
            os_ = [plan.new_items[i][0] for i in ids]
            sts = [plan.changed.get(i, db._ItemPlan()) for i in ids]
            cur.execute(
                """INSERT INTO raw.quarantine_item
                          (item_id, scheme_code, reason, opened_run_id, review_mark, detail, resolution, resolved_at,
                           resolved_run_id)
                   SELECT t.item_id, t.scheme_code, t.reason, %s, t.mark, t.detail, t.resolution,
                          CASE WHEN t.resolution IS NOT NULL THEN now() END,
                          CASE WHEN t.resolution IS NOT NULL THEN %s::bigint END
                     FROM unnest(%s::bigint[], %s::integer[], %s::text[], %s::text[], %s::text[], %s::text[])
                          AS t(item_id, scheme_code, reason, mark, detail, resolution)
                    ORDER BY t.item_id""",
                (
                    run_id,
                    run_id,
                    ids,
                    [o.scheme_code for o in os_],
                    [o.reason for o in os_],
                    [s.mark for s in sts],
                    [s.detail for s in sts],
                    [s.resolution for s in sts],
                ),
            )
            if cur.rowcount != len(ids):
                raise RuntimeError(f"re-check opened {cur.rowcount} quarantine items, expected {len(ids)}")

        # 4. New first_nav_implausible rows (8.3.4) for rows now a first NAV below 1.0000.
        first_nav_of: dict[int, int] = {}  # candidate id -> new row id
        fn = [(idx, rp) for idx, rp in enumerate(rps) if rp.new_first_nav]
        if fn:
            for idx, rp in fn:
                first_nav_of[rp.cand.id] = row_ids[idx]
            cur.execute(
                """INSERT INTO raw.quarantine (id, run_id, scheme_code, nav_date, nav_text, reason, detail, raw_line,
                                              item_id)
                   SELECT t.id, %s, t.scheme_code, t.nav_date, t.nav_text, %s, t.detail, t.raw_line, t.item_id
                     FROM unnest(%s::bigint[], %s::integer[], %s::date[], %s::text[], %s::text[], %s::text[],
                                 %s::bigint[]) AS t(id, scheme_code, nav_date, nav_text, detail, raw_line, item_id)
                    ORDER BY t.id
                   ON CONFLICT DO NOTHING RETURNING id""",
                (
                    run_id,
                    R_FIRST_NAV,
                    [row_ids[idx] for idx, _ in fn],
                    [rp.cand.scheme_code for _, rp in fn],
                    [rp.cand.nav_date for _, rp in fn],
                    [rp.cand.nav_text for _, rp in fn],
                    [
                        f"{rp.decision.detail} (re-check of day-change row {rp.cand.id}, METRICS.md 8.3.7)"
                        for _, rp in fn
                    ],
                    [rp.cand.raw_line for _, rp in fn],
                    [_item_id(b.target[idx], plan) for idx, _ in fn],
                ),
            )
            if len(cur.fetchall()) != len(fn):
                raise RuntimeError("re-check: a first_nav_implausible row was already recorded")

        # 5. The re-checked rows themselves: end item, resolution, loaded run, and the note that marks them done.
        cur.execute(
            """UPDATE raw.quarantine q
                  SET item_id = COALESCE(t.item_id, q.item_id),
                      resolution = t.resolution,
                      resolved_at = CASE WHEN t.resolution IS NULL THEN NULL ELSE now() END,
                      loaded_run_id = CASE WHEN t.loaded THEN %s::bigint END,
                      detail = coalesce(q.detail, '') || t.note
                 FROM unnest(%s::bigint[], %s::bigint[], %s::text[], %s::boolean[], %s::text[])
                      AS t(id, item_id, resolution, loaded, note)
                WHERE q.id = t.id AND q.loaded_run_id IS NULL AND strpos(coalesce(q.detail, ''), %s) = 0
            RETURNING q.id""",
            (
                run_id,
                [rp.cand.id for rp in rps],
                [_item_id(rp.item_ref, plan) if rp.item_ref is not None else None for rp in rps],
                [rp.resolution for rp in rps],
                [rp.loaded for rp in rps],
                [_note(run_id, rp, plan, first_nav_of.get(rp.cand.id)) for rp in rps],
                RECHECK_MARK,
            ),
        )
        if len(cur.fetchall()) != len(rps):
            raise RuntimeError("re-check: a row changed while it was being re-checked; rolled back")

        # 6. METRICS.md 8.3.7.4: close touched open day-change items that have no open row left.
        touched = {c.item_id for c in b.cands if c.item_id is not None}
        touched |= {_item_id(t, plan) for t in b.target.values()}
        cur.execute(
            f"""WITH s AS (
                    SELECT i.item_id,
                           CASE WHEN bool_and(q.loaded_run_id IS NOT NULL) THEN '{RES_PASSED}'
                                WHEN bool_and(q.loaded_run_id IS NOT NULL OR q.resolution = '{RES_REQUEUED}')
                                     THEN '{RES_REQUEUED}' END AS code
                      FROM raw.quarantine_item i JOIN raw.quarantine q ON q.item_id = i.item_id
                     WHERE i.item_id = ANY(%s) AND i.resolution IS NULL AND i.reason = '{R_DAY_CHANGE}'
                     GROUP BY i.item_id
                    HAVING count(*) FILTER (WHERE q.resolution IS NULL) = 0)
                UPDATE raw.quarantine_item i
                   SET resolution = s.code, resolved_at = now(), resolved_run_id = %s, updated_at = now(),
                       detail = CASE WHEN s.code = '{RES_PASSED}'
                                     THEN 'all rows loaded by the rulebook 1.2.0 re-check (METRICS.md 8.3.7)'
                                     ELSE 'no open row left after the rulebook 1.2.0 re-check; rows now a first NAV '
                                          'below 1.0000 were moved to first_nav_implausible (METRICS.md 8.3.7)' END
                  FROM s
                 WHERE i.item_id = s.item_id AND s.code IS NOT NULL
             RETURNING i.item_id, i.resolution""",
            (sorted(touched), run_id),
        )
        done = dict(cur.fetchall())
        if done != closures:
            raise RuntimeError(f"re-check closed items {done}, expected {closures}; rolled back")

    db.refresh_nav_dates(conn, {rp.cand.scheme_code for rp in rps if rp.decision.outcome in (INSERT, CORRECT)})
    d = b.result.counts()
    run_counts = {
        "rows_read": len(rps),
        "rows_loaded": d[INSERT],
        "rows_unchanged": d[UNCHANGED],
        "rows_corrected": d[CORRECT],
        "rows_quarantined": d[QUARANTINE],
        "rows_skipped": 0,
    }
    return counts, run_counts


def _dry(conn: psycopg.Connection, b: _Batch) -> Counter:
    """The counts _write would produce, without writing. New item and row ids are stand-ins that are never real ids."""
    events = b.result.events
    opens = [e for e in events if e.kind == EV_OPEN]
    fake_items = {e.item: -1_000_000_000 + i for i, e in enumerate(opens)}  # not real ids; only used as keys
    row_ids = {
        e.decision: (b.cand_of[e.decision].id if b.result.decisions[e.decision].reason == R_DAY_CHANGE else -1 - i)
        for i, e in enumerate(events)
        if e.kind == EV_ROW and e.decision is not None
    }
    plan = db._plan_item_events(events, fake_items, row_ids)
    rps = _row_plans(b, plan)
    closures, left_open, other_closed = _predict_closures(conn, b, plan, rps)
    return _counts(b, plan, rps, closures, left_open, other_closed)


# ---------------------------------------------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------------------------------------------


def run_recheck(
    conn: psycopg.Connection,
    today: date | None = None,
    dry_run: bool = False,
    batch_schemes: int = DEFAULT_BATCH_SCHEMES,
) -> Report:
    """Run the 8.3.7 re-check on an autocommit connection (pipeline.db.connect). Returns the counts."""
    today = today or today_ist()
    if batch_schemes < 1:
        raise ValueError("batch_schemes must be at least 1")
    codes = [
        r[0]
        for r in conn.execute(
            f"""SELECT DISTINCT q.scheme_code
                  FROM raw.quarantine q LEFT JOIN raw.quarantine_item i ON i.item_id = q.item_id
                 WHERE {CANDIDATE_CONDITION} ORDER BY 1"""
        ).fetchall()
    ]
    report = Report(schemes=len(codes))
    batches = [codes[i : i + batch_schemes] for i in range(0, len(codes), batch_schemes)]

    if dry_run:
        for batch in batches:
            with conn.transaction():
                cands = _select(conn, batch)
                if cands:
                    report.rows += len(cands)
                    report.batches += 1
                    report.add(_dry(conn, _decide(conn, cands, today)))
                raise psycopg.Rollback()
        return report

    if codes and not _codes_ready(conn):
        raise RuntimeError(
            f"resolution codes {RES_PASSED} and {RES_REQUEUED} are missing: apply db/003 with the migrate workflow "
            "before the re-check (METRICS.md 8.3.7). Nothing was changed."
        )
    run_id = db.start_run(conn, JOB, None)
    totals = Counter({f: 0 for f in db.COUNT_FIELDS})
    try:
        for n, batch in enumerate(batches, start=1):
            with conn.transaction():
                db.lock_ingest(conn)
                cands = _select(conn, batch)  # again, under the lock
                if not cands:
                    continue
                counts, run_counts = _write(conn, _decide(conn, cands, today), run_id)
            report.rows += len(cands)
            report.batches += 1
            report.add(counts)
            totals.update(run_counts)
            log.info("re-check batch %d/%d: %d rows of %d schemes: %s", n, len(batches), len(cands), len(batch),
                     dict(sorted(counts.items())))  # fmt: skip
    except BaseException as e:
        # Batches before the failed one are committed: record their counts with the error.
        try:
            db.finish_run(conn, run_id, "failed", dict(totals), error=error_text(e),
                          notes="FAILED; committed batches only: " + report.text())  # fmt: skip
        except BaseException:  # noqa: BLE001 - fall back to the plain failure record, never mask the error
            record_failure(conn, run_id, e)
        raise
    if not codes:
        report_text = f"METRICS.md {METRICS_VERSION} 8.3.7 re-check: nothing to re-check"
    else:
        report_text = report.text()
    db.finish_run(conn, run_id, "success", dict(totals), notes=report_text)
    log.info("re-check run %d success: %s", run_id, report_text)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-check rows held under rulebook 1.1.0 by a distant N (8.3.7).")
    parser.add_argument("--dry-run", action="store_true", help="decide everything, write nothing, print the counts")
    parser.add_argument("--batch-schemes", type=int, default=DEFAULT_BATCH_SCHEMES, help="schemes per transaction")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    with db.connect() as conn:
        report = run_recheck(conn, dry_run=args.dry_run, batch_schemes=args.batch_schemes)
    print(("DRY RUN, nothing written. " if args.dry_run else "") + report.text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
