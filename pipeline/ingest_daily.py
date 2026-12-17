"""Nightly ingest of AMFI's daily NAV file.

    python -m pipeline.ingest_daily [--file PATH]

Fetch NAVAll.txt (or read --file), land the raw bytes (gzip) and SHA-256, parse, refresh the scheme master,
validate (METRICS.md section 8, v1.2.0, including the 8.4 hold rule), upsert, and record everything in one
raw.ingest_runs row.
Re-running the same file changes nothing (rows_loaded 0, rows_unchanged N).

Exit codes: 0 success, 2 held for review (hold rule fired, nothing loaded), non-zero traceback on failure.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
from datetime import date
from pathlib import Path

from pipeline import amfi, db, fetch
from pipeline.load import LoadHeld, file_latest_date, load_parsed, record_failure, today_ist

log = logging.getLogger("pipeline.ingest_daily")
JOB = "daily"
EXIT_HELD = 2


def run(file_path: Path | None = None, url: str = fetch.DAILY_URL, today: date | None = None) -> int:
    today = today or today_ist()
    source = f"file:{file_path.resolve()}" if file_path else url
    with db.connect() as conn:
        run_id = db.start_run(conn, JOB, source)
        log.info("run %d started: %s", run_id, source)
        try:
            data = file_path.read_bytes() if file_path else fetch.fetch(url)
            sha = hashlib.sha256(data).hexdigest()
            stored = db.land_raw_file(conn, run_id, sha, data, keep_bytes=True)
            log.info("landed %d bytes sha256=%s (bytes %s)", len(data), sha, "stored" if stored else "already stored")

            parsed = amfi.parse(data)
            if not parsed.rows and not parsed.skipped:
                raise amfi.ParseError("daily file has a header but no data rows")
            latest = file_latest_date(parsed, today)
            db.update_run(conn, run_id, window_start=latest, window_end=latest)
            log.info(
                "parsed layout=%s encoding=%s rows=%d skipped=%d malformed=%d schemes=%d latest=%s",
                parsed.layout, parsed.encoding, len(parsed.rows), len(parsed.skipped), len(parsed.malformed),
                len(parsed.schemes), latest,
            )  # fmt: skip

            counts = load_parsed(conn, run_id, parsed, source="daily", today=today, apply_hold_rule=True)
        except LoadHeld as held:
            db.finish_run(conn, run_id, "held", held.counts, error=f"held for review: {held.detail}", notes=held.notes)
            log.error("run %d HELD for review, nothing loaded: %s", run_id, held.detail)
            return EXIT_HELD
        except BaseException as e:
            record_failure(conn, run_id, e)
            log.error("run %d failed: %s", run_id, e)
            raise
        db.finish_run(conn, run_id, "success", counts.run_counts(), notes=counts.notes)
        log.info(
            "run %d success: %s; new quarantine rows %d; items %s; schemes inserted %d updated %d",
            run_id, counts.run_counts(), counts.quarantine_new, counts.item_stats, counts.schemes_inserted,
            counts.schemes_updated,
        )  # fmt: skip
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest AMFI's daily NAV file.")
    parser.add_argument("--file", type=Path, help="read this file instead of downloading (offline testing/replay)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return run(file_path=args.file)


if __name__ == "__main__":
    sys.exit(main())
