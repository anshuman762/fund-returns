# Runbook: nightly metrics (`nightly_metrics`)

Job: `python -m pipeline.nightly_metrics`, run by the Render cron `fund-returns-daily-ingest` third, after the NAV
ingest and the AMFI performance load (23:00 IST, 17:30 UTC). The three jobs run independently: any one can fail
without stopping the others, and the cron is marked failed if any of them fails. See `ingest.md` and
`amfi-performance.md` for the other two. Needs `db/005_metric_rows.sql` applied (the `calc` schema).

## What it does

It runs our engine (`python -m engine.compute`, as a child process) over `ts.nav` and stores the rows it writes in
the `calc` tables. Every number comes from the engine; this job only runs it and stores the result. Each run writes
one row to `raw.ingest_runs` with `job = 'metrics'`, and that `run_id` is stored on every row it writes.

1. **Latest figures**, every night: the engine runs as of the last NAV date in `ts.nav` (on or before today in
   IST). One row per scheme and metric in `calc.metric_latest`.
2. **Month-end snapshot**: the previous calendar month-end, into `calc.metric_history`. It is computed again on
   every run up to 7 days after the month-end, to pick up late or corrected NAVs, so **on days 1-7 of each month
   the engine runs twice in full** (latest, then month-end). After that it runs again only if the snapshot is missing.
3. **AMFI-date snapshots**: for each report date in `raw.amfi_performance` that has no snapshot yet (or is at most 7
   days before the run date), a smaller engine run limited to the schemes AMFI listed and the metrics the reconciliation compares
   (`METRICS.md` section 7). At most 10 dates a night (`--max-amfi-dates`), newest first; the rest follow on later
   nights, and `notes` says how many are waiting. The first nights after deployment work through this backlog.

All engine runs happen first, into a temporary folder; then everything is stored in **one transaction**. A night is
stored completely or not at all. `calc.metric_snapshot` records which snapshots exist, under which `METRICS.md`
version, and which run last computed them. A stored figure that changes in place is copied to `calc.metric_audit`
first.

