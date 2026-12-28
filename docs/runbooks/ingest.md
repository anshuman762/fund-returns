# Runbook: daily ingest

Job: Render cron `fund-returns-daily-ingest`, runs `python -m pipeline.ingest_daily` at 23:00 IST (17:30 UTC).
It downloads AMFI's NAV file, checks every row against `METRICS.md` section 8 (rulebook 1.1.0), and upserts the
rows that pass into `ts.nav` on `(scheme_code, nav_date)`. Each run writes one row to `raw.ingest_runs` with
`job = 'daily'` (the history backfill uses `job = 'history'`, one row per window; see `backfill.md`).

Exit codes: 0 success, 2 held (nothing loaded), anything else is a failure with a traceback.

The cron runs four jobs in this order. Each has its own `job` name in `raw.ingest_runs` and its own runbook:

1. `python -m pipeline.catch_up` (`catch_up`): NAVs of the last 7 days that earlier nights missed. `catch-up.md`
2. `python -m pipeline.ingest_daily` (`daily`): this runbook.
3. `python -m pipeline.nightly_metrics` (`metrics`): our returns, computed by the engine. `metrics.md`
4. `python -m pipeline.export_site` (`export`): the results the public site reads. `site-export.md`

They run independently: a failed or held job does not stop the others. The cron shows as failed if **any** job
failed, so always check which `job` failed in `raw.ingest_runs` before acting. After re-running a failed or held
ingest by itself, re-run the metrics and export jobs too, or the site stays one day behind until the next night.

## Before anything else: the database role

Row level security is on for every table in `raw`, `ref` and `ts` (db/002), with **no policies**. Only the table
owner can read or write. The pipeline's `DATABASE_URL` (in Render) must connect as the role that owns the tables:
the role the `migrate` workflow ran as. Any other role sees empty tables and fails on insert with
"new row violates row-level security policy". Check the owner:

```sql
SELECT schemaname, tablename, tableowner
FROM pg_tables
WHERE schemaname IN ('raw', 'ref', 'ts')
ORDER BY 1, 2;
```

If `DATABASE_URL` uses a different role, do not add policies or turn row level security off. Ask the owner to
set the right connection string in Render.

## What the alert means

- **Sentry error / run status `failed`**: the job started but did not finish. Most often AMFI was slow, down, or
  had not published the file yet.
- **Run status `held`**: the whole-load hold rule fired (section 8.4). **Nothing from the file was loaded.**
  See "Held runs" below.
- **Run status `running` with no `finished_at`** long after the start: the process was killed (out of memory,
  or Render stopped it).
- **New open quarantine items**: some rows need a person. See `quarantine.md`.
- **Sentry "missed check-in"**: the job never started. See `cron.md`.
- **Parser error "no known header"** (or "daily file has a header but no data rows"): AMFI may have changed its
  file format. See `format-change.md`.

## 1. Look at the run

Connect to the database as the table owner (the URL is in Render; never paste it anywhere):

```sql
SELECT run_id, status, window_start, window_end, started_at, finished_at,
       rows_read, rows_loaded, rows_unchanged, rows_corrected, rows_quarantined, rows_skipped,
       rows_released, error, notes
FROM raw.ingest_runs
WHERE job = 'daily'
ORDER BY started_at DESC
LIMIT 10;
```

- `rows_read` always equals `rows_loaded + rows_unchanged + rows_corrected + rows_quarantined + rows_skipped`.
- `rows_released` is separate: rows quarantined by **earlier** runs that this run loaded, because this run's NAV
  confirmed them (section 8.3.5).
- `rows_skipped` are NAVs that are not a number (`N.A.`, `-`, ...). They are normal and never need review.
- `notes` records the hold rule: the baseline (`hold baseline B=...`), the file date and its count, any thin dates
  after the file date, or why the rule was not applied.

How many schemes have a NAV on recent dates:

```sql
SELECT nav_date, count(*) AS schemes
FROM ts.nav
WHERE nav_date >= current_date - 10
GROUP BY nav_date
ORDER BY nav_date DESC;
```

Weekends and market holidays show only a few hundred schemes (mostly liquid and overnight funds). That is normal.

Then open the Render logs for the run and the Sentry event, and check that AMFI's NAV page loads in a browser.

## 2. Re-run once if it looks transient

Network errors, timeouts, HTTP 5xx from AMFI, or "file not published yet" are transient.

Re-running is safe: rows are upserted, a file already landed (same `raw_sha256`) is not stored twice, and a row
already quarantined is not recorded twice, and a new failing row for the same scheme and reason joins
the open item instead of opening a new one. In Render, open
`fund-returns-daily-ingest` and click **Trigger Run**. Wait for it to finish, then read `raw.ingest_runs` again.

If AMFI is still down or the file is still not there, wait an hour and try once more. Late publication on month
ends is normal.

## Held runs (`status = 'held'`)

How the rule works (section 8.4): the baseline `B` is the median count of schemes (leaving out overnight, liquid
and money-market funds) over the 10 most recent business dates stored in the last 30 days. The file's date is its
latest date with at least 10% of `B`. Dates below that are "thin" (weekends, holidays, dormant schemes). They are
ignored by the rule, and their rows still go through the row checks. The load is held when the file has no such
date, or when the file date's count is below 90% of `B`.

So weekend and holiday files do **not** hold. A held run means the file really looks incomplete. Read `error`
(starts with "held for review:") and `notes`:

- `file date ...: N schemes vs baseline B (hold if fewer than ...)`: AMFI's file is probably partial or still
  being updated. The next night's `catch_up` job fills the date (see `catch-up.md`), so one held night needs no
  action. To have the figures sooner, re-run once AMFI's file is complete.
- `no file date: ...`: no date in the file has a business-day count. The file is probably stale, empty of
  equity and debt schemes, or a wrong page. Check AMFI in a browser, then re-run.

If a re-run with a complete file on AMFI's site still holds, open an issue (below). Do not change the rule or force
a load. The rule lives in `METRICS.md`, which only the fund expert changes.

If `notes` says `hold rule not applied: ...`, fewer than 5 business dates were stored in the last 30 days (a new
database, or a long outage). The run loaded without the check. Run the backfill (see `backfill.md`) so the
baseline exists.

## 3. When to open an issue

Open an issue for **data-agent** (owner of `pipeline/` and `db/`) when:

- the re-run fails again with the same error, and AMFI's site is up with the file published;
- the error is in our code (a Python traceback that is not a network error);
- a run keeps holding after AMFI's file is complete;
- `rows_quarantined` jumps far above recent runs (check `quarantine.md` first).

Put in the issue: the `raw.ingest_runs` row (from the query above, including `notes`), the Render log lines around
the error, the Sentry link, and what you already tried. Never paste the database URL or any other secret.

## Never

- Delete rows from `raw.ingest_runs`, `raw.quarantine`, `raw.quarantine_item` or `ts.nav`. Upserts make clean-up
  unnecessary, and quarantine rows and items are resolved, never deleted.
- Turn off row level security or add policies to get a connection working.
- Edit data by hand to fill a gap. Re-run the job instead, or the backfill for a date range
  (see `backfill.md`).
