# METRICS.md: the formula rulebook

**Version:** 1.3.0 · **Owner:** fund-expert agent · **Status:** approved by owner on 2026-12-17

### Changes in 1.3.0

MINOR: changes which values are produced. Some SIP results that 1.2.1 produced as a number are now `null` with a
reason; no value that is still produced changes, and no point-to-point return (§1, §2) changes. All five points are
**[decision]**, owner-approved 2026-12-17.

- **SIP cash flows on one date (§4 "Null results"):** when every cash flow (each instalment and the final value) is
  dated on the same day, the XIRR is undefined; the result is `null` with the new reason
  `xirr_undefined_single_date`, checked before solving. In exact arithmetic such a SIP's final value always equals the
  amount invested (every instalment buys at the final NAV). Under 1.2.1 the expert calculator gave −0.99 (the
  solver's lower bracket end, with no reason) when the 28-digit result came out exactly equal, as in G12, and
  `xirr_no_root_in_bracket` when the last digit differed (for example a final NAV of 3.0000).
- **Late SIP instalments (§4 "Day"):** reverses the 1.2.1 "no staleness limit". A SIP is `null` with the new reason
  `stale_instalment` when any instalment buys more than 7 calendar days after its scheduled day. Exactly 7 days still
  counts.
- **Totals beside a `null` XIRR (§4):** when only the rate is undefined, total invested, final value and gain are
  still reported.
- **Reason codes (§0.7):** every reason a metric can be `null` for is listed with a one-line meaning.
- **Inactive schemes (§0.6):** a scheme whose last NAV is more than 7 days before the run date is marked `inactive`,
  computed as of its last NAV, and left out of category and peer lists. Rule text only; storage follows separately.

Golden set: cases G12 (cash flows on one date), G13 (an instalment exactly 7 days late, still a number) and G14 (an
instalment 8 days late, `stale_instalment`) are new. No existing golden value changes.

### Changes in 1.2.1

PATCH: wording only. Seven points the text of 1.2.0 left open are written down, each as the reading the expert
calculator (`expert/calc.py`) already followed, so no computed number and no worked example changes. All seven are
**[decision]**, owner-approved 2026-12-17.

- **1 week (§0.4):** 7 calendar days, then the lookup rule (§0.3).
- **No NAV on the as-of date (§0.2, §7):** the end NAV uses the lookup rule; the period start is still offset from
  the as-of date.
- **Zero expert value (§0.5):** passes only an engine value of exactly 0.
- **SIP (§4):** no staleness limit on "the next NAV date"; a scheduled day equal to `as_of` is an instalment; a
  scheme younger than the SIP period gives `null` with `insufficient_history`; each instalment's cash flow is dated
  on the NAV date it buys at.

### Changes in 1.2.0

Only §8.3 changes. No formula, worked example or engine-vs-expert tolerance in §0 to §7 changes. MINOR, not PATCH,
because it changes which rows are stored (see "Versioning" below).

- **Later reference within 7 days (§8.3.3):** a stored NAV dated after a row is a reference (`N`) only when it is at
  most 7 calendar days after the row. On 2026-12-17 a daily file was loaded before the history backfill, and 1.1.0
  compared 2006 rows with the stored NAV of 2026-12-16, so almost every history row of 559 schemes failed.
- **Older than everything stored (§8.3.3):** a row with no stored NAV before it and none within 7 days after it is
  checked as a first NAV (§8.3.4), even though later NAVs are stored. Stored NAVs are still never re-checked.
- **Re-check (§8.3.7):** rows held under 1.1.0 because of such a distant reference are decided again once under
  1.2.0; rows that pass load and are resolved `recheck_passed`.

### Changes in 1.1.0

Only §8 (ingest validation) changes. No formula, worked example or engine-vs-expert tolerance in §0 to §7 changes.

- **Hold rule (§8.4):** count only schemes that publish on business days (not liquid, money-market or overnight),
  compare with the median of the last 10 business days, and ignore dates where almost no such scheme reports. This
  stops weekends and market holidays from holding the load.
- **Gap scaling (§8.3.2):** if the previous NAV is more than 7 days old, the day-on-day limit grows with the gap
  (square-root rule), capped at 50%, so a scheme that resumes after a gap is not wrongly blocked.
- **No more cascades (§8.3.5):** a quarantined NAV becomes a second reference. If the next NAV agrees with it, both
  load automatically; if the next NAV returns to the old level, the odd value is rejected automatically. Only
  halvings, doublings and ambiguous cases wait for a person.
- **One open item per scheme and reason (§8.3.6):** later rows join the open item, so the review queue and GitHub
  issues stop growing daily for one problem.
- **First NAV (§8.3.4):** a scheme's first NAV below ₹1 is held for review (catches placeholders such as 0.0001).
- **Late rows (§8.3.3):** a backfilled or corrected NAV is checked against both stored neighbours; stored rows are
  never re-checked or removed because a late row arrived.
- **Category `other` (§8.3.1):** fund of funds, solution-oriented and unrecognised headings use the 20% limit.
- **Launch-date check (§8.2):** removed until we have a launch-date source.
- **"Not in the scheme master" (§8.2):** means the row has no usable scheme code. New codes are accepted.
- **Non-numeric NAVs (§8.1):** skipped, recorded as resolved `skipped_non_numeric`, never sent for review.

This file is the single source of truth for every number the project computes. The engine (`engine/`) and the
expert's independent calculator (`expert/`) are both written from this file alone. When they disagree, one of them
does not follow this file, and that is a bug.

Versioning: MAJOR when an existing number would change, MINOR when a metric is added, PATCH for wording only.
Every computed metric row stores the version that produced it. A change to §8 that changes no formula is MINOR
**[decision]** (it changes which rows are stored, not how any metric is computed). A change that only turns some
values into `null` with a reason, and changes no value that is still produced, is MINOR **[decision]**
owner-approved 2026-12-17 (1.3.0).

Rows marked **[decision]** are conventions the fund expert proposed. The owner approved those in §0 to §7 in version
1.0.0, and they remain subject to testing by the AMFI reconciliation. The owner approved the §8 rules new in 1.1.0
and in 1.2.0 on 2026-12-17, the §0, §4 and §7 points new in 1.2.1 on 2026-12-17, and the §0.6, §0.7 and §4 points new
in 1.3.0 on 2026-12-17.

---

## 0. Basis and shared rules

### 0.1 What a "fund" is here

- The unit of calculation is one **AMFI scheme code**: one scheme, one plan (direct or regular), one option
  (growth, IDCW, ...). Names change; codes don't.
- Returns are computed on the **NAV series as published**. No adjustment for IDCW payouts in v1.
- IDCW options are computed but **flagged** `idcw_unadjusted = true`, because their NAV drops on payout and the
  return understates what an investor earned. Growth options are the headline basis. **[decision]**

### 0.2 The as-of date

- `as_of` = the latest date with a validated NAV for that scheme.
- All trailing periods end on `as_of`.
- **A date with no NAV.** When a calculation is run for a date that has no NAV for the scheme (for example AMFI's
  stated date in a reconciliation, §7), that date is still `as_of`: the end NAV is found with the lookup rule
  (§0.3), and the period start is still offset from `as_of` itself (§0.4), not from the end NAV date found.
  **[decision]** owner-approved 2026-12-17.

### 0.3 Finding the NAV for a date (the lookup rule)

When a calculation needs the NAV on date `d`:

1. If a NAV exists on `d`, use it.
2. Otherwise use the **last NAV on or before `d`** (weekends, holidays, missing days). **[decision]**
3. If that NAV is more than **7 calendar days** before `d`, the result is `null` with reason `stale_start`.
   **[decision]**
4. If there is no NAV on or before `d` (the fund did not exist yet), the result is `null` with reason
   `insufficient_history`.

### 0.4 Calendar offsets

Periods are calendar offsets, not row counts: `start = as_of − N months` or `as_of − N years`, using the same day of
month, clipped to month end (31 March − 1 month = 28 or 29 February).

**1 week** is 7 calendar days: `start = as_of − 7 days`, then the lookup rule (§0.3). **[decision]**
owner-approved 2026-12-17.

### 0.5 Precision and rounding

- Inputs: NAVs exactly as published (AMFI text, parsed as decimal).
- Engine: float64. Expert: `decimal`, 28 significant digits.
- Engine vs expert tolerance: relative difference ≤ 1e-7, that is `|engine − expert| / |expert| ≤ 1e-7`.
- **An expert value of exactly 0** (for example a flat NAV series): the relative difference is undefined, so it
  passes only an engine value of exactly 0. **[decision]** owner-approved 2026-12-17.
- Display: percentages rounded to 2 decimals, **half-up**. Rounding happens only at display.

### 0.6 Inactive schemes

A scheme that stops publishing NAVs (merged away, wound up, or a long gap) is not dropped. **[decision]**
owner-approved 2026-12-17.

- **As of its last NAV.** Its metrics are computed as of its last validated NAV, as for every scheme (§0.2), and that
  `as_of` date is shown beside them.
- **Inactive.** On a run whose date (the IST date of the pipeline run) is more than **7 calendar days** after the
  scheme's last NAV, the scheme is marked `inactive`. Exactly 7 days is still active. The 7 days are the same as in
  §0.3 and §4.
- **Left out of comparisons.** Inactive schemes are left out of category lists and peer comparisons, because their
  returns end on an older date than their peers'.
- **No nightly rewrite.** A scheme's metrics are not recomputed or rewritten while its NAVs (and this rulebook's
  version) are unchanged; the rows already stored stay as they are. How the `inactive` mark is stored is decided with
  the storage change, not here.

