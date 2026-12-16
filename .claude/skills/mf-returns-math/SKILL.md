---
name: mf-returns-math
description: The maths behind mutual fund returns (absolute, CAGR, rolling, SIP XIRR, volatility, drawdown) and the pitfalls that cause mismatches. Use when implementing, testing or checking any metric. METRICS.md is the authority; this skill explains it.
---

# Mutual fund returns maths

`METRICS.md` is the specification. This skill is the explanation and the list of traps.

## The metrics in one line each

- **Absolute return** = end NAV / start NAV − 1. For periods under a year.
- **CAGR** = (end / start) ^ (365 / days) − 1, where `days` is between the NAV dates actually used.
- **Rolling returns** = a CAGR for every possible start date in history; summarised by mean, median, min, max and
  shares below 0% and above 10%. Shows consistency, not one lucky period.
- **SIP XIRR** = the single yearly rate that makes all monthly instalments and the final value balance, with a
  365-day year (same as Excel `XIRR`).
- **Volatility** = standard deviation of daily returns × √252.
- **Max drawdown** = the largest fall from a running peak, with peak, trough and recovery dates.

## Traps that cause mismatches

1. **Nominal vs actual days.** If the start date is a Sunday and you use Friday's NAV, `days` grows by two. Use the
   dates actually used.
2. **Row offsets instead of calendar offsets.** `shift(252)` is not "one year". Use date offsets.
3. **Month-end clipping.** 31 March minus one month is the end of February.
4. **Float drift.** Summing many float returns or compounding long series drifts. The engine may use float64, but
   compare against the expert's `decimal` result with a relative tolerance, never equality.
5. **XIRR brackets.** Newton's method can diverge on odd cash flows. Use a bracketed solver.
6. **Missing data is not zero.** A missing NAV is unknown; never fill with 0 or forward-fill in storage.
7. **IDCW options.** Their NAV drops on payout; returns understate the investor's gain. Flag, don't silently report.
8. **Leap years.** Don't divide by 365.25 "to be safe"; the rulebook says 365.
9. **Display rounding.** Round half-up at display only. Python's `round()` rounds half to even.

## Testing ideas

- Constant series → every return is 0.
- Scale invariance: multiplying all NAVs by k changes no return.
- Exactly 365 days apart → CAGR equals absolute return.
- A single SIP instalment held exactly 365 days → XIRR equals that period's return.
