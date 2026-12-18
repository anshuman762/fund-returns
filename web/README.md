# web/: the public site (static, for GitHub Pages)

Plain HTML, CSS and JS, no build step and no framework. Pages: `index.html` (home, "Interactive proof" plus search) and
`fund.html?code=<scheme_code>`. The browser reads `calc.site_export(key, payload jsonb)` from Supabase over the public
REST API (anon key, SELECT only). Nothing is computed here: `assets/lib.js` only formats stored decimal strings
(string and BigInt arithmetic, no floats).

## Run locally (sample data)

    cd web && python3 -m http.server 8765      # then open http://127.0.0.1:8765/

On localhost, while `config.js` still has placeholders (or with `?source=sample`), the site reads
`fixtures/site_export.json` and shows a SAMPLE DATA banner. On any other host the fixture is never read. The Pages
deploy should not publish `web/fixtures/`.
Rebuild the fixture: `python3 -I web/fixtures/build_fixtures.py <mock-data dir> > web/fixtures/site_export.json`.

## config.js

`SUPABASE_URL` and `SUPABASE_ANON_KEY` (publishable) are public values. Never put a service-role key, DATABASE_URL or
password here. The `calc` schema must be exposed to the API and `calc.site_export` needs a SELECT-only policy for `anon`.

## Payload shape

The site reads what `pipeline/export_site.py` writes ("v": 1; see that file's docstring for the full shape). `assets/lib.js`
(`adapt`) maps those rows to the shapes the pages use, and does no arithmetic. The local sample fixture
(`fixtures/site_export.json`, "schema": 1) is already in the page shapes and passes through unchanged.

- `status`: `metrics_version`, `totals {..., metrics_as_of}`, `runs {job: [newest first]}`, `quarantine_items {reason: {open, resolved}}`.
  The page uses the newest successful `daily` run for the "last night" panel and quarantine counts for "held for review".
- `index`: `columns`, `amcs`, `categories [[name, class]]`, `rows` (code, name, amc index, category index, plan, option, nav, as_of, headlines).
- `fund:<code>`: `identity`, `nav {date, value}`, `as_of`, `metrics {name: {value, reason, total_invested?, final_value?, gain?}}`,
  `working {point metric: {start_requested, start_date, start_nav, end_date, end_nav, days, ratio}}`,
  `sip {"1"|"3"|"5": {count, amount_each, units_total, instalments [[scheduled, nav_date, nav, units]]} | null}`,
  `nav_line [[month-end date, nav]]`, `previous_month_end`.
Values are fractions (0.125 = 12.50%) as decimal strings.

Not in the stored payload, so not shown: the independent expert check per metric, the calendar around the start date,
the tolerance and step-back rule values, the AMFI comparison result, a computed-at date, held-row examples, a featured list.