Exit codes: 0 success, anything else failed (the engine's exit code, a row the store refused, the database). Nothing
is retried inside the job: it downloads nothing.

**It runs even when the NAV ingest failed or held.** It then computes from the NAVs already stored, which is correct
but one day behind. After you fix and re-run the ingest, re-run this job too (step 2).

## 1. Look at the run

Connect to the database as the table owner (the URL is in Render; never paste it anywhere). Recent runs:

```sql
SELECT run_id, status, window_start AS as_of, started_at, finished_at, finished_at - started_at AS took,
       rows_read, rows_loaded, rows_unchanged, rows_corrected, rows_skipped, error, notes
FROM raw.ingest_runs
WHERE job = 'metrics'
ORDER BY started_at DESC
LIMIT 10;
```

- `rows_read = rows_loaded + rows_unchanged + rows_corrected + rows_skipped`, summed over every file of the night.
  `rows_skipped` are latest rows not stored because their date is not the scheme's last NAV date (see `--as-of`).
- `notes` has the engine's summary line for each engine run, one line per stored file, and any waiting AMFI dates.
- Watch `took`. It grows with history and is longest on days 1-7 of a month.

What is in `calc.metric_latest` now:

```sql
SELECT metrics_version, max(as_of) AS newest_as_of, count(*) AS rows, count(DISTINCT scheme_code) AS schemes,
       count(value) AS with_value, count(reason) AS without_value, count(*) FILTER (WHERE inactive) AS inactive_rows,
       max(run_id) AS last_run
FROM calc.metric_latest
GROUP BY metrics_version;
```

One row is expected (the current rulebook version). `newest_as_of` should be the latest NAV date. A large change in
`rows`, `schemes` or `without_value` from one night to the next, with no rulebook change, is worth an issue.
Why figures are missing, by metric:

```sql
SELECT metric, reason, count(*)
FROM calc.metric_latest
WHERE reason IS NOT NULL
GROUP BY metric, reason
ORDER BY metric, count(*) DESC;
```

Last snapshots:

```sql
SELECT snapshot_date, kind, metrics_version, rows_stored, first_run_id, run_id, updated_at
FROM calc.metric_snapshot
ORDER BY snapshot_date DESC, kind
LIMIT 20;
```

Every month-end should have a `month_end` row, and every recent AMFI report date an `amfi` row. Stored figures
that changed in place (late NAV corrections, a new rulebook version):

```sql
SELECT source_table, scheme_code, metric, as_of, metrics_version, run_id, changed_at
FROM calc.metric_audit
ORDER BY id DESC
LIMIT 20;
```

Then open the Render logs for the run (the engine's stderr tail is in the error) and the Sentry event.

## 2. Re-run

Re-running is safe: rows are upserted, unchanged rows are not rewritten, and a night is stored in one transaction.
**Trigger Run** in Render re-runs all three jobs; that is safe too. To run only this job, run it from a checkout of
`main` with the engine's requirements installed (`pip install -r requirements.txt`) and `DATABASE_URL` set in your
shell from Render (do not write it to a file):

```bash
python -m pipeline.nightly_metrics                                # the normal nightly run
python -m pipeline.nightly_metrics --snapshot month_end:2026-11-30 # (re)compute one month-end snapshot only
python -m pipeline.nightly_metrics --snapshot amfi:2026-12-12      # (re)compute one AMFI report date only
```

- `--snapshot KIND:DATE` computes and stores only that snapshot (`month_end` or `amfi`), whether or not it already
  exists. Use it to fill a missed month-end, or to redo a snapshot after `ts.nav` was corrected for that period.
  For `amfi`, `raw.amfi_performance` must have records for that date. It cannot be combined with `--as-of`.
- `--as-of YYYY-MM-DD` sets the engine's as-of date (default: the last NAV date in `ts.nav`). An older date does
  **not** move `calc.metric_latest` backwards: rows that are not each scheme's last NAV date are skipped
  (`rows_skipped`). It mainly helps when investigating; to fill a past snapshot use `--snapshot`.
- `--run-date YYYY-MM-DD` sets the run date (default: today in IST). It decides the `inactive` mark (more than 7
  days since the scheme's last NAV) and which snapshots count as recent. Leave it unset for real runs. If you set it
  to reproduce a past night, run once more without it afterwards so `calc.metric_latest` reflects today.
- `--timeout SECONDS` is the limit per engine run (default 3 hours). `--max-amfi-dates N` changes the 10 a night.

To store one engine CSV again without re-running the engine (for example one kept from a local run), see
`pipeline/REQUIREMENTS.md` (`python -m pipeline.store_metrics --csv FILE ...`).

If a re-run fails the same way, it is not transient. Go to step 4.

## 3. Out of memory, or too slow

Signs: the error says `engine.compute exited with code -9` (the process was killed), the Render log shows the
instance ran out of memory, a run stays `running` with no `finished_at`, or `took` keeps growing towards the cron's
time limit or into the next morning.

The cron runs on the smallest paid plan (`0.5c-512mb`). The engine loads all of `ts.nav` with numpy and pandas, and
on days 1-7 of a month it does that twice. If memory or time runs out:

1. Re-run once, to rule out a one-off.
2. If it fails again, **tell the owner**. Include the failing runs from the query in step 1 (`took`, `error`,
   `notes`) and the Render memory graph. A larger Render plan costs money, so only the owner decides it. Do not
   change `plan:` in `infra/render.yaml`, and do not split the job into a second Render service (also a paid service).
3. Open an issue for **quant-agent** (owner of `engine/`) about the engine's memory use, with the same evidence. A
   lower-memory engine is the change that does not cost money.

Do not shorten the history, skip metrics or skip snapshots to make it fit.

## 4. When to open an issue

- For **data-agent** (owner of `pipeline/` and `db/`) when: the store refuses rows (`... rows cannot be stored in
  calc...`), a run-id or `inactive` cross-check fails, or a database error appears that is not a connection problem.
- For **quant-agent** (owner of `engine/`) when: the engine exits non-zero with a Python traceback, writes no rows
  (`wrote no rows for ...`), or uses too much memory (step 3).
- For **fund-expert** when figures look wrong but the job succeeded. Never fix figures yourself.

Put in the issue: the `raw.ingest_runs` row (including `error` and `notes`), the Render log lines around the error,
the Sentry link, and what you already tried. Never paste the database URL or any other secret.

## Never

- Delete rows from `calc.metric_latest`, `calc.metric_history`, `calc.metric_snapshot`, `calc.metric_audit` or
  `raw.ingest_runs`. Re-run the job, or `--snapshot`, instead; upserts make clean-up unnecessary.
- Type a figure into any `calc` table by hand, or edit an engine CSV before storing it. Every number comes from
  running the engine.
- Turn off row level security or add policies to get a connection working (see `ingest.md`).
- Change the Render plan, or add a service, to fix memory or time. Ask the owner.
