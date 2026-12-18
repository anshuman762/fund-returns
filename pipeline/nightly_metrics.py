"""Nightly metrics: run the engine over ts.nav and store its rows in the calc tables (db/005).

    python -m pipeline.nightly_metrics [--as-of YYYY-MM-DD] [--run-date YYYY-MM-DD] [--timeout SECONDS]
    python -m pipeline.nightly_metrics --snapshot month_end:2026-10-31     # (re)compute one kept snapshot only
    python -m pipeline.nightly_metrics --snapshot amfi:2026-12-12

One raw.ingest_runs row with job 'metrics'; its run_id is passed to every engine call and stored on every row.

1. **Latest.** ``engine.compute --as-of D --run-date R`` where R is the run date (today in IST) and D defaults to the
   last NAV date in ts.nav on or before R; each scheme's as_of is its latest NAV on or before D (METRICS.md 0.2).
   Stored in calc.metric_latest.
2. **Month-end snapshot** (owner decision 2026-12-17). E = the last calendar day of the month before D's month.
   ``engine.compute --as-of E --run-date E``: each scheme's as_of is its own last NAV date of the month (or of the
   last month it published in), so no holiday calendar is needed and any month-end can be recomputed later from
   ts.nav alone. Computed when calc.metric_snapshot has no row for E under this rulebook version, and again on every
   run up to 7 days after E so NAVs that arrive or are corrected late are picked up (the 7 days of METRICS.md 0.3).
3. **AMFI-date snapshots** (METRICS.md 7). For each raw.amfi_performance report date on or before D that has no
   snapshot under this version, or is at most 7 days before R: ``engine.compute --fixed-as-of --as-of A
   --run-date A --schemes <codes AMFI listed that day> --metrics <RECONCILIATION_METRICS>``. At most
   ``--max-amfi-dates`` dates a night, newest first; the rest wait for the next night.

Snapshots use the snapshot date as the engine's run date, so the engine's ``inactive`` mark describes the scheme on
that day (the store checks it against the last NAV date it keeps on history rows).
All engine calls run first, into a temporary folder; then every CSV is stored in one transaction, so a night is
stored completely or not at all.

The engine runs as a separate process (``python -m engine.compute``). The pipeline does not import engine/: it is
the quant-agent's code with its own dependencies (numpy, pandas), and a child process keeps its memory out of this
one and its exit code explicit. It reads ts.nav through the inherited DATABASE_URL in read-only transactions.

Any failure (an engine exit code, a bad row, the database) marks the run failed and exits non-zero, so the cron fails
and Sentry alerts. Nothing is retried: nothing here downloads. Re-running is safe: unchanged rows are not rewritten.
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import psycopg

from pipeline import db, store_metrics
from pipeline.load import record_failure, today_ist
from pipeline.store_metrics import AMFI, MONTH_END, Snapshot, iso_date, parse_snapshot

log = logging.getLogger("pipeline.nightly_metrics")
REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_MODULE = "engine.compute"
DEFAULT_TIMEOUT_S = 3 * 3600  # per engine call
STDERR_TAIL = 20
#: Snapshots are recomputed on every run up to this many days after their date (late or corrected NAVs).
RECOMPUTE_DAYS = 7
DEFAULT_MAX_AMFI_DATES = 10
#: METRICS.md 7 compares 1-, 3-, 5- and 10-year returns: the engine's CAGR metrics for those periods. The engine has
#: no 10-year CAGR yet; add "cagr_10y" here when it does.
RECONCILIATION_METRICS = ("cagr_1y", "cagr_3y", "cagr_5y")


class EngineError(RuntimeError):
    """engine.compute exited non-zero or timed out."""


def last_nav_date(conn: psycopg.Connection, run_date: date) -> date:
    row = conn.execute("SELECT max(nav_date) FROM ts.nav WHERE nav_date <= %s", (run_date,)).fetchone()
    if row is None or row[0] is None:
        raise RuntimeError(f"ts.nav has no NAV on or before {run_date}: nothing to compute")
    return row[0]


def previous_month_end(d: date) -> date:
    return d.replace(day=1) - timedelta(days=1)


def engine_command(
    as_of: date,
    run_date: date,
    out: Path,
    run_id: int,
    fixed_as_of: bool = False,
    schemes: list[int] | None = None,
    metrics: tuple[str, ...] | None = None,
) -> list[str]:
    cmd = [sys.executable, "-m", ENGINE_MODULE, "--as-of", as_of.isoformat(), "--run-date", run_date.isoformat(),
           "--out", str(out), "--run-id", str(run_id)]  # fmt: skip
    if fixed_as_of:
        cmd.append("--fixed-as-of")
    if schemes:
        cmd += ["--schemes", *(str(c) for c in schemes)]
    if metrics:
        cmd += ["--metrics", *metrics]
    return cmd


def run_engine(cmd: list[str], out: Path, timeout_s: float) -> str:
    """Run engine.compute in a child process (environment inherited, so it uses the same DATABASE_URL).
    Returns the tail of its stderr (its summary line). Raises EngineError on a non-zero exit or a timeout."""
    shown = cmd[1:]
    if "--schemes" in shown:  # do not log thousands of scheme codes
        i = shown.index("--schemes")
        n = next((j for j in range(i + 1, len(shown)) if shown[j].startswith("--")), len(shown)) - i - 1
        shown = [*shown[: i + 1], f"<{n} codes>", *shown[i + 1 + n :]]
    log.info("running %s", " ".join(shown))
    try:
        done = subprocess.run(
            cmd, cwd=REPO_ROOT, env=os.environ.copy(), capture_output=True, text=True, timeout=timeout_s, check=False
        )
    except subprocess.TimeoutExpired as e:
        raise EngineError(f"{ENGINE_MODULE} did not finish within {timeout_s:.0f}s") from e
    tail = "\n".join(done.stderr.strip().splitlines()[-STDERR_TAIL:])
    if done.returncode != 0:
        raise EngineError(f"{ENGINE_MODULE} exited with code {done.returncode}:\n{tail}")
    if not out.is_file():
        raise EngineError(f"{ENGINE_MODULE} exited 0 but wrote no {out}:\n{tail}")
    return tail


def csv_version(path: Path) -> str | None:
    """The metrics_version of the first data row, or None when the file has no rows."""
    with path.open(encoding="utf-8", newline="") as f:
        row = next(csv.DictReader(f), None)
    return row["metrics_version"] if row else None


def snapshot_done(conn: psycopg.Connection, snap: Snapshot, version: str) -> bool:
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM calc.metric_snapshot WHERE snapshot_date = %s AND kind = %s "
        "AND metrics_version = %s)",
        (snap.day, snap.kind, version),
    ).fetchone()
    return bool(row and row[0])


def month_end_due(conn: psycopg.Connection, as_of: date, run_date: date, version: str) -> Snapshot | None:
    snap = Snapshot(MONTH_END, previous_month_end(as_of))
    has_navs = conn.execute("SELECT EXISTS (SELECT 1 FROM ts.nav WHERE nav_date <= %s)", (snap.day,)).fetchone()
    if not (has_navs and has_navs[0]):
        return None
    if (run_date - snap.day).days <= RECOMPUTE_DAYS or not snapshot_done(conn, snap, version):
        return snap
    return None


def amfi_dates_due(
    conn: psycopg.Connection, as_of: date, run_date: date, version: str, limit: int
) -> tuple[list[tuple[Snapshot, list[int]]], int]:
    """AMFI report dates to compute now, newest first, each with the scheme codes AMFI listed that we hold. Returns
    (up to ``limit`` dates, how many more are due)."""
    rows = conn.execute(
        """SELECT a.report_date, array_agg(DISTINCT a.scheme_code ORDER BY a.scheme_code)
             FROM raw.amfi_performance a JOIN ref.scheme s USING (scheme_code)
            WHERE a.report_date <= %(as_of)s
              AND (a.report_date >= %(recent)s OR NOT EXISTS (
                       SELECT 1 FROM calc.metric_snapshot m
                        WHERE m.snapshot_date = a.report_date AND m.kind = 'amfi' AND m.metrics_version = %(v)s))
            GROUP BY a.report_date
            ORDER BY a.report_date DESC""",
        {"as_of": as_of, "recent": run_date - timedelta(days=RECOMPUTE_DAYS), "v": version},
    ).fetchall()
    due = [(Snapshot(AMFI, d), list(codes)) for d, codes in rows]
    return due[:limit], max(0, len(due) - limit)


def _snapshot_command(snap: Snapshot, out: Path, run_id: int, schemes: list[int] | None) -> list[str]:
    if snap.kind == MONTH_END:
        return engine_command(snap.day, snap.day, out, run_id)
    return engine_command(snap.day, snap.day, out, run_id, True, schemes, RECONCILIATION_METRICS)


def run(
    as_of: date | None = None,
    run_date: date | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_amfi_dates: int = DEFAULT_MAX_AMFI_DATES,
    only: Snapshot | None = None,
) -> int:
    """The nightly job, or with ``only`` just that snapshot (its AMFI scheme codes read from raw.amfi_performance)."""
    run_date = run_date or today_ist()
    with db.connect() as conn:
        run_id = db.start_run(conn, store_metrics.JOB, ENGINE_MODULE, as_of, as_of)
        log.info("run %d started: run date %s, as of %s, %s", run_id, run_date, as_of or "last NAV date",
                 f"only {only}" if only else "nightly")  # fmt: skip
        notes: list[str] = []
        results: list[store_metrics.StoreResult] = []
        try:
            with tempfile.TemporaryDirectory(prefix="metrics-") as tmp:
                # (csv, snapshot or None for latest, run date the engine was given)
                files: list[tuple[Path, Snapshot | None, date]] = []
                if only is None:
                    as_of = as_of or last_nav_date(conn, run_date)
                    if as_of > run_date:
                        raise ValueError(f"--as-of {as_of} is after the run date {run_date}")
                    db.update_run(conn, run_id, window_start=as_of, window_end=as_of)
                    out = Path(tmp) / "latest.csv"
                    notes.append(run_engine(engine_command(as_of, run_date, out, run_id), out, timeout_s))
                    files.append((out, None, run_date))
                    version = csv_version(out)
                    if version is None:
                        raise RuntimeError(f"{ENGINE_MODULE} wrote no rows for {as_of}: ref.scheme or ts.nav is empty")
                    snaps: list[tuple[Snapshot, list[int] | None]] = []
                    if month_end := month_end_due(conn, as_of, run_date, version):
                        snaps.append((month_end, None))
                    amfi, waiting = amfi_dates_due(conn, as_of, run_date, version, max_amfi_dates)
                    snaps += amfi
                    if waiting:
                        notes.append(f"{waiting} more AMFI report dates are due; they follow on later nights")
                else:
                    if only.day > run_date:
                        raise ValueError(f"snapshot {only} is after the run date {run_date}")
                    db.update_run(conn, run_id, window_start=only.day, window_end=only.day)
                    codes = None
                    if only.kind == AMFI:
                        row = conn.execute(
                            "SELECT array_agg(DISTINCT scheme_code ORDER BY scheme_code) FROM raw.amfi_performance "
                            "JOIN ref.scheme USING (scheme_code) WHERE report_date = %s",
                            (only.day,),
                        ).fetchone()
                        codes = list(row[0]) if row and row[0] else []
                        if not codes:
                            raise RuntimeError(f"raw.amfi_performance has no scheme we hold for {only.day}")
                    snaps = [(only, codes)]
                for snap, codes in snaps:
                    out = Path(tmp) / f"{snap.kind}-{snap.day.isoformat()}.csv"
                    notes.append(f"{snap}: " + run_engine(_snapshot_command(snap, out, run_id, codes), out, timeout_s))
                    files.append((out, snap, snap.day))

                with conn.transaction():  # every CSV of the night, or none
                    for out, snap, engine_run_date in files:
                        if csv_version(out) is None:  # e.g. no AMFI scheme had a NAV by that date
                            notes.append(f"{snap}: the engine wrote no rows; nothing stored, not recorded as done")
                            continue
                        res = store_metrics.load(conn, run_id, out, engine_run_date, str(run_id), snap)
                        results.append(res)
                        notes += res.notes
        except BaseException as e:
            record_failure(conn, run_id, e)
            log.error("run %d failed: %s", run_id, e)
            raise
        counts = store_metrics.add_counts(results)
        db.finish_run(conn, run_id, "success", counts, notes="\n".join(notes))
        log.info("run %d success: %s; stored %s", run_id, counts, ", ".join(r.target for r in results))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute every metric with engine.compute and store the rows.")
    parser.add_argument("--as-of", type=iso_date, help="engine as-of date (default: last NAV date by the run date)")
    parser.add_argument("--run-date", type=iso_date, help="run date (default: today in IST)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="time limit per engine call, seconds")
    parser.add_argument(
        "--max-amfi-dates", type=int, default=DEFAULT_MAX_AMFI_DATES, help="AMFI report dates computed per night"
    )
    parser.add_argument(
        "--snapshot", type=parse_snapshot, help="only (re)compute this snapshot: month_end:YYYY-MM-DD, amfi:YYYY-MM-DD"
    )
    args = parser.parse_args(argv)
    if args.snapshot and args.as_of:
        parser.error("--snapshot and --as-of cannot be combined")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return run(args.as_of, args.run_date, args.timeout, args.max_amfi_dates, args.snapshot)


if __name__ == "__main__":
    sys.exit(main())
