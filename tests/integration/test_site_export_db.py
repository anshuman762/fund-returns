"""db/006 (calc.site_export, the one public read-only table) and pipeline.export_site against a real PostgreSQL
database. Written from the test list in pull request 24, not from the code.

Skipped when DATABASE_URL is not set. Each test creates a fresh, uniquely named database on the same server, applies
the migrations with scripts/migrate.py and drops the database at the end. Fund data is the fixed NAV set of
tests/unit/test_engine_compute.py (seven schemes; 104 stopped publishing, 105 starts after the as-of date, 102 stops
on the Friday before it). Every figure compared here is read back from ts.nav or computed in this file with
``decimal``; nothing is typed in from the pipeline's output.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL is not set")

psycopg = pytest.importorskip("psycopg")
from psycopg import errors, sql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

from pipeline import db, export_site, nightly_metrics  # noqa: E402
from tests.unit.test_engine_compute import write_navs  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
RUN_DATE = date(2024, 12, 16)  # last NAV date of the set; 104 stopped on 2024-10-31 (inactive)
ACTIVE = (101, 102, 103, 106, 107)  # active Direct Growth schemes in the fixture
CORE_METRICS = "abs_1w abs_1m abs_3m abs_6m cagr_1y cagr_3y cagr_5y sip_xirr_1y sip_xirr_3y sip_xirr_5y".split()
POINT_METRICS = [m for m in CORE_METRICS if not m.startswith("sip_")]


def _url_for(url: str, dbname: str) -> str:
    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


def _migrate(url: str, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "migrate.py"), *args], env=env, capture_output=True, text=True
    )


@pytest.fixture
def server_url() -> Iterator[tuple[str, str]]:
    """(admin url, url of a fresh empty database)."""
    base = os.environ["DATABASE_URL"]
    admin = _url_for(base, "postgres")
    name = f"fr_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield admin, _url_for(base, name)
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def empty_db(server_url: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> str:
    """Migrated (001 to 006), no data."""
    url = server_url[1]
    done = _migrate(url)
    assert done.returncode == 0, done.stdout + done.stderr
    monkeypatch.setenv("DATABASE_URL", url)
    return url


def load_navs(url: str, tmp_path: Path, extra_schemes: list[tuple] | None = None) -> None:
    navs = write_navs(tmp_path / "navs.csv")
    with navs.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    codes = sorted({int(r["scheme_code"]) for r in rows})
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO raw.ingest_runs (job, status) VALUES ('test', 'success') RETURNING run_id")
        run_id = cur.fetchone()[0]
        cur.executemany(
            "INSERT INTO ref.scheme (scheme_code, scheme_name, plan, option_class) VALUES (%s, %s, 'direct', 'growth')",
            [(c, f"S{c}") for c in codes],
        )
        with cur.copy("COPY ts.nav (scheme_code, nav_date, nav, source, run_id) FROM STDIN") as copy:
            for r in rows:
                copy.write_row((int(r["scheme_code"]), r["nav_date"], r["nav"], "history", run_id))
        for code, name, plan, option, source in extra_schemes or []:
            cur.execute(
                "INSERT INTO ref.scheme (scheme_code, scheme_name, plan, option_class) VALUES (%s, %s, %s, %s)",
                (code, name, plan, option),
            )
            cur.execute(
                "INSERT INTO ts.nav (scheme_code, nav_date, nav, source, run_id)"
                " SELECT %s, nav_date, nav, source, run_id FROM ts.nav WHERE scheme_code = %s",
                (code, source),
            )


@pytest.fixture
def loaded_db(empty_db: str, tmp_path: Path) -> str:
    """Seven schemes in ts.nav, metrics stored by nightly_metrics for RUN_DATE, nothing exported yet."""
    load_navs(empty_db, tmp_path)
    assert nightly_metrics.run(run_date=RUN_DATE) == 0
    return empty_db


def exported(url: str) -> dict[str, tuple[object, object]]:
    with psycopg.connect(url) as conn:
        return {k: (p, u) for k, p, u in conn.execute("SELECT key, payload, updated_at FROM calc.site_export")}


def payloads(url: str) -> dict[str, dict]:
    return {k: v[0] for k, v in exported(url).items()}


def export_runs(url: str) -> list[dict[str, object]]:
    with psycopg.connect(url) as conn:
        cur = conn.execute("SELECT * FROM raw.ingest_runs WHERE job = 'export' ORDER BY run_id")
        names = [d.name for d in cur.description]
        return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def _plain(text: str) -> str:
    """The stored NUMERIC text without trailing zeros (16.61910000 -> 16.6191, 10.0000 -> 10)."""
    return text.rstrip("0").rstrip(".") if "." in text else text


def nav_text(url: str, code: int) -> dict[str, str]:
    with psycopg.connect(url) as conn:
        return {d.isoformat(): _plain(t) for d, t in conn.execute(
            "SELECT nav_date, nav::text FROM ts.nav WHERE scheme_code = %s", (code,))}  # fmt: skip


def as_role(url: str, role: str) -> psycopg.Connection:
    conn = psycopg.connect(url)
    conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
    conn.commit()  # a later rollback must not undo the role change
    return conn


# --- 1. db/006 ---------------------------------------------------------------------------------------------------


def test_006_is_recorded_and_reapplying_is_skipped(empty_db: str) -> None:
    with psycopg.connect(empty_db) as conn:
        assert "006" in {r[0] for r in conn.execute("SELECT version FROM raw.schema_migrations")}
    again = _migrate(empty_db)
    assert again.returncode == 0, again.stderr
    assert "already applied" in again.stdout or "Nothing to run" in again.stdout
    assert "Applying" not in again.stdout


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_public_roles_can_read_site_export_and_nothing_else(empty_db: str, role: str) -> None:
    with psycopg.connect(empty_db) as conn:
        conn.execute("INSERT INTO calc.site_export (key, payload) VALUES ('status', '{\"v\": 1}')")
    with as_role(empty_db, role) as conn:
        assert conn.execute("SELECT key, payload FROM calc.site_export").fetchall() == [("status", {"v": 1})]
    tables = (
        "calc.metric_latest calc.metric_history calc.metric_snapshot calc.metric_audit ts.nav ref.scheme "
        "raw.ingest_runs raw.schema_migrations raw.quarantine_item"
    ).split()
    for table in tables:
        with as_role(empty_db, role) as conn, pytest.raises(errors.InsufficientPrivilege):
            conn.execute(f"SELECT * FROM {table}")  # noqa: S608


@pytest.mark.parametrize("role", ["anon", "authenticated"])
@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO calc.site_export (key, payload) VALUES ('index', '{}')",
        "UPDATE calc.site_export SET payload = '{\"v\": 2}'",
        "DELETE FROM calc.site_export",
        "TRUNCATE calc.site_export",
        "INSERT INTO calc.metric_latest (scheme_code) VALUES (1)",
        "CREATE TABLE calc.mine (x int)",
        "CREATE TABLE public.mine (x int)",
    ],
)
def test_public_roles_cannot_write(empty_db: str, role: str, statement: str) -> None:
    with psycopg.connect(empty_db) as conn:
        conn.execute("INSERT INTO calc.site_export (key, payload) VALUES ('status', '{\"v\": 1}')")
    with as_role(empty_db, role) as conn, pytest.raises((errors.InsufficientPrivilege, errors.UndefinedTable)):
        conn.execute(statement)
    with psycopg.connect(empty_db) as conn:
        assert conn.execute("SELECT payload FROM calc.site_export").fetchall() == [({"v": 1},)]


def test_a_grant_added_by_mistake_still_cannot_write_because_no_write_policy(empty_db: str) -> None:
    with psycopg.connect(empty_db) as conn:
        conn.execute("INSERT INTO calc.site_export (key, payload) VALUES ('status', '{\"v\": 1}')")
        conn.execute("GRANT INSERT, UPDATE, DELETE ON calc.site_export TO anon")
        conn.commit()
    with as_role(empty_db, "anon") as conn:
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("INSERT INTO calc.site_export (key, payload) VALUES ('index', '{}')")
        conn.rollback()
        # UPDATE and DELETE see no row (no policy lets them), so they change nothing
        assert conn.execute("UPDATE calc.site_export SET payload = '{\"v\": 9}'").rowcount == 0
        assert conn.execute("DELETE FROM calc.site_export").rowcount == 0
        conn.rollback()
    with psycopg.connect(empty_db) as conn:
        assert conn.execute("SELECT payload FROM calc.site_export").fetchall() == [({"v": 1},)]


def test_exactly_one_select_policy(empty_db: str) -> None:
    with psycopg.connect(empty_db) as conn:
        pol = conn.execute(
            "SELECT cmd, roles::text[] FROM pg_policies WHERE schemaname = 'calc' AND tablename = 'site_export'"
        ).fetchall()
    assert len(pol) == 1
    assert pol[0][0] == "SELECT"
    assert set(pol[0][1]) == {"anon", "authenticated"}


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_a_table_added_to_calc_later_has_no_public_privilege(empty_db: str, role: str) -> None:
    with psycopg.connect(empty_db) as conn:
        conn.execute("CREATE TABLE calc.later (x int)")
        conn.execute("CREATE TABLE ts.later (x int)")
        conn.commit()
        for t in ("calc.later", "ts.later"):
            assert not conn.execute(
                "SELECT has_table_privilege(%s, %s, 'SELECT, INSERT, UPDATE, DELETE')", (role, t)
            ).fetchone()[0]


def test_a_public_grant_present_before_006_does_not_survive_it(server_url: tuple[str, str], tmp_path: Path) -> None:
    """PR text: "the migration fails if a public grant is added first". Whether it fails or cleans up, the public
    roles must not be able to read ts.nav afterwards."""
    url = server_url[1]
    folder = tmp_path / "db"
    folder.mkdir()
    for f in sorted((ROOT / "db").glob("00[1-5]_*.sql")):
        shutil.copy(f, folder)
    assert _migrate(url, "--dir", str(folder)).returncode == 0
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN "
                     "CREATE ROLE anon NOLOGIN; END IF; END $$")  # fmt: skip
        conn.execute("GRANT USAGE ON SCHEMA ts TO anon")
        conn.execute("GRANT SELECT ON ts.nav TO anon")
    shutil.copy(next((ROOT / "db").glob("006_*.sql")), folder)
    _migrate(url, "--dir", str(folder))
    with psycopg.connect(url) as conn:
        assert not conn.execute("SELECT has_table_privilege('anon', 'ts.nav', 'SELECT')").fetchone()[0]


def test_migration_fails_and_rolls_back_when_the_table_has_a_second_policy(
    server_url: tuple[str, str], tmp_path: Path
) -> None:
    url = server_url[1]
    folder = tmp_path / "db"
    folder.mkdir()
    for f in sorted((ROOT / "db").glob("00[1-5]_*.sql")):
        shutil.copy(f, folder)
    assert _migrate(url, "--dir", str(folder)).returncode == 0
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS calc")
        conn.execute("CREATE TABLE calc.site_export (key text, payload jsonb)")
        conn.execute("ALTER TABLE calc.site_export ENABLE ROW LEVEL SECURITY")
        conn.execute("CREATE POLICY sneaky ON calc.site_export FOR ALL USING (true)")
    shutil.copy(next((ROOT / "db").glob("006_*.sql")), folder)
    done = _migrate(url, "--dir", str(folder))
    assert done.returncode != 0
    with psycopg.connect(url) as conn:
        assert "006" not in {r[0] for r in conn.execute("SELECT version FROM raw.schema_migrations")}


# --- 2. Key, object and size CHECKs --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "fund:abc",
        "fund:0",
        "fund:01",
        "fund:",
        "fund:-5",
        "fund:1x",
        "other",
        "Status",
        "",
        "index ",
        "index:1",
        "index:0",
        "index:x",
    ],
)
def test_bad_keys_are_refused(empty_db: str, key: str) -> None:
    with psycopg.connect(empty_db) as conn, pytest.raises(errors.CheckViolation):
        conn.execute("INSERT INTO calc.site_export (key, payload) VALUES (%s, '{}')", (key,))


@pytest.mark.parametrize("key", ["status", "index", "fund:1", "fund:119551", "fund:1000000000", "index:2", "index:3"])
def test_good_keys_are_accepted(empty_db: str, key: str) -> None:
    with psycopg.connect(empty_db) as conn:
        conn.execute("INSERT INTO calc.site_export (key, payload) VALUES (%s, '{}')", (key,))


@pytest.mark.parametrize("payload", ["[]", "[1, 2]", '"text"', "12", "true", "null"])
def test_a_payload_that_is_not_an_object_is_refused(empty_db: str, payload: str) -> None:
    with psycopg.connect(empty_db) as conn, pytest.raises((errors.CheckViolation, errors.NotNullViolation)):
        conn.execute("INSERT INTO calc.site_export (key, payload) VALUES ('status', %s::jsonb)", (payload,))


def test_payload_size_limit_is_four_million_bytes(empty_db: str) -> None:
    def text_length(n: int) -> str:
        return json.dumps({"x": "a" * n})  # the key and punctuation take 8 bytes: {"x": "..."}

    with psycopg.connect(empty_db) as conn:
        conn.execute(
            "INSERT INTO calc.site_export (key, payload) VALUES ('fund:1', %s::jsonb)", (text_length(3_999_000),)
        )
        conn.commit()
        with pytest.raises(errors.CheckViolation):
            conn.execute(
                "INSERT INTO calc.site_export (key, payload) VALUES ('fund:2', %s::jsonb)", (text_length(4_000_100),)
            )


# --- 3 and 4. export_site, happy path and the SIP line-up -------------------------------------------------------------


def test_happy_path_keys_pages_and_numbers(loaded_db: str) -> None:
    assert export_site.run() == 0
    got = payloads(loaded_db)
    assert set(got) == {"status", "index", *(f"fund:{c}" for c in ACTIVE)}
    runs = export_runs(loaded_db)
    assert [r["status"] for r in runs] == ["success"]
    assert runs[0]["rows_read"] == len(got) == runs[0]["rows_loaded"] + runs[0]["rows_corrected"]

    for code in ACTIVE:
        page = got[f"fund:{code}"]
        navs = nav_text(loaded_db, code)
        assert page["nav"]["date"] == max(navs)
        assert page["nav"]["value"] == navs[max(navs)]  # the stored text
        assert not page["nav"]["value"].endswith("0") or "." not in page["nav"]["value"]
        for _d, v in page["nav_line"]:
            assert isinstance(v, str) and v in navs.values()
        assert set(CORE_METRICS) <= set(page["metrics"])
        for name in CORE_METRICS:
            m = page["metrics"][name]
            assert (m["value"] is None) != (m["reason"] is None), (code, name, m)
            assert m["value"] is None or isinstance(m["value"], str)
        for name in POINT_METRICS:
            w = page["working"][name]
            if page["metrics"][name]["value"] is None:
                continue
            start, end = navs[w["start_date"]], navs[w["end_date"]]
            assert (w["start_nav"], w["end_nav"]) == (start, end)
            with localcontext() as ctx:
                ctx.prec = 28
                ratio = Decimal(end) / Decimal(start)
            assert abs(Decimal(w["ratio"]) - ratio) <= abs(ratio) * Decimal("1e-25"), (code, name)
            assert w["days"] == (date.fromisoformat(w["end_date"]) - date.fromisoformat(w["start_date"])).days


def test_sip_lineup_counts_holiday_buys_and_units(loaded_db: str) -> None:
    assert export_site.run() == 0
    page = payloads(loaded_db)["fund:101"]
    navs = nav_text(loaded_db, 101)
    for years, name in ((1, "1"), (3, "3"), (5, "5")):
        sip = page["sip"][name]
        assert sip["count"] == 12 * years == len(sip["instalments"])  # as-of 2024-12-16 is not the 1st
        # first instalment: the first 1st-of-month on or after as-of minus N years (2024-12-16 minus N years)
        assert sip["instalments"][0][0] == f"{2025 - years}-01-01"
        for sched, bought, nav, units in sip["instalments"]:
            assert sched.endswith("-01")
            # buys at the NAV on the scheduled day, or at the next NAV date
            expected = min(d for d in navs if d >= sched)
            assert bought == expected
            assert nav == navs[bought]
            assert abs(Decimal(units) - Decimal(10000) / Decimal(nav)) <= Decimal("1e-20") * Decimal(units)
    # 2024-06-01 is a Saturday: the NAV of Monday 2024-06-03 is used
    by_sched = {r[0]: r for r in page["sip"]["1"]["instalments"]}
    assert by_sched["2024-06-01"][1] == "2024-06-03"


def test_sip_lineup_has_one_more_instalment_when_as_of_is_the_first(empty_db: str, tmp_path: Path) -> None:
    loaded_db = empty_db
    load_navs(empty_db, tmp_path)
    # as-of 2024-11-01 (a Friday with a NAV): the 1st of the as-of month counts (METRICS.md 4)
    with psycopg.connect(loaded_db) as conn:  # end every scheme's history on Friday 2024-11-01
        conn.execute("DELETE FROM ts.nav WHERE nav_date > '2024-11-01'")
        assert conn.execute(
            "SELECT count(*) FROM ts.nav WHERE scheme_code = 101 AND nav_date = '2024-11-01'"
        ).fetchone() == (1,)
    assert nightly_metrics.run(run_date=date(2024, 11, 1)) == 0
    assert export_site.run() == 0
    page = payloads(loaded_db)["fund:101"]
    assert page["as_of"] == "2024-11-01"
    for years in ("1", "3", "5"):
        sip = page["sip"][years]
        assert sip["count"] == 12 * int(years) + 1 == len(sip["instalments"]), years


# --- 5. Which schemes are published -----------------------------------------------------------------------------


def test_only_active_direct_or_regular_growth_schemes_are_published(empty_db: str, tmp_path: Path) -> None:
    load_navs(
        empty_db,
        tmp_path,
        extra_schemes=[
            (201, "Direct IDCW", "direct", "idcw", 101),
            (202, "Regular Growth", "regular", "growth", 101),
            (203, "Regular IDCW", "regular", "idcw", 101),
            (204, "Direct Bonus", "direct", "bonus", 101),
            (205, "Direct Growth, stopped", "direct", "growth", 104),
        ],
    )
    assert nightly_metrics.run(run_date=RUN_DATE) == 0
    assert export_site.run() == 0
    got = payloads(empty_db)
    pages = {k for k in got if k.startswith("fund:")}
    assert {"fund:201", "fund:203", "fund:204", "fund:205", "fund:104", "fund:105"}.isdisjoint(pages)
    assert {"fund:101", "fund:202"} <= pages
    codes = {r[0] for r in got["index"]["rows"]}
    assert codes == {int(k.split(":")[1]) for k in pages}


def test_a_null_metric_has_a_reason_and_no_working_dates(loaded_db: str) -> None:
    assert export_site.run() == 0
    page = payloads(loaded_db)["fund:103"]  # first NAV 2024-02-01: no 3-year or 5-year history
    for name in ("cagr_3y", "cagr_5y"):
        assert page["metrics"][name]["value"] is None
        assert page["metrics"][name]["reason"] == "insufficient_history"
        w = page["working"][name]
        assert all(w[k] is None for k in ("start_date", "end_date", "start_nav", "end_nav", "ratio", "days"))
    with psycopg.connect(loaded_db) as conn:
        stored = conn.execute(
            "SELECT reason FROM calc.metric_latest WHERE scheme_code = 103 AND metric = 'cagr_5y'"
        ).fetchone()
    assert stored == ("insufficient_history",)


# --- 6. Idempotency --------------------------------------------------------------------------------------------------


def test_second_run_writes_nothing(loaded_db: str) -> None:
    assert export_site.run() == 0
    first = exported(loaded_db)
    assert export_site.run() == 0
    assert exported(loaded_db) == first  # payloads and updated_at identical
    runs = export_runs(loaded_db)
    assert len(runs) == 2 and [r["status"] for r in runs] == ["success", "success"]
    assert (runs[1]["rows_loaded"], runs[1]["rows_corrected"]) == (0, 0)
    assert runs[1]["rows_unchanged"] == runs[1]["rows_read"] > 0
    with psycopg.connect(loaded_db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM calc.site_export WHERE run_id = %s", (runs[1]["run_id"],)
        ).fetchone() == (0,)


def test_a_changed_nav_changes_only_that_funds_page(loaded_db: str) -> None:
    assert export_site.run() == 0
    before = exported(loaded_db)
    with psycopg.connect(loaded_db) as conn:
        conn.execute(
            "UPDATE ts.nav SET nav = nav * 2 WHERE scheme_code = 103 AND nav_date = "
            "(SELECT max(nav_date) FROM ts.nav WHERE scheme_code = 103)"
        )
    assert nightly_metrics.run(run_date=RUN_DATE) == 0
    assert export_site.run() == 0
    after = exported(loaded_db)
    for key in (f"fund:{c}" for c in ACTIVE if c != 103):
        assert after[key] == before[key], key  # payload and updated_at
    assert after["fund:103"][0] != before["fund:103"][0]
    assert after["fund:103"][1] > before["fund:103"][1]


# --- 7. Cross-check failure ------------------------------------------------------------------------------------------


def test_a_fund_that_disagrees_with_stored_figures_is_not_published_and_the_run_fails(loaded_db: str) -> None:
    # NAV corrected after nightly_metrics: the stored engine figures no longer match the NAVs
    with psycopg.connect(loaded_db) as conn:
        conn.execute("UPDATE ts.nav SET nav = nav * 2 WHERE scheme_code = 101 AND nav_date = %s", (RUN_DATE,))
    with pytest.raises(Exception, match="101"):
        export_site.run()
    got = payloads(loaded_db)
    assert "fund:101" not in got
    assert {f"fund:{c}" for c in ACTIVE if c != 101} <= set(got)
    runs = export_runs(loaded_db)
    assert [r["status"] for r in runs] == ["failed"]
    assert runs[0]["error"] and "101" in runs[0]["error"]


def test_failing_fund_keeps_its_old_page_unchanged(loaded_db: str) -> None:
    assert export_site.run() == 0
    old = exported(loaded_db)["fund:101"]
    with psycopg.connect(loaded_db) as conn:
        conn.execute("UPDATE ts.nav SET nav = nav * 2 WHERE scheme_code = 101 AND nav_date = %s", (RUN_DATE,))
    with pytest.raises(Exception, match="101"):
        export_site.run()
    assert exported(loaded_db)["fund:101"] == old
    assert export_runs(loaded_db)[-1]["status"] == "failed"


def test_main_exits_non_zero_on_a_failed_run(loaded_db: str) -> None:
    with psycopg.connect(loaded_db) as conn:
        conn.execute("UPDATE ts.nav SET nav = nav * 2 WHERE scheme_code = 101 AND nav_date = %s", (RUN_DATE,))
    done = subprocess.run(
        [sys.executable, "-m", "pipeline.export_site"],
        cwd=ROOT, env={**os.environ, "DATABASE_URL": loaded_db}, capture_output=True, text=True,
    )  # fmt: skip
    assert done.returncode != 0


# --- 8. Index size, concurrency, no metrics ------------------------------------------------------------------------


def test_index_over_its_size_limit_fails_the_run_before_the_index_is_written(
    loaded_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export_site, "INDEX_MAX_BYTES", 100)  # the real limit is 2 MB; five funds are far below it
    with pytest.raises(Exception, match="index"):
        export_site.run()
    got = payloads(loaded_db)
    assert "index" not in got
    assert export_runs(loaded_db)[-1]["status"] == "failed"


def test_a_second_concurrent_run_fails_on_the_advisory_lock(loaded_db: str) -> None:
    with psycopg.connect(loaded_db, autocommit=True) as other:
        assert other.execute("SELECT pg_try_advisory_lock(%s)", (db.EXPORT_LOCK_KEY,)).fetchone() == (True,)
        with pytest.raises(Exception, match="another"):
            export_site.run()
    assert payloads(loaded_db) == {}
    assert export_runs(loaded_db)[-1]["status"] == "failed"
    assert export_site.run() == 0  # lock released: the next run works


def test_empty_metric_latest_fails_loudly(empty_db: str, tmp_path: Path) -> None:
    load_navs(empty_db, tmp_path)  # NAVs but no nightly_metrics run
    with pytest.raises(Exception, match="no active"):
        export_site.run()
    assert payloads(empty_db) == {}
    assert export_runs(empty_db)[-1]["status"] == "failed"


# --- 9. status -------------------------------------------------------------------------------------------------------


def test_status_counts_match_the_run_rows_and_leak_no_error_text(loaded_db: str) -> None:
    secret = "SECRET-ERROR-TEXT-77"
    note = "SECRET-NOTE-TEXT-88"
    url = "https://example.invalid/SECRET-URL-99"
    with psycopg.connect(loaded_db) as conn:
        conn.execute(
            "INSERT INTO raw.ingest_runs (job, status, error, notes, source_url, rows_read, rows_loaded, finished_at)"
            " VALUES ('daily', 'failed', %s, %s, %s, 10, 4, now())",
            (secret, note, url),
        )
        conn.execute(
            "INSERT INTO raw.quarantine_item (scheme_code, reason, detail, opened_run_id)"
            " VALUES (101, 'day_change', 'SECRET-DETAIL-55', (SELECT max(run_id) FROM raw.ingest_runs))"
        )
    assert export_site.run() == 0
    status = payloads(loaded_db)["status"]
    text = json.dumps(payloads(loaded_db))
    for leak in (secret, note, url, "SECRET-DETAIL-55"):
        assert leak not in text
    for page in payloads(loaded_db).values():
        assert not ({"error", "notes", "source_url", "detail"} & _all_keys(page))
    daily = status["runs"]["daily"]
    assert len(daily) == 1 and (daily[0]["read"], daily[0]["loaded"], daily[0]["status"]) == (10, 4, "failed")
    metrics = status["runs"]["metrics"]
    with psycopg.connect(loaded_db) as conn:
        m = conn.execute(
            "SELECT run_id, rows_read, rows_loaded FROM raw.ingest_runs WHERE job = 'metrics' ORDER BY run_id DESC"
        ).fetchall()
    assert [(r["run_id"], r["read"], r["loaded"]) for r in metrics] == m
    assert "day_change" in json.dumps(status["quarantine_items"])


def _all_keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | set().union(*(_all_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_all_keys(v) for v in value)) if value else set()
    return set()


# --- 10. Boundaries --------------------------------------------------------------------------------------------------


def test_boundary_check_passes() -> None:
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_boundaries.py")], cwd=ROOT, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout + done.stderr
