---
name: reconciliation
description: How to investigate and classify a difference between two calculations of the same number (engine vs expert, or ours vs AMFI's published figure). Use whenever a comparison exceeds tolerance.
---

# Reconciliation

A difference is a finding, never noise. The goal is to explain every difference above tolerance.

## Tolerances

- Engine vs expert, same data: relative difference ≤ 1e-7.
- Ours vs AMFI published: ≤ 0.01 percentage points (AMFI shows two decimals).

## Procedure

1. **Reproduce** the single scheme, period and date. Print both values to full precision.
2. **Line up the inputs.** Start date used, start NAV, end date used, end NAV, day count. Most differences are here.
3. **Check the date convention.** Did one side use the NAV on or before the start date and the other on or after?
   Different as-of dates?
4. **Check the data.** Does our stored NAV for those dates match AMFI's NAV history? Was it corrected later?
5. **Check the mapping.** Is it the same scheme code, plan and option on both sides?
6. **Only then suspect the formula.** Recompute by hand in the expert's workbook.

## Classes

| Class | Meaning | Counts as failure |
| --- | --- | --- |
| `date_convention` | Same data, different date rule | No, but feeds a rulebook question |
| `data_difference` | A NAV differs between sources | No, but goes to the data agent |
| `scheme_mapping` | Different scheme, plan or option compared | No, fix the mapping |
| `engine_bug` | Engine doesn't follow the rulebook | Yes |
| `unexplained` | None of the above, yet | Yes |

## Write-up

One issue per root cause, not per scheme. Include: the class, three example schemes with both values, the input
line-up from step 2, and the proposed fix with its owner.
