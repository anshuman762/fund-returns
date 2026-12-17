"""Write the golden cases into an Excel workbook whose numbers are computed by Excel formulas, not by Python.

    python -m expert.build_workbench            # writes expert/workbench.xlsx
    python -m expert.build_workbench --verify   # also recalculates it with LibreOffice (headless) and compares
                                                # every formula result with expert.calc at relative 1e-7

The workbook holds only inputs (the NAV series and the case list) and formulas:

Functions added after Excel 2007 are written with the ``_xlfn.`` prefix the file format needs.

- ``NAVs``: the synthetic NAV series from tests/reference/golden/navs.csv plus the METRICS.md section 4 worked
  example (scheme ``W01``).
- ``Point to point``: start date by ``EDATE`` (calendar offset with month-end clipping, §0.4) or ``as_of − 7``;
  the NAV date actually used by ``MAXIFS`` (last NAV on or before, §0.3); the stale and insufficient-history rules;
  absolute return ``=end/start−1`` (§1) and CAGR ``=POWER(end/start, 365/days)−1`` (§2).
- ``SIP``: scheduled 1sts by ``EDATE``; the buy date by ``MINIFS`` (next NAV on or after, §4); days late; the null
  rules ``xirr_undefined_single_date`` (every cash-flow date equal) and ``stale_instalment`` (more than 7 days late);
  units, final value and ``=XIRR(...)`` (§4).

Each row also carries expert.calc's value as a number and a relative-difference formula. The workbook is a build
output (``*.xlsx`` is git-ignored); rebuild it from this script.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from expert import calc
from expert.make_golden import CASES_JSON, NAVS_CSV, ROOT, build_cases
from expert.signoff import nav_csv_loader

OUT = ROOT / "expert" / "workbench.xlsx"
DATE_FMT = "yyyy-mm-dd"
BOLD = Font(bold=True)
EXCEL_ERRORS = {"#NAME?", "#VALUE!", "#DIV/0!", "#REF!", "#N/A", "#NUM!", "#NULL!"}
NAV_LAST_ROW = 2000  # fixed ranges keep the formulas readable and fast in every spreadsheet program


def _rng(col: str) -> str:
    return f"NAVs!${col}$2:${col}${NAV_LAST_ROW}"


def build(path: Path = OUT) -> dict[str, list[tuple[str, str, str]]]:
    """Write the workbook. Returns, per sheet, the (case id, formula cell, calc.py value) triples to verify."""
    cases = build_cases()
    wb = Workbook()
    readme = wb.active
    readme.title = "Read me"
    for i, line in enumerate(
        [
            "fund-returns: the fund expert's workbench for the golden cases (METRICS.md " + calc.METRICS_VERSION + ")",
            "Every return on the other sheets is an Excel formula over the NAVs sheet; nothing is typed in.",
            "Column 'calc.py' is the expert's Python value; 'Rel diff' compares the two. Values are fractions.",
            "Section 0.3: the NAV used is the last NAV on or before the date asked for (MAXIFS); more than 7 days",
            "earlier gives stale_start; none at all gives insufficient_history.",
            "Section 0.4: calendar offsets use EDATE, which clips to month end like the rulebook.",
            "Section 4: a SIP instalment buys at the first NAV on or after its scheduled day (MINIFS).",
            "Section 4 (1.3.0): all cash flows on one date gives xirr_undefined_single_date; otherwise an instalment",
            "more than 7 days late gives stale_instalment; in both cases XIRR is not computed.",
            "Scheme codes 990001-990010 are synthetic, not AMFI codes. W01 is the METRICS.md section 4 example.",
            "Built by: python -m expert.build_workbench",
        ],
        start=1,
    ):
        readme.cell(row=i, column=1, value=line)
    readme.column_dimensions["A"].width = 110

    # NAVs sheet ------------------------------------------------------------------------------------------------
    navs_ws = wb.create_sheet("NAVs")
    navs_ws.append(["scheme_code", "nav_date", "nav"])
    series_by_code = nav_csv_loader(NAVS_CSV)
    worked = next(c for c in cases if c["id"] == "W01")
    worked_series = [
        (date.fromisoformat(i["nav_date"]), Decimal(i["nav"])) for i in worked["inputs_used"]["instalments"]
    ]
    worked_series.append(
        (date.fromisoformat(worked["inputs_used"]["final_nav_date"]), Decimal(worked["inputs_used"]["final_nav"]))
    )
    rows: list[tuple[Any, date, Decimal]] = [(c, d, n) for c, s in series_by_code.items() for d, n in s]
    rows += [("W01", d, n) for d, n in worked_series]
    if len(rows) + 1 > NAV_LAST_ROW:
        raise RuntimeError("NAV_LAST_ROW is too small for the NAV sheet")
    for code, d, nav in rows:
        navs_ws.append([code, d, float(nav)])  # NAVs have at most 4 decimals: exact enough as Excel doubles
        navs_ws.cell(row=navs_ws.max_row, column=2).number_format = DATE_FMT

    checks: dict[str, list[tuple[str, str, str]]] = {"Point to point": [], "SIP": []}

    # Point to point ---------------------------------------------------------------------------------------------
    ws = wb.create_sheet("Point to point")
    head = [
        "Case",
        "Scheme",
        "Metric",
        "As of",
        "Offset months",
        "Offset days",
        "Start requested",
        "Start NAV date",
        "Start NAV",
        "End NAV date",
        "End NAV",
        "Days",
        "Reason (Excel)",
        "Value (Excel)",
        "Display % (Excel)",
        "calc.py value",
        "calc.py reason",
        "Rel diff",
        "Match",
    ]
    ws.append(head)
    for c in [c for c in cases if c["metric"] in calc.ABSOLUTE_PERIODS or c["metric"] in calc.CAGR_PERIODS]:
        r = ws.max_row + 1
        metric = c["metric"]
        if metric in calc.ABSOLUTE_PERIODS:
            unit, n = calc.ABSOLUTE_PERIODS[metric]
            months, days = (n, 0) if unit == "months" else (0, n)
        else:
            months, days = 12 * calc.CAGR_PERIODS[metric], 0
        value_formula = (
            f'=IF(M{r}<>"","",K{r}/I{r}-1)'
            if metric in calc.ABSOLUTE_PERIODS
            else f'=IF(M{r}<>"","",POWER(K{r}/I{r},365/L{r})-1)'
        )
        expected = c["expected"]["value"]
        ws.append(
            [
                c["id"],
                c["scheme_code"],
                metric,
                date.fromisoformat(c["as_of"]),
                months,
                days,
                f"=EDATE(D{r},-E{r})-F{r}",
                f'=_xlfn.MAXIFS({_rng("B")},{_rng("A")},B{r},{_rng("B")},"<="&G{r})',
                f'=IF(H{r}=0,"",SUMIFS({_rng("C")},{_rng("A")},B{r},{_rng("B")},H{r}))',
                f'=_xlfn.MAXIFS({_rng("B")},{_rng("A")},B{r},{_rng("B")},"<="&D{r})',
                f"=SUMIFS({_rng('C')},{_rng('A')},B{r},{_rng('B')},J{r})",
                f'=IF(H{r}=0,"",J{r}-H{r})',
                f'=IF(H{r}=0,"insufficient_history",IF(G{r}-H{r}>7,"stale_start",""))',
                value_formula,
                f'=IF(M{r}<>"","null",ROUND(N{r}*100,2))',
                float(expected) if expected is not None else None,
                c["expected"]["reason"] or "",
                f'=IF(M{r}<>"",IF(M{r}=Q{r},0,1),ABS(N{r}/P{r}-1))',
                f'=IF(R{r}<=0.0000001,"MATCH","DIFF")',
            ]
        )
        for col in ("D", "G", "H", "J"):
            ws[f"{col}{r}"].number_format = DATE_FMT
        checks["Point to point"].append((c["id"], f"N{r}", expected or ""))
        checks["Point to point"].append((c["id"], f"M{r}", c["expected"]["reason"] or ""))

    # SIP ----------------------------------------------------------------------------------------------------------
    sip = wb.create_sheet("SIP")
    row = 1
    for c in [c for c in cases if c["metric"] in calc.SIP_PERIODS or c["id"] == "W01"]:
        code = c["scheme_code"] if c["scheme_code"] is not None else "W01"
        inst = c["inputs_used"]["instalments"]
        sip.cell(row=row, column=1, value=f"{c['id']}: {c['title']}").font = BOLD
        sip.cell(row=row + 1, column=1, value="Scheme")
        sip.cell(row=row + 1, column=2, value=code)
        sip.cell(row=row + 2, column=1, value="As of")
        sip.cell(row=row + 2, column=2, value=date.fromisoformat(c["as_of"])).number_format = DATE_FMT
        sip.cell(row=row + 3, column=1, value="Amount")
        sip.cell(row=row + 3, column=2, value=float(calc.SIP_AMOUNT))
        sip.cell(row=row + 4, column=1, value="Period start (as of - N years)")
        scheme, as_of, amount = f"$B${row + 1}", f"$B${row + 2}", f"$B${row + 3}"
        if c["id"] == "W01":
            sip.cell(row=row + 4, column=2, value="n/a: explicit dates")
        else:
            years = calc.SIP_PERIODS[c["metric"]]
            sip.cell(row=row + 4, column=2, value=f"=EDATE({as_of},-{12 * years})").number_format = DATE_FMT
        hdr = row + 6
        for j, h in enumerate(
            ["#", "Scheduled", "Buy date (next NAV)", "NAV", "Units", "Cash flow date", "Cash flow", "Days late"],
            start=1,
        ):
            sip.cell(row=hdr, column=j, value=h).font = BOLD
        first = hdr + 1
        for k, i in enumerate(inst):
            r = first + k
            sip.cell(row=r, column=1, value=k + 1)
            if c["id"] == "W01":
                sip.cell(row=r, column=2, value=date.fromisoformat(i["scheduled"]))
            elif k == 0:
                # First 1st of a month on or after the period start.
                sip.cell(
                    row=r,
                    column=2,
                    value=f"=IF(DAY($B${row + 4})=1,$B${row + 4},DATE(YEAR($B${row + 4}),MONTH($B${row + 4})+1,1))",
                )
            else:
                sip.cell(row=r, column=2, value=f"=EDATE(B{r - 1},1)")
            sip.cell(row=r, column=3, value=f'=_xlfn.MINIFS({_rng("B")},{_rng("A")},{scheme},{_rng("B")},">="&B{r})')
            sip.cell(row=r, column=4, value=f"=SUMIFS({_rng('C')},{_rng('A')},{scheme},{_rng('B')},C{r})")
            sip.cell(row=r, column=5, value=f"={amount}/D{r}")
            sip.cell(row=r, column=6, value=f"=C{r}")
            sip.cell(row=r, column=7, value=f"=-{amount}")
            sip.cell(row=r, column=8, value=f"=C{r}-B{r}")
            for col in (2, 3, 6):
                sip.cell(row=r, column=col).number_format = DATE_FMT
        last = first + len(inst) - 1
        fin = last + 1
        sip.cell(row=fin, column=1, value="Final value")
        sip.cell(row=fin, column=3, value=f"={as_of}")
        sip.cell(row=fin, column=4, value=f"=SUMIFS({_rng('C')},{_rng('A')},{scheme},{_rng('B')},C{fin})")
        sip.cell(row=fin, column=5, value=f"=SUM(E{first}:E{last})")
        sip.cell(row=fin, column=6, value=f"={as_of}")
        sip.cell(row=fin, column=7, value=f"=E{fin}*D{fin}")
        for col in (3, 6):
            sip.cell(row=fin, column=col).number_format = DATE_FMT
        out = fin + 2
        expected = c["expected"]["value"]
        pos = {
            name: out + k
            for k, name in enumerate(
                ["next", "count", "invested", "units", "final", "reason", "xirr", "display", "calc", "calc_reason"]
                + ["rel", "match"]
            )
        }
        rs = f"B{pos['reason']}"
        labels = [
            ("Next 1st after the last instalment is after as of", f"=EDATE(B{last},1)>{as_of}"),
            ("Instalments", f"=COUNT(G{first}:G{last})"),
            ("Total invested", f"=-SUM(G{first}:G{last})"),
            ("Total units", f"=E{fin}"),
            ("Final value", f"=G{fin}"),
            (
                "Reason (Excel)",
                f'=IF(MIN(F{first}:F{fin})=MAX(F{first}:F{fin}),"xirr_undefined_single_date",'
                f'IF(MAX(H{first}:H{last})>7,"stale_instalment",""))',
            ),
            ("XIRR (Excel)", f'=IF({rs}<>"","",XIRR(G{first}:G{fin},F{first}:F{fin}))'),
            ("Display % (Excel)", f'=IF({rs}<>"","null",ROUND(B{pos["xirr"]}*100,2))'),
            ("calc.py XIRR", float(expected) if expected is not None else None),
            ("calc.py reason", c["expected"]["reason"] or ""),
            (
                "Rel diff",
                f'=IF(OR({rs}<>"",B{pos["calc_reason"]}<>""),IF({rs}=B{pos["calc_reason"]},0,1),'
                f"ABS(B{pos['xirr']}/B{pos['calc']}-1))",
            ),
            ("Match", f'=IF(B{pos["rel"]}<=0.0000001,"MATCH","DIFF")'),
        ]
        for k, (label, formula) in enumerate(labels):
            sip.cell(row=out + k, column=1, value=label)
            sip.cell(row=out + k, column=2, value=formula)
        checks["SIP"] += [
            (c["id"], f"B{pos['xirr']}", expected or ""),
            (c["id"], f"B{pos['reason']}", c["expected"]["reason"] or ""),
            (c["id"], f"B{pos['count']}", str(len(inst))),
        ]
        if expected is not None:
            checks["SIP"] += [
                (c["id"], f"B{pos['units']}", c["expected"]["total_units"]),
                (c["id"], f"B{pos['final']}", c["expected"]["final_value"]),
            ]
        if c["id"] != "W01":  # the worked example lists its dates explicitly; the schedule rule does not apply
            checks["SIP"].append((c["id"], f"B{pos['next']}", "True"))
        row = out + len(labels) + 2

    for sheet in (ws, sip, navs_ws):
        for col in range(1, sheet.max_column + 1):
            sheet.column_dimensions[get_column_letter(col)].width = 16
    sip.column_dimensions["A"].width = 48
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return checks


def recalculate_with_libreoffice(path: Path) -> Path:
    """Open the workbook in LibreOffice headless, which computes every formula, and save the results."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice is None:
        raise FileNotFoundError("LibreOffice (soffice) is not installed; the Excel formulas cannot be evaluated here")
    outdir = Path(tempfile.mkdtemp(prefix="workbench-recalc-"))
    profile = Path(tempfile.mkdtemp(prefix="lo-profile-"))
    subprocess.run(
        [
            soffice,
            f"-env:UserInstallation=file://{profile}",
            "--headless",
            "--calc",
            "--convert-to",
            "xlsx",
            "--outdir",
            str(outdir),
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=180,
    )
    return outdir / path.name


def _same(excel_value: Any, expected: str) -> tuple[bool, str]:
    if expected in ("True", "False"):
        return str(excel_value) == expected, ""
    if expected == "" or not expected[0].isdigit() and expected[0] != "-":
        return (excel_value or "") == expected, ""
    if excel_value is None or isinstance(excel_value, str):
        return False, "no number"
    x = Decimal(expected)
    e = Decimal(repr(float(excel_value)))
    rel = abs(e - x) / abs(x) if x != 0 else abs(e)
    return rel <= Decimal("1e-7"), "0" if rel == 0 else f"{rel:.3E}"


def verify(path: Path, checks: dict[str, list[tuple[str, str, str]]]) -> int:
    recalculated = recalculate_with_libreoffice(path)
    wb = load_workbook(recalculated, data_only=True)
    failures = 0
    print(f"{'Sheet':<15} {'Case':<5} {'Cell':<6} {'Excel (LibreOffice)':<28} {'calc.py':<32} {'Rel diff':<10} Result")
    for sheet, items in checks.items():
        ws = wb[sheet]
        for case_id, cell, expected in items:
            got = ws[cell].value
            ok, rel = _same(got, expected)
            failures += not ok
            print(
                f"{sheet:<15} {case_id:<5} {cell:<6} {got!s:<28} {expected:<32} {rel:<10} {'MATCH' if ok else 'DIFF'}"
            )
    for sheet in ("Point to point", "SIP"):
        for row in wb[sheet].iter_rows(values_only=True):
            for v in row:
                if isinstance(v, str) and (v.startswith("Err:") or v in EXCEL_ERRORS):
                    print(f"Formula error in {sheet}: {v}")
                    failures += 1
    print(f"\n{'All formula results match expert.calc.' if not failures else f'{failures} mismatches.'}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Build the expert's Excel workbench for the golden cases.")
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument("--verify", action="store_true", help="recalculate with LibreOffice and compare with calc.py")
    args = p.parse_args(argv)
    if not CASES_JSON.exists():
        print("Run python -m expert.make_golden first.", file=sys.stderr)
        return 2
    committed = json.loads(CASES_JSON.read_text(encoding="utf-8"))
    if [c["expected"] for c in committed["cases"]] != [c["expected"] for c in build_cases()]:
        print("tests/reference/golden/cases.json is out of date with expert.calc; rerun make_golden.", file=sys.stderr)
        return 2
    checks = build(args.out)
    print(f"wrote {args.out}")
    return verify(args.out, checks) if args.verify else 0


if __name__ == "__main__":
    sys.exit(main())
