"""Write the SYNTHETIC AMFI Fund Performance samples used for offline development and tests.

    python -m pipeline.samples.make_amfi_performance_samples

Nothing here came from AMFI's performance API (the development workspace cannot reach it). The API responses are
built in code in the two shapes we expect (see pipeline/amfi_performance.py), then passed through the real
collect() with a fake POST function, so the files have exactly the envelope a real run lands in raw.files.

- Scheme codes, names, categories and NAVs are copied by code from navall_sample.txt (real AMFI NAV-file rows).
- Every return figure is made up: random.Random(SEED) integers divided by 100. They are NOT AMFI figures and must
  never be used as expected values for the engine.
- Each file carries "synthetic": true and a note saying so.

Edge cases written in on purpose (flat file): blank, "-" and "N.A." returns (stored as NULL), a JSON number instead of
a string, a record without a scheme code, a bad number, a record for another report date, a duplicate record in a
second sub-category, an empty sub-category, and responses with and without the {"data": ...} wrapper.
"""

from __future__ import annotations

import json
import random
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from pipeline import amfi
from pipeline.amfi_performance import (
    FILTERS_URL,
    PERFORMANCE_URL,
    SUBCATEGORY_URL,
    collect,
    format_amfi_date,
)

HERE = Path(__file__).resolve().parent
SEED = 20261216
REPORT_DATE = date(2026, 12, 16)
FLAT_FILE = HERE / "amfi_performance_flat_SYNTHETIC.json"
SPLIT_FILE = HERE / "amfi_performance_split_SYNTHETIC.json"
NOTE = "SYNTHETIC sample built by pipeline/samples/make_amfi_performance_samples.py; returns are random, not AMFI's"

# (category id, category name) -> [(sub-category id, sub-category name)]; ids are made up.
CATEGORIES = [(1, "Equity"), (2, "Debt"), (3, "Hybrid"), (4, "Solution Oriented"), (5, "Other")]
SUBCATEGORIES = {
    1: [(1, "Large Cap Fund"), (2, "Mid Cap Fund")],
    2: [(11, "Liquid Fund")],
    3: [(21, "Aggressive Hybrid Fund")],  # no records: an empty sub-category
    4: [(31, "Childrens Fund")],
    5: [(41, "Index Funds")],
}
# Which navall_sample.txt section heading goes into which sub-category id.
HEADING_TO_SUB = {
    "Open Ended Schemes(Equity Scheme - Large Cap Fund)": 1,
    "Open Ended Schemes(Debt Scheme - Liquid Fund)": 11,
    "Open Ended Schemes(Children’s Fund - Childrens' Fund)": 31,
    "Open Ended Schemes(Other Scheme - Index Funds)": 41,
}


def _pct(rng: random.Random, lo: int, hi: int) -> str:
    return str(Decimal(rng.randint(lo, hi)) / 100)


def _sample_schemes() -> list[tuple[int, str, str | None, str, Any]]:
    """(code, name, plan, nav text, info) of open-ended rows dated 2026-12-16 in navall_sample.txt."""
    parsed = amfi.parse((HERE / "navall_sample.txt").read_bytes())
    out = []
    for r in parsed.rows:
        info = parsed.schemes[r.scheme_code]
        if r.nav_date == REPORT_DATE and info.section_heading in HEADING_TO_SUB:
            out.append((r.scheme_code, info.scheme_name, info.plan, r.nav_text, info))
    return out


def _sub_name(sub_id: int) -> tuple[str, str]:
    for cat_id, cat_name in CATEGORIES:
        for sid, sname in SUBCATEGORIES[cat_id]:
            if sid == sub_id:
                return cat_name, sname
    raise KeyError(sub_id)


