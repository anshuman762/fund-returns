# Runbook: nightly catch-up

Job: `python -m pipeline.catch_up`, the first command of the Render cron `fund-returns-daily-ingest` (23:00 IST). It
downloads AMFI's NAV history report for the last 7 days, ending yesterday, and adds the NAVs we do not have. Each
download writes one row to `raw.ingest_runs` with `job = 'catch_up'`.

## Why it exists

AMFI's daily file holds only the latest NAV of each scheme. If a night is held, or a fund publishes after 23:00, the
next night's file has moved on and that date is never offered again. On 2026-12-21 and 2026-12-22 both loads were
held. A week later, of the 3,653 funds on the site, 2 had a NAV for the 21st and 468 for the 22nd.

## What it will and will not do

- New NAVs go through the same row checks as every other load (`METRICS.md` 8.1 to 8.3). A row that fails is held.
- It never changes a stored NAV, and never offers a held NAV again. Both are listed in `notes`.
- It never loads today's NAVs: today belongs to the daily file and its hold rule (8.4).
- After missed nights it goes back to where the last successful run stopped, up to 90 days. The very first run starts
  where the history backfill stopped.

## When the cron fails because of this job

| What you see | Meaning | What to do |
| --- | --- | --- |
| `status = 'failed'`, network error, timeout, HTTP 5xx | AMFI's history server is slow or down. It is not the server of the daily file, so the daily load can still work | Nothing for one night: the next run covers it. After three nights, check the site in a browser |
| `status = 'failed'`, error `SystemExit: 143` | Stopped by the 20-minute limit | The same |
| `status = 'running'` with no `finished_at` | Killed, for example out of memory | The same. It does not count as read |
| "has no NAV dated inside it" | AMFI answered with another report | Open `source_url` in a browser to see what AMFI sends |
| "no known header" | AMFI may have changed its format | `format-change.md` |
| `status = 'success'`, `notes` says INCOMPLETE | A date is leaving the 7 days with less than 90% of its funds. This is said once per date | See below |
| Log says dates "are out of reach" | An outage of more than 90 days | Run the backfill for those dates (`backfill.md`) |

## A date is INCOMPLETE

```sql
SELECT run_id, status, window_start, window_end, rows_loaded, rows_quarantined, notes, error
FROM raw.ingest_runs
WHERE job = 'catch_up'
ORDER BY run_id DESC
LIMIT 3;
```

`notes` has one line per weekday, such as `2026-12-21 Mon: stored 7690 of 7712 in AMFI's report`. Liquid,
money-market and overnight funds are left out. "Usual" is the median of the report or of the 30 days before it,
whichever is larger.

**Limit:** a date with less than 10% of the usual funds is taken for a market holiday, as in `METRICS.md` 8.4, and
raises no alarm. The notes still show its count. A shortage that lasts longer than about two weeks becomes the usual
level, and the alarm stops (`pipeline/QUESTIONS.md`, Q10).

- **Stored is close to the report, and the report is small**: AMFI has not published the rest. Look at the date on
  AMFI's site a few days later. If it is complete by then, open an issue for **data-agent** to load it. The backfill
  workflow skips dates that an earlier backfill already covered.
- **Stored is far below the report**: our row checks held many NAVs. See `quarantine.md`.

## NAVs listed as "in the report but not stored"

These were held by the row checks. One kind never clears by itself: a fund whose price really moved during a gap. Its
missing NAVs agree with the days after the gap but not with the day before, and the rulebook holds them
(`pipeline/QUESTIONS.md`, Q8). They stay in the notes for as long as the date is in the window. They do **not** show
up in the "needs a person" query of `quarantine.md`, so look here for them.
