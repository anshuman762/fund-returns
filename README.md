# fund-returns

Every Indian mutual fund's returns, computed nightly from AMFI data and checked against an independent expert
calculation that you can follow in Excel. See the results at
[anshuman762.github.io/fund-returns](https://anshuman762.github.io/fund-returns/).

The rule that shapes everything here: **code computes every number.** AI agents write, review and explain the code;
no AI model is ever called when the numbers are produced.

## Status

| Part | State |
| --- | --- |
| Nightly NAV ingest from AMFI | **Live.** Render cron at 23:00 IST, about 14,500 rows a night |
| Nightly catch-up of the last 7 days | **New.** Adds NAVs that a held night or a late publisher left out, and raises an alarm if a date stays incomplete |
| History back to 2006 | **Loaded.** Resumable backfill from GitHub Actions, in 30-day windows |
| Data-quality rules (METRICS.md §8) | **Live.** Suspicious NAVs are held for review with an audit trail, never deleted |
| Expert calculator, golden set, Excel workbench | **Done.** Independent Decimal implementation, checked against Excel formulas |
| Returns engine: absolute, CAGR, SIP XIRR | **Live.** Runs every night; agrees with the expert on every golden case |
| Public site | **Live.** Static pages on GitHub Pages, for active Growth plans |
| Comparison with AMFI's published returns | **Blocked.** Built, but AMFI's endpoint refuses the request (HTTP 403) |
| Morning report | Planned |

As of 2026-12-27: 35.9 million NAVs stored for 38,527 schemes, from 2006-04-01, and 3,649 active funds on the site.
These figures come from the nightly status record in the database, not an estimate.

## How it works

```
AMFI NAV files ──► pipeline/ (fetch, parse, validate) ──► Postgres ts.nav (exact NUMERIC)
                         │                                   │
                         └─► raw.quarantine (held for review)│
                                                             ▼
                      engine/ (pandas, NumPy) ──► returns ──► expert/ sign-off (Decimal, 1e-7)
                                                             └─► public site
```

1. **Collect.** Downloads AMFI's daily NAV file, and its history report for the last 7 days. Daily files are kept
   whole; for history reports only the SHA-256 is kept.
2. **Check.** Each row is validated against a versioned rulebook (`METRICS.md` §8): non-numbers are skipped, and
   day-to-day moves beyond a limit that widens with the gap are held. A move is confirmed or reverted by the next NAV.
3. **Store.** NAVs are stored exactly as published (`NUMERIC`, never float) with idempotent upserts, so re-running
   any day changes nothing. Every table has row-level security.
4. **Calculate.** The engine computes point-to-point returns, CAGR and SIP XIRR exactly as `METRICS.md` defines them.
5. **Prove.** The fund expert's independent calculator (Python `decimal`, 28 digits) recomputes a golden set; a
   pull request that changes the engine cannot merge unless both agree to a relative 1e-7. The same cases are
   rebuilt in an Excel workbook with live formulas (`EDATE`, `XIRR`, `POWER`) so a person can check them.

## Things that went wrong, and what changed

- **Writes were too slow from far away.** The backfill ran from GitHub (US) to Supabase (Mumbai), about 300 ms per
  round trip, writing one row at a time. Batching the writes cut one 30-day window from over 50 minutes to about
  26 seconds.
- **A check compared 2006 NAVs with 2026 ones.** With today's NAVs already stored, the rule's "later neighbour"
  reached 20 years ahead and held 46,561 good history rows. The run was stopped, the rule was changed through the
  rulebook (1.2.0: a later NAV counts only within 7 days), and a one-off re-check loaded 53,559 held rows. No data
  was deleted.
- **Two days went missing and nothing noticed.** On 21 and 22 December 2026 AMFI's file was incomplete at 23:00, and
  the hold rule rightly refused it. But the daily file carries only each scheme's latest NAV, so the next night could
  not bring those dates back. The rulebook said the history report would fill such gaps, and nothing ran it. Now a
  catch-up job re-reads the last 7 days every night, and goes further back after an outage. Its first version had
  faults of its own: an independent review showed that it could load a NAV a person had rejected, and that it lost
  dates in a long outage without a word. It now only adds NAVs, and raises an alarm when a date leaves its window
  with less than 90% of the usual funds.

## How it is built

Nine Claude Code agents each own one part of the repo. A hook and CODEOWNERS stop an agent editing another's folders,
and production jobs and database migrations wait for the owner's approval. See `CLAUDE.md` for the rules and
`docs/ARCHITECTURE.md` for the design.

| Folder | What it holds | Owner |
| --- | --- | --- |
| `METRICS.md` | The formula rulebook (versioned; formula changes need owner approval) | fund-expert |
| `expert/` | Independent calculator, golden set, Excel workbench, sign-off | fund-expert |
| `engine/` | pandas/NumPy returns engine | quant-agent |
| `pipeline/`, `db/` | Ingestion, validation, schema and numbered migrations | data-agent |
| `api/`, `web/` | API and site | app-agent |
| `.github/`, `infra/`, `scripts/`, `docs/runbooks/` | CI/CD, hosting, checks, runbooks | ops-agent |
| `tests/` | Unit, property and integration tests (reference fixtures belong to fund-expert) | qa-agent |

Stack: Python 3.12, pandas, NumPy, psycopg 3, PostgreSQL 17 on Supabase (Mumbai), Render cron (Singapore),
GitHub Actions, pytest and Hypothesis.

## Run the checks locally

```bash
pip install -r requirements-dev.txt
python scripts/check_boundaries.py
ruff check .
pytest -q        # database tests need DATABASE_URL pointing at a throwaway Postgres
```

## Data

NAV data is published by AMFI (Association of Mutual Funds in India). This project shows facts and arithmetic only;
it is not investment advice.
