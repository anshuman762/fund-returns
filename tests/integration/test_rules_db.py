"""METRICS.md 1.1.0 section 8 rules and db/002 on a real PostgreSQL database.

Skipped when DATABASE_URL is not set. Each test creates a fresh, uniquely named database on the same server, applies
every migration in db/ (001 and 002) with scripts/migrate.py, and drops the database at the end. Files are small
AMFI-format texts written by the tests; ingest runs with a fixed "today" so results do not depend on the clock.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL is not set")

psycopg = pytest.importorskip("psycopg")
from psycopg import sql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

from pipeline import amfi  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "pipeline" / "samples"
TODAY = date(2026, 12, 17)
DAILY_HEADER = (
    "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date"
)
HISTORY_HEADER = (
    "Scheme Code;Scheme Name;Plan;Option;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Net Asset Value;Date"
)
HEADINGS = {
    "equity": "Open Ended Schemes(Equity Scheme - Large Cap Fund)",
    "debt": "Open Ended Schemes(Debt Scheme - Corporate Bond Fund)",
    "liquid": "Open Ended Schemes(Debt Scheme - Liquid Fund)",
}


def _with_db(url: str, dbname: str) -> str:
    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture
def db_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    base = os.environ["DATABASE_URL"]
    admin = _with_db(base, "postgres")
    name = f"fr_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = _with_db(base, name)
    try:
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "migrate.py")],
            env={**os.environ, "DATABASE_URL": url},
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        monkeypatch.setenv("DATABASE_URL", url)
        yield url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


# --- helpers ------------------------------------------------------------------------------------------------------

Row = tuple[int, str, str, date]  # (code, category key, NAV text, date)


def _text(rows: list[Row], history: bool = False) -> str:
    lines = [HISTORY_HEADER if history else DAILY_HEADER, ""]
    for code, cat, nav, d in rows:
        lines += [HEADINGS[cat], "", "Test Mutual Fund", ""]
        dt = amfi.format_amfi_date(d)
        if history:
            lines.append(f"{code};Test Fund {code};Direct Plan;Growth;INF000000001;;{nav};{dt}")
        else:
            lines.append(f"{code};INF000000001;-;Test Fund {code};Direct Plan;Growth;{nav};{dt}")
    return "\n".join(lines) + "\n"


def _ingest(tmp_path: Path, rows: list[Row], today: date = TODAY) -> int:
    from pipeline import ingest_daily

    path = tmp_path / f"navall_{uuid.uuid4().hex[:8]}.txt"
    path.write_text(_text(rows), encoding="utf-8")
    return ingest_daily.run(file_path=path, today=today)


def _backfill(tmp_path: Path, rows: list[Row], start: date, end: date) -> int:
    from pipeline import backfill

    folder = tmp_path / f"hist_{uuid.uuid4().hex[:8]}"
    folder.mkdir()
    (folder / f"{start.isoformat()}_{end.isoformat()}.txt").write_text(_text(rows, history=True), encoding="utf-8")
    days = (end - start).days + 1
    return backfill.run(start, end, window_days=days, sleep_s=0, file_dir=folder)


def _q(url: str, query: str, params: tuple = ()) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(query, params).fetchall()


def _navs(url: str, code: int) -> dict[date, Decimal]:
    return dict(_q(url, "SELECT nav_date, nav FROM ts.nav WHERE scheme_code = %s", (code,)))


def _items(url: str, code: int) -> list[tuple]:
    return _q(
        url,
        "SELECT item_id, reason, review_mark, resolution FROM raw.quarantine_item WHERE scheme_code = %s ORDER BY 1",
        (code,),
    )


def _last_run(url: str) -> dict:
    with psycopg.connect(url) as conn:
        cur = conn.execute("SELECT * FROM raw.ingest_runs ORDER BY run_id DESC LIMIT 1")
        return dict(zip([c.name for c in cur.description], cur.fetchone(), strict=True))


D0, D1, D2 = date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)


# --- db/002: row level security -----------------------------------------------------------------------------------


def test_db002_enables_row_level_security_on_every_table(db_url):
    rows = _q(
        db_url,
        """SELECT n.nspname || '.' || c.relname, c.relrowsecurity
             FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname IN ('raw', 'ref', 'ts') AND c.relkind IN ('r', 'p')""",
    )
    tables = dict(rows)
    expected = {
        "raw.schema_migrations",
        "raw.ingest_runs",
        "raw.files",
        "raw.quarantine",
        "raw.quarantine_item",
        "raw.nav_audit",
        "ref.scheme",
        "ref.quarantine_resolution",
        "ts.nav",
    }
    assert expected <= set(tables)
    assert [t for t, rls in tables.items() if not rls] == []
    assert {v for (v,) in _q(db_url, "SELECT version FROM raw.schema_migrations")} >= {"001", "002"}


def test_rls_hides_rows_from_a_role_without_bypass(db_url, tmp_path):
    assert _ingest(tmp_path, [(910001, "equity", "10.0000", D2)]) == 0
    role = f"fr_test_role_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOBYPASSRLS").format(sql.Identifier(role)))
        try:
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA ts TO {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("GRANT SELECT ON ts.nav TO {}").format(sql.Identifier(role)))
            assert conn.execute("SELECT count(*) FROM ts.nav").fetchone()[0] == 1  # the owner sees the row
            conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
            assert conn.execute("SELECT count(*) FROM ts.nav").fetchone()[0] == 0  # no policy: no rows
            conn.execute("RESET ROLE")
        finally:
            conn.execute("RESET ROLE")
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# --- 8.3.4 first NAV ------------------------------------------------------------------------------------------------


def test_daily_sample_placeholder_first_nav_goes_to_review(db_url):
    from pipeline import ingest_daily

    assert ingest_daily.run(file_path=SAMPLES / "navall_sample.txt", today=TODAY) == 0
    assert _navs(db_url, 146837) == {}  # NAV 0.0001 on 2019-04-22, the scheme's first
    assert [(r, m, res) for _, r, m, res in _items(db_url, 146837)] == [("first_nav_implausible", None, None)]
    assert _navs(db_url, 146839) == {date(2019, 4, 17): Decimal("10.0087785")}
    assert _last_run(db_url)["notes"]  # the hold rule could not be applied (no history): the run records why


# --- 8.3.5 across nightly runs ----------------------------------------------------------------------------------------


def test_jump_confirmed_by_next_nights_nav(db_url, tmp_path):
    code = 920001
    assert _ingest(tmp_path, [(code, "debt", "100.0000", D0)]) == 0
    assert _ingest(tmp_path, [(code, "debt", "92.0000", D1)]) == 0
    assert set(_navs(db_url, code)) == {D0}
    (item,) = _items(db_url, code)
    assert item[1:] == ("day_change_exceeds_limit", None, None)

    assert _ingest(tmp_path, [(code, "debt", "92.1000", D2)]) == 0
    run = _last_run(db_url)
    assert run["rows_released"] == 1
    assert _navs(db_url, code) == {D0: Decimal("100"), D1: Decimal("92"), D2: Decimal("92.1")}
    assert _items(db_url, code) == [(item[0], "day_change_exceeds_limit", None, "confirmed_by_next_nav")]
    q = _q(db_url, "SELECT loaded_run_id, resolution FROM raw.quarantine WHERE scheme_code = %s", (code,))
    assert q == [(run["run_id"], "confirmed_by_next_nav")]


def test_jump_rejected_by_next_nights_nav(db_url, tmp_path):
    code = 920002
    assert _ingest(tmp_path, [(code, "liquid", "1000.0000", D0)]) == 0
    assert _ingest(tmp_path, [(code, "liquid", "1100.0000", D1)]) == 0
    assert _ingest(tmp_path, [(code, "liquid", "1000.2000", D2)]) == 0
    assert _navs(db_url, code) == {D0: Decimal("1000"), D2: Decimal("1000.2")}
    assert [res for *_, res in _items(db_url, code)] == ["rejected_reverted"]
    q = _q(db_url, "SELECT loaded_run_id, resolution FROM raw.quarantine WHERE scheme_code = %s", (code,))
    assert q == [(None, "rejected_reverted")]


def test_exact_doubling_waits_for_a_person(db_url, tmp_path):
    code = 920003
    assert _ingest(tmp_path, [(code, "equity", "25.0000", D0)]) == 0
    assert _ingest(tmp_path, [(code, "equity", "50.0000", D1)]) == 0
    assert _ingest(tmp_path, [(code, "equity", "50.1000", D2)]) == 0
    assert set(_navs(db_url, code)) == {D0}
    ((item_id, reason, mark, resolution),) = _items(db_url, code)
    assert (reason, mark, resolution) == ("day_change_exceeds_limit", "extreme_move", None)
    rows = _q(db_url, "SELECT nav_date, item_id FROM raw.quarantine WHERE scheme_code = %s ORDER BY 1", (code,))
    assert rows == [(D1, item_id), (D2, item_id)]


# --- 8.3.6 one open item per scheme and reason -----------------------------------------------------------------------


def test_second_quarantined_row_joins_open_item_across_runs(db_url, tmp_path):
    code = 930001
    assert _ingest(tmp_path, [(code, "equity", "0", D1)]) == 0
    assert _ingest(tmp_path, [(code, "equity", "0", D2)]) == 0
    items = _items(db_url, code)
    assert [(r, res) for _, r, _m, res in items] == [("nav_not_positive", None)]
    rows = _q(db_url, "SELECT nav_date, item_id FROM raw.quarantine WHERE scheme_code = %s ORDER BY 1", (code,))
    assert rows == [(D1, items[0][0]), (D2, items[0][0])]

    # Seeing the same row again changes nothing.
    assert _ingest(tmp_path, [(code, "equity", "0", D2)]) == 0
    assert _items(db_url, code) == items
    assert len(_q(db_url, "SELECT 1 FROM raw.quarantine WHERE scheme_code = %s", (code,))) == 2


# --- 8.3.3 late rows --------------------------------------------------------------------------------------------------


def test_late_backfilled_rows_are_checked_against_both_neighbours(db_url, tmp_path):
    # Each scheme has S = 100 on D0 and N stored on D2; the backfill then brings a late row for D1.
    both_ok, fails_s, fails_n_only = 940001, 940002, 940003
    assert _ingest(tmp_path, [(c, "equity", "100", D0) for c in (both_ok, fails_s, fails_n_only)]) == 0
    n_rows = [(both_ok, "equity", "105", D2), (fails_s, "equity", "100", D2), (fails_n_only, "equity", "115", D2)]
    assert _ingest(tmp_path, n_rows) == 0

    late = [
        (both_ok, "equity", "110", D1),  # +10% vs S, -4.5% vs N: loads
        (fails_s, "equity", "125", D1),  # +25% vs S: fails
        (fails_n_only, "equity", "90", D1),  # -10% vs S passes; -21.7% vs N fails
    ]
    assert _backfill(tmp_path, late, D1, D1) == 0
    assert _navs(db_url, both_ok) == {D0: Decimal("100"), D1: Decimal("110"), D2: Decimal("105")}
    for code in (fails_s, fails_n_only):
        assert set(_navs(db_url, code)) == {D0, D2}
        assert [r for _, r, _m, _res in _items(db_url, code)] == ["day_change_exceeds_limit"]
    # Stored rows are never re-checked or removed because a late row arrives.
    assert _navs(db_url, fails_n_only)[D2] == Decimal("115")


# --- 8.4 hold rule on a real database --------------------------------------------------------------------------------


def _weekdays_before(day: date, n: int) -> list[date]:
    out, d = [], day - timedelta(days=1)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return sorted(out)


@pytest.mark.parametrize("reported, held", [(9, False), (8, True)])
def test_daily_load_held_below_90_percent_of_business_baseline(db_url, tmp_path, reported, held):
    codes = list(range(960001, 960011))  # 10 equity schemes
    liquid = list(range(961001, 961021))  # 20 liquid schemes: never counted
    days = _weekdays_before(D2, 10)
    history = [(c, "equity", "10.0000", d) for c in codes for d in days]
    history += [(c, "liquid", "1000.0000", d) for c in liquid for d in days]
    assert _backfill(tmp_path, history, days[0], days[-1]) == 0

    today_rows = [(c, "equity", "10.0100", D2) for c in codes[:reported]]
    today_rows += [(c, "liquid", "1000.1000", D2) for c in liquid]  # liquid rows do not lift the count
    rc = _ingest(tmp_path, today_rows)
    run = _last_run(db_url)
    if held:
        assert rc == 2
        assert run["status"] == "held"
        assert _q(db_url, "SELECT count(*) FROM ts.nav WHERE nav_date = %s", (D2,)) == [(0,)]
    else:
        assert rc == 0
        assert run["status"] == "success"
        assert _q(db_url, "SELECT count(*) FROM ts.nav WHERE nav_date = %s", (D2,)) == [(reported + len(liquid),)]
    assert run["notes"]
