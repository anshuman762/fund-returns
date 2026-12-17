# Pipeline runtime requirements (for ops-agent to add to `requirements.txt`)

`requirements.txt` is owned by ops-agent, so the pipeline's needs are listed here.

| Package | Version | Why |
| --- | --- | --- |
| `psycopg[binary]` | `>=3.2` | PostgreSQL driver (COPY, transactions) used by `pipeline/db.py` |

Everything else is the Python 3.12 standard library (`urllib`, `decimal`, `zoneinfo`, `gzip`, `hashlib`).
`zoneinfo` needs the system tz database; on slim images add `tzdata` (`>=2024.1`) if `Asia/Kolkata` is missing.

Environment: `DATABASE_URL` (secret, set in Render). Jobs:

- Nightly: `python -m pipeline.ingest_daily` (exit 0 success, 2 held for review, other non-zero = failed).
- One-off history: `python -m pipeline.backfill --start YYYY-MM-DD --end YYYY-MM-DD [--window-days 30] [--sleep 3]`.
  Run the backfill before the first nightly ingest. Re-running resumes after the last successful window.
- Nightly, after the NAV ingest and the AMFI performance load: `python -m pipeline.nightly_metrics` (runs
  `python -m engine.compute` as a child process, so the engine's own requirements, `numpy` and `pandas`, must be
  installed in the same environment; stores the latest figures in `calc.metric_latest` and, when due, the previous
  month-end and AMFI report-date snapshots in `calc.metric_history`). Exit 0 success, non-zero failed. Needs
  `db/005_metric_rows.sql` applied first.
- One snapshot by hand: `python -m pipeline.nightly_metrics --snapshot month_end:YYYY-MM-DD` (or `amfi:YYYY-MM-DD`).
- Replay one engine CSV: `python -m pipeline.store_metrics --csv FILE [--snapshot KIND:DATE] [--run-date YYYY-MM-DD]`.

Database: apply `db/001_init.sql` and `db/002_quarantine_items_and_rls.sql` through the `migrate` workflow
(needs PostgreSQL 15+ for `NULLS NOT DISTINCT`). Deploy pipeline code that uses rulebook 1.1.0 only after db/002 has
been applied: it writes `raw.quarantine_item`, `raw.quarantine.item_id`, `raw.ingest_runs.rows_released` and `notes`.
The pipeline must connect as the owner of the `raw`, `ref`, `ts` and `calc` tables (row level security is on, with no
policies; owners are not affected).
