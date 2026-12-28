# Architecture

The full design, with diagrams, lives in the owner's design doc "Fund returns project: architecture and agents".
This file is the short version that agents read.

## The rule

Code computes every number. Agents build, check and explain. No AI in `pipeline/` or `engine/`.

## Runtime (nightly, Render cron, Python)

0. **Catch up**: AMFI's history report for the last 7 days, ending yesterday, adds NAVs that earlier nights missed.
1. **Ingest**: AMFI daily file (history in 90-day windows on first run); raw file landed with checksum; upsert on
   `(scheme_code, nav_date)`.
2. **Validate**: `METRICS.md` §8 thresholds; suspicious rows to quarantine.
3. **Compute**: every metric for every changed scheme, tagged with `metrics_version` and `run_id`.
4. **Reconcile**: our 1/3/5/10-year returns vs AMFI's published figures; one row per scheme and period.

Storage: Supabase Postgres, schemas `raw`, `ref`, `ts`, `calc`, `recon`, `expert`.
Outputs: FastAPI + small Next.js site (fund pages, reconciliation, expert workbench), morning report, Sentry.

## Agents

| Agent | Role | Runs in |
| --- | --- | --- |
| lead | Plans, assigns, merges green ordinary changes | Claude Code main session |
| data-agent | Pipeline, schema, quarantine review | Claude Code; scheduled task |
| quant-agent | Engine, reconciliation job | Claude Code |
| app-agent | API, site | Claude Code |
| ops-agent | CI/CD, Render, Sentry, incidents | Claude Code; scheduled task |
| qa-agent | Independent tests | Claude Code; GitHub Actions |
| reviewer | Code review | GitHub Actions |
| fund-expert | Rulebook, independent calculator, sign-off, audit | Claude Code; GitHub Actions; scheduled task |
| reporter | Morning report, weekly summary | Scheduled task |

## Human gates

The owner approves: rulebook (`METRICS.md`) changes, merges touching `engine/`, production migrations, and anything
that deletes data or adds cost. Everything else runs on its own.

## Build order

1. Finalise decisions. 2. Agents and rules (this commit). 3. Data foundation. 4. Expert calculator and workbench
(before the engine, on purpose). 5. Engine and reconciliation. 6. App and automation. 7. Ready to show.