def flat_responses() -> dict[int, Any]:
    rng = random.Random(SEED)
    rd = format_amfi_date(REPORT_DATE)
    by_sub: dict[int, list[dict[str, Any]]] = {sid: [] for subs in SUBCATEGORIES.values() for sid, _ in subs}
    for code, name, plan, nav_text, info in _sample_schemes():
        sub = HEADING_TO_SUB[info.section_heading]
        cat_name, sub_name = _sub_name(sub)
        rec: dict[str, Any] = {
            "Scheme_Code": str(code),
            "Scheme_Name": f"{name} - {(plan or 'regular').title()} Plan - {info.option_raw or 'Growth'}",
            "Category": cat_name,
            "Sub_Category": sub_name,
            "NAV": nav_text,
            "Returns_1yr": _pct(rng, -1500, 4500),
            "Returns_3yr": _pct(rng, -500, 3000),
            "Returns_5yr": _pct(rng, 0, 2500),
            "Benchmark_Returns_1yr": _pct(rng, -1500, 4500),
            "Benchmark_Returns_3yr": _pct(rng, -500, 3000),
            "Benchmark_Returns_5yr": _pct(rng, 0, 2500),
            "Report_Date": rd,
            "Daily_AUM_Cr": _pct(rng, 10000, 9000000),
        }
        by_sub[sub].append(rec)
    large = by_sub[1]
    # A young fund: no 3- or 5-year figures.
    young = next(r for r in large if r["Scheme_Code"] == "152783")
    young["Returns_3yr"], young["Returns_5yr"] = "", "-"
    young["Benchmark_Returns_3yr"], young["Benchmark_Returns_5yr"] = "N.A.", None
    # A JSON number instead of a string (must be kept exactly, never via float).
    liquid = by_sub[11][0]
    liquid["NAV"] = json.loads(liquid["NAV"], parse_float=lambda s: _Literal(s))
    # Records that must be rejected.
    template = dict(large[0])
    by_sub[2] = [
        {**template, "Scheme_Code": "", "Scheme_Name": "Synthetic record without a scheme code"},
        {**template, "Scheme_Code": "990001", "Scheme_Name": "Synthetic bad number", "Returns_1yr": "12.3.4"},
        {**template, "Scheme_Code": "990002", "Scheme_Name": "Synthetic other date", "Report_Date": "15-Dec-2026"},
        dict(large[0]),  # duplicate of a Large Cap record, listed again in Mid Cap
    ]
    return {sid: (recs if sid % 2 else {"data": recs}) for sid, recs in by_sub.items()}


def split_responses() -> dict[int, Any]:
    """One record per scheme with Regular and Direct side by side (the layout AMFI's web page shows)."""
    rng = random.Random(SEED + 1)
    schemes: dict[tuple[str, int], dict[str, tuple[int, str]]] = {}
    for code, name, plan, nav_text, info in _sample_schemes():
        if info.option_class != "growth":
            continue
        schemes.setdefault((name, HEADING_TO_SUB[info.section_heading]), {})[plan or "regular"] = (code, nav_text)
    by_sub: dict[int, list[dict[str, Any]]] = {sid: [] for subs in SUBCATEGORIES.values() for sid, _ in subs}
    for (name, sub), plans in schemes.items():
        rec: dict[str, Any] = {
            "schemeName": name,
            "benchmark": "Synthetic Benchmark TRI",
            "riskometerScheme": "Very High",
            "riskometerBenchmark": "Very High",
            "navDate": format_amfi_date(REPORT_DATE),
        }
        for plan in ("regular", "direct"):
            code, nav = plans.get(plan, ("", ""))
            p = plan.title()
            rec[f"schemeCode{p}"] = str(code)
            rec[f"nav{p}"] = nav
            for period in ("1Year", "3Year", "5Year", "10Year", "SinceLaunch"):
                rec[f"return{period}{p}"] = _pct(rng, -1000, 3000) if code else ""
        for period in ("1Year", "3Year", "5Year", "10Year", "SinceLaunch"):
            rec[f"return{period}Benchmark"] = _pct(rng, -1000, 3000)
        rec["dailyAUM"] = _pct(rng, 10000, 9000000)
        by_sub[sub].append(rec)
    return {sid: {"data": recs} for sid, recs in by_sub.items()}


class _Literal(str):
    """Marks a number literal for _to_json."""


def _to_json(value: Any) -> str:
    if isinstance(value, _Literal):
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(k)}:{_to_json(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_to_json(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def fake_post(perf: dict[int, Any]):  # noqa: ANN201
    def post(url: str, payload: dict[str, Any]) -> bytes:
        if url == FILTERS_URL:
            body: Any = {
                "data": {
                    "maturityTypeList": [{"name": "Open Ended", "id": 1}, {"name": "Close Ended", "id": 2}],
                    "investmentTypeList": [{"name": n, "id": i} for i, n in CATEGORIES],
                    "mutualFundList": [{"name": "All", "id": 0}],
                }
            }
        elif url == SUBCATEGORY_URL:
            body = {"data": [{"name": n, "id": i} for i, n in SUBCATEGORIES[payload["category"]]]}
        elif url == PERFORMANCE_URL:
            assert payload["reportDate"] == format_amfi_date(REPORT_DATE) and payload["maturityType"] == 1
            body = perf[payload["subCategory"]]
        else:
            raise AssertionError(url)
        return _to_json(body).encode("utf-8")

    return post


def build(perf: dict[int, Any]) -> bytes:
    data = collect(REPORT_DATE, REPORT_DATE, post=fake_post(perf), pause=0, sleep=lambda _s: None)
    env = json.loads(data)  # response bodies are kept as text inside the envelope, so this changes none of them
    env["synthetic"] = True
    env["notes"] = [NOTE, *env["notes"]]
    return json.dumps(env, ensure_ascii=False, sort_keys=True, indent=1).encode("utf-8")


def main() -> None:
    FLAT_FILE.write_bytes(build(flat_responses()))
    SPLIT_FILE.write_bytes(build(split_responses()))
    print(f"wrote {FLAT_FILE} and {SPLIT_FILE}")


if __name__ == "__main__":
    main()
