# fund-returns

Every Indian mutual fund's returns, computed nightly from AMFI data, and proved two ways: against AMFI's own
published figures, and against an independent expert calculation you can check in Excel.

> Status: **build phase 2 of 7**: agents, rules and guardrails are in place. No data pipeline yet.

## What it does

1. **Collect**: downloads AMFI's daily NAV file (and history, 90 days at a time).
2. **Check**: quarantines impossible or suspicious NAVs instead of loading them.
3. **Store**: keeps every NAV exactly as published, in Postgres.
4. **Calculate**: returns, CAGR, rolling returns, SIP XIRR, volatility and drawdown, per `METRICS.md`.
5. **Prove**: compares every result with AMFI's published returns and with the fund expert's independent calculator.
6. **Show**: a small site with fund charts, the reconciliation results and the expert's workbench.

## How it is built

The nightly numbers come from plain, deterministic Python. AI agents write and check that code, but never compute
the numbers. Nine Claude Code agents each own one part of the repo; see `CLAUDE.md` for who owns what and
`docs/ARCHITECTURE.md` for the design.

| Folder | What it holds | Owner |
| --- | --- | --- |
| `METRICS.md` | The formula rulebook | fund-expert |
| `expert/` | Independent calculator, Excel workbook, audit | fund-expert |
| `engine/` | pandas/NumPy calculation engine | quant-agent |
| `pipeline/`, `db/` | Ingestion, validation, schema | data-agent |
| `api/`, `web/` | API and site | app-agent |
| `.github/`, `infra/`, `scripts/` | CI/CD, hosting, checks | ops-agent |
| `tests/` | Tests (reference fixtures belong to fund-expert) | qa-agent |

## Run the checks locally

```bash
pip install -r requirements-dev.txt
python scripts/check_boundaries.py
ruff check .
pytest -q
```

## Data

NAV data is published by AMFI (Association of Mutual Funds in India). This project shows facts and arithmetic only;
it is not investment advice.
