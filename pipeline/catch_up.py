"""Nightly catch-up: re-read AMFI's NAV history report for the last few days and add the NAVs we do not have.

    python -m pipeline.catch_up [--days 7] [--file PATH]

Why: NAVAll.txt carries only each scheme's latest NAV. When the daily load is held (METRICS.md 8.4), or a fund
publishes after the nightly download, the next night's file has already moved on and that date is never offered again.
METRICS.md 8.5 (item 1) says those NAVs come from the history backfill; this job is a small one, every night.

**Window.** Normally the last --days days, ending YESTERDAY (IST), so a date is read every night until it is --days
days old. No date is given up before that final read: after missed or failed nights the window reaches back to where
the last successful run stopped, at most 90 days, in downloads of at most 15 days, oldest first. Today is left to the
daily file and its hold rule: rows outside the window are dropped. 7 days matches nightly_metrics.RECOMPUTE_DAYS, so a
month-end NAV that this job adds still reaches the month-end snapshot.

**It only adds.** A NAV that is already stored is never changed: where AMFI's two files disagree, the difference goes
in the notes. A NAV that was already quarantined is not offered again, so re-reading a date cannot load what a person
rejected or what the rulebook never releases automatically. New rows go through the usual row checks (METRICS.md 8.1
to 8.3), and names and categories of known schemes are left to the daily file.

Each download is one raw.ingest_runs row with job 'catch_up'. It is deliberately not 'history': pipeline.backfill
skips a window that a successful 'history' run covers, and AMFI may still add rows to these dates.

Exit codes: 0 success. 3: loaded, but a date is leaving the window incomplete, or dates are out of reach (see the
notes and docs/runbooks/catch-up.md). Anything else is a failure with a traceback.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import signal
import sys
import time
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from statistics import median

import psycopg

from pipeline import amfi, db, fetch
from pipeline.backfill import MAX_WINDOW_DAYS, windows
from pipeline.load import file_business_counts, load_parsed, record_failure, today_ist

log = logging.getLogger("pipeline.catch_up")
JOB = "catch_up"
DEFAULT_DAYS = 7
CHUNK_DAYS = 15  # one download; keeps memory within the 512 MB of the nightly cron (283 MB measured)
PAUSE_S = 3.0
EXIT_INCOMPLETE = 3
LIST_LIMIT = 20  # rows named in the notes
BUSINESS_SHARE = 0.10  # below this share of a normal day, a weekday is a market holiday (as in METRICS.md 8.4)
COMPLETE_SHARE = 0.90
USUAL_DAYS = 30


def window_start(today: date, days: int, last_end: date | None) -> date:
    """``last_end``: the last date an earlier successful run read. The window starts where the first missed night's
    window would have started, so every date is read once more when it is at least ``days`` days old, however long the
    outage was."""
    if not 1 <= days <= MAX_WINDOW_DAYS:
        raise ValueError(f"--days must be between 1 and {MAX_WINDOW_DAYS}, got {days}")
    usual = today - timedelta(days=days)
    return usual if last_end is None else min(usual, last_end - timedelta(days=days - 2))


def _last_end(conn: psycopg.Connection) -> date | None:
    """Where the last successful catch-up stopped, or before the first one, where the history backfill stopped."""
    for job in (JOB, "history"):
        ends = [end for _, end in db.covered_windows(conn, job)]
        if ends:
            return max(ends)
    return None


def _keep_new(conn: psycopg.Connection, parsed: amfi.ParseResult) -> tuple[amfi.ParseResult, list[str]]:
    """Drop rows that disagree with a stored NAV and rows already quarantined with the same NAV."""
    stored, held = db.stored_and_held(conn, _keys(parsed))
    rows, differ, held_again = [], [], 0
    for r in parsed.rows:
        key = (r.scheme_code, r.nav_date)
        if key in stored:
            if stored[key] == r.nav:
                rows.append(r)  # counted as unchanged
            else:
                differ.append(f"{r.scheme_code} {r.nav_date}: stored {stored[key].normalize():f}, report {r.nav}")
        elif (*key, r.nav) in held:
            held_again += 1
        else:
            rows.append(r)
    known = db.scheme_categories(conn, parsed.schemes.keys())
    schemes = {c: replace(s, attrs_as_of=date.min) if c in known else s for c, s in parsed.schemes.items()}
    notes = [f"already held, not offered again: {held_again}"] if held_again else []
    return replace(parsed, rows=rows, schemes=schemes), notes + _listed(
        "differ from the stored NAV, not changed", differ
    )


def _keys(parsed: amfi.ParseResult) -> list[tuple[int, date]]:
    return [(r.scheme_code, r.nav_date) for r in parsed.rows if r.scheme_code and r.nav_date]


def _listed(title: str, lines: list[str]) -> list[str]:
    if not lines:
        return []
    more = [f"  ... and {len(lines) - LIST_LIMIT} more"] if len(lines) > LIST_LIMIT else []
    return [f"{title}: {len(lines)}", *(f"  {x}" for x in lines[:LIST_LIMIT]), *more]


def _median_business(counts: dict[date, int]) -> float:
    floor = BUSINESS_SHARE * max(counts.values(), default=0)
    return median([c for c in counts.values() if c and c >= floor] or [0])


def _coverage(
    conn: psycopg.Connection, parsed: amfi.ParseResult, start: date, end: date, leaving: date
) -> tuple[list[str], bool]:
    """After loading: what AMFI's report has, and what of it is stored. Returns the notes, and whether a date that is
    leaving the window (on or before ``leaving``) is incomplete. A date leaves once, so it is reported once."""
    stored, _ = db.stored_and_held(conn, _keys(parsed))
    in_report = file_business_counts(parsed)
    loaded = file_business_counts(
        replace(parsed, rows=[r for r in parsed.rows if (r.scheme_code, r.nav_date) in stored])
    )
    # Dates before the window too: in a shortage that lasts, every date of the report is short.
    before = db.business_day_counts(conn, start - timedelta(days=USUAL_DAYS), start - timedelta(days=1))
    usual = max(_median_business(in_report), _median_business(before))

    notes, incomplete = [], False
    for d in (start + timedelta(days=i) for i in range((end - start).days + 1)):
        have, there = loaded.get(d, 0), in_report.get(d, 0)
        business = there >= BUSINESS_SHARE * usual and there > 0
        short = business and (there < COMPLETE_SHARE * usual or have < COMPLETE_SHARE * there)
        if d.weekday() < 5 or business:
            notes.append(f"{d} {d:%a}: stored {have} of {there} in AMFI's report{' SHORT' if short else ''}")
        if short and d <= leaving:
            incomplete = True
            notes.append(f"  INCOMPLETE and leaving the window: a usual day has {usual:g}")
    missing = [
        f"{r.scheme_code} {r.nav_date}: {r.nav}"
        for r in parsed.rows
        if r.nav and r.nav > 0 and r.nav_date and (r.scheme_code, r.nav_date) not in stored
    ]
    return notes + _listed("in the report but not stored (held for review)", missing), incomplete


def _load(conn: psycopg.Connection, start: date, end: date, today: date, days: int, file_path: Path | None) -> bool:
    """One download. Returns whether a date is leaving the window incomplete."""
    source = f"file:{file_path.resolve()}" if file_path else fetch.history_url(start, end)
    run_id = db.start_run(conn, JOB, source, start, end)
    log.info("run %d started: %s..%s from %s", run_id, start, end, source)
    try:
        data = file_path.read_bytes() if file_path else fetch.fetch(source)
        db.land_raw_file(conn, run_id, hashlib.sha256(data).hexdigest(), data, keep_bytes=False)
        report = amfi.parse(data)
        inside = [r for r in report.rows if r.nav_date is None or start <= r.nav_date <= end]
        if not any(r.nav_date for r in inside):
            raise amfi.ParseError(f"history report {start}..{end} has no NAV dated inside it ({len(report.rows)} rows)")
        outside = Counter(r.nav_date for r in report.rows if r.nav_date and not start <= r.nav_date <= end)
        notes = [f"dropped {n} rows dated {d}, outside the window" for d, n in sorted(outside.items())]
        report = replace(report, rows=inside)

        new, kept_notes = _keep_new(conn, report)
        counts = load_parsed(conn, run_id, new, source="history", today=today, apply_hold_rule=False)
        coverage, incomplete = _coverage(conn, report, start, end, leaving=today - timedelta(days=days))
        notes += [*coverage, *kept_notes]
    except BaseException as e:
        record_failure(conn, run_id, e)
        log.error("run %d failed: %s", run_id, e)
        raise
    db.finish_run(conn, run_id, "success", counts.run_counts(), notes="\n".join(notes))
    log.info("run %d success: %s\n%s", run_id, counts.run_counts(), "\n".join(notes))
    return incomplete


def run(days: int = DEFAULT_DAYS, file_path: Path | None = None, today: date | None = None) -> int:
    """``file_path``: read this one file for the whole window instead of downloading (offline testing)."""
    today = today or today_ist()
    end = today - timedelta(days=1)
    with db.connect() as conn:
        start = window_start(today, days, _last_end(conn))
        oldest = today - timedelta(days=MAX_WINDOW_DAYS)
        alarm = start < oldest
        if alarm:
            log.error("dates %s..%s are out of reach: run the backfill for them", start, oldest - timedelta(days=1))
            start = oldest
        for i, (ws, we) in enumerate(windows(start, end, CHUNK_DAYS)):
            if i and file_path is None:
                time.sleep(PAUSE_S)
            alarm |= _load(conn, ws, we, today, days, file_path)
    return EXIT_INCOMPLETE if alarm else 0


def _stop(signum: int, frame: object) -> None:
    """The cron's time limit sends SIGTERM. Raise, so that the run is recorded as failed and not left 'running'."""
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Add NAVs of the last few days that the daily file missed.")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="re-read at least this many days (1 to 90)")
    parser.add_argument("--file", type=Path, help="read this history file instead of downloading (offline testing)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    signal.signal(signal.SIGTERM, _stop)
    return run(args.days, args.file)


if __name__ == "__main__":
    sys.exit(main())
