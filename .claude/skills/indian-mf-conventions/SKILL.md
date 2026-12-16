---
name: indian-mf-conventions
description: Indian mutual fund market conventions and SEBI/AMFI disclosure rules relevant to calculating and presenting fund returns. Owned by the fund-expert agent. Use when deciding or checking how an Indian fund number should be calculated or shown.
---

# Indian mutual fund conventions

Owned by the fund expert. Every rule here either cites its source or is marked **[decision]** or **[verify]**.
Never present a [verify] item as settled.

## Structure of a fund

- A **scheme** has **plans** (direct, sold without a distributor commission and with a lower expense ratio; and
  regular) and **options** (growth, where gains stay in the NAV; IDCW, which pays out income and capital).
- Each plan-option pair has its own **AMFI scheme code** and its own NAV series. Direct and regular NAVs differ
  because their expenses differ. Never mix them.
- SEBI groups schemes into **categories** (large cap, mid cap, liquid, and so on). Category decides the validation
  thresholds in `METRICS.md` §8 and the peer group for comparisons.

## Disclosure rules that shape our numbers

- Returns for periods of one year or more are shown as **CAGR** for 1, 3, 5 and 10 years and since inception,
  against a **Total Return Index** benchmark. Source: SEBI circular SEBI/HO/IMD/DF2/CIR/P/2018/137.
- SEBI's worked CAGR example uses **1 year = 365 days**. Source: SEBI circular SEBI/HO/IMD/DF3/CIR/P/2018/04
  (4 January 2018).
- Schemes **under one year old do not show past performance**. Source: SEBI circular of 15 March 2017, reiterating
  Clause C(4) of the 22 August 2011 circular.
- Returns under one year are commonly shown as **absolute** (not annualised); some AMCs show simple annualised
  returns for liquid and money-market funds. Our choice is in `METRICS.md` §1. **[decision]**

## Events that break naive calculations

- **Scheme mergers:** the merged-away scheme stops; investors move to the surviving scheme. Don't stitch NAV series
  together in v1; end the old series and flag it.
- **Segregated portfolios ("side pockets"):** after a credit event, a scheme can split off a stressed holding into a
  separate portfolio with its own NAV. The main NAV drops on that day. Flag the day; don't treat it as a market fall
  in validation without checking. **[verify]** how AMFI reports these in the daily file.
- **IDCW payouts:** the IDCW option's NAV falls by the payout. Growth is the headline basis.
- **Stamp duty** on mutual fund purchases (applied from July 2020) slightly reduces units bought. Excluded in v1 SIP
  calculations. **[verify]** the rate and effective date before including it.

## Boundaries

- This project reports facts and maths. It does not recommend funds or give advice.
- If a rule matters and you can't find a source, write the question for the owner instead of choosing silently.
