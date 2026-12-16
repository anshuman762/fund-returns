# Runbook: daily ingest

Job: Render cron `fund-returns-daily-ingest`, runs `python -m pipeline.ingest_daily` at 23:00 IST (17:30 UTC).
It downloads AMFI's NAV file for the day and upserts it into `ts.nav` on `(scheme_code, nav_date)`.
Each run writes one row to `raw.ingest_runs` with `job = 'daily'` (the history backfill uses `job = 'history'`,
one row per window).

## What the alert means

- **Sentry error from the ingest job / run status `failed`**: the job started but did not finish. Most often AMFI
  was slow, down, or had not published the day's file yet.
- **Run status `held`**: the whole-load hold rule fired. The file had more than 10% fewer schemes on its latest date
  than the latest earlier date in `ts.nav`, so **nothing from the file was loaded**. See "Held runs" below.
- **Sentry "missed check-in"**: the job never started. See `cron.md`.
- **Parser error "no known header"** (or "daily file has a header but no data rows"): AMFI may have changed its
  file format. Go to `format-change.md` instead.

## 1. Look at the run

Connect to the database (the URL is in Render, never paste it anywhere) and read the latest daily runs:

```sql
SELECT run_id, status, window_start AS nav_date, started_at, finished_at,
       rows_read, rows_loaded, rows_unchanged, rows_corrected, rows_quarantined, rows_skipped,
       raw_sha256, error
FROM raw.ingest_runs
WHERE job = 'daily'
ORDER BY started_at DESC
LIMIT 10;
```

`window_start` (= `window_end`) is the latest NAV date in the file. `rows_read` always equals
`rows_loaded + rows_unchanged + rows_corrected + rows_quarantined + rows_skipped`. A run stuck at
`status = 'running'` with no `finished_at` means the process was killed (out of memory, or Render stopped it).

Compare how many schemes have a NAV on recent dates:

```sql
SELECT nav_date, count(*) AS schemes
FROM ts.nav
WHERE nav_date >= current_date - 10
GROUP BY nav_date
ORDER BY nav_date DESC;
```

New quarantine rows from a run (open ones need review):

```sql
SELECT reason, count(*) AS rows, count(*) FILTER (WHERE resolution IS NULL) AS still_open
FROM raw.quarantine
WHERE run_id = <run_id>
GROUP BY reason
ORDER BY rows DESC;
```

Then open the Render logs for the run and the Sentry event, and check that AMFI's NAV page loads in a browser.

## 2. Re-run once if it looks transient

Network errors, timeouts, HTTP 5xx from AMFI, or "file not published yet" are transient.

Re-running is safe: the job upserts, so a second run never duplicates rows, and a file already landed
(same `raw_sha256`) is not stored twice. In Render, open `fund-returns-daily-ingest` and click **Trigger Run**.
Wait for it to finish, then read `raw.ingest_runs` again.

If AMFI is still down or the file is still not there, wait an hour and try once more. Late publication on
market holidays and month ends is normal.

## Held runs (`status = 'held'`)

The `error` column says why, starting with "held for review:". Nothing was loaded, so no wrong data went in.

- **Weekend or holiday file**: a known false alarm until the fund expert settles the rule
  (`pipeline/QUESTIONS.md`, Q5). Liquid and overnight funds publish NAVs for non-business days, so a file whose
  latest date is a Saturday or Sunday has only a few hundred schemes and holds. If `window_start` is a weekend or
  market holiday, no action is needed. The next business-day run loads normally. Do not force a load.
- **Business-day file**: AMFI probably published a partial file. Re-run later in the evening, once AMFI's file
  is complete. If it still holds with a complete file on AMFI's site, open an issue (below).

## 3. When to open an issue

Open an issue for **data-agent** (owner of `pipeline/` and `db/`) when:

- the re-run fails again with the same error, and AMFI's site is up with the file published;
- the error is in our code (a Python traceback that is not a network error);
- a business-day run keeps holding after AMFI's file is complete;
- `rows_quarantined` jumps far above recent runs (see also `quarantine.md`).

Put in the issue: the `raw.ingest_runs` row (from the query above), the Render log lines around the error, the
Sentry link, and what you already tried. Never paste the database URL or any other secret.

## Never

- Delete rows from `raw.ingest_runs`, `raw.quarantine` or `ts.nav` to "clean up". Upserts make that unnecessary,
  and quarantine rows are resolved, never deleted.
- Edit data by hand to fill a gap. Re-run the job instead, or the backfill for a date range
  (see the comment in `infra/render.yaml`).
