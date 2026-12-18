# ruff: noqa: F811  (fixtures imported from test_site_export_db are used by argument name)
"""Second round for pull request 24 ("Update 2026-12-18"): the key CHECK for index pages, the expert check on every
metric, the status rules, the held examples, the featured list and index paging.

Written from the PR text, not from pipeline/export_site.py. Expected values are computed here with ``decimal`` from
ts.nav text (or read from calc.metric_latest where it is the engine's own stored figure); nothing is copied from the
pipeline's output. Same setup as test_site_export_db.py (skipped when DATABASE_URL is not set; the 14,000-scheme
timing run is not repeated, small data only).
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL is not set")

psycopg = pytest.importorskip("psycopg")
from psycopg import errors  # noqa: E402

from pipeline import export_site, nightly_metrics  # noqa: E402
from tests.integration.test_site_export_db import (  # noqa: E402, F401  (fixtures are used by name)
    ACTIVE,
    CORE_METRICS,
    POINT_METRICS,
    RUN_DATE,
    empty_db,
    export_runs,
    exported,
    load_navs,
    loaded_db,
    nav_text,
    payloads,
    server_url,
)

NUMBER = re.compile(r"^-?\d+(\.\d+)?$")  # plain decimal text, no exponent
SIP_METRICS = [m for m in CORE_METRICS if m.startswith("sip_")]


def sig_digits(text: str) -> int:
    digits = text.lstrip("-").replace(".", "").lstrip("0")
    return len(digits)


def stored(url: str, code: int, metric: str) -> tuple[str | None, str | None]:
    with psycopg.connect(url) as conn:
        row = conn.execute(
            "SELECT value::text, reason FROM calc.metric_latest WHERE scheme_code = %s AND metric = %s", (code, metric)
        ).fetchone()
    assert row is not None
    return row


def tamper(url: str, code: int, metric: str, value: str | None, reason: str | None) -> None:
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE calc.metric_latest SET value = %s, reason = %s WHERE scheme_code = %s AND metric = %s",
            (value, reason, code, metric),
        )


# --- 1. db/006 key CHECK -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["index:2", "index:3", "index:9", "index:10", "index:123"])
def test_index_page_keys_from_two_up_are_accepted(empty_db: str, key: str) -> None:
    with psycopg.connect(empty_db) as conn:
        conn.execute("INSERT INTO calc.site_export (key, payload) VALUES (%s, '{}')", (key,))


@pytest.mark.parametrize(
    "key", ["index:1", "index:0", "index:x", "index:", "index:02", "index:-2", "index:2x", "index:1.5", "Index:2"]
)
def test_index_page_keys_below_two_or_not_numbers_are_refused(empty_db: str, key: str) -> None:
    with psycopg.connect(empty_db) as conn, pytest.raises(errors.CheckViolation):
        conn.execute("INSERT INTO calc.site_export (key, payload) VALUES (%s, '{}')", (key,))


def test_status_index_and_fund_keys_are_still_accepted(empty_db: str) -> None:
    with psycopg.connect(empty_db) as conn:
        for key in ("status", "index", "fund:1", "fund:119551", "index:2"):
            conn.execute("INSERT INTO calc.site_export (key, payload) VALUES (%s, '{}')", (key,))


# --- 2. The expert check on every metric ---------------------------------------------------------------------------


def _dec(text: str) -> Decimal:
    return Decimal(text)


def _xirr(flows: list[tuple[date, Decimal]]) -> Decimal:
    """Bisection on (-0.99, 10), 365-day year, 50-digit arithmetic (METRICS.md 4)."""
    t0 = flows[0][0]

    def npv(rate: Decimal) -> Decimal:
        return sum((amt / (1 + rate) ** (Decimal((d - t0).days) / Decimal(365)) for d, amt in flows), Decimal(0))

    lo, hi = Decimal("-0.99"), Decimal(10)
    f_lo = npv(lo)
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if (f_mid > 0) == (f_lo > 0):
            lo, f_lo = mid, f_mid
        else:
            hi = mid
    return (lo + hi) / 2


def test_every_metric_entry_has_a_check_with_the_expert_value_and_relative_difference(loaded_db: str) -> None:
    assert export_site.run() == 0
    got = payloads(loaded_db)
    for code in ACTIVE:
        page = got[f"fund:{code}"]
        navs = nav_text(loaded_db, code)
        latest = navs[page["nav"]["date"]]
        for name in CORE_METRICS:
            entry = page["metrics"][name]
            assert set(entry["check"]) == {"value", "rel_diff"}, (code, name)
            check = entry["check"]
            engine_value, engine_reason = stored(loaded_db, code, name)
            if entry["value"] is None:
                # the engine has no value: the expert must have none either, so both fields are null
                assert engine_value is None
                assert check == {"value": None, "rel_diff": None}, (code, name, entry["reason"])
                continue
            assert isinstance(check["value"], str) and NUMBER.match(check["value"]), (code, name, check)
            assert isinstance(check["rel_diff"], str), (code, name, check)
            assert 20 <= sig_digits(check["value"]) <= 28 or _dec(check["value"]) == 0, (code, name, check["value"])
            # relative difference as METRICS.md 0.5 defines it, from the engine's stored value and the expert's value
            with localcontext() as ctx:
                ctx.prec = 50
                expert, engine = _dec(check["value"]), _dec(engine_value)
                rel = abs(engine - expert) / abs(expert) if expert != 0 else Decimal(0)
                assert rel <= Decimal("1e-7"), (code, name)
                shown = _dec(check["rel_diff"])
                assert abs(shown - rel) <= rel * Decimal("0.01") + Decimal("1e-40"), (code, name, shown, rel)

            if name in POINT_METRICS:
                w = page["working"][name]
                start, end = _dec(navs[w["start_date"]]), _dec(navs[w["end_date"]])
                with localcontext() as ctx:
                    ctx.prec = 60
                    if name.startswith("abs_"):
                        want = end / start - 1
                    else:
                        days = (date.fromisoformat(w["end_date"]) - date.fromisoformat(w["start_date"])).days
                        want = (end / start) ** (Decimal(365) / Decimal(days)) - 1
                    assert abs(_dec(check["value"]) - want) <= abs(want) * Decimal("1e-22") + Decimal("1e-30"), (
                        code,
                        name,
                    )
            else:
                years = name.removeprefix("sip_xirr_").removesuffix("y")
                sip = page["sip"][years]
                flows = [(date.fromisoformat(bought), Decimal(-10000)) for _s, bought, _n, _u in sip["instalments"]]
                with localcontext() as ctx:
                    ctx.prec = 50
                    units = sum((Decimal(10000) / _dec(navs[bought]) for _s, bought, _n, _u in sip["instalments"]))
                    final = units * _dec(latest)
                    flows.append((date.fromisoformat(page["as_of"]), final))
                    want = _xirr(flows)
                    assert abs(_dec(check["value"]) - want) <= Decimal("1e-9"), (
                        code,
                        name,
                        want,
                    )  # METRICS.md 4: bracket < 1e-10


def test_a_null_on_both_sides_with_the_same_reason_gives_two_nulls_and_the_reason_stays_in_the_entry(
    loaded_db: str,
) -> None:
    assert export_site.run() == 0
    entry = payloads(loaded_db)["fund:103"]["metrics"]["cagr_3y"]  # 103 is under one year old
    assert entry["value"] is None and entry["reason"] == "insufficient_history"
    assert entry["check"] == {"value": None, "rel_diff": None}


def test_expert_zero_and_engine_zero_gives_relative_difference_zero(empty_db: str, tmp_path: Path) -> None:
    load_navs(empty_db, tmp_path, extra_schemes=[(301, "Flat", "direct", "growth", 101)])
    with psycopg.connect(empty_db) as conn:
        conn.execute("UPDATE ts.nav SET nav = 10 WHERE scheme_code = 301")  # constant NAV: every return is exactly 0
    assert nightly_metrics.run(run_date=RUN_DATE) == 0
    assert stored(empty_db, 301, "abs_1m")[0] is not None
    assert _dec(stored(empty_db, 301, "abs_1m")[0]) == 0
    export_site.run(only=[301])
    entry = payloads(empty_db)["fund:301"]["metrics"]
    for name in ("abs_1w", "abs_1m", "abs_3m", "abs_6m", "cagr_1y", "cagr_3y", "cagr_5y"):
        e = entry[name]
        if e["value"] is None:
            continue
        assert _dec(e["value"]) == 0
        assert e["check"] == {"value": "0", "rel_diff": "0"}, (name, e)


@pytest.mark.parametrize(
    ("scenario", "code", "metric", "value", "reason"),
    [
        ("engine 2e-7 above the expert", 101, "abs_1m", "x2e-7", None),
        ("engine null, expert has a value", 101, "cagr_1y", None, "insufficient_history"),
        ("engine has a value, expert has none", 103, "cagr_3y", "0.1", None),
        ("both null, different reasons", 103, "cagr_3y", None, "stale_start"),
        ("both null, different reasons (SIP)", 103, "sip_xirr_3y", None, "sparse_series"),
    ],
)
def test_a_disagreement_means_the_fund_is_not_published_and_the_run_fails_after_the_others(
    loaded_db: str, scenario: str, code: int, metric: str, value: str | None, reason: str | None
) -> None:
    if value and value.startswith("x"):
        good = _dec(stored(loaded_db, code, metric)[0])
        value = str(good * (1 + Decimal(value[1:])))
    tamper(loaded_db, code, metric, value, reason)
    with pytest.raises(Exception, match=str(code)) as caught:
        export_site.run()
    assert metric in str(caught.value), scenario
    got = payloads(loaded_db)
    assert f"fund:{code}" not in got, scenario
    assert {f"fund:{c}" for c in ACTIVE if c != code} <= set(got), scenario
    runs = export_runs(loaded_db)
    assert [r["status"] for r in runs] == ["failed"] and str(code) in runs[0]["error"]


def test_a_difference_under_the_tolerance_is_published_with_that_difference_shown(loaded_db: str) -> None:
    good = _dec(stored(loaded_db, 101, "abs_1m")[0])
    tamper(loaded_db, 101, "abs_1m", str(good * (1 + Decimal("5e-8"))), None)
    assert export_site.run() == 0
    check = payloads(loaded_db)["fund:101"]["metrics"]["abs_1m"]["check"]
    assert abs(_dec(check["rel_diff"]) - Decimal("5e-8")) <= Decimal("1e-9")
    assert _dec(check["value"]) == pytest.approx(good, rel=Decimal("1e-12"))


# --- 3. status: rules, computed_at, amfi_comparison, held examples -------------------------------------------------


def test_status_rules(loaded_db: str) -> None:
    assert export_site.run() == 0
    assert payloads(loaded_db)["status"]["rules"] == {"tolerance": "1e-7", "maxStepBackDays": 7}


def test_computed_at_is_the_metrics_run_finish_time_in_ist_and_a_rerun_changes_nothing(loaded_db: str) -> None:
    assert export_site.run() == 0
    first = exported(loaded_db)
    computed_at = first["status"][0]["computed_at"]
    with psycopg.connect(loaded_db) as conn:
        finished = conn.execute(
            "SELECT finished_at FROM raw.ingest_runs WHERE job = 'metrics' AND status = 'success' "
            "ORDER BY run_id DESC LIMIT 1"
        ).fetchone()[0]
    parsed = datetime.fromisoformat(computed_at)
    assert parsed.utcoffset() == timedelta(hours=5, minutes=30)
    assert abs((parsed - finished).total_seconds()) < 1
    time.sleep(1.2)  # a clock-based value would now differ
    assert export_site.run() == 0
    assert exported(loaded_db) == first  # payloads and updated_at, status row included
    runs = export_runs(loaded_db)
    assert (runs[1]["rows_loaded"], runs[1]["rows_corrected"]) == (0, 0)
    assert runs[1]["rows_unchanged"] == runs[1]["rows_read"]


def test_amfi_comparison_is_pending_when_the_reconciliation_table_does_not_exist(loaded_db: str) -> None:
    with psycopg.connect(loaded_db) as conn:
        assert conn.execute("SELECT to_regclass('calc.reconciliation_result')").fetchone() == (None,)
    assert export_site.run() == 0
    assert payloads(loaded_db)["status"]["amfi_comparison"] == {"state": "pending", "note": ""}


def test_amfi_comparison_is_pending_for_an_empty_table_and_available_once_it_has_rows(loaded_db: str) -> None:
    with psycopg.connect(loaded_db) as conn:
        conn.execute("CREATE TABLE calc.reconciliation_result (x int)")
    assert export_site.run() == 0
    assert payloads(loaded_db)["status"]["amfi_comparison"] == {"state": "pending", "note": ""}
    with psycopg.connect(loaded_db) as conn:
        conn.execute("INSERT INTO calc.reconciliation_result VALUES (1)")
    assert export_site.run() == 0
    assert payloads(loaded_db)["status"]["amfi_comparison"] == {"state": "available", "note": ""}


SECRET_NAV = "98765.4321"
SECRET_LINE = "RAWLINE-SECRET-1234;98765.4321"
SECRET_DETAIL = "DETAIL-SECRET-5678"


def _quarantine(url: str, run_id: int, code: int, minute: int, reason: str = "day_change_exceeds_limit") -> None:
    with psycopg.connect(url) as conn:
        item = conn.execute(
            "INSERT INTO raw.quarantine_item (scheme_code, reason, opened_run_id) VALUES (%s, %s, %s)"
            " ON CONFLICT (scheme_code, reason) WHERE resolution IS NULL AND scheme_code IS NOT NULL"
            " DO UPDATE SET updated_at = now() RETURNING item_id",
            (code, reason, run_id),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO raw.quarantine (run_id, scheme_code, nav_date, nav_text, reason, detail, raw_line, item_id,"
            " created_at) VALUES (%s, %s, '2024-12-13', %s, %s, %s, %s, %s,"
            " timestamptz '2024-12-16 10:00+05:30' + %s * interval '1 minute')",
            (run_id, code, SECRET_NAV, reason, SECRET_DETAIL, SECRET_LINE, item, minute),
        )


def _daily_run(url: str, status: str) -> int:
    with psycopg.connect(url) as conn:
        return conn.execute(
            "INSERT INTO raw.ingest_runs (job, status, finished_at) VALUES ('daily', %s, now()) RETURNING run_id",
            (status,),
        ).fetchone()[0]


def test_held_examples_are_at_most_five_newest_first_with_only_the_allowed_fields(loaded_db: str) -> None:
    old_run = _daily_run(loaded_db, "success")
    _quarantine(loaded_db, old_run, 901, 500)  # an earlier run's row, even though it has the newest timestamp
    last_ok = _daily_run(loaded_db, "success")
    for i in range(7):
        _quarantine(loaded_db, last_ok, 101 + i if i < 2 else 910 + i, i)
    failed = _daily_run(loaded_db, "failed")
    _quarantine(loaded_db, failed, 902, 600)  # a failed run's row
    assert export_site.run() == 0
    held = payloads(loaded_db)["status"]["held_examples"]
    assert len(held) == 5
    assert [h["scheme_code"] for h in held] == [916, 915, 914, 913, 912]  # newest first, from the last good run
    for h in held:
        assert set(h) == {"scheme_code", "scheme_name", "nav_date", "reason", "explanation"}
        assert h["nav_date"] == "2024-12-13" and h["reason"] == "day_change_exceeds_limit"
        assert isinstance(h["explanation"], str) and h["explanation"]
    text = json.dumps(payloads(loaded_db))
    for secret in (SECRET_NAV, SECRET_LINE, SECRET_DETAIL, "RAWLINE-SECRET"):
        assert secret not in text


def test_held_examples_name_a_known_scheme_and_are_empty_when_nothing_was_held(loaded_db: str) -> None:
    assert export_site.run() == 0
    assert payloads(loaded_db)["status"]["held_examples"] == []
    run = _daily_run(loaded_db, "success")
    _quarantine(loaded_db, run, 101, 0)
    assert export_site.run() == 0
    held = payloads(loaded_db)["status"]["held_examples"]
    assert [(h["scheme_code"], h["scheme_name"]) for h in held] == [(101, "S101")]


# --- 4. index: featured list, order, paging --------------------------------------------------------------------------

# (code, plan, option, category name, class). Counts by category: Large Cap 4, Flexi Cap 3, Liquid 3, Banking 2,
# Gilt 2, Index 2, Dynamic 1. Rule: top 5 categories by fund count, ties by category name then class, and in each the
# lowest scheme code. Expected: Large Cap, Flexi Cap, Liquid (3 each: name order), Banking, Gilt (2 each: name order;
# Index is cut).
EXTRA = [  # extra schemes are copies of 101's NAVs
    (301, "direct", "growth"), (302, "regular", "growth"), (303, "direct", "growth"), (304, "direct", "growth"),
    (305, "regular", "growth"), (306, "direct", "growth"), (307, "direct", "growth"), (308, "direct", "growth"),
    (309, "regular", "growth"), (310, "direct", "growth"), (311, "direct", "growth"),
]  # fmt: skip
CATEGORY = {
    107: ("Large Cap", "equity"), 301: ("Large Cap", "equity"), 302: ("Large Cap", "equity"), 303: ("Large Cap", "equity"),
    101: ("Flexi Cap", "equity"), 304: ("Flexi Cap", "equity"), 305: ("Flexi Cap", "equity"),
    306: ("Liquid", "liquid_mm_overnight"), 307: ("Liquid", "liquid_mm_overnight"), 308: ("Liquid", "liquid_mm_overnight"),
    102: ("Gilt", "debt"), 309: ("Gilt", "debt"),
    103: ("Index Fund", "index"), 310: ("Index Fund", "index"),
    106: ("Banking", "debt"), 311: ("Banking", "debt"),
}  # fmt: skip
ALL_CODES = sorted(CATEGORY)
FEATURED = {107, 101, 306, 106, 102}  # lowest code in Large Cap, Flexi Cap, Liquid, Banking, Gilt


@pytest.fixture
def many_db(empty_db: str, tmp_path: Path) -> str:
    load_navs(
        empty_db,
        tmp_path,
        extra_schemes=[(c, f"Fund {c}", plan, option, 101) for c, plan, option in EXTRA],
    )
    with psycopg.connect(empty_db) as conn:
        for code, (cat, cls) in CATEGORY.items():
            conn.execute(
                "UPDATE ref.scheme SET category_raw = %s, category_class = %s, amc_name = %s WHERE scheme_code = %s",
                (cat, cls, f"AMC {code % 3}", code),
            )
    assert nightly_metrics.run(run_date=RUN_DATE) == 0
    return empty_db


def _pages(url: str) -> dict[str, dict]:
    got = {k: v for k, v in payloads(url).items() if k == "index" or k.startswith("index:")}
    return got


def test_featured_has_five_codes_chosen_by_the_documented_rule(many_db: str) -> None:
    assert export_site.run() == 0
    index = payloads(many_db)["index"]
    assert len(index["featured"]) == 5 and len(set(index["featured"])) == 5
    assert set(index["featured"]) == FEATURED
    assert index["page"] == 1 and index["pages"] == 1
    assert set(_pages(many_db)) == {"index"}  # one page in the normal case


def test_featured_does_not_depend_on_which_funds_are_hand_picked(many_db: str) -> None:
    """Remove the lowest code of Large Cap from the index; the rule then picks the next lowest in that category."""
    with psycopg.connect(many_db) as conn:
        conn.execute("UPDATE ref.scheme SET option_class = 'idcw' WHERE scheme_code = 107")
    assert export_site.run() == 0
    assert set(payloads(many_db)["index"]["featured"]) == (FEATURED - {107}) | {301}


def test_index_rows_are_sorted_by_scheme_code_and_match_the_columns(many_db: str) -> None:
    assert export_site.run() == 0
    index = payloads(many_db)["index"]
    codes = [r[0] for r in index["rows"]]
    assert codes == ALL_CODES
    assert all(len(r) == len(index["columns"]) for r in index["rows"])
    assert index["columns"][0] == "code"


def test_rows_pass_the_page_size_and_go_to_index_two_and_up(many_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(export_site, "INDEX_PAGE_BYTES", 900)  # about five rows a page
    assert export_site.run() == 0
    pages = _pages(many_db)
    n = pages["index"]["pages"]
    assert n >= 3
    assert set(pages) == {"index", *(f"index:{i}" for i in range(2, n + 1))}
    assert "index:1" not in pages
    for i in range(1, n + 1):
        page = pages["index" if i == 1 else f"index:{i}"]
        assert page["page"] == i and page["pages"] == n and page["v"] == 1
        assert page["rows"], i
        if i > 1:
            assert set(page) == {"v", "page", "pages", "rows"}, i  # amcs and categories are only on page 1
        assert len(json.dumps(page).encode()) < 2_000_000
    assert {"columns", "amcs", "categories", "featured"} <= set(pages["index"])
    rows = [r for i in range(1, n + 1) for r in pages["index" if i == 1 else f"index:{i}"]["rows"]]
    assert [r[0] for r in rows] == ALL_CODES  # every fund once, in scheme-code order across pages
    assert all(len(r) == len(pages["index"]["columns"]) for r in rows)
    assert set(pages["index"]["featured"]) == FEATURED  # the rule looks at all pages, not only page 1
    # the category and AMC numbers in later pages point into page 1's lists
    cat_i, amc_i = pages["index"]["columns"].index("category"), pages["index"]["columns"].index("amc")
    for r in rows:
        assert pages["index"]["categories"][r[cat_i]][0] == CATEGORY[r[0]][0]
        assert pages["index"]["amcs"][r[amc_i]] == f"AMC {r[0] % 3}"


def test_paged_index_is_idempotent(many_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(export_site, "INDEX_PAGE_BYTES", 900)
    assert export_site.run() == 0
    first = exported(many_db)
    assert export_site.run() == 0
    assert exported(many_db) == first
    assert export_runs(many_db)[1]["rows_loaded"] == 0


def test_a_page_over_two_megabytes_fails_the_run_and_no_index_page_is_written(
    many_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export_site, "INDEX_PAGE_BYTES", 900)
    monkeypatch.setattr(export_site, "INDEX_MAX_BYTES", 400)  # every page is over it
    with pytest.raises(Exception, match="index"):
        export_site.run()
    assert _pages(many_db) == {}
    assert "status" not in payloads(many_db)
    assert export_runs(many_db)[-1]["status"] == "failed"
    assert {f"fund:{c}" for c in ALL_CODES} <= set(payloads(many_db))  # fund pages were written first


def test_fewer_funds_later_does_not_delete_old_index_pages(many_db: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(export_site, "INDEX_PAGE_BYTES", 900)
    assert export_site.run() == 0
    before = exported(many_db)
    old_pages = before["index"][0]["pages"]
    assert old_pages >= 3
    with psycopg.connect(many_db) as conn:  # nine funds stop being listed
        conn.execute("UPDATE ref.scheme SET option_class = 'idcw' WHERE scheme_code >= 304")
    assert export_site.run() == 0
    after = exported(many_db)
    new_pages = after["index"][0]["pages"]
    assert new_pages < old_pages
    for i in range(new_pages + 1, old_pages + 1):
        assert f"index:{i}" in after, i  # kept, never deleted
        assert after[f"index:{i}"] == before[f"index:{i}"], i  # and left as they were
    listed = [r[0] for i in range(1, new_pages + 1) for r in after["index" if i == 1 else f"index:{i}"][0]["rows"]]
    assert listed == [c for c in ALL_CODES if c < 304]  # the site reads only up to `pages`
    assert set(before) <= set(after)
