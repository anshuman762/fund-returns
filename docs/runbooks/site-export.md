# Runbook: site export (`export`)

Job: `python -m pipeline.export_site`, the 4th command of the nightly cron `fund-returns-daily-ingest`.
It writes the finished results the public site reads into one table, `calc.site_export` (db/006). The job name in
`raw.ingest_runs` is `export`. It is safe to re-run at any time: rows whose content did not change are not rewritten.

## 1. Look at the run

Connect as the table owner (the URL is in Render; never paste it anywhere):

```sql
SELECT run_id, status, rows_read, rows_loaded, rows_unchanged, rows_corrected, rows_skipped, error, notes
FROM raw.ingest_runs
WHERE job = 'export'
ORDER BY run_id DESC
LIMIT 5;
```

A normal trading-day night shows `rows_loaded` and `rows_corrected` as the funds whose NAV changed (most funds).
A weekend night shows mostly `rows_unchanged`.

## 2. Find the message

- **"N fund(s) not published"**: the error names the first ten, with the reason. If it says "stored value ... NAVs now
  give ...", a NAV was corrected after the returns were computed. Run `python -m pipeline.nightly_metrics`, then
  `python -m pipeline.export_site`. Any other reason: open an issue for the data-agent with the error text.
- **"the index is N bytes, over the limit"**: there are more active funds than the index layout allows. Open an issue
  for the data-agent (the index needs paging). The fund pages are already written; only the index and status are old.
- **"another site export is running"**: wait, then re-run.
- **"no active ... scheme"**: `nightly_metrics` has not produced rows. Check the `metrics` job first
  (`docs/runbooks/metrics.md`).

## 3. The public site shows old data

Compare when the index and status last changed with the last export run:

```sql
SELECT key, updated_at FROM calc.site_export WHERE key IN ('index', 'status');
```

`updated_at` moves only when a payload changes, so an old time on a quiet day is normal. If the export run itself
failed or did not run, use section 2, or check the cron (Sentry "missed check-in").

## 4. Privacy check

After any change in `db/`, the public roles (`anon`, `authenticated`) may read only `calc.site_export`, and only
SELECT. The migration checks this itself and rolls back if it is wrong. The site uses the project URL and the public
(anon) key only, never the service key.

## Never

- Grant anything else to `anon` or `authenticated`.
- Put the service key in the site or in any file.
- Delete rows from `calc.site_export` by hand.
