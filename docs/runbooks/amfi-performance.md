# Runbook: AMFI published returns (`amfi_performance`)

**Not in the nightly job for now.** AMFI's endpoint answers HTTP 403 every night (from Render and from GitHub
Actions), so the step failed the whole cron every night and hid real failures. It is out of the Render command in
`infra/render.yaml` until a legitimate data route exists. Do not work around the 403 (see section 4). To put it back,
add `python -m pipeline.amfi_performance; b=$?; ` after the ingest command and `|| b != 0` in the final `exit` test
in `infra/render.yaml`. The job code, the `amfi-probe` workflow and this runbook stay. Until then the reconciliation
against AMFI's figures gets no new data.

Job: `python -m pipeline.amfi_performance`, when enabled, run by the Render cron `fund-returns-daily-ingest` right after the NAV
ingest (23:00 IST, 17:30 UTC). The two jobs run independently: either one can fail without stopping the other, and
the cron is marked failed if either fails. See `ingest.md` for the NAV ingest.

## What it does

It reads AMFI's Fund Performance data (the JSON API behind https://www.amfiindia.com/otherdata/fund-performance),
walking every open-ended category and sub-category for all AMCs. It keeps every request and response in one JSON
"envelope", lands that in `raw.files` (gzip + SHA-256), then checks each record and upserts it into
`raw.amfi_performance` on `(report_date, scheme_code, plan)`. These figures feed the reconciliation
(`METRICS.md` section 7). Each run writes one row to `raw.ingest_runs` with `job = 'amfi_performance'`.

- Records that fail a check (no scheme code, a value that is not a number, wrong report date, ...) are not loaded.
  They are counted in `rows_skipped` and the first ones are listed in `notes`. A run that loads no valid record fails.
- A figure AMFI changes for a report date already stored replaces it, and the old row is kept in
  `raw.amfi_performance_audit` (`rows_corrected`).
- Exit codes: 0 success, anything else is a failure with a traceback.

**Which date it loads.** Without `--report-date` it asks for the weekday before today (IST). If that has no records
(not published yet, or a market holiday), it steps back one weekday at a time, at most 4 extra weekdays, and says so
in `notes`. So the 23:00 IST run normally loads the previous weekday's figures.

**Schedule.** It stays at 23:00 IST with the NAV ingest. We do not know when AMFI publishes each day's performance
figures. If `notes` often shows "no records for <yesterday> ... trying the weekday before", AMFI publishes later than
we run and the stored figures lag by a day. That is not an error; raise it with the owner if it matters for
reconciliation, rather than adding a second cron (a second paid service).

## 1. Look at the run

Connect to the database as the table owner (the URL is in Render; never paste it anywhere):

```sql
SELECT run_id, status, window_start AS report_date, started_at, finished_at,
       rows_read, rows_loaded, rows_unchanged, rows_corrected, rows_skipped, raw_sha256, error, notes
FROM raw.ingest_runs
WHERE job = 'amfi_performance'
ORDER BY started_at DESC
LIMIT 10;
```

`rows_read = rows_loaded + rows_unchanged + rows_corrected + rows_skipped`. Re-running the same report date gives
`rows_unchanged = rows_read - rows_skipped`.

What was stored for recent report dates:

```sql
SELECT report_date, plan, count(*) AS schemes,
       count(return_1y) AS with_1y, count(return_3y) AS with_3y, count(return_5y) AS with_5y
FROM raw.amfi_performance
WHERE report_date >= current_date - 14
GROUP BY report_date, plan
ORDER BY report_date DESC, plan;
```

A big drop in `schemes` from one report date to the next, with no failure, is worth an issue (below).

Figures AMFI changed after we stored them:

```sql
SELECT report_date, scheme_code, plan, run_id, old_row
FROM raw.amfi_performance_audit
ORDER BY id DESC
LIMIT 20;
```

## 2. Re-run once if it looks transient

Network errors, timeouts, HTTP 5xx or 429 from AMFI, or "no records for any weekday from ..." on a day AMFI's page
also shows nothing are transient. Re-running is safe: rows are upserted, the same envelope is not stored twice, and
unchanged figures stay unchanged.

