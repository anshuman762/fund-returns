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

- `status`: `metrics_version`, `computed_at` (IST), `rules {tolerance, maxStepBackDays}`, `amfi_comparison {state, note}` (`pending` is shown
  as pending, never as a result), `held_examples [{scheme_code, scheme_name, nav_date, reason, explanation}]` (the "what we held" panel; the
  explanation sentence is shown as stored), `totals {..., metrics_as_of}`, `runs {job: [newest first]}`, `quarantine_items {reason: {open, resolved}}`.
  The page uses the newest successful `daily` run for the "last night" panel; quarantine counts are the fallback when there are no examples.
- `index` (page 1): `page`, `pages`, `columns`, `amcs`, `categories [[name, class]]`, `featured [scheme codes]` (the home page's fund pills; falls
  back to `status.featured`, then the first five funds), `rows` (code, name, amc index, category index, plan, option, nav, as_of, headlines).
  When there are more funds than fit one row, `index:2` .. `index:<pages>` hold `{page, pages, rows}` in the same column order (no `amcs` or
  `categories`). The site fetches them in the background as soon as search is set up (`FR.loadIndexRest`) and the search runs over all pages;
  a key pressed before they arrive gets "still loading the rest of the fund list" and is re-run when they land. `pages` decides how many to
  read; stale higher pages are ignored.
- `fund:<code>`: `identity`, `nav {date, value}`, `as_of`, `metrics {name: {value, reason, check {value, rel_diff}, total_invested?, final_value?, gain?}}`,
  `working {point metric: {start_requested, start_date, start_nav, end_date, end_nav, days, ratio}}`,
  `sip {"1"|"3"|"5": {count, amount_each, units_total, instalments [[scheduled, nav_date, nav, units]]} | null}`,
  `nav_line [[month-end date, nav]]`, `previous_month_end`.
Values are fractions (0.125 = 12.50%) as decimal strings.

The `check` is the expert calculator's value and `rel_diff` (text such as `3.355e-15`). The "Two calculators" step prints both values and
"agrees to N digits", where N is read from the exponent of the `rel_diff` text (`3.355e-15` -> 14, i.e. the exponent minus one, a conservative count; a `rel_diff` of `0` -> "identical"); nothing
is recomputed. `check: {value: null, rel_diff: null}` means both calculators give no value for the same reason (shown as such, not as a
gap). A metric with no `check` key (an older payload) shows "No independent check stored for this figure yet"; that fallback stays for
older payloads and for the local sample fixture.

Still not in the stored payload, so not shown: the calendar around the start date (the "find the start NAV" step shows the sentence only),
a reconciliation result (the page shows `pending` until `amfi_comparison.state` changes; what an `available` result should look like is
not defined yet).