### 0.7 Reason codes for a `null` result

A metric that cannot be computed is stored as `null` with exactly one reason. **[decision]** owner-approved
2026-12-17.

| Reason | Section | Meaning |
| --- | --- | --- |
| `insufficient_history` | §0.3 rule 4, §2, §4 | The scheme has no NAV on or before the period start (it is younger than the period). |
| `stale_start` | §0.3 rule 3 | The last NAV on or before the date asked for is more than 7 calendar days earlier. |
| `no_nav_on_or_after` | §4 | A SIP instalment has no NAV from its scheduled day up to `as_of`, so it cannot be bought. |
| `xirr_undefined_single_date` | §4 | Every SIP cash flow is on one date, so the NPV is the same at every rate and no XIRR exists. |
| `stale_instalment` | §4 | A SIP instalment buys more than 7 calendar days after its scheduled day. |
| `xirr_no_root_in_bracket` | §4 step 5 | The SIP's NPV has the same sign at both ends of the solver's range (−0.99, 10). |
| `sparse_series` | §5 | The volatility window has fewer than 80% of its expected trading days. |

The codes of §8 (`nav_not_positive`, `day_change_exceeds_limit`, ...) are ingest quarantine reasons, not metric
reasons, and are listed in §8.

---

## 1. Absolute return (periods under one year)

