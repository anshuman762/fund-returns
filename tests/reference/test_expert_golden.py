"""expert.calc against the golden set, the METRICS.md worked examples and the rulebook's invariants.

The expected values live in tests/reference/golden/ and were written by ``python -m expert.make_golden``, which
also records an independent check (exact fractions, a float closed form, a Newton solver) for every case.
"""

from __future__ import annotations

import csv
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from expert import calc, make_golden, signoff

REF = Path(__file__).resolve().parent
CASES = json.loads((REF / "golden" / "cases.json").read_text(encoding="utf-8"))["cases"]
TOL = Decimal("1e-7")
D = date.fromisoformat


def rel(a: Decimal, b: Decimal) -> Decimal:
    return abs(a - b) / abs(b) if b != 0 else abs(a)


# --- golden set -------------------------------------------------------------------------------------------------


def test_fixtures_match_a_fresh_run():
    """The committed fixtures are exactly what make_golden writes today (no hand edits, no drift)."""
    assert make_golden.main(["--check"]) == 0


@pytest.mark.parametrize("case", [c for c in CASES if c["kind"] == "metric"], ids=lambda c: c["id"])
def test_golden_metric(case):
    series = make_golden.series_for(case["scheme_code"])
    result = calc.compute(series, case["metric"], D(case["as_of"]))
    exp = case["expected"]
    assert result.reason == exp["reason"]
    if exp["value"] is None:
        assert result.value is None
    else:
        assert result.value == Decimal(exp["value"])
    assert calc.display_pct(result.value) == exp["display"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_independent_checks_agree(case):
    """Every independent check recorded in the fixture agrees with the expected value at relative 1e-7."""
    assert case["independent_checks"], "each case needs an independent check"
    exp = case["expected"]
    for check in case["independent_checks"]:
        if check["method"] in ("fraction", "float_pow", "float_newton"):
            target = exp[check.get("what", "value")] if check.get("what") != "xirr" else exp["value"]
            assert rel(Decimal(check["value"]), Decimal(target)) <= TOL, check
        elif check["method"] == "npv_at_rate":
            assert check["sign_change"] is True
        elif check["method"] == "day_count":
            assert check["stale"] is True and exp["reason"] == calc.STALE_START
        elif check["method"] == "first_nav_date":
            assert exp["reason"] == calc.INSUFFICIENT_HISTORY
        elif check["method"] == "lateness_days":
            # A SIP's largest delay decides stale_instalment, unless all cash flows are on one date (checked first).
            if exp["reason"] != calc.SINGLE_DATE:
                assert check["stale"] == (exp["reason"] == calc.STALE_INSTALMENT), check
            assert check["stale"] == (check["max_days_late"] > 7)
        elif check["method"] == "cash_flow_dates":
            assert check["single_date"] is True and len(check["distinct_dates"]) == 1
            assert exp["reason"] == calc.SINGLE_DATE and exp["value"] is None
        else:
            raise AssertionError(f"unknown check method {check['method']!r}")


def test_golden_set_csv_matches_cases():
    with (REF / "golden_set.csv").open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    metric_cases = {c["id"]: c for c in CASES if c["kind"] == "metric"}
    assert {r["case_id"] for r in rows} == set(metric_cases)
    for r in rows:
        c = metric_cases[r["case_id"]]
        assert (int(r["scheme_code"]), r["metric"], r["as_of"]) == (c["scheme_code"], c["metric"], c["as_of"])
        assert (r["expected_value"] or None) == c["expected"]["value"]
        assert (r["expected_reason"] or None) == c["expected"]["reason"]


def test_golden_covers_the_required_cases():
    by_id = {c["id"]: c for c in CASES}
    g01, g02, g03, g06, g11 = (by_id[k] for k in ("G01", "G02", "G03", "G06", "G11"))
    assert g01["inputs_used"]["start_date"] == g01["inputs_used"]["start_requested"]  # exact anniversary
    assert g02["inputs_used"]["start_date"] < g02["inputs_used"]["start_requested"]  # lookup rule used
    assert g03["metric"] in calc.ABSOLUTE_PERIODS
    assert g06["metric"] == "cagr_3y" and g06["expected"]["value"] is not None
    inst = g11["inputs_used"]["instalments"]
    assert len(inst) == 12 and any(i["scheduled"] != i["nav_date"] for i in inst)
    # METRICS.md 1.3.0 section 4: single-date null, the 7-day boundary that still counts, and a stale instalment.
    g12, g13, g14, w02 = (by_id[k] for k in ("G12", "G13", "G14", "W02"))
    assert g12["kind"] == "metric" and g12["expected"]["reason"] == calc.SINGLE_DATE
    assert {i["nav_date"] for i in g12["inputs_used"]["instalments"]} == {g12["as_of"]}
    assert g13["expected"]["value"] is not None
    assert max(D(i["nav_date"]) - D(i["scheduled"]) for i in g13["inputs_used"]["instalments"]).days == 7
    assert g14["expected"]["reason"] == calc.STALE_INSTALMENT
    assert max(D(i["nav_date"]) - D(i["scheduled"]) for i in g14["inputs_used"]["instalments"]).days == 8
    assert w02["expected"]["reason"] == calc.SINGLE_DATE


# --- METRICS.md worked examples -----------------------------------------------------------------------------------


def test_worked_example_section_1():
    assert calc.display_pct(calc.absolute_return_from_navs(Decimal("100.0000"), Decimal("104.2500"))) == "4.25%"


def test_worked_example_section_2():
    series = [(D("2021-12-15"), Decimal("100.0000")), (D("2024-12-16"), Decimal("150.0000"))]
    r = calc.cagr(series, D("2024-12-16"), "cagr_3y")
    assert r.days == 1097 and calc.display_pct(r.value) == "14.44%"


def test_worked_example_section_4():
    w01 = next(c for c in CASES if c["id"] == "W01")
    assert w01["expected"]["display"] == "24.07%"
    assert Decimal(w01["expected"]["total_units"]).quantize(Decimal("0.0001")) == Decimal("2961.7225")
    assert Decimal(w01["expected"]["final_value"]).quantize(Decimal("0.01")) == Decimal("31098.09")


# --- rules and invariants (mf-returns-math "Testing ideas") ---------------------------------------------------------


def test_minus_months_clips_to_month_end():
    assert calc.minus_months(D("2024-03-31"), 1) == D("2024-02-29")
    assert calc.minus_months(D("2023-03-31"), 1) == D("2023-02-28")
    assert calc.minus_months(D("2024-01-15"), 1) == D("2023-12-15")
    assert calc.minus_years(D("2024-02-29"), 1) == D("2023-02-28")


def test_lookup_rule():
    series = [(D("2024-01-01"), Decimal("10")), (D("2024-01-10"), Decimal("11"))]
    assert calc.lookup_nav(series, D("2024-01-10")).nav_date == D("2024-01-10")
    assert calc.lookup_nav(series, D("2024-01-08")).nav_date == D("2024-01-01")  # 7 days: not stale
    assert calc.lookup_nav(series, D("2024-01-09")).reason == calc.STALE_START  # 8 days
    assert calc.lookup_nav(series, D("2023-12-31")).reason == calc.INSUFFICIENT_HISTORY


def _daily(start: date, navs: list[str]) -> list[tuple[date, Decimal]]:
    return [(start + timedelta(days=i), Decimal(n)) for i, n in enumerate(navs)]


def test_constant_series_gives_zero():
    series = [(D("2019-01-01") + timedelta(days=i), Decimal("12.3456")) for i in range(0, 2200, 1)]
    as_of = series[-1][0]
    for metric in ("abs_1m", "cagr_1y", "cagr_5y"):
        assert calc.compute(series, metric, as_of).value == 0
    sip = calc.sip_xirr(series, as_of, "sip_xirr_1y")
    assert sip.value is not None and abs(sip.value) < Decimal("1e-9")


def test_scale_invariance():
    series = make_golden.series_for(990007)
    scaled = [(d, n * 7) for d, n in series]
    as_of = D("2024-12-16")
    for metric in ("abs_3m", "abs_6m", "cagr_1y"):
        a, b = calc.compute(series, metric, as_of).value, calc.compute(scaled, metric, as_of).value
        assert rel(b, a) <= Decimal("1e-20")
    a, b = calc.sip_xirr(series, as_of, "sip_xirr_1y").value, calc.sip_xirr(scaled, as_of, "sip_xirr_1y").value
    assert abs(a - b) < Decimal("1e-9")


def test_exactly_365_days_cagr_equals_absolute():
    series = [(D("2022-06-15"), Decimal("40")), (D("2023-06-15"), Decimal("47.3"))]
    r = calc.cagr(series, D("2023-06-15"), "cagr_1y")
    assert r.days == 365 and r.value == calc.absolute_return_from_navs(Decimal("40"), Decimal("47.3"))


def test_single_instalment_held_365_days():
    series = [(D("2022-06-15"), Decimal("40")), (D("2023-06-15"), Decimal("47.3"))]
    r = calc.sip_on_dates(series, [D("2022-06-15")], D("2023-06-15"))
    expected = Decimal("47.3") / Decimal("40") - 1
    assert abs(r.value - expected) < Decimal("1e-10")


def test_sip_schedule_inclusive_ends():
    assert len(calc.sip_schedule(D("2024-12-16"), 1)) == 12
    sched = calc.sip_schedule(D("2024-12-01"), 1)
    assert sched[0] == D("2023-12-01") and sched[-1] == D("2024-12-01") and len(sched) == 13


def test_sip_needs_full_history():
    series = make_golden.series_for(990007)  # starts 2023-11-01
    assert calc.sip_xirr(series, D("2024-12-16"), "sip_xirr_3y").reason == calc.INSUFFICIENT_HISTORY


def test_sip_single_date_is_null_not_minus_099():
    """1.3.0 section 4: all cash flows on one date gives null, xirr_undefined_single_date (1.2.1 returned -0.99)."""
    series = [(D("2024-04-01"), Decimal("10.50"))]
    r = calc.sip_on_dates(series, [D("2024-04-01")], D("2024-04-01"))
    assert r.value is None and r.reason == calc.SINGLE_DATE
    with pytest.raises(ValueError):
        calc.xirr([(D("2024-04-01"), Decimal(-10000)), (D("2024-04-01"), Decimal(10000))])


def test_sip_null_order():
    """1.3.0 section 4 "Null results": no_nav_on_or_after, then single date, then stale_instalment."""
    series = [(D("2023-06-09"), Decimal("10")), (D("2024-06-14"), Decimal("11"))]
    # Every instalment buys on 2024-06-14 (also more than 7 days late): single date wins.
    assert calc.sip_xirr(series, D("2024-06-14"), "sip_xirr_1y").reason == calc.SINGLE_DATE
    # As of 2024-06-20 (no NAV that day) the final value is dated 2024-06-20, so the dates differ: stale_instalment.
    assert calc.sip_xirr(series, D("2024-06-20"), "sip_xirr_1y").reason == calc.STALE_INSTALMENT
    # The 2024-07-01 instalment has no NAV up to as_of 2024-07-03: no_nav_on_or_after wins over everything after it.
    later = [(D("2023-06-09"), Decimal("10")), (D("2024-06-28"), Decimal("11"))]
    assert calc.sip_xirr(later, D("2024-07-03"), "sip_xirr_1y").reason == calc.NO_NAV_AFTER
    # Two buy dates (not single), one instalment 8 days late: stale_instalment.
    two = [(D("2024-01-01"), Decimal("10")), (D("2024-02-09"), Decimal("10.2")), (D("2024-03-01"), Decimal("10.4"))]
    r = calc.sip_on_dates(two, [D("2024-01-01"), D("2024-02-01")], D("2024-03-01"))
    assert r.reason == calc.STALE_INSTALMENT and r.value is None
    # The same with the February NAV exactly 7 days late: counts, and the XIRR is a number.
    ok = [(D("2024-01-01"), Decimal("10")), (D("2024-02-08"), Decimal("10.2")), (D("2024-03-01"), Decimal("10.4"))]
    r = calc.sip_on_dates(ok, [D("2024-01-01"), D("2024-02-01")], D("2024-03-01"))
    assert r.reason is None and r.value is not None


def test_inactive_boundary():
    """1.3.0 section 0.6: inactive when the last NAV is more than 7 days before the run date."""
    assert not calc.is_inactive(D("2026-12-10"), D("2026-12-17"))  # exactly 7 days
    assert calc.is_inactive(D("2026-12-09"), D("2026-12-17"))  # 8 days


def test_display_rounds_half_up():
    assert calc.display_pct(Decimal("0.00125")) == "0.13%"
    assert calc.display_pct(Decimal("0.00135")) == "0.14%"
    assert calc.display_pct(Decimal("-0.00125")) == "-0.13%"


def test_rejects_float_navs():
    with pytest.raises(ValueError):
        calc.check_series([(D("2024-01-01"), 10.5)])  # type: ignore[list-item]


# --- sign-off ----------------------------------------------------------------------------------------------------


def _engine_golden_outputs(tmp_path: Path) -> Path:
    """Run ``python -m engine.golden`` in a separate process (this file never imports engine/) into a temp CSV."""
    import subprocess
    import sys

    out = tmp_path / "engine_outputs.csv"
    subprocess.run(
        [sys.executable, "-m", "engine.golden", "--golden", str(REF / "golden_set.csv"), "--out", str(out)],
        cwd=REF.parents[1],
        check=True,
        capture_output=True,
        text=True,
    )
    return out


def _report_rows(text: str) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 10 and cells[0] in ("PASS", "FAIL"):
            rows.append(cells)
    return rows


def test_signoff_self_check_passes(tmp_path):
    """Fixture self-check plus engine vs expert on every golden case: all PASS at relative 1e-7."""
    engine_csv = _engine_golden_outputs(tmp_path)
    out = tmp_path / "signoff.md"
    argv = ["--golden", str(REF / "golden_set.csv"), "--engine", str(engine_csv), "--out", str(out)]
    assert signoff.main(argv) == 0
    text = out.read_text(encoding="utf-8")
    assert "**Result: PASS**" in text

    rows = _report_rows(text)
    assert rows and all(r[0] == "PASS" for r in rows), [r for r in rows if r[0] != "PASS"]
    golden = {c["id"]: (str(c["scheme_code"]), c["metric"], c["as_of"]) for c in CASES if c["kind"] == "metric"}
    self_checked = {r[2] for r in rows if r[1] == "golden"}
    engine_checked = {(r[3], r[4], r[5]) for r in rows if r[1] == "engine"}
    assert self_checked == set(golden)
    missing = {cid for cid, key in golden.items() if key not in engine_checked}
    assert not missing, f"no engine PASS row for golden cases {sorted(missing)}"


def test_signoff_refuses_without_engine_outputs(tmp_path):
    """Once engine/ exists, the golden self-check alone must not pass: the engine comparison is required."""
    if not (REF.parents[1] / "engine").exists():
        pytest.skip("engine/ does not exist yet")
    out = tmp_path / "signoff.md"
    assert signoff.main(["--golden", str(REF / "golden_set.csv"), "--out", str(out)]) == 1
    assert "**Result: FAIL**" in out.read_text(encoding="utf-8")


def _engine_csv(tmp_path: Path, rows: list[tuple]) -> Path:
    path = tmp_path / "engine.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["scheme_code", "metric", "as_of", "value", "reason"])
        w.writerows(rows)
    return path


def test_signoff_engine_within_and_beyond_tolerance(tmp_path):
    navs = REF / "golden" / "navs.csv"
    good = Decimal("0.125") * (1 + Decimal("5e-8"))
    bad = Decimal("0.125") * (1 + Decimal("2e-7"))
    ok = _engine_csv(
        tmp_path,
        [
            (990001, "cagr_1y", "2023-06-15", str(good), ""),
            (990003, "cagr_1y", "2024-05-31", "", "insufficient_history"),
        ],
    )
    assert signoff.main(["--engine", str(ok), "--navs", str(navs)]) == 0
    fail = _engine_csv(tmp_path, [(990001, "cagr_1y", "2023-06-15", str(bad), "")])
    assert signoff.main(["--engine", str(fail), "--navs", str(navs)]) == 1
    null_vs_value = _engine_csv(tmp_path, [(990006, "cagr_1y", "2024-11-15", "0.01", "")])
    assert signoff.main(["--engine", str(null_vs_value), "--navs", str(navs)]) == 1


def test_signoff_missing_golden_row_fails(tmp_path):
    partial = _engine_csv(tmp_path, [(990001, "cagr_1y", "2023-06-15", "0.125", "")])
    assert signoff.main(["--golden", str(REF / "golden_set.csv"), "--engine", str(partial)]) == 1


def test_expert_never_imports_engine():
    import ast

    for path in (REF.parents[1] / "expert").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else ([node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            )
            assert not any(n.split(".")[0] == "engine" for n in names), path


# --- Excel workbench (skipped where openpyxl or LibreOffice is not installed) -------------------------------------


def test_workbench_formulas_match_calc(tmp_path):
    pytest.importorskip("openpyxl")
    import shutil

    from expert import build_workbench

    if not (shutil.which("soffice") or shutil.which("libreoffice")):
        pytest.skip("LibreOffice is not installed; the Excel formulas cannot be evaluated")
    path = tmp_path / "workbench.xlsx"
    checks = build_workbench.build(path)
    assert build_workbench.verify(path, checks) == 0
