"""Backfill NAV history from AMFI's NAV history report, in windows of at most 90 days.

    python -m pipeline.backfill --start YYYY-MM-DD --end YYYY-MM-DD [--window-days 30] [--sleep 3]
                                [--file-dir DIR]

Walks forward window by window. Each window is one raw.ingest_runs row (job 'history'). Windows already covered by
a successful run are skipped, so a stopped backfill resumes where it left off. Only status 'success' covers a window:
a 'failed' run, or an orphan 'running' row left by a cancelled job, does not, and its window is loaded again. History
files are not stored, only their SHA-256. Stops at the first failed window (exit non-zero); re-run the same command
to resume.

Before the first window, if any row still needs the one-off re-check of METRICS.md 1.2.0 section 8.3.7 (rows held
under 1.1.0 by a stored NAV more than 7 days after them), the re-check runs first (pipeline.recheck, its own
raw.ingest_runs row with job 'recheck'). If it fails, no window is loaded.

--file-dir reads DIR/<window_start>_<window_end>.txt (ISO dates) instead of downloading, for offline testing.
The whole-load hold rule (METRICS.md 8.4) is a daily-file rule and is not applied to history windows. Row checks
(METRICS.md 8.1 to 8.3, v1.2.0) are the same as for the daily file.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
import time
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import psycopg

from pipeline import amfi, db, fetch, recheck
from pipeline.load import load_parsed, record_failure, today_ist

log = logging.getLogger("pipeline.backfill")
JOB = "history"
MAX_WINDOW_DAYS = 90
ORPHAN_AFTER_HOURS = 6  # a 'running' row with no finished_at older than this is reported as an orphan


def windows(start: date, end: date, window_days: int) -> Iterator[tuple[date, date]]:
    if not 1 <= window_days <= MAX_WINDOW_DAYS:
        raise ValueError(f"--window-days must be between 1 and {MAX_WINDOW_DAYS} (AMFI's limit), got {window_days}")
    if end < start:
        raise ValueError(f"--end {end} is before --start {start}")
    ws = start
    while ws <= end:
        we = min(ws + timedelta(days=window_days - 1), end)
        yield ws, we
        ws = we + timedelta(days=1)


def _covered(ws: date, we: date, done: list[tuple[date, date]]) -> bool:
    return any(s <= ws and we <= e for s, e in done)


def _report_orphans(conn: psycopg.Connection) -> None:
    """Log orphan 'running' history rows. They do not cover their window (only status 'success' does), so a window
    is skipped only if a successful run covers it; this only makes them visible."""
    for run_id, ws, we in db.stale_running_runs(conn, JOB, ORPHAN_AFTER_HOURS):
        log.warning(
            "run %d (%s..%s) is still 'running' after %d hours with no finish time: it does not count as loading "
            "its window",
            run_id, ws, we, ORPHAN_AFTER_HOURS,
        )  # fmt: skip


def _recheck_first(conn: psycopg.Connection, today: date) -> None:
    rows, schemes = recheck.pending(conn)
    if not rows:
        return
    log.info("METRICS.md 8.3.7: %d held rows of %d schemes to re-check before loading windows", rows, schemes)
    report = recheck.run_recheck(conn, today)
    log.info("re-check done: %s", report.text())


def run(
    start: date,
    end: date,
    window_days: int = 30,
    sleep_s: float = 3.0,
    file_dir: Path | None = None,
) -> int:
    today = today_ist()
    if end > today:
        log.info("clipping --end %s to today %s (IST)", end, today)
        end = today
    plan = list(windows(start, end, window_days))
    with db.connect() as conn:
        _report_orphans(conn)
        _recheck_first(conn, today)
        done = db.covered_windows(conn, JOB)
        fetched_any = False
        for i, (ws, we) in enumerate(plan, start=1):
            if _covered(ws, we, done):
                log.info("window %d/%d %s..%s already loaded; skipping", i, len(plan), ws, we)
                continue
            if fetched_any and sleep_s > 0 and file_dir is None:
                time.sleep(sleep_s)
            path = file_dir / f"{ws.isoformat()}_{we.isoformat()}.txt" if file_dir else None
            source = f"file:{path.resolve()}" if path else fetch.history_url(ws, we)
            run_id = db.start_run(conn, JOB, source, ws, we)
            try:
                if path is not None:
                    if not path.exists():
                        raise FileNotFoundError(f"offline backfill expects {path}")
                    data = path.read_bytes()
                else:
                    data = fetch.fetch(source)
                fetched_any = True
                sha = hashlib.sha256(data).hexdigest()
                db.land_raw_file(conn, run_id, sha, data, keep_bytes=False)
                parsed = amfi.parse(data)
                outside = [r for r in parsed.rows if r.nav_date and not ws <= r.nav_date <= we]
                if outside:
                    log.warning("window %s..%s: %d rows dated outside the window", ws, we, len(outside))
                if not parsed.rows and not parsed.skipped:
                    log.warning("window %s..%s: header present but no data rows", ws, we)
                counts = load_parsed(conn, run_id, parsed, source="history", today=today, apply_hold_rule=False)
            except BaseException as e:
                record_failure(conn, run_id, e)
                log.error("window %s..%s (run %d) failed: %s. Re-run the same command to resume.", ws, we, run_id, e)
                raise
            db.finish_run(conn, run_id, "success", counts.run_counts())
            done.append((ws, we))
            log.info(
                "window %d/%d %s..%s run %d success: %s; items %s",
                i, len(plan), ws, we, run_id, counts.run_counts(), counts.item_stats,
            )  # fmt: skip
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill AMFI NAV history in windows of at most 90 days.")
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--window-days", type=int, default=30)
    parser.add_argument("--sleep", type=float, default=3.0, help="seconds between downloads")
    parser.add_argument("--file-dir", type=Path, help="read <start>_<end>.txt files from here instead of AMFI")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return run(args.start, args.end, args.window_days, args.sleep, args.file_dir)


if __name__ == "__main__":
    sys.exit(main())
