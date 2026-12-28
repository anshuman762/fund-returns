# Questions for the fund expert (METRICS.md section 8)

Q1 to Q7 are settled. **Q8 to Q10 are open** (at the end).

Q1 to Q7 were open against version 1.0.0. Version 1.1.0 (approved by the owner on 2026-12-17) settles every one.
The pipeline (`pipeline/validate.py`, `pipeline/load.py`) implements the 1.1.0 text, including the boundary fix:
a move to NAV / ref ≤ 0.5 or ≥ 2 always fails (§8.3.2), and only 0.5 < Q / S < 2 strictly is confirmed (§8.3.5).
New questions go below this list with the next free number.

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

## Q8. A real price move inside a gap: OPEN

A debt scheme (5% limit) is stored at 100.00 on the 18th, 92.20 on the 23rd and 92.30 on the 24th. The history report
then brings 92.00 for the 21st and 92.10 for the 22nd. Both agree with the 23rd (N) and fail against the 18th (S), so
§8.3.3 rule 2 holds them, every time and for good: confirmation by the next NAV (§8.3.5) is not used when N exists.

- Should a late row that passes against N, where N is itself outside the limit of S, load as confirmed?
- The held rows join the scheme's open `day_change_exceeds_limit` item. A later, unrelated move can close that item as
  `confirmed_by_next_nav` although these rows were never loaded. Which resolution should they get?

Until this is settled, `pipeline.catch_up` names these rows in its run notes.

## Q9. AMFI's two files disagree on a stored NAV: OPEN

`pipeline.catch_up` never changes a stored NAV. It lists the difference in its run notes. When the history report
differs from the NAV that came from the daily file, which one is right, and may it replace the stored one? No case has
been seen: on 2026-12-18 the report for 12 to 17 December matched all 17,027 rows already stored.

## Q10. Short dates in the hold rule's baseline: OPEN

The history report has no whole-load check, so a date that AMFI itself leaves incomplete is stored as it is and counts
towards the baseline `B` of §8.4. With a usual count of 7,700 and a report that stays at 6,000, the daily load is held
until six such dates are among the last ten; after that it passes and the alarm goes quiet. `pipeline.catch_up` raises
its own alarm as each such date leaves its window, but it too compares with the 30 days before, so it also goes quiet
after about two weeks of short dates. Should §8.4 also leave them out of the baseline?
