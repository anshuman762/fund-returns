"""Load one parsed AMFI file into the database, in one transaction.

Steps (all inside ``conn.transaction()``): lock, optional whole-load hold check (METRICS.md 8.4), refresh the scheme
master from the same file, look up stored neighbours, open quarantine items and already-recorded quarantine rows,
validate (METRICS.md section 8, v1.2.0), upsert accepted and released NAVs with audit, record skipped rows, apply
quarantine item events, refresh first/last NAV dates. Any exception rolls everything back.
"""

from __future__ import annotations

import logging
import sys
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg

from pipeline import db
from pipeline.amfi import ParseResult
from pipeline.validate import (
    CORRECT,
    HOLD_EXCLUDED_CLASS,
    HOLD_WINDOW_DAYS,
    INSERT,
    QUARANTINE,
    SKIPPED,
    UNCHANGED,
    hold_check,
    validate,
)

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


def today_ist() -> date:
    return datetime.now(IST).date()


def error_text(e: BaseException) -> str:
    """Error message plus the last lines of the traceback, for raw.ingest_runs.error."""
    tail = "".join(traceback.format_exception(e)[-3:])
    return f"{type(e).__name__}: {e}\n{tail}"


def record_failure(conn: psycopg.Connection, run_id: int, original: BaseException) -> None:
    """Mark the run failed. Never raises: if recording fails too (for example the connection dropped), the
    secondary error goes to stderr so the caller can re-raise the original exception unmasked."""
    try:
        db.finish_run(conn, run_id, "failed", error=error_text(original))
    except BaseException as secondary:  # noqa: BLE001 - must not mask the original error
        print(
            f"could not record run {run_id} as failed ({type(secondary).__name__}: {secondary}); "
            f"original error follows: {type(original).__name__}: {original}",
            file=sys.stderr,
        )


def file_latest_date(parsed: ParseResult, today: date) -> date | None:
    """The file's latest NAV date, ignoring future-dated rows (those are quarantined, not a sign of a new day)."""
    dates = [r.nav_date for r in parsed.rows if r.nav_date is not None and r.nav_date <= today]
    return max(dates) if dates else None


def file_business_counts(parsed: ParseResult) -> dict[date, int]:
    """METRICS.md 8.4 c(d) for the file, before row checks: distinct scheme codes outside the overnight, liquid and
    money-market class with a numeric NAV dated d. The class is the file's own heading for the scheme."""
    codes_by_date: dict[date, set[int]] = {}
    for r in parsed.rows:
        if r.scheme_code is None or r.nav_date is None:
            continue
        codes = codes_by_date.setdefault(r.nav_date, set())  # a date with only excluded schemes counts 0
        info = parsed.schemes.get(r.scheme_code)
        if info is None or info.category_class != HOLD_EXCLUDED_CLASS:
            codes.add(r.scheme_code)
    return {d: len(c) for d, c in codes_by_date.items()}


class LoadHeld(Exception):  # noqa: N818 - this is an expected outcome, not an error
    """The whole-load hold rule fired; nothing was loaded."""

    def __init__(self, detail: str, counts: dict[str, int], notes: str | None = None):
        super().__init__(detail)
        self.detail = detail
        self.counts = counts
        self.notes = notes


@dataclass(frozen=True)
class LoadCounts:
    rows_read: int
    rows_loaded: int
    rows_unchanged: int
    rows_corrected: int
    rows_quarantined: int
    rows_skipped: int
    quarantine_new: int
    schemes_inserted: int
    schemes_updated: int
    rows_released: int = 0  # quarantined rows from earlier runs loaded by this run (outside the rows_read identity)
    item_stats: dict[str, int] = field(default_factory=dict)
    notes: str | None = None

    def run_counts(self) -> dict[str, int]:
        return {f: getattr(self, f) for f in (*db.COUNT_FIELDS, *db.EXTRA_COUNT_FIELDS)}


def load_parsed(
    conn: psycopg.Connection,
    run_id: int,
    parsed: ParseResult,
    source: str,
    today: date,
    apply_hold_rule: bool,
) -> LoadCounts:
    with conn.transaction():
        db.lock_ingest(conn)
        notes: list[str] = []

        if apply_hold_rule:
            stored_counts = db.business_day_counts(
                conn, today - timedelta(days=HOLD_WINDOW_DAYS), today - timedelta(days=1)
            )
            hold = hold_check(file_business_counts(parsed), stored_counts, today)
            notes.extend(hold.notes)
            log.info("hold check: %s -> %s", hold.detail, "HELD" if hold.held else "ok")
            if hold.held:
                raise LoadHeld(hold.detail, {"rows_read": parsed.rows_read}, "\n".join(notes))

        schemes_inserted, schemes_updated = db.upsert_schemes(conn, parsed.schemes.values())
        categories = db.scheme_categories(conn, parsed.schemes.keys())
        db.stage_keys(conn, [(r.scheme_code, r.nav_date) for r in parsed.rows if r.scheme_code and r.nav_date])
        existing, previous, following = db.nav_context(conn)
        items = db.open_items(conn, parsed.schemes.keys())
        unkeyed = [r.raw_line for r in parsed.rows if r.scheme_code is None or r.nav_date is None]
        unkeyed += [m.raw_line for m in parsed.malformed]
        recorded = db.recorded_keys(conn, unkeyed)

        result = validate(
            parsed.rows,
            parsed.skipped,
            parsed.malformed,
            categories,
            existing,
            previous,
            today,
            following=following,
            open_items=items,
            recorded=recorded,
        )
        c = result.counts()

        inserted, corrected = db.apply_navs(conn, result.decisions, result.releases, run_id, source)
        expected = (c[INSERT] + len(result.releases), c[CORRECT])
        if (inserted, corrected) != expected:
            raise RuntimeError(
                f"database wrote {inserted} new / {corrected} corrected NAVs but validation expected "
                f"{expected[0]} / {expected[1]}; rolled back"
            )
        skipped_new = db.write_skipped(conn, result.decisions, run_id)
        item_stats = db.apply_item_events(conn, result.decisions, result.events, run_id)
        loaded_codes = {d.row.scheme_code for d in result.decisions if d.outcome in (INSERT, CORRECT) and d.row}
        db.refresh_nav_dates(conn, loaded_codes | {r.scheme_code for r in result.releases})

        counts = LoadCounts(
            rows_read=parsed.rows_read,
            rows_loaded=c[INSERT],
            rows_unchanged=c[UNCHANGED],
            rows_corrected=c[CORRECT],
            rows_quarantined=c[QUARANTINE],
            rows_skipped=c[SKIPPED],
            quarantine_new=skipped_new + item_stats["rows_recorded"],
            schemes_inserted=schemes_inserted,
            schemes_updated=schemes_updated,
            rows_released=len(result.releases),
            item_stats=item_stats,
            notes="\n".join(notes) or None,
        )
        accounted = sum(getattr(counts, f) for f in db.COUNT_FIELDS if f != "rows_read")
        if accounted != counts.rows_read:  # guards the accounting identity; raising here rolls back
            raise RuntimeError(f"row accounting mismatch: read {counts.rows_read}, accounted {accounted}")
    return counts
