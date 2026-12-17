"""pipeline.nightly_metrics end to end against a real PostgreSQL database: engine.compute as a child process, then
every CSV stored in the calc tables (db/005) in one transaction.

Skipped when DATABASE_URL is not set. Each test creates a fresh database, applies migrations 001 to 005, loads the
fixed NAV set of tests/unit/test_engine_compute.py into ts.nav and one AMFI report date into raw.amfi_performance.
Every figure compared here comes from running engine.compute; nothing is typed in.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL is not set")

psycopg = pytest.importorskip("psycopg")
from psycopg import sql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

from engine import compute  # noqa: E402
from pipeline import nightly_metrics, store_metrics  # noqa: E402
from tests.unit.test_engine_compute import write_navs  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
RUN_DATE = date(2024, 12, 16)  # the NAV set's last date; 104 stopped on 2024-10-31
AMFI_DATE = date(2024, 12, 13)
AMFI_CODES = (101, 102, 104, 999)  # 999 is not in ref.scheme: left out
CALC_TABLES = ("metric_latest", "metric_history", "metric_snapshot", "metric_audit")


def _url_for(url: str, dbname: str) -> str:
    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture
def db_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[str]:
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
        navs = write_navs(tmp_path / "navs.csv")
        with navs.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        codes = sorted({int(r["scheme_code"]) for r in rows})
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO ref.scheme (scheme_code, scheme_name) VALUES (%s, %s)", [(c, f"S{c}") for c in codes]
            )
            cur.execute("INSERT INTO raw.ingest_runs (job, status) VALUES ('test', 'success') RETURNING run_id")
            run_id = cur.fetchone()[0]
            with cur.copy("COPY ts.nav (scheme_code, nav_date, nav, source, run_id) FROM STDIN") as copy:
                for r in rows:
                    copy.write_row((int(r["scheme_code"]), r["nav_date"], r["nav"], "history", run_id))
            cur.executemany(
                "INSERT INTO raw.amfi_performance (report_date, scheme_code, plan, raw_record, first_run_id, run_id)"
                " VALUES (%s, %s, 'as_listed', %s, %s, %s)",
                [(AMFI_DATE, c, json.dumps({"code": c}), run_id, run_id) for c in AMFI_CODES],
            )
        monkeypatch.setenv("DATABASE_URL", url)
        yield url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def dump(url: str) -> dict[str, list[tuple]]:
    with psycopg.connect(url) as conn:
        return {t: conn.execute(f"SELECT * FROM calc.{t} ORDER BY 1, 2, 3, 4").fetchall() for t in CALC_TABLES}


def metrics_runs(url: str) -> list[dict[str, object]]:
    with psycopg.connect(url) as conn:
        cur = conn.execute("SELECT * FROM raw.ingest_runs WHERE job = 'metrics' ORDER BY run_id")
        names = [d.name for d in cur.description]
        return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def check_identity(run: dict[str, object]) -> None:
    parts = ("rows_loaded", "rows_corrected", "rows_unchanged", "rows_skipped", "rows_quarantined")
    assert run["rows_read"] == sum(int(run[k]) for k in parts), run
    assert run["rows_read"] > 0


def nav_le(url: str, code: int, day: date) -> date | None:
    with psycopg.connect(url) as conn:
        return conn.execute(
            "SELECT max(nav_date) FROM ts.nav WHERE scheme_code = %s AND nav_date <= %s", (code, day)
        ).fetchone()[0]


# --- 1. Re-running the same night changes nothing --------------------------------------------------------------


@pytest.mark.parametrize("run_date", [RUN_DATE, date(2024, 12, 5)], ids=["month_end_done", "month_end_window"])
def test_rerunning_the_night_changes_nothing(db_url: str, run_date: date) -> None:
    assert nightly_metrics.run(run_date=run_date) == 0
    first = dump(db_url)
    assert first["metric_latest"] and first["metric_history"] and not first["metric_audit"]
    assert nightly_metrics.run(run_date=run_date) == 0
    second = dump(db_url)

    runs = metrics_runs(db_url)
    assert [r["status"] for r in runs] == ["success", "success"]
    for r in runs:
        check_identity(r)
    assert runs[0]["rows_loaded"] == runs[0]["rows_read"] - runs[0]["rows_skipped"]
    assert (runs[1]["rows_loaded"], runs[1]["rows_corrected"]) == (0, 0)
    assert runs[1]["rows_unchanged"] == runs[1]["rows_read"] - runs[1]["rows_skipped"]
    # inside its 7-day window the month-end is recomputed (and found unchanged); after it, it is not recomputed
    recomputed = "month_end:2024-11-30" in str(runs[1]["notes"])
    assert recomputed is (run_date == date(2024, 12, 5))

    assert second["metric_latest"] == first["metric_latest"]
    assert second["metric_history"] == first["metric_history"]
    assert second["metric_audit"] == []
    # a snapshot recomputed inside its 7-day window records the newer run; its identity and first run stay
    assert [(r[0], r[1], r[2], r[3], r[4]) for r in second["metric_snapshot"]] == [
        (r[0], r[1], r[2], r[3], r[4]) for r in first["metric_snapshot"]
    ]


# --- 5. Month-end and AMFI-date snapshots ---------------------------------------------------------------------------


def test_snapshots_use_each_schemes_last_nav_and_amfi_date(db_url: str) -> None:
    assert nightly_metrics.run(run_date=RUN_DATE) == 0
    with psycopg.connect(db_url) as conn:
        snaps = conn.execute("SELECT snapshot_date, kind, rows_stored FROM calc.metric_snapshot ORDER BY 1").fetchall()
        hist = conn.execute(
            "SELECT scheme_code, metric, as_of, last_nav_date FROM calc.metric_history ORDER BY 1, 2, 3"
        ).fetchall()
    month_end = date(2024, 11, 30)
    assert [(d, k) for d, k, _ in snaps] == [(month_end, "month_end"), (AMFI_DATE, "amfi")]

    me_rows = [r for r in hist if r[2] <= month_end]
    amfi_rows = [r for r in hist if r[2] == AMFI_DATE]
    assert len(me_rows) + len(amfi_rows) == len(hist)
    assert dict((k, n) for _, k, n in snaps) == {"month_end": len(me_rows), "amfi": len(amfi_rows)}

    # month-end: every scheme's own last NAV on or before 2024-11-30 (104 stopped on 2024-10-31)
    for code, _metric, as_of, last in me_rows:
        assert as_of == last == nav_le(db_url, code, month_end), (code, as_of)
    assert {r[2] for r in me_rows if r[0] == 104} == {date(2024, 10, 31)}

    # AMFI date: fixed as_of, only the schemes AMFI listed that we hold, only the reconciliation metrics
    assert {r[0] for r in amfi_rows} == {101, 102, 104}
    assert {r[1] for r in amfi_rows} <= set(nightly_metrics.RECONCILIATION_METRICS)
    for code, _metric, _as_of, last in amfi_rows:
        assert last == nav_le(db_url, code, AMFI_DATE)


# --- 9. Stored NUMERIC equals the engine CSV text --------------------------------------------------------------------


def test_stored_latest_rows_equal_the_engine_csv(db_url: str, tmp_path: Path) -> None:
    assert nightly_metrics.run(run_date=RUN_DATE) == 0
    run_id = metrics_runs(db_url)[0]["run_id"]
    out = tmp_path / "engine.csv"
    args = ["--as-of", RUN_DATE.isoformat(), "--run-date", RUN_DATE.isoformat(), "--run-id", str(run_id)]
    assert compute.main([*args, "--out", str(out)]) == 0
    with out.open(encoding="utf-8") as f:
        engine_rows = {(int(r["scheme_code"]), r["metric"]): r for r in csv.DictReader(f)}
    with psycopg.connect(db_url) as conn:
        cur = conn.execute(
            "SELECT scheme_code, metric, as_of::text, value::text, reason, metrics_version, run_id::text,"
            " total_invested::text, final_value::text, gain::text, inactive FROM calc.metric_latest"
        )
        stored = {(r[0], r[1]): r for r in cur.fetchall()}
    assert stored.keys() == engine_rows.keys()
    numeric = ("value", "total_invested", "final_value", "gain")
    for key, s in stored.items():
        e = engine_rows[key]
        _, _, as_of, value, reason, version, rid, invested, final, gain, inactive = s
        assert (as_of, reason or "", version, rid) == (e["as_of"], e["reason"], e["metrics_version"], e["run_id"])
        assert inactive == (e["inactive"] == "true")
        for name, got in zip(numeric, (value, invested, final, gain), strict=True):
            text = e[name]
            if text == "":
                assert got is None, (key, name)
                continue
            assert Decimal(got) == Decimal(text), (key, name, got, text)
            if "e" not in text.lower() and text != "-0.0":
                assert got == text, (key, name, got, text)


# --- 7. One transaction; an engine failure fails the run ------------------------------------------------------------


def assert_failed_with_nothing_stored(url: str, words: str) -> None:
    assert dump(url) == {t: [] for t in CALC_TABLES}
    runs = metrics_runs(url)
    assert len(runs) == 1 and runs[0]["status"] == "failed", runs
    assert words in str(runs[0]["error"])


def test_failing_snapshot_load_stores_nothing(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real_load = store_metrics.load

    def load_then_fail_snapshots(conn, run_id, csv_path, run_date, label, snapshot=None):  # type: ignore[no-untyped-def]
        res = real_load(conn, run_id, csv_path, run_date, label, snapshot)  # really written, inside the night's txn
        if snapshot is not None:
            raise store_metrics.MetricsFileError(f"test: refusing {snapshot}")
        return res

    monkeypatch.setattr(store_metrics, "load", load_then_fail_snapshots)
    with pytest.raises(store_metrics.MetricsFileError):
        nightly_metrics.run(run_date=RUN_DATE)
    assert_failed_with_nothing_stored(db_url, "test: refusing")


def test_engine_failure_marks_the_run_failed(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nightly_metrics, "ENGINE_MODULE", "engine.no_such_module")
    with pytest.raises(nightly_metrics.EngineError):
        nightly_metrics.run(run_date=RUN_DATE)
    assert_failed_with_nothing_stored(db_url, "exited with code")


def test_engine_failure_on_a_snapshot_stores_not_even_the_latest(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real = nightly_metrics._snapshot_command

    def broken(snap, out, run_id, schemes):  # type: ignore[no-untyped-def]
        cmd = real(snap, out, run_id, schemes)
        return [*cmd, "--no-such-option"]

    monkeypatch.setattr(nightly_metrics, "_snapshot_command", broken)
    with pytest.raises(nightly_metrics.EngineError):
        nightly_metrics.run(run_date=RUN_DATE)
    assert_failed_with_nothing_stored(db_url, "exited with code")
