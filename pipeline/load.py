"""Load one parsed AMFI file into the database, in one transaction.

Steps (all inside ``conn.transaction()``): lock, optional whole-load hold check, refresh the scheme master from the
same file, look up stored NAVs, validate (METRICS.md section 8), upsert accepted NAVs with audit, record quarantined
and skipped rows, refresh first/last NAV dates. Any exception rolls everything back.
"""

from __future__ import annotations

import logging
import sys
import traceback
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

import psycopg

from pipeline import db
from pipeline.amfi import ParseResult
from pipeline.validate import CORRECT, INSERT, QUARANTINE, SKIPPED, UNCHANGED, hold_check, validate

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


class LoadHeld(Exception):  # noqa: N818 - this is an expected outcome, not an error
    """The whole-load hold rule fired; nothing was loaded."""

    def __init__(self, detail: str, counts: dict[str, int]):
        super().__init__(detail)
        self.detail = detail
        self.counts = counts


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

    def run_counts(self) -> dict[str, int]:
        return {f: getattr(self, f) for f in db.COUNT_FIELDS}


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

        if apply_hold_rule:
            latest = file_latest_date(parsed, today)
            latest_count = len({r.scheme_code for r in parsed.rows if r.nav_date == latest and r.scheme_code})
            prev_date, prev_count = db.previous_trading_day(conn, latest) if latest else (None, 0)
            hold = hold_check(latest, latest_count, prev_date, prev_count)
            log.info("hold check: %s -> %s", hold.detail, "HELD" if hold.held else "ok")
            if hold.held:
                raise LoadHeld(hold.detail, {"rows_read": parsed.rows_read})

        schemes_inserted, schemes_updated = db.upsert_schemes(conn, parsed.schemes.values())
        categories = db.scheme_categories(conn, parsed.schemes.keys())
        keys = [(r.scheme_code, r.nav_date) for r in parsed.rows if r.scheme_code and r.nav_date]
        existing, previous = db.nav_context(conn, keys)

        result = validate(parsed.rows, parsed.skipped, parsed.malformed, categories, existing, previous, today)
        c = result.counts()

        inserted, corrected = db.apply_navs(conn, result.decisions, run_id, source)
        if (inserted, corrected) != (c[INSERT], c[CORRECT]):
            raise RuntimeError(
                f"database wrote {inserted} new / {corrected} corrected NAVs but validation expected "
                f"{c[INSERT]} / {c[CORRECT]}; rolled back"
            )
        quarantine_new = db.write_quarantine(conn, result.decisions, run_id)
        db.refresh_nav_dates(
            conn, {d.row.scheme_code for d in result.decisions if d.outcome in (INSERT, CORRECT) and d.row}
        )

        counts = LoadCounts(
            rows_read=parsed.rows_read,
            rows_loaded=c[INSERT],
            rows_unchanged=c[UNCHANGED],
            rows_corrected=c[CORRECT],
            rows_quarantined=c[QUARANTINE],
            rows_skipped=c[SKIPPED],
            quarantine_new=quarantine_new,
            schemes_inserted=schemes_inserted,
            schemes_updated=schemes_updated,
        )
        accounted = sum(v for f, v in counts.run_counts().items() if f != "rows_read")
        if accounted != counts.rows_read:  # guards the accounting identity; raising here rolls back
            raise RuntimeError(f"row accounting mismatch: read {counts.rows_read}, accounted {accounted}")
    return counts
