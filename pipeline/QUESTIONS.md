# Questions for the fund expert (METRICS.md section 8): all settled by METRICS.md 1.1.0

These were open against version 1.0.0. Version 1.1.0 (approved by the owner on 2026-12-17) settles every one of them.
The pipeline (`pipeline/validate.py`, `pipeline/load.py`) implements the 1.1.0 text, including the boundary fix:
a move to NAV / ref ≤ 0.5 or ≥ 2 always fails (§8.3.2), and only 0.5 < Q / S < 2 strictly is confirmed (§8.3.5).
No question is open. New questions go below this list with the next free number.

## Q1. "The scheme code is not in the scheme master": settled by §8.2

It means the row has no usable scheme code (`no_scheme_code`, reviewed by a person). A new positive code is accepted
and added to the scheme master; the first-NAV check (§8.3.4) guards its first value.

## Q2. Day-on-day limit for category `other`: settled by §8.3.1

Fund of funds, solution-oriented (retirement, children's) and unrecognised headings use the 20% limit.

## Q3. "Before the scheme's launch": settled by §8.2

The launch-date check is removed until a launch-date source is loaded. Not applied.

## Q4. Non-numeric NAVs: settled by §8.1

Not loaded, counted in `rows_skipped`, recorded in `raw.quarantine` already resolved as `skipped_non_numeric`, never
sent for review. Zero and negative NAVs stay `nav_not_positive`, reviewed by a person (§8.2).

## Q5. Hold rule on weekends and holidays: settled by §8.4

Only schemes outside the overnight, liquid and money-market class are counted; the baseline is the median over the 10
most recent business dates stored in the last 30 days (not applied, with the reason recorded, when there are fewer
than 5); the file date is the latest date with at least 10% of the baseline; the load is held when there is no such
date or its count is below 90% of the baseline. Thin dates after the file date are recorded in
`raw.ingest_runs.notes`.

## Q6. Previous NAV far in the past, and suspicious first NAVs: settled by §8.3.2 and §8.3.4

Gaps over 7 days scale the limit by √(gap / 7), capped at 50% (§8.3.2). A scheme's first NAV below 1.0000 is
quarantined as `first_nav_implausible` and never released automatically (§8.3.4). Cascades after one quarantined row
are settled by §8.3.5 (the next NAV confirms or rejects it).

## Q7. Late rows and later neighbours: settled by §8.3.3

A late or corrected row is checked against both stored neighbours (S and N). Stored rows are never re-checked or
removed because a late row arrives.
