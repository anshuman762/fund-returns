# Runbook: NAV history backfill

Job: GitHub Actions workflow **Backfill NAV history** (`.github/workflows/backfill.yml`). It runs
`python -m pipeline.backfill` against production, using the `PROD_DATABASE_URL` secret in the GitHub `production`
environment (the same secret the `migrate` workflow uses). It is not a Render job: Render cannot start one-off jobs
from the dashboard without an API key.

The backfill downloads AMFI's NAV history report in windows (30 days by default, AMFI allows at most 90). Each
window is one row in `raw.ingest_runs` with `job = 'history'`. Rows go through the same row checks as the daily
file (`METRICS.md` section 8) and are upserted into `ts.nav` on `(scheme_code, nav_date)`. The whole-load hold rule
is not applied to history windows. History files are not stored, only their SHA-256.

Run it once after the `db/` migrations are applied, and again later only to fill a gap (for example after a
format change, see `format-change.md`).

## 1. Start it

1. Check that `PROD_DATABASE_URL` is set in GitHub: Settings > Environments > production > Environment secrets.
   It must connect as the role that owns the tables (see "the database role" in `ingest.md`). Never paste it
   anywhere else.
2. In GitHub, open **Actions > Backfill NAV history > Run workflow**. The inputs:
   - `start`: first date to load. Default `2006-04-01` (the start of AMFI's history).
   - `end`: last date to load. Leave blank for yesterday in IST.
   - `window_days`: days per download, 1 to 90. Default `30`.
   - `sleep`: seconds to wait between downloads, to be gentle on AMFI. Default `3`.
3. The run waits for approval. The owner opens the run and clicks **Review deployments > production > Approve**.

Only one backfill runs at a time (concurrency group `backfill`). A second one queues until the first finishes.

## 2. How long it takes

From `2006-04-01` to late 2026 with 30-day windows the plan is about 250 windows (253 for an end date of
2026-12-16). Each window is one download from AMFI plus the load, with `sleep` seconds between downloads. The total
time depends mostly on how fast AMFI answers. The job stops after 340 minutes (GitHub's hard limit for a job is 360).
If it stops on the time limit, resume it (below); finished windows are not downloaded again.

## 3. Check progress

Connect to the database as the table owner and run:

```sql
-- Overall progress
SELECT status, count(*) AS windows, min(window_start) AS first_start, max(window_end) AS last_end,
       sum(rows_loaded) AS rows_loaded, sum(rows_quarantined) AS rows_quarantined
FROM raw.ingest_runs
WHERE job = 'history'
GROUP BY status
ORDER BY status;

-- The most recent windows, with any error
SELECT run_id, status, window_start, window_end, started_at, finished_at,
       rows_read, rows_loaded, rows_unchanged, rows_corrected, rows_quarantined, rows_skipped, error
FROM raw.ingest_runs
WHERE job = 'history'
ORDER BY started_at DESC
LIMIT 10;
```

The workflow log also prints one line per window, for example `window 12/253 ... success`.

A window with `status = 'running'` and no `finished_at` after the workflow has ended was cut off (time limit or a
cancelled run). It is not counted as done and is loaded again on the next run.

## 4. Resume after a failure

The backfill stops at the first failed window and the workflow run goes red. The job summary says how to resume.

1. Read the failed row (`status = 'failed'`, the query above) and the workflow log around the error.
2. If the cause is transient (AMFI slow or down, timeout, HTTP 5xx, network error), run the workflow again with the
   **same `start` and `window_days`**. `end` can be blank or later than before. Windows already covered by a
   successful `history` run are skipped, so it carries on from the failed window. Keeping the same `start` and
   `window_days` keeps the window boundaries the same, so nothing is downloaded twice.
3. If the same window fails again the same way, it is not transient. Open an issue for **data-agent** (owner of
   `pipeline/` and `db/`) with the `raw.ingest_runs` row, the log lines around the error, and what you tried.
   A parser error "no known header" means AMFI may have changed its format: see `format-change.md`.

Re-running is always safe: rows are upserted, nothing is deleted, and a quarantined row is not recorded twice.

## Never

- Delete rows from `raw.ingest_runs`, `raw.quarantine`, `raw.quarantine_item` or `ts.nav` to "restart" a backfill.
  Failed and cut-off windows are retried automatically on the next run.
- Raise `window_days` above 90 or set `sleep` to 0 to make it faster. AMFI limits the range and may block us.
- Put the database URL in an input, a log, an issue or a chat.
