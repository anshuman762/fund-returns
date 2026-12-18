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

## Payload shape (schema 1; the contract data-agent should produce)

- `status`: `runDate`, `runTime`, `computedAt`, `metricsVersion`, `amfiComparison` ("pending"), `rules {tolerance, maxStepBackDays}`,
  `run {read, loaded, unchanged, corrected, held}`, `heldExamples [{name, code, what, why}]`, `featured [codes]`.
- `index`: `funds [{code, name, amc, category}]`.
- `fund:<code>`: `code, name, amc, category, plan, nav, navDate, asOf, metricsVersion, computedAt, inactive`,
  `returns [{metric, kind: abs|cagr, label, value (fraction string or null), reason, check {value, relDiff} | null,
  working {asked, startDate, startNav, endDate, endNav, days, ratio, calendar [{date, nav|null, role}]}}]`,
  `sip {"1"|"3"|"5": {n, monthlyAmount, invested, finalValue, gain, units, xirr|null, reason, instalments [{date, nav, units}]}}`,
  `series [[date, nav]]` (downsampled), `growth100 {"1Y"|"3Y"|"5Y"|"Max": [[date, "value"]]}`.
Values are fractions (0.125 = 12.50%) as decimal strings, as stored in `calc.metric_latest`.