Used for 1 week (7 calendar days, §0.4), 1 month, 3 months and 6 months.

```
absolute_return = NAV(end) / NAV(start) − 1
```

- Not annualised. **[decision]** (common industry practice; some AMCs show simple annualised returns for liquid and
  money-market funds. See §1.1.)

**Worked example.** NAV(start) = 100.0000, NAV(end) = 104.2500 → 104.25 / 100 − 1 = **0.0425 → 4.25%**.

### 1.1 Simple annualised (liquid and money-market funds only)

Shown as an extra column for SEBI categories Overnight, Liquid and Money Market, periods under one year:

```
simple_annualised = absolute_return × 365 / days
```

where `days` = calendar days between the two NAV dates actually used. **[decision]**

---

## 2. CAGR (periods of one year or more)

Used for 1, 3, 5 and 10 years and since inception.

```
CAGR = (NAV(end) / NAV(start)) ^ (365 / days) − 1
```

- `days` = calendar days between the two **NAV dates actually used** (after the lookup rule in §0.3), not the
  nominal period.
- Year length is **365 days**, matching SEBI's worked CAGR example in its January 2018 circular.
- **Since inception:** start = the scheme's first NAV in our data. Shown only if the scheme is at least one year old.
- **Funds under one year old:** no CAGR of any period is shown, following SEBI's rule that schemes under a year
  old do not show past performance.

**Worked example.** NAV 100.0000 on 2021-12-15, NAV 150.0000 on 2024-12-16. days = 1,097.
(150 / 100) ^ (365 / 1097) − 1 = 0.144432… → **14.44%**.

---

## 3. Rolling returns

For a window `W` of 1, 3 or 5 years:

1. For every NAV date `t` in the scheme's history where `t − W` is on or after the first NAV date:
   - `start = t − W` (calendar offset, §0.4)
   - rolling CAGR(t) = CAGR from NAV(start) to NAV(t), using the lookup rule (§0.3) for the start.
2. Step is **daily**: one value per NAV date. **[decision]**
3. Report over the scheme's full history:
   - count of windows
   - mean, median, minimum, maximum
   - share of windows below 0%
   - share of windows above 10% **[decision: threshold]**
   - the date of the minimum and of the maximum

Windows whose start is `null` (stale or insufficient history) are skipped and counted separately.

---

## 4. SIP return (XIRR)

Simulates a fixed monthly investment.

**Inputs (v1 defaults)**

