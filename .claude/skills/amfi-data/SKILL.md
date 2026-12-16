---
name: amfi-data
description: How AMFI publishes Indian mutual fund NAV data, its file quirks and limits, and how to ingest it safely. Use when writing or debugging ingestion, backfill or the scheme master.
---

# AMFI data

## Sources

- **Daily NAV file:** AMFI's "NAV Download" page, complete NAV report in text format (the classic `NAVAll.txt`).
  Published in the evening after AMCs report; late and corrected NAVs can appear later the same night or next day.
- **NAV history:** AMFI's "NAV History" report. **At most 90 days per request**, so a backfill loops in 90-day
  windows. AMFI notes this limit on its download page.
- **Fund performance:** AMFI's published scheme returns, used for reconciliation (`METRICS.md` §7).

AMFI has changed its download format before (it notes that the old format was discontinued). Treat the format as
something to verify, not assume.

## Parsing rules

1. **Detect, don't assume, the layout.** Find the header line by its column names (scheme code, ISINs, scheme name,
   NAV, date). Detect the delimiter from that line (`;` or `|`). If no known header is found, fail loudly: do not
   guess columns.
2. Non-data lines exist: section headings (for example open-ended scheme categories), AMC names and blank lines.
   Keep the latest section heading and AMC name as context for the rows beneath them.
3. NAV values can be `N.A.`, blank or `-`. Those rows are not data; count them, don't load them.
4. Dates look like `16-Dec-2026`. Parse with an explicit format, never with locale guessing.
5. Keep NAVs as text, then `Decimal`. Never float.
6. Scheme names have stray spaces and change over time. The **scheme code** is the key; names are attributes.

## Ingestion rules

- Land the raw file first (`raw/<source>/<date>/<file>` plus a SHA-256), then parse. Every later step can be
  replayed from the raw file.
- Upsert on `(scheme_code, nav_date)`. If a NAV changes on re-ingest, record the old and new value in the audit table
  (AMFI corrections are real and should be visible).
- Backfill: start from the earliest date the history report serves, walk forward in 90-day windows, sleep between
  requests, and record each window in `raw.ingest_runs` so a stopped backfill resumes where it left off.

## Network note

The Claude workspace used for development cannot reach amfiindia.com unless the owner allows that domain. Tests use
fixed fixture files in AMFI's format; real downloads run on Render.
