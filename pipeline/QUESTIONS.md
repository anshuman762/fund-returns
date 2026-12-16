# Open questions for the fund expert (METRICS.md section 8, v1.0.0)

The pipeline implements section 8 as written. Where the text left a choice, the interpretation below is what the
code does today (`pipeline/validate.py`). Please confirm or change `METRICS.md`; the pipeline will follow.

## Q1. "The scheme code is not in the scheme master"

The scheme master (`ref.scheme`) is refreshed from the same file before validation, so every row with a valid code
is in the master by the time it is checked. Implemented as: **the row has no usable scheme code** (not a positive
integer), reason `no_scheme_code`. Should new codes instead be held until a separate master source (for example
AMFI's scheme list) confirms them?

## Q2. Day-on-day limit for category `other`

Section 8 gives limits for equity, hybrid, index (20%), debt (5%) and liquid/money market/overnight (1%). Headings
that map to none of these (children's and retirement solution-oriented funds, fund of funds, and anything
unrecognised) get **20% provisionally**. Is 20% right, or should some of these use another limit?

## Q3. "Before the scheme's launch"

We have no launch-date source yet (`ref.scheme.first_nav_date` is derived from our own data, so it cannot be used to
reject data). **This check is not applied.** Which source should define the launch date?

## Q4. Non-numeric NAVs ("N.A.", "-", "#DIV/0!", "#N/A", "B.C.", "1000(Div0.18...)")

Section 8 says "not a number" is quarantined. The 2006-2008 history has thousands of such rows, and the daily file
repeats stale rows nightly. Implemented as: **not loaded, counted in `rows_skipped`, and recorded in
`raw.quarantine` already resolved as `skipped_non_numeric`**, so they are visible but do not enter the daily review
queue or open GitHub issues. Zero and negative NAVs are quarantined for review (`nav_not_positive`). Confirm?

## Q5. Hold rule on weekends and holidays

Rule as implemented: count schemes with a NAV on the file's latest date (ignoring future dates) and hold if that is
more than 10% below the count on the latest earlier date in `ts.nav` (looking back 30 days). Liquid and overnight
funds publish NAVs for non-business days, so a file whose latest date is a Saturday or Sunday would hold every
weekend (a few hundred schemes vs about 8,800), and a Monday file compared with Sunday would never hold. Should
"previous trading day" and "the file's date" ignore dates with only non-business-day NAVs (for example, use the date
with the most NAVs in the file)? We have no weekend sample yet to measure this.

## Q6. Previous NAV far in the past, and suspicious first NAVs

The day-on-day check compares with the latest stored NAV before the row's date however old it is (a scheme
resuming after a long gap can exceed its limit legitimately). A scheme's first NAV has nothing to compare with and is
loaded: the daily file's `146837` row with NAV `0.0001` on 2019-04-22 loaded for that reason when no earlier
history was present. Should there be a gap limit (for example compare only within 7 days) or an absolute sanity
check for first NAVs? Operationally, the backfill should run before the first daily ingest so stale daily rows are
checked against history.

## Q7. Late rows are not re-checked against later neighbours

When a backfill inserts a NAV before dates already stored, the later stored rows are not re-validated against the
new neighbour. Acceptable for v1?
