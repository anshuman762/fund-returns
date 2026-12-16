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

Database: apply `db/001_init.sql` through the `migrate` workflow (needs PostgreSQL 15+ for `NULLS NOT DISTINCT`).
