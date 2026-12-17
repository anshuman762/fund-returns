# AMFI formats observed on 2026-12-17 (read in a browser from AMFI's portal)

## Daily file
- URL https://www.amfiindia.com/spages/NAVAll.txt redirects to https://portal.amfiindia.com/spages/NAVAll.txt
- Header: Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date
- Semicolon delimited, 8 columns on every data row. Bytes are UTF-8 (a browser shows "Children’s" as mojibake when it guesses Latin-1).
- 17 Dec 2026 file: 18,385 lines, 14,529 data rows, 14,529 unique scheme codes. Only 8,363 rows carry the latest date
  (16-Dec-2026) and 517 the day before; the rest are old NAVs of dormant or matured schemes (dates back to 2018 and
  earlier). Each row's own Date column is the NAV date, not the file date.
- Non-data lines: section headings like "Open Ended Schemes(Equity Scheme - Large Cap Fund)" (104 distinct headings,
  including Close Ended Schemes(...) and Interval Fund Schemes(...)), AMC name lines, and lines holding one space.
- Plan is blank on 5,714 rows and Option blank on 5,717 rows. Option text varies widely: Growth, GROWTH, Growth Option,
  IDCW, IDCW Option, Monthly IDCW, Daily IDCW, IDCW Payout, "Income Distribution cum capital withdrawal", Bonus Option ...
- Category headings use two taxonomies (old "Income/Debt Oriented Schemes - ..." and new "Debt Scheme - ...").
- Seen NAV values of 0 and 0.0001 (old interval and liquid rows). No "N.A." on this day.

## History report
- URL: https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx?frmdt=DD-Mon-YYYY&todt=DD-Mon-YYYY
- Header: Scheme Code;Scheme Name;Plan;Option;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Net Asset Value;Date
  The column ORDER differs from the daily file, so columns must be mapped by header name.
- Section headings have spaces inside the brackets: "Open Ended Schemes ( Income )". AMC name lines can sit directly
  above rows with no blank line between.
- 01-02 Dec 2026: 17,682 data rows for 2 days (about 8,800 schemes a day).
- 03-04 Apr 2006: 3,585 rows, 1,800 scheme codes. Plan and Option blank. 60 rows with non-numeric NAVs:
  "#DIV/0!", "#N/A", "B.C.", "-", and "1000(Div0.1817645)" style values.

## Fund Performance API (NOT observed by us yet; read from amfipy 0.3.0 source on 2026-12-17)
- Page: https://www.amfiindia.com/otherdata/fund-performance. Its table and Excel export are built in the browser.
- All POST, JSON body, base https://www.amfiindia.com/gateway/pollingsebi, sent with Referer set to the page:
  `/api/amfi/fundperformancefilters` body `{}`; `/api/amfi/getsubcategory` body `{"category": <id>}`;
  `/api/amfi/fundperformance` body `{"maturityType": 1, "category": <id>, "subCategory": <id>, "mfid": 0,
  "reportDate": "DD-Mon-YYYY"}`. Responses are wrapped as `{"data": ...}`; values are strings.
- amfipy's notes: maturityType 1 = Open Ended, 2 = Close Ended; category 1 Equity, 2 Debt, 3 Hybrid, 4 Solution
  Oriented, 5 Other; mfid 0 = all AMCs; reportDate must be a business date. Our loader reads these ids from the
  filters response instead of hard-coding them.
- `amfi_performance_flat_SYNTHETIC.json` and `amfi_performance_split_SYNTHETIC.json` are SYNTHETIC envelopes written
  by `make_amfi_performance_samples.py`: the API shapes are our guess (flat = amfipy's documented record fields;
  split = Regular/Direct side by side, as AMFI's page shows), NAVs and codes come from navall_sample.txt, and every
  return is a random number. Replace them with a real landed envelope after the first run on Render.