**Trigger Run** in Render re-runs **both** jobs (NAV ingest and this one). That is safe too, since both are
re-runnable. To run only this job, run it from a checkout of `main` with `DATABASE_URL` set in your shell from
Render (do not write it to a file):

```bash
python -m pipeline.amfi_performance                          # latest weekday with records
python -m pipeline.amfi_performance --report-date 2026-12-16  # one specific report date
```

`--report-date YYYY-MM-DD` asks AMFI for that date only (no stepping back) and fails with "no valid records for <date>" if AMFI has none for it.
Use it to fill a missed date.

## 3. Replay a landed file (`--file`)

Every run that downloaded successfully landed its envelope first, so a parse failure, or a fixed parser after a
data-agent change, can be replayed offline without calling AMFI again:

```bash
psql "$DATABASE_URL" -At -c "
  SELECT encode(bytes_gz, 'base64') FROM raw.files
  WHERE sha256 = (SELECT raw_sha256 FROM raw.ingest_runs WHERE run_id = <run_id>)
    AND bytes_gz IS NOT NULL
  LIMIT 1" | base64 -d | gunzip > /tmp/amfi_performance_<run_id>.json

python -m pipeline.amfi_performance --file /tmp/amfi_performance_<run_id>.json
```

The bytes are stored only the first time a checksum is seen, hence the lookup by `sha256`. A replay writes a new
`raw.ingest_runs` row and upserts like a normal run. With `--report-date` as well, the file must be for that date.
If the run failed before landing anything (`raw_sha256` is empty), there is nothing to replay: the download itself
failed.

## 4. AMFI changed its format or blocked us: do not work around it

These errors are not transient. Re-run once to rule out a bad response, then stop and tell the owner:

- **`no known layout: need a scheme code and a NAV or return field; got fields [...]`**, **`... refusing to
  guess`**, **`mixed layout ...`**, **`fields name only the ... plan`**, or **`... cannot find a numeric id and a
  name ...`**: AMFI's JSON fields changed. The job refuses to guess which column is which, on purpose.
- **`... response is not UTF-8 JSON (...); first bytes b'<!DOCTYPE html ...`** (or `<html`): AMFI returned a web
  page instead of data: a maintenance page, a bot-protection page, or a moved API.
- **`... returned HTTP 403 Forbidden`** (or 401, 404, 410): AMFI refused or removed the endpoint. These are not
  retried.
- **`refusing redirect ...`**: AMFI sent us off `amfiindia.com`; the fetcher only follows `https://*.amfiindia.com`.

Do **not** change headers, user agent, add a proxy, scrape the HTML page, loosen the field matching, or switch to
another site's copy of the data. The endpoints are undocumented (read from the open-source client amfipy), so AMFI
may change or close them at any time, and getting past a block is not our call. The NAV ingest is unaffected, so the
site keeps working; only reconciliation against AMFI's figures stops.

**Finding, 2026-12-18 (issue #18).** The 403 on `fundperformancefilters` (run_id 241) is not specific to Render. The
manual workflow `.github/workflows/amfi-probe.yml` makes one request through `pipeline.fetch`, and from a GitHub
Actions runner AMFI also answered 403 (3681-byte body). The NAV download works from Render, so only this undocumented
API is refused. Run the probe at most once per question; do not loop it, and do not add headers or proxies.

Open an issue for **data-agent** (owner of `pipeline/`) and tell the owner. Include the `raw.ingest_runs` row
(including `error` and `notes`), the Render log lines around the error, whether AMFI's Fund Performance page still
works in a browser, and, if the envelope was landed, the field names from the error. Never paste the database URL.

## 5. When else to open an issue

For **data-agent** when: a re-run fails again with the same error while AMFI's page works in a browser; the error is
a Python traceback in our code (for example `row accounting mismatch`); or `rows_skipped` or the scheme count changes
sharply from recent runs.

## Never

- Delete rows from `raw.amfi_performance`, `raw.amfi_performance_audit`, `raw.files` or `raw.ingest_runs`.
- Type AMFI figures into the table by hand. Re-run the job, or replay a landed file.
- Split this job into its own Render service without asking the owner (it is a second paid cron).
