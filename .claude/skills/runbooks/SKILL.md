---
name: runbooks
description: What to do when a nightly job or service fails. Use when a job fails, Sentry alerts, or the morning report shows a problem.
---

# Runbooks

Each job has a detailed runbook in `docs/runbooks/`. This is the index and the shared first steps.

## First steps for any failure

1. Find the run in `raw.ingest_runs`: which job, which date, what error.
2. Check whether AMFI's site is up and today's file is published. Most failures are "not published yet".
3. Re-running is safe: every job is idempotent. Re-run once.
4. If it fails again the same way, it's not transient. Open an issue for the owning agent with the evidence.

## Index

| Symptom | Likely cause | Runbook |
| --- | --- | --- |
| Ingest fails with a network error | AMFI slow or down | `docs/runbooks/ingest.md` |
| Ingest loads far fewer schemes than yesterday | Partial file published | `docs/runbooks/ingest.md` |
| Parser error "no known header" | AMFI changed its format | `docs/runbooks/format-change.md` |
| Many rows quarantined at once | Market event, or segregated portfolios | `docs/runbooks/quarantine.md` |
| Compute job slow or out of memory | Data growth | `docs/runbooks/compute.md` |
| Reconciliation pass rate drops | AMFI changed its figures, or an engine change | `docs/runbooks/reconciliation.md` |
| Expert audit fails | Engine and expert disagree | `docs/runbooks/expert-audit.md` |
| Sentry "missed check-in" | Cron didn't start | `docs/runbooks/cron.md` |

## Never during an incident

- Delete data, disable a check, or edit a migration that has already run.
- Change a formula to make numbers "look right".
