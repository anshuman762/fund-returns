# METRICS.md: the formula rulebook

**Version:** 1.0.0 · **Owner:** fund-expert agent · **Status:** approved by owner on 2026-12-17

This file is the single source of truth for every number the project computes. The engine (`engine/`) and the
expert's independent calculator (`expert/`) are both written from this file alone. When they disagree, one of them
does not follow this file, and that is a bug.

Versioning: MAJOR when an existing number would change, MINOR when a metric is added, PATCH for wording only.
Every computed metric row stores the version that produced it.

Rows marked **[decision]** are conventions the fund expert proposed. The owner approved them in version 1.0.0, and
they remain subject to testing by the AMFI reconciliation.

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

### 0.5 Precision and rounding

- Inputs: NAVs exactly as published (AMFI text, parsed as decimal).
- Engine: float64. Expert: `decimal`, 28 significant digits.
- Engine vs expert tolerance: relative difference ≤ 1e-7.
- Display: percentages rounded to 2 decimals, **half-up**. Rounding happens only at display.

---

## 1. Absolute return (periods under one year)

Used for 1 week, 1 month, 3 months and 6 months.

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
- Period: 1, 3, 5 and 10 years ending on `as_of`; the first instalment is on the first scheduled day on or after
  `as_of − N years`.
- Excluded in v1: stamp duty, exit load, tax, and the gap between order date and allotment date. **[decision]**

**Steps**

1. For each instalment `i` on date `dᵢ` at NAV `nᵢ`: units `uᵢ = amount / nᵢ` (full precision, no unit rounding in
   v1 **[decision]**).
2. Final value `V = (Σ uᵢ) × NAV(as_of)`.
3. Cash flows: `−amount` on each `dᵢ`, `+V` on `as_of`.
4. XIRR is the rate `r` that solves

```
Σ CFₖ / (1 + r) ^ ((dₖ − d₀) / 365) = 0
```

   with a 365-day year, the same convention as Excel's `XIRR()`, so the expert's workbook can check it.
5. Solver: bracketed (bisection or Brent) on r ∈ (−0.99, 10). Converged when the bracket width < 1e-10.
6. Also report: total invested, final value, absolute gain.

**Worked example.** Instalments of ₹10,000 on 2024-01-01 (NAV 10.00), 2024-02-01 (NAV 11.00) and 2024-03-01
(NAV 9.50). Units = 1,000 + 909.0909… + 1,052.6316… = 2,961.7225. On 2024-04-01 the NAV is 10.50, so value =
₹31,098.09. XIRR ≈ **24.07%**.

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
  that same date for the comparison.
- Tolerance: **0.01 percentage points**, because AMFI shows two decimals.
- Each difference above tolerance is classified by the fund expert as one of: `date_convention`, `data_difference`
  (a NAV differs), `scheme_mapping`, `engine_bug`, `unexplained`. Only `unexplained` and `engine_bug` count as
  failures.
- The first reconciliation sets the real baseline. Target for v1: at least 95% of comparable schemes within
  tolerance, every other scheme classified.

---

## 8. Validation thresholds (used by the pipeline, owned here)

A NAV row is quarantined, not loaded, when:

- the NAV is zero, negative or not a number
- the date is in the future or before the scheme's launch
- the day-on-day change exceeds the category limit: 20% for equity, hybrid and index funds; 5% for debt funds;
  1% for overnight, liquid and money-market funds **[decision]**
- the scheme code is not in the scheme master

The whole night's load is held for review when the number of schemes reported falls more than 10% below the
previous trading day. **[decision]**

---

## Sources

- SEBI circular SEBI/HO/IMD/DF2/CIR/P/2018/137: scheme returns as CAGR for 1, 3, 5, 10 years and since inception,
  against a TRI benchmark.
- SEBI circular SEBI/HO/IMD/DF3/CIR/P/2018/04 (4 January 2018): worked CAGR example using 1 year = 365 days.
- SEBI circular of 15 March 2017 and Clause C(4) of the 22 August 2011 circular: no past performance for schemes
  under one year old.
- AMFI NAV download and fund performance pages: amfiindia.com.

## Change log

| Version | Date | Change | Approved by |
| --- | --- | --- | --- |
| 1.0.0 | 2026-12-17 | First rulebook, all [decision] conventions approved | anshuman762 (owner) |