- Amount: ₹10,000 per instalment.
- Day: the **1st of each month**. If there is no NAV that day, the instalment buys at the **next** NAV date
  (the investor's money is invested on the next business day). **[decision]**
  - **The 7-day limit.** If any instalment buys more than **7 calendar days** after its scheduled day, the SIP
    result is `null` with reason `stale_instalment`. An instalment exactly 7 days late still counts. **[decision]**
    owner-approved 2026-12-17. This reverses the 1.2.1 rule of no limit: a fund that stops publishing for weeks
    would otherwise show a SIP return built on instalments bought long after their date. The 7 days are the same as
    the look-back limit of §0.3.
- Period: 1, 3, 5 and 10 years ending on `as_of`; the first instalment is on the first scheduled day on or after
  `as_of − N years`.
  - Both ends are inclusive: a scheduled day equal to `as_of` is an instalment. So a 1-year SIP has 13 instalments
    when `as_of` is the 1st of a month and 12 otherwise. **[decision]** owner-approved 2026-12-17.
  - **Scheme younger than the period:** if the scheme has no NAV on or before `as_of − N years`, the result is
    `null` with reason `insufficient_history`, as for CAGR (§2). No shorter SIP is substituted. **[decision]**
    owner-approved 2026-12-17.
- Excluded in v1: stamp duty, exit load, tax, and the gap between order date and allotment date. **[decision]**

**Steps**

1. For each instalment `i` on date `dᵢ` at NAV `nᵢ`: units `uᵢ = amount / nᵢ` (full precision, no unit rounding in
   v1 **[decision]**).
2. Final value `V = (Σ uᵢ) × NAV(as_of)`.
3. Cash flows: `−amount` on each `dᵢ`, `+V` on `as_of`. `dᵢ` is the **NAV date the instalment buys at** (the day
   the money is invested), not its scheduled day; the two differ when the scheduled day has no NAV. Two scheduled
   days that buy at the same NAV date stay two separate cash flows. **[decision]** owner-approved 2026-12-17.
4. XIRR is the rate `r` that solves

```
Σ CFₖ / (1 + r) ^ ((dₖ − d₀) / 365) = 0
```

   with a 365-day year, the same convention as Excel's `XIRR()`, so the expert's workbook can check it. When every
   cash flow is on one date, every exponent is 0, the sum does not depend on `r`, and no XIRR exists (see "Null
   results" below).
5. Solver: bracketed (bisection or Brent) on r ∈ (−0.99, 10). Converged when the bracket width < 1e-10.
6. Also report: total invested, final value, absolute gain.

**Null results.** Checked in this order; the first that applies gives the reason (§0.7). Rules 1 to 5 are checked
before the solver runs.
**[decision]** owner-approved 2026-12-17 (rules 4 and 5 are new in 1.3.0; rule 4 comes before rule 5 because the
owner's answer for a fund with no NAVs for a whole year, where both apply, was "nothing, with reason 'undefined'").

1. The scheme is younger than the period: `insufficient_history`.
2. NAV(`as_of`) fails the lookup rule (§0.3): `stale_start`.
3. An instalment has no NAV from its scheduled day up to `as_of`: `no_nav_on_or_after`.
4. Every cash flow, the final value included, is dated on the same day: `xirr_undefined_single_date`.
5. An instalment buys more than 7 calendar days after its scheduled day: `stale_instalment`.
6. The solver finds no sign change in (−0.99, 10): `xirr_no_root_in_bracket`.

Rule 2 also covers a stale NAV on `as_of` for a SIP; a separate reason name for it is a possible later rename, not
part of 1.3.0.

**Totals when the XIRR is `null`.** A `null` XIRR does not hide amounts that can still be computed: when every
instalment has a NAV and NAV(`as_of`) passes the lookup rule, total invested, final value and absolute gain (step 6)
are reported, because they are real amounts and only the rate is undefined. **[decision]** owner-approved 2026-12-17.

- Totals reported, XIRR `null`: `xirr_undefined_single_date`, `stale_instalment`, `xirr_no_root_in_bracket`.
- Nothing reported, because the line-up of instalments or the final NAV is incomplete: `insufficient_history`,
  `stale_start`, `no_nav_on_or_after`.

Storing these totals comes with the metric-row table, in a later change.

**Worked example.** Instalments of ₹10,000 on 2024-01-01 (NAV 10.00), 2024-02-01 (NAV 11.00) and 2024-03-01
(NAV 9.50). Units = 1,000 + 909.0909… + 1,052.6316… = 2,961.7225. On 2024-04-01 the NAV is 10.50, so value =
₹31,098.09. XIRR ≈ **24.07%**.

**Worked examples of the null rules** (golden cases G12 to G14, computed by `expert/calc.py`, checked by an
independent scan of the NAV dates and by Excel formulas in the expert's workbench):

- *Cash flows on one date (G12).* A scheme has NAVs only on 2023-06-09 (10.0000) and 2024-06-14 (11.0000). The 1-year
  SIP as of 2024-06-14 has 12 instalments, 2023-07-01 to 2024-06-01; each buys on 2024-06-14, the date of the final
  value. Result `null`, `xirr_undefined_single_date` (rule 4 comes before rule 5, although the instalments are up to
  349 days late). Under 1.2.1 this SIP gave −0.99, because the final value equals the amount invested and the NPV is
  exactly 0 at every rate.
- *Exactly 7 days late (G13).* A weekday NAV series with no NAVs from 2024-04-01 to 2024-04-07: the April instalment
  buys on 2024-04-08, 7 days late, and counts. 1-year SIP as of 2024-12-16: XIRR **12.45%**.
- *8 days late (G14).* The same series with the gap extended to 2024-04-08: the April instalment buys on 2024-04-09,
  8 days late. Result `null`, `stale_instalment`. Without the limit the cash flows would give 11.21%.

---

## 5. Volatility

```
daily return rₜ = NAV(t) / NAV(previous NAV date) − 1
volatility = sample standard deviation of rₜ (ddof = 1) × √252
```

- Windows: 1 and 3 years ending on `as_of`.
- A gap (holiday, missing day) produces one return across the gap. Nothing is interpolated. **[decision]**
- Annualisation factor √252. **[decision]**
- Requires at least 80% of the window's expected trading days; otherwise `null` with reason `sparse_series`.
  **[decision]**

---

## 6. Maximum drawdown

For the window (3 years, 5 years, since inception):

```
running_peak(t) = max NAV(s) for s ≤ t within the window
drawdown(t)     = 1 − NAV(t) / running_peak(t)
max_drawdown    = max over t of drawdown(t)
```

Report: max drawdown, peak date, trough date, and recovery date (first date after the trough with NAV ≥ the peak
NAV), or `null` if not yet recovered.

**Worked example.** NAVs 100, 120, 90, 110, 125. Peak 120, trough 90 → 1 − 90 / 120 = **25.00%**; recovered on
the date NAV reached 125.

---

## 7. Reconciliation with AMFI

- Source: AMFI's published fund performance data (returns by scheme and period).
- Compared: 1-, 3-, 5- and 10-year returns, plan by plan, on AMFI's stated as-of date. Our figure is recomputed on
  that same date for the comparison. If that date has no NAV for the scheme, the end NAV uses the lookup rule (§0.3)
  and the start is still offset from AMFI's date (§0.2). **[decision]** owner-approved 2026-12-17.
- Tolerance: **0.01 percentage points**, because AMFI shows two decimals.
- Each difference above tolerance is classified by the fund expert as one of: `date_convention`, `data_difference`
  (a NAV differs), `scheme_mapping`, `engine_bug`, `unexplained`. Only `unexplained` and `engine_bug` count as
  failures.
- The first reconciliation sets the real baseline. Target for v1: at least 95% of comparable schemes within
  tolerance, every other scheme classified.

---

## 8. Ingest validation (used by the pipeline, owned here)

These rules apply to every NAV row the pipeline reads (daily file and history backfill) before it reaches `ts.nav`.
Terms: a **stored** NAV is in `ts.nav`; an **item** is a quarantine record awaiting resolution (it may hold several
rows, §8.3.6); the **gap** between two NAV dates is the number of calendar days between them; "today" is the IST date.
Within one run, rows are decided per scheme in date order, and each decision counts before the next row is checked.

### 8.1 Rows skipped without review

- A NAV that is not a number (seen: `N.A.`, `-`, `#DIV/0!`, `#N/A`, `B.C.`, `1000(Div0.1817645)`) is not loaded,
  is counted as skipped, and is recorded in quarantine already resolved as `skipped_non_numeric`. It never enters the
  review queue or opens an issue. **[decision]** Reason: these are AMFI placeholders (mostly 2006 to 2008 history
  and stale rows repeated nightly); a missing NAV is unknown, and there is nothing a reviewer can fix.

### 8.2 Rows quarantined on their own content

| Check | Reason code | Review |
| --- | --- | --- |
| NAV is zero or negative | `nav_not_positive` | person |
| NAV date is after today | `future_date` | person |
| Scheme code is not a positive integer | `no_scheme_code` | person |

- **"Not in the scheme master"** means the row has no usable scheme code (the third row above). A new positive
  code is accepted and added to the scheme master. **[decision]** Reason: AMFI's NAV file is itself the
  authoritative list of live codes, and the first-NAV check (§8.3.4) guards a new code's first value.
- **The launch-date check is removed.** **[decision]** Reason: we have no launch-date source (our own first NAV date
  cannot be used to reject our own data); §8.3.4 catches the failure we have actually seen (placeholder values). It
  can return in a later version once a launch-date source is loaded. **[verify]** whether AMFI publishes scheme
  launch dates in a downloadable file.
- The pipeline's storage guards (unparseable date, NAV beyond `NUMERIC(20,8)`, conflicting duplicates of one scheme
  and date in a file, malformed lines) stay as they are, reviewed by a person.

### 8.3 Day-on-day check

#### 8.3.1 Category limits

| Category class | Limit |
| --- | --- |
| Equity, hybrid, index (includes ETFs) | 20% |
| Debt | 5% |
| Overnight, liquid, money market | 1% |
| Other: fund of funds, solution-oriented (retirement, children's), any unrecognised heading | 20% |

The first three rows are unchanged from 1.0.0 **[decision]**. The `other` limit is **[decision]**. Reason: these
schemes hold equity, overseas or mixed assets, so a tighter limit would quarantine genuine moves, while 20% still
catches decimal and unit errors (×10, ÷10).

#### 8.3.2 Gap scaling

For a comparison between a row and a reference NAV `ref` whose dates are `g` calendar days apart:

```
limit_eff = limit                              if g ≤ 7
limit_eff = min(limit × √(g / 7), 0.50)        if g > 7
fails     = |NAV / ref − 1| > limit_eff   or   NAV / ref ≤ 0.5   or   NAV / ref ≥ 2
```

**[decision]** Reason: price moves grow roughly with the square root of time; 7 days matches the stale limit in §0.3,
so ordinary weekends and holidays keep the plain limit; the 50% cap stops a long gap from loosening the check too
far; and the last two conditions make a halving or doubling (or anything beyond) always fail, whatever the limit.

**Worked example** (computed with `decimal`, 28 digits):

| Class | Limit | g | limit_eff |
| --- | --- | --- | --- |
| Debt | 5% | 3 | 5.00% |
| Debt | 5% | 28 | 10.00% |
| Equity | 20% | 8 | 21.38% |
| Equity | 20% | 63 | 50.00% (cap) |
| Liquid | 1% | 365 | 7.22% |

A debt scheme resuming after 120 days at 54.5000 against a last NAV of 50.0000 moves +9.00% against a limit of
20.70%, so it loads.

Boundaries, equity after a 63-day gap (limit_eff 50.00%), last NAV 40.0000:

| NAV | NAV / ref | Change | Result |
| --- | --- | --- | --- |
| 20.0000 | 0.5 | −50.00% | fails (exact halving) |
| 60.0000 | 1.5 | +50.00% | passes (not above the 50% cap, not a doubling) |
| 80.0000 | 2 | +100.00% | fails (exact doubling) |

#### 8.3.3 Reference NAVs and late rows

For a row of scheme `s` dated `d`:

- `S` = the latest stored NAV of `s` dated before `d`.
- `N` = the earliest stored NAV of `s` dated after `d`, **only if it is dated at most 7 calendar days after `d`**.
  A stored NAV further after `d` is not a reference. `N` exists only for late rows, AMFI corrections, and the last
  rows of a backfill that reaches dates already stored.
- `Q` = the latest row of `s`'s open `day_change_exceeds_limit` item, if that row is dated after `S` and before `d`.

A stored NAV dated after `d` is used only as `N`; every other reference is dated before `d`.

Rules:

1. No `S`, no `N` and no `Q`: treat the row as the scheme's first NAV and apply §8.3.4. This includes a row dated
   before every stored NAV of `s` when the earliest of them is more than 7 days after `d` (history loaded after newer
   data).
2. `N` exists (a late row, or AMFI's corrected value for a date already stored): the row loads if it passes against
   `S` (when `S` exists) and against `N`; otherwise it is quarantined as `day_change_exceeds_limit`. `Q` is not used.
3. Otherwise, with no `Q`: the row loads if it passes against `S`; otherwise it is quarantined as
   `day_change_exceeds_limit` and opens (or joins) the scheme's item.
4. Otherwise, with `Q`: apply §8.3.5.

Stored rows are never re-checked or removed because a late row arrives. **[decision]** Reason: what is stored must
not depend on the order files were loaded in; a stored NAV changes only through an AMFI correction or a person's
resolution.

**The 7-day bound on `N` (new in 1.2.0).** **[decision]** Reason: §8.3 compares neighbouring NAVs. When history is
loaded after newer data, the earliest stored NAV after a history row can be years later, and no limit can tell an
error from years of genuine growth; the §8.3.2 cap of 50% made almost every such row fail. The 7 days are the same
as in §0.3 and §8.3.2. The backfill loads in date order, so each history row is still checked against the row before
it (`S`), and its last rows before the stored data are checked against `N`. Trade-offs: a late row in a hole longer
than 7 days is checked against `S` only; and the pair at the join is checked once, from the late row's side, which
is not exactly symmetric (a stored NAV 25.00% above the row before it fails a 20% limit in date order, while the
same pair seen from the late row is −20.00% and passes).

**Worked example** (computed with `decimal`, 28 digits): on 2026-12-17 only the 2026-12-16 NAV 6525.7655 of a debt
scheme was stored when its history row for 2006-04-01, 15.7196, arrived. Under 1.1.0 the row was −99.76% against
`N` over 7,564 days, failed the 50% cap and was quarantined. Under 1.2.0 that stored NAV is not `N`, there is no `S`
and no `Q`, so the row is a first NAV (§8.3.4): 15.7196 is not below 1.0000, and it loads.

#### 8.3.4 First NAV

A scheme's first NAV (rule 1 above) is quarantined as `first_nav_implausible` when it is below 1.0000, and loaded
otherwise. Such an item is never released automatically. **[decision]** Reason: a first NAV below ₹1 is far below
any usual launch price, so it is either a placeholder (the 0.0001 row for scheme 146837 seen in the daily file) or
a rare case such as a segregated portfolio; both need a person. While the item is open, the scheme's next row is
again treated as a first NAV.

#### 8.3.5 Open items: confirming or rejecting a jump

When `s` has an open day-change item whose latest row is `Q`, a new row `r` is checked against both `S` and `Q`
(each with its own gap, §8.3.2):

| r against S | r against Q | Result |
| --- | --- | --- |
| passes | fails | Load `r`. Resolve the item `rejected_reverted`: `Q` was a one-off and its rows are never loaded. |
| fails | passes | If 0.5 < Q / S < 2 (strictly): load `Q` and `r`, resolve the item `confirmed_by_next_nav` (any earlier rows in the item stay unloaded). Otherwise `r` joins the item, which stays open for a person, marked `extreme_move`. |
| passes | passes | Load `r`. The item stays open for a person (ambiguous). `Q` stops being a reference because `r` is now stored after it. |
| fails | fails | `r` joins the item and becomes its latest row (the new `Q`). |

**[decision]** Reason: two consecutive NAVs at a new level are strong evidence of a genuine move (a debt repricing, a
segregated portfolio, a resumption), and a value the next NAV contradicts is a one-off error. A scheme stays frozen
only after a halving or doubling, which is almost always a unit or decimal error or a corporate action (face-value
change, merger) that a person must look at. AMFI can still correct any date later through rule 2 of §8.3.3.

**Worked examples** (computed with `decimal`, 28 digits):

- *Debt level shift (limit 5%).* `S` = 100.0000; the next NAV 92.0000 (−8.00%) is quarantined. The next NAV
  92.1000 is −7.90% against `S` (fails) and +0.11% against `Q` (passes); Q / S = 0.92. Both 92.0000 and 92.1000
  load, and the item is resolved `confirmed_by_next_nav`.
- *Liquid spike (limit 1%).* `S` = 1000.0000; the next NAV 1100.0000 (+10.00%) is quarantined. The next NAV
  1000.2000 is +0.02% against `S` (passes) and −9.07% against `Q` (fails). 1000.2000 loads, and the item is resolved
  `rejected_reverted`.
- *Unit error (limit 20%).* `S` = 25.5000; the next NAV 255.0000 is quarantined. The next NAV 256.1000 is +0.43%
  against `Q` (passes) and +904.31% against `S` (fails), but Q / S = 10, so it joins the item and waits for a person.
- *Exact doubling (limit 20%).* `S` = 25.0000; the next NAV 50.0000 (+100.00%) is quarantined. The next NAV 50.1000
  is +0.20% against `Q` (passes) and +100.40% against `S` (fails), but Q / S = 2 exactly, which is not strictly below
  2, so it joins the item and waits for a person (`extreme_move`).

#### 8.3.6 One open item per scheme and reason

For rows with a usable scheme code there is at most one open item per (scheme code, reason). A later quarantined row
with the same scheme code and reason is recorded and linked to that item; it does not open a new one. The review
queue, the workbench and GitHub issues count items, not rows. Rows without a usable code stay deduplicated per
distinct line, as in 1.0.0. **[decision]** Reason: one problem should produce one thing to review.

Items that need a person: `nav_not_positive`, `future_date`, `no_scheme_code`, `first_nav_implausible`, the storage
guards in §8.2, and day-change items marked `extreme_move` or left open as ambiguous (§8.3.5). Every other outcome
in §8.3 resolves automatically and is recorded with its resolution code.

#### 8.3.7 Re-check of rows held by a distant `N` under 1.1.0 (one-off)

Under 1.1.0, `N` had no 7-day bound. A `day_change_exceeds_limit` row whose recorded check used an `N` more than 7
days after the row, and which is still open or was closed automatically (not by a person), is decided again once
under 1.2.0:

1. Per scheme, these rows are decided in date order by §8.3.3 to §8.3.5 against the NAVs stored at the time of the
   re-check, as if they arrived then. Each decision counts before the next row: a row that loads becomes `S`; a row
   that fails becomes the item's latest row (`Q`). A row not yet re-decided is never `Q`.
2. A row that loads is resolved `recheck_passed` (automatic).
3. A row that fails again as `day_change_exceeds_limit` stays open in the scheme's item, and from then on follows
   the normal rules (§8.3.5, §8.3.6). A row that is now a first NAV below 1.0000 is recorded as
   `first_nav_implausible` (§8.3.4), and its day-change record is closed `recheck_requeued` (automatic).
4. Rows that loaded under 1.1.0 are stored rows and are not re-checked (§8.3.3). An item is closed `recheck_passed`
   only when all its rows loaded; an item that still has an open row stays open.

**[decision]** Reason: the rows were held by a rule since corrected, not by their own values; deciding them again in
date order gives the result the backfill would have given under 1.2.0, and keeps the confirm-or-reject logic of
§8.3.5 for any genuine jump among them.

#### 8.3.8 Open question: history and daily rows in one item

Under §8.3.6 a scheme's quarantined history rows (for example 2006) and its quarantined daily rows (for example
2026) join the same open item, and a §8.3.5 resolution caused by a daily row closes every open row in that item,
history rows included. Should history and daily rows be kept in separate items? The owner chose on 2026-12-17 to
decide this after the history backfill; until then the 1.1.0 behaviour above stays unchanged.

### 8.4 Whole-load hold rule (daily file only)

Definitions:

- **Business-day count** `c(d)` = the number of distinct scheme codes outside the overnight, liquid and money-market
  class that have a numeric NAV dated `d`. For the file, it is counted from the file's rows before the row checks
  (a quarantined row still counts as reported). For stored data, it is counted from `ts.nav`.
- **Window** = stored dates from today − 30 to today − 1.
- **Business date** in the window = a date with `c(d)` ≥ 10% of the largest `c(d)` in the window.
- **Baseline** `B` = the median of `c(d)` over the 10 most recent business dates in the window (all of them if there
  are fewer). If there are fewer than 5, the hold rule is not applied, and the run records why.
- **File date** `D` = the latest date on or before today in the file with `c(d)` ≥ 10% of `B`. The file's other dates
  ("thin dates": weekends and holidays where almost only liquid and overnight funds publish, and old rows of dormant
  schemes) are not used by the hold rule; their rows go through the row checks as usual. The run records each thin
  date that is later than `D`, with its count.

The load is **held** when no file date `D` exists, or when `c(D)` in the file is below 90% of `B`. What happens to a
held load is unchanged from 1.0.0. **[decision]** Reason: counting only schemes that publish on business days makes
weekends and holidays like-for-like; a 10-day median means one odd day does not set the bar; and 10% separates a
business day (thousands of schemes) from a date where almost only liquid and overnight funds report.

**Market holidays and weekends.** On the night of a weekday market holiday or a weekend day, the file's newest date
is thin (only liquid and overnight funds), so `D` is the previous business date, which is already stored and has a
full count; the load is not held, and the liquid and overnight rows for the holiday load after the row checks. A
holiday or weekend date never becomes a business date in the window, so it never lowers the baseline.

**Worked example** (computed): the last 10 business-date counts are 7,790; 7,802; 7,795; 7,810; 7,801; 7,798; 7,805;
7,812; 7,807; 7,800, so `B` = 7,801.5. Dates with fewer than 780.15 such schemes are thin (a Saturday with only
liquid funds has close to 0). The hold threshold is 7,021.35: a file date with 7,795 schemes loads; one with 6,900 is
held.

### 8.5 Recorded trade-offs (owner-approved on 2026-12-17)

1. **Partial upload.** If the nightly download catches AMFI's file mid-update and fewer than 10% of schemes carry
   the new date, that date counts as thin: those rows load and the load is not held. The other schemes' NAVs for
   that date come from the history backfill. A thin weekday date does not hold the load. **[decision]**
2. **IDCW payouts.** An IDCW option's NAV falls by its payout, and a large payout on a debt IDCW option can exceed
   the 5% limit. No separate IDCW rule: under §8.3.5 the next NAV confirms the drop, so the scheme does not freeze and
   that day's NAV loads one night late. **[decision]**

---

## Sources

- SEBI circular SEBI/HO/IMD/DF2/CIR/P/2018/137: scheme returns as CAGR for 1, 3, 5, 10 years and since inception,
  against a TRI benchmark.
- SEBI circular SEBI/HO/IMD/DF3/CIR/P/2018/04 (4 January 2018): worked CAGR example using 1 year = 365 days.
- SEBI circular of 15 March 2017 and Clause C(4) of the 22 August 2011 circular: no past performance for schemes
  under one year old.
- AMFI NAV download and fund performance pages: amfiindia.com.
- §8 has no external source: its rules are **[decision]** conventions based on the AMFI file formats seen on
  2026-12-17 (`pipeline/samples/FORMAT_NOTES.md`) and the data agent's questions (`pipeline/QUESTIONS.md`). The AMFI
  scheme details page (amfiindia.com/otherdata/scheme-details) was checked on 2026-12-17 for a downloadable launch
  date and none was found. **[verify]**

## Change log

| Version | Date | Change | Approved by |
| --- | --- | --- | --- |
| 1.0.0 | 2026-12-17 | First rulebook, all [decision] conventions approved | anshuman762 (owner) |
| 1.1.0 | 2026-12-17 | §8 ingest validation rewritten: hold rule baseline, gap scaling, cascade fix, one item per scheme and reason, first-NAV check, late rows, `other` limit, launch-date check removed, Q1 and Q4 settled, §8.5 trade-offs recorded. No formula changes.<br>Boundary fix (PR #3 review): a move to NAV / ref ≤ 0.5 or ≥ 2 always fails (§8.3.2), and only 0.5 < Q / S < 2 strictly can be confirmed (§8.3.5), as the approved text "a halving or doubling is always caught" intended. | anshuman762 (owner) |
| 1.2.0 | 2026-12-17 | §8.3.3: a stored NAV after a row is a reference (`N`) only within 7 calendar days; a row older than everything stored, with no stored NAV within 7 days after it, is checked as a first NAV. §8.3.7: one-off re-check of rows held under 1.1.0 by a distant `N` (`recheck_passed`, `recheck_requeued`). Cause: production incident of 2026-12-17 (history backfill compared with a 2026-12-16 NAV). No formula changes. Open question recorded in §8.3.8 (history and daily rows in one item). | anshuman762 (owner) |
| 1.3.0 | 2026-12-17 | MINOR: changes which values are produced. §4: a SIP whose cash flows are all on one date is `null` with `xirr_undefined_single_date` (checked before solving; no more −0.99); a SIP with any instalment more than 7 calendar days late is `null` with `stale_instalment` (reverses the 1.2.1 "no limit"); the order of the SIP null checks is written down; total invested, final value and gain are still reported when only the XIRR is `null` (`xirr_undefined_single_date`, `stale_instalment`, `xirr_no_root_in_bracket`). §0.7: reason codes listed. §0.6: inactive schemes (last NAV more than 7 days before the run date) computed as of their last NAV, marked `inactive`, left out of category and peer lists, not rewritten nightly (rule text only). New golden cases G12 to G14; no existing golden value changes. | anshuman762 (owner) |
| 1.2.1 | 2026-12-17 | PATCH, wording only. Seven open readings written down as [decision]: 1 week = 7 calendar days (§0.4); no NAV on the as-of date uses the lookup rule for the end, start offset from the as-of date (§0.2, §7); an expert value of exactly 0 passes only an engine 0 (§0.5); SIP: no staleness limit on the next NAV date, a scheduled day equal to `as_of` is an instalment, a scheme younger than the period gives `insufficient_history`, cash flows dated on the NAV date bought (§4). No computed number or worked example changes (checked against `expert/calc.py` golden values). | anshuman762 (owner) |
