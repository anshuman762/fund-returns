# fund-returns: rules every agent follows

This repo downloads every Indian mutual fund's NAV from AMFI each night, computes returns, SIP results and risk,
proves them against AMFI's published figures and an independent expert calculation, and shows them on a small site.

The full design is in `docs/ARCHITECTURE.md`. The formula rulebook is `METRICS.md`. Read both before changing anything.

## The one rule

**Code computes every number. Agents build, check and explain.**

- No AI model is ever called from `pipeline/` or `engine/`. Nightly numbers are produced by deterministic Python only.
- An agent never types a number into the database, a report or a fixture that it did not get from running code.
- If you are an AI agent and you find yourself estimating a figure, stop and run the code instead.

## Who owns what

Each agent may edit only its own folders. A hook (`.claude/hooks/path_guard.py`) enforces this for file edits,
and CODEOWNERS plus branch protection enforce it on GitHub.

| Path | Owner agent |
| --- | --- |
| `METRICS.md`, `expert/`, `tests/reference/` | fund-expert |
| `engine/` | quant-agent |
| `pipeline/`, `db/` | data-agent |
| `api/`, `web/` | app-agent |
| `.github/`, `infra/`, `docs/runbooks/`, `scripts/` | ops-agent |
| `tests/unit/`, `tests/property/`, `tests/integration/` | qa-agent |
| `CLAUDE.md`, `README.md`, `docs/` (except runbooks), `.claude/` | lead |

If a task needs a change in a folder you don't own, open a GitHub issue for the owner. Do not work around the guard
with shell commands; CI will reject the pull request anyway.

## Hard boundaries

- `expert/` must never import from `engine/`. The two are independent on purpose.
- `engine/` and `pipeline/` must never import an AI library (`anthropic`, `openai`, `langchain`, ...).
- Builders never edit tests or reference fixtures to make a failing check pass. Report the failure instead.
- Every database change is a new numbered file in `db/` (`db/NNN_short_name.sql`). Never edit an applied file.
- Production database changes run only through the `migrate` workflow, which needs the owner's approval.
- Never delete data, add a paid plan or change billing. Prepare it, then stop and ask.
- Secrets live in Render and GitHub settings. Never write a secret into a file, a commit, an issue or a chat.

## Numbers and precision

- NAVs are stored exactly as AMFI publishes them (`NUMERIC`), never as floats in the database.
- `engine/` may use float64 for speed. `expert/` uses Python `decimal` with 28 significant digits.
- Engine and expert must agree to a relative difference of 1e-7. Larger is a bug.
- Round only for display: percentages to 2 decimals, half-up.
- Every computed metric row stores the `METRICS.md` version and the pipeline run id that produced it.

## How work moves

1. Work starts from a GitHub issue. The lead assigns it to one owner agent.
2. The owner works on a branch and opens a pull request that links the issue.
3. CI, the QA agent, the reviewer and (for `engine/` or `METRICS.md`) the fund expert must all pass.
4. Ordinary changes merge automatically when green. Formula changes and database migrations wait for the owner.
5. Render deploys `main`.

## Style

- Python 3.12, `ruff` for lint and format, type hints on public functions, `pytest` for tests.
- Small pull requests: one issue, one concern.
- Write for a reader who did not see this conversation: plain words in commits, issues and reports.
- Dates are ISO `YYYY-MM-DD`. Times in reports are IST.
