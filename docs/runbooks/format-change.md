# Runbook: AMFI changed its file format

## What the alert means

The ingest job failed with a parser error such as **"no known header"**, or it loaded zero rows from a file
that is clearly not empty. AMFI has changed the layout of its NAV file: new or renamed columns, a different
separator, a different date format, or extra header lines.

The parser refuses files it does not recognise on purpose, so no wrong numbers reach the database.
Nothing is lost: AMFI keeps publishing, and the missed dates can be loaded once the parser is fixed.

## 1. Confirm it is a format change, not a bad download

1. Read the run:

   ```sql
   SELECT run_id, job, status, started_at, source_url, raw_sha256, error
   FROM raw.ingest_runs
   WHERE status = 'failed'
   ORDER BY started_at DESC
   LIMIT 5;
   ```

   Check what was downloaded. The file is landed before parsing, so a failed run still has a checksum and size:

   ```sql
   SELECT run_id, sha256, byte_count, bytes_gz IS NOT NULL AS bytes_kept
   FROM raw.files
   WHERE run_id = <run_id>;
   ```

   A very small `byte_count`, or the same `sha256` as an earlier successful run, points to a bad download or a
   stale file rather than a new format. For daily runs the gzipped bytes are kept in `raw.files.bytes_gz`
   (only the first time a given checksum is seen).
2. Re-run the job once from Render (**Trigger Run**). An HTML error page or a cut-off download can look like a
   format change. Re-running is safe because the job upserts.
3. If it fails the same way, download today's AMFI file by hand and compare the first few lines with an
   older raw file that loaded fine. If the header or layout differs, it is a format change.

## 2. Open an issue for data-agent

This is a code fix in `pipeline/`, owned by **data-agent**. Ops does not patch the parser.

Include:

- the `raw.ingest_runs` row and the exact error text;
- the first 20 lines of the new file and of an older file that worked (NAV data is public, so this is fine);
- the first NAV date that failed.

Label it urgent: until it is fixed, no new NAVs load and the site shows stale numbers.

## 3. After the fix is merged and deployed

1. Trigger the daily ingest once and check that the newest `job = 'daily'` row in `raw.ingest_runs` has
   `status = 'success'` and a `rows_read` close to recent successful runs, with no jump in `rows_quarantined`
   or `rows_skipped`.
2. Load the dates that were missed with the backfill command (see the comment in `infra/render.yaml`), with
   `--start` set to the first failed date and `--end` set to yesterday.
3. Check the morning report and reconciliation the next day.

## Never

- Edit downloaded files by hand to make them parse.
- Turn off the header check to get data in.
