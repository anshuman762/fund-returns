"""Ingest the AMFI samples into a real PostgreSQL database and check idempotency, quarantine and audit.

Skipped when DATABASE_URL is not set. Otherwise each test creates a fresh, uniquely named database on the same server
(using the 'postgres' maintenance database for admin commands), applies migrations with scripts/migrate.py, and drops
the database at the end.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL is not set")

psycopg = pytest.importorskip("psycopg")
from psycopg import sql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "pipeline" / "samples"
DAILY = SAMPLES / "navall_sample.txt"
HIST_2006 = SAMPLES / "history_2006_sample.txt"


def _admin_url(url: str) -> str:
    params = conninfo_to_dict(url)
    params["dbname"] = "postgres"
    return make_conninfo(**params)


def _url_for(url: str, dbname: str) -> str:
    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture
def fresh_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    base = os.environ["DATABASE_URL"]
    admin = _admin_url(base)
    name = f"fr_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = _url_for(base, name)
    try:
        env = {**os.environ, "DATABASE_URL": url}
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "migrate.py")], env=env, capture_output=True, text=True
        )
        assert done.returncode == 0, done.stdout + done.stderr
        monkeypatch.setenv("DATABASE_URL", url)
        yield url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _ingest(path: Path) -> int:
    from pipeline import ingest_daily

    return ingest_daily.main(["--file", str(path)])


def _scalar(url: str, query: str, params: tuple = ()) -> object:
    with psycopg.connect(url) as conn:
        row = conn.execute(query, params).fetchone()
        return row[0] if row else None


def _rows(url: str, query: str, params: tuple = ()) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(query, params).fetchall()


def _snapshot(url: str) -> dict[str, object]:
    """Row counts of every data table plus content checksums of ts.nav and ref.scheme."""
    snap: dict[str, object] = {}
    for table in ("ts.nav", "ref.scheme", "raw.quarantine", "raw.quarantine_item", "raw.nav_audit"):
        snap[f"count {table}"] = _scalar(url, f"SELECT count(*) FROM {table}")
    snap["checksum ts.nav"] = _scalar(
        url,
        """SELECT md5(coalesce(string_agg(concat_ws('|', scheme_code, nav_date, nav, source, run_id, ingested_at),
                                          ',' ORDER BY scheme_code, nav_date), ''))
             FROM ts.nav""",
    )
    snap["checksum ref.scheme"] = _scalar(
        url, "SELECT md5(coalesce(string_agg(s::text, ',' ORDER BY scheme_code), '')) FROM ref.scheme s"
    )
    return snap


def _last_run(url: str) -> dict[str, object]:
    with psycopg.connect(url) as conn:
        cur = conn.execute(
            """SELECT status, rows_read, rows_loaded, rows_unchanged, rows_corrected, rows_quarantined, rows_skipped
                 FROM raw.ingest_runs ORDER BY run_id DESC LIMIT 1"""
        )
        names = [c.name for c in cur.description]
        return dict(zip(names, cur.fetchone(), strict=True))


def test_migrations_are_idempotent(fresh_db):
    env = {**os.environ, "DATABASE_URL": fresh_db}
    again = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "migrate.py")], env=env, capture_output=True, text=True
    )
    assert again.returncode == 0, again.stdout + again.stderr
    assert _scalar(fresh_db, "SELECT count(*) FROM raw.schema_migrations WHERE version = '001'") == 1


def test_ingesting_same_file_twice_changes_nothing(fresh_db):
    assert _ingest(DAILY) == 0
    first_run = _last_run(fresh_db)
    assert first_run["status"] == "success"
    assert first_run["rows_read"] == 20
    assert first_run["rows_loaded"] > 0
    after_first = _snapshot(fresh_db)

    assert _ingest(DAILY) == 0
    second_run = _last_run(fresh_db)
    assert second_run["status"] == "success"
    assert second_run["rows_read"] == 20
    assert second_run["rows_loaded"] == 0
    assert second_run["rows_corrected"] == 0
    assert second_run["rows_unchanged"] == first_run["rows_loaded"]
    assert _snapshot(fresh_db) == after_first


def test_zero_nav_row_is_quarantined(fresh_db):
    assert _ingest(DAILY) == 0
    # 108694 BANDHAN LIQUID Fund, NAV 0 on 02-Oct-2008.
    assert _scalar(fresh_db, "SELECT count(*) FROM ts.nav WHERE scheme_code = 108694") == 0
    q = _rows(
        fresh_db,
        "SELECT nav_date::text, nav_text, reason, resolution FROM raw.quarantine WHERE scheme_code = 108694",
    )
    assert len(q) == 1
    nav_date, nav_text, reason, resolution = q[0]
    assert (nav_date, nav_text) == ("2008-10-02", "0")
    assert reason
    assert resolution is None  # open for human review, not silently resolved
    items = _rows(
        fresh_db,
        "SELECT reason, resolution FROM raw.quarantine_item WHERE scheme_code = 108694",
    )
    assert items == [(reason, None)]  # one open item for a person
    assert _last_run(fresh_db)["rows_quarantined"] >= 1


def test_offline_backfill_of_2006_sample_skips_five_non_numeric_rows(fresh_db, tmp_path):
    from pipeline import backfill

    file_dir = tmp_path / "history"
    file_dir.mkdir()
    shutil.copy(HIST_2006, file_dir / "2006-04-03_2006-04-04.txt")
    args = ["--start", "2006-04-03", "--end", "2006-04-04", "--window-days", "2", "--sleep", "0"]
    args += ["--file-dir", str(file_dir)]
    rc = backfill.main(args)
    assert rc == 0
    run = _last_run(fresh_db)
    assert run["status"] == "success"
    assert run["rows_read"] == 14
    assert run["rows_skipped"] == 5
    assert run["rows_loaded"] == 9
    stored = {r[0] for r in _rows(fresh_db, "SELECT DISTINCT scheme_code FROM ts.nav")}
    assert stored.isdisjoint({103063, 103273, 102680, 102842})
    assert _scalar(fresh_db, "SELECT nav::text FROM ts.nav WHERE scheme_code = 102652 AND nav_date = '2006-04-04'") == (
        "11.73800000"
    )

    # Re-running the same window is a no-op (resume logic) and loads nothing new.
    before = _snapshot(fresh_db)
    assert backfill.main(args) == 0
    assert _snapshot(fresh_db) == before


def test_changed_nav_on_reingest_writes_audit_row(fresh_db, tmp_path):
    assert _ingest(DAILY) == 0
    original = DAILY.read_text(encoding="utf-8")
    old_line = "119528;INF209K01YY7;-;Aditya Birla Sun Life Large Cap Fund;Direct Plan;GROWTH;609.89;16-Dec-2026"
    assert old_line in original
    changed = tmp_path / "navall_changed.txt"
    changed.write_bytes(original.replace(old_line, old_line.replace(";609.89;", ";609.95;")).encode("utf-8"))

    assert _ingest(changed) == 0
    run = _last_run(fresh_db)
    assert run["rows_corrected"] == 1
    assert run["rows_loaded"] == 0

    audit = _rows(
        fresh_db, "SELECT scheme_code, nav_date::text, old_nav, new_nav, run_id FROM raw.nav_audit ORDER BY id"
    )
    assert len(audit) == 1
    code, nav_date, old_nav, new_nav, run_id = audit[0]
    assert (code, nav_date) == (119528, "2026-12-16")
    assert old_nav == Decimal("609.89")
    assert new_nav == Decimal("609.95")
    assert run_id == _scalar(fresh_db, "SELECT max(run_id) FROM raw.ingest_runs")
    assert _scalar(fresh_db, "SELECT nav FROM ts.nav WHERE scheme_code = 119528 AND nav_date = '2026-12-16'") == (
        Decimal("609.95")
    )
