"""engine.compute against a real PostgreSQL database: the DB path equals the CSV path, and the connection is read-only.

Skipped when DATABASE_URL is not set. Each test creates a fresh, uniquely named database on the same server, applies
the migrations with scripts/migrate.py, loads a fixed NAV set into ts.nav, and drops the database at the end.
"""

from __future__ import annotations

import csv
import hashlib
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL is not set")

psycopg = pytest.importorskip("psycopg")
from psycopg import sql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

from engine import compute  # noqa: E402
from tests.unit.test_engine_compute import AS_OF, RUN_DATE, write_navs  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
#: --run-date pinned so no output depends on the clock (§0.6 inactive mark).
PINNED = ["--as-of", AS_OF, "--run-date", RUN_DATE]


def _url_for(url: str, dbname: str) -> str:
    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture
def fresh_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    base = os.environ["DATABASE_URL"]
    admin = _url_for(base, "postgres")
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


@pytest.fixture
def loaded_db(fresh_db: str, tmp_path: Path) -> tuple[str, Path]:
    """The fixed NAV set of the unit tests loaded into ts.nav, plus a scheme with no NAVs at all."""
    navs = write_navs(tmp_path / "navs.csv")
    with navs.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    codes = sorted({int(r["scheme_code"]) for r in rows} | {108})
    with psycopg.connect(fresh_db) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO ref.scheme (scheme_code, scheme_name) VALUES (%s, %s)", [(c, f"Scheme {c}") for c in codes]
            )
            cur.execute("INSERT INTO raw.ingest_runs (job, status) VALUES ('test', 'success') RETURNING run_id")
            run_id = cur.fetchone()[0]
            with cur.copy("COPY ts.nav (scheme_code, nav_date, nav, source, run_id) FROM STDIN") as copy:
                for r in rows:
                    copy.write_row((int(r["scheme_code"]), r["nav_date"], r["nav"], "history", run_id))
    return fresh_db, navs


def _db_snapshot(url: str) -> str:
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT scheme_code, nav_date, nav, source, run_id, ingested_at FROM ts.nav ORDER BY scheme_code, nav_date"
        ).fetchall()
        runs = conn.execute("SELECT * FROM raw.ingest_runs ORDER BY run_id").fetchall()
    return hashlib.sha256(repr((rows, runs)).encode()).hexdigest()


def test_db_path_equals_csv_path(loaded_db: tuple[str, Path], tmp_path: Path) -> None:
    url, navs = loaded_db
    for chunk in ("1000", "2"):
        db_out, csv_out = tmp_path / f"db{chunk}.csv", tmp_path / f"csv{chunk}.csv"
        assert compute.main([*PINNED, "--out", str(db_out), "--run-id", "r", "--chunk", chunk]) == 0
        assert (
            compute.main([*PINNED, "--navs", str(navs), "--out", str(csv_out), "--run-id", "r", "--chunk", chunk]) == 0
        )
        assert db_out.read_bytes() == csv_out.read_bytes()
        assert len(db_out.read_bytes().splitlines()) > 1
        # the 1.3.0 columns come through the DB path too: 104 (last NAV 2024-10-31) is the one inactive scheme
        with db_out.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert list(rows[0]) == compute.OUTPUT_COLUMNS
        assert {r["scheme_code"] for r in rows if r["inactive"] == "true"} == {"104"}
        assert any(r["total_invested"] != "" for r in rows)


def test_db_path_fixed_as_of_and_scheme_filter(loaded_db: tuple[str, Path], tmp_path: Path) -> None:
    url, navs = loaded_db
    args = [*PINNED, "--run-id", "r", "--fixed-as-of", "--schemes", "104", "101", "108"]
    assert compute.main([*args, "--out", str(tmp_path / "db.csv")]) == 0
    assert compute.main([*args, "--navs", str(navs), "--out", str(tmp_path / "csv.csv")]) == 0
    assert (tmp_path / "db.csv").read_bytes() == (tmp_path / "csv.csv").read_bytes()


def test_db_run_is_idempotent_and_writes_nothing(loaded_db: tuple[str, Path], tmp_path: Path) -> None:
    url, _ = loaded_db
    before = _db_snapshot(url)
    assert compute.main([*PINNED, "--out", str(tmp_path / "a.csv")]) == 0
    assert compute.main([*PINNED, "--out", str(tmp_path / "b.csv")]) == 0
    assert (tmp_path / "a.csv").read_bytes() == (tmp_path / "b.csv").read_bytes()
    assert _db_snapshot(url) == before


def test_db_connection_is_read_only(loaded_db: tuple[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    url, _ = loaded_db
    opened: list[psycopg.Connection] = []
    real_connect = psycopg.connect

    def spy(*args: object, **kwargs: object) -> psycopg.Connection:
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(psycopg, "connect", spy)
    panels = compute.db_panels(url, date.fromisoformat(AS_OF), None, 2)
    first = next(panels)
    assert len(first.codes) > 0
    assert len(opened) == 1
    conn = opened[0]
    assert conn.read_only is True
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        conn.execute("DELETE FROM ts.nav WHERE scheme_code = 101")
    panels.close()
    assert conn.closed
    monkeypatch.setattr(psycopg, "connect", real_connect)
    with real_connect(url) as check:
        assert check.execute("SELECT count(*) FROM ts.nav WHERE scheme_code = 101").fetchone()[0] > 0
