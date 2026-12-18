"""pipeline.store_metrics against a real PostgreSQL database (db/005, calc schema).

Skipped when DATABASE_URL is not set. Each test creates a fresh, uniquely named database on the same server, applies
migrations 001 to 005 with scripts/migrate.py, loads a small fixed NAV set into ts.nav, and drops the database at the
end. The metric CSVs are written by hand in the engine.compute 1.3.0 layout; their values are labels, not computed
figures: this file tests storage, not formulas.

Fixed NAV dates (ts.nav):

- 201: 2026-11-26, 2026-11-27, 2026-12-01, 2026-12-09, 2026-12-10 (no NAV on 2026-11-30: its November month-end
  is 2026-11-27).
- 202: 2026-11-30, 2026-12-03 (last NAV 2026-12-03: 7 days before 2026-12-10, 8 days before 2026-12-11).
- 203: 2026-10-28 only (stopped publishing).
- 204: in ref.scheme with no NAV at all.
"""

from __future__ import annotations

import os
import re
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

from pipeline import store_metrics  # noqa: E402
from pipeline.store_metrics import MetricsFileError, Snapshot  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
HEADER = (
    "scheme_code",
    "metric",
    "as_of",
    "value",
    "reason",
    "metrics_version",
    "run_id",
    "total_invested",
    "final_value",
    "gain",
    "inactive",
)
NAVS = {
    201: ["2026-11-26", "2026-11-27", "2026-12-01", "2026-12-09", "2026-12-10"],
    202: ["2026-11-30", "2026-12-03"],
    203: ["2026-10-28"],
    204: [],
}
D10 = date(2026, 12, 10)
D11 = date(2026, 12, 11)
CALC_TABLES = ("metric_latest", "metric_history", "metric_snapshot", "metric_audit")


def _url_for(url: str, dbname: str) -> str:
    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture
def db_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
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
        with psycopg.connect(url, autocommit=True) as conn:
            assert {r[0] for r in conn.execute("SELECT version FROM raw.schema_migrations")} >= {"005"}
            run_id = conn.execute(
                "INSERT INTO raw.ingest_runs (job, status) VALUES ('test', 'success') RETURNING run_id"
            ).fetchone()[0]
            for code, days in NAVS.items():
                conn.execute("INSERT INTO ref.scheme (scheme_code, scheme_name) VALUES (%s, %s)", (code, f"S{code}"))
                for i, d in enumerate(days):
                    conn.execute(
                        "INSERT INTO ts.nav (scheme_code, nav_date, nav, source, run_id) VALUES (%s, %s, %s, %s, %s)",
                        (code, d, Decimal("10.0000") + i, "history", run_id),
                    )
        monkeypatch.setenv("DATABASE_URL", url)
        yield url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def row(
    code: int,
    metric: str,
    as_of: str,
    value: str = "0.1",
    reason: str = "",
    version: str = "1.3.0",
    run_id: str = "r1",
    totals: tuple[str, str, str] = ("", "", ""),
    inactive: str = "false",
) -> list[str]:
    return [str(code), metric, as_of, value, reason, version, run_id, *totals, inactive]


def write_csv(path: Path, rows: list[list[str]], header: tuple[str, ...] = HEADER) -> Path:
    path.write_text("\n".join(",".join(r) for r in [list(header), *rows]) + "\n", encoding="utf-8")
    return path


def dump(url: str) -> dict[str, list[tuple]]:
    """Every row of every calc table, every column, in key order."""
    with psycopg.connect(url) as conn:
        return {t: conn.execute(f"SELECT * FROM calc.{t} ORDER BY 1, 2, 3, 4").fetchall() for t in CALC_TABLES}


def last_run(url: str) -> dict[str, object]:
    with psycopg.connect(url) as conn:
        cur = conn.execute("SELECT * FROM raw.ingest_runs WHERE job = 'metrics' ORDER BY run_id DESC LIMIT 1")
        names = [d.name for d in cur.description]
        r = cur.fetchone()
    assert r is not None
    return dict(zip(names, r, strict=True))


def counts(run: dict[str, object]) -> tuple[int, int, int, int, int]:
    """(read, loaded, corrected, unchanged, skipped); also checks the identity read = the other four."""
    c = tuple(int(run[k]) for k in ("rows_read", "rows_loaded", "rows_corrected", "rows_unchanged", "rows_skipped"))
    assert c[0] == c[1] + c[2] + c[3] + c[4], run
    assert run["rows_quarantined"] == 0
    return c  # type: ignore[return-value]


def store(path: Path, run_date: date | None = D10, snapshot: Snapshot | None = None) -> None:
    assert store_metrics.run(path, run_date=run_date, snapshot=snapshot) == 0


def latest(url: str) -> dict[tuple[int, str], tuple]:
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT scheme_code, metric, as_of, value::text, reason, inactive, metrics_version FROM calc.metric_latest"
        ).fetchall()
    return {(r[0], r[1]): r[2:] for r in rows}


SIP_TOTALS = ("120000.0", "131250.5", "11250.5")


# --- 1. Re-running the same night changes nothing --------------------------------------------------------------


def test_rerun_of_same_latest_file_changes_nothing_and_counts_add_up(db_url: str, tmp_path: Path) -> None:
    f = write_csv(
        tmp_path / "latest.csv",
        [
            row(201, "cagr_1y", "2026-12-10", "0.125"),
            row(201, "sip_xirr_1y", "2026-12-10", "0.0931", totals=SIP_TOTALS),
            row(201, "abs_1w", "2026-12-09", "0.01"),  # not 201's last NAV date: skipped
            row(202, "cagr_1y", "2026-12-03", "", "insufficient_history"),
        ],
    )
    store(f)
    assert counts(last_run(db_url)) == (4, 3, 0, 0, 1)
    assert last_run(db_url)["status"] == "success"
    first = dump(db_url)
    assert len(first["metric_latest"]) == 3 and not first["metric_audit"] and not first["metric_history"]

    store(f)
    assert counts(last_run(db_url)) == (4, 0, 0, 3, 1)
    assert dump(db_url) == first  # not even updated_at or run_id moved


def test_rerun_of_same_snapshot_changes_nothing(db_url: str, tmp_path: Path) -> None:
    f = write_csv(
        tmp_path / "me.csv",
        [row(201, "cagr_1y", "2026-11-27", "0.2"), row(202, "cagr_1y", "2026-11-30", "0.3")],
    )
    snap = Snapshot("month_end", date(2026, 11, 30))
    store(f, None, snap)
    assert counts(last_run(db_url)) == (2, 2, 0, 0, 0)
    before = dump(db_url)
    store(f, None, snap)
    assert counts(last_run(db_url)) == (2, 0, 0, 2, 0)
    after = dump(db_url)
    # the snapshot row records the newer run; nothing else changes
    assert after["metric_history"] == before["metric_history"]
    assert after["metric_latest"] == before["metric_latest"] == []
    assert after["metric_audit"] == []
    assert [r[:4] for r in after["metric_snapshot"]] == [r[:4] for r in before["metric_snapshot"]]


# --- 2. metric_latest never moves backwards -----------------------------------------------------------------------


def test_latest_skips_rows_that_are_not_the_last_nav_date(db_url: str, tmp_path: Path) -> None:
    store(write_csv(tmp_path / "a.csv", [row(201, "cagr_1y", "2026-12-10", "0.125")]))
    before = dump(db_url)
    # an older NAV date (a replay) and a fixed-date row on a day with no NAV: neither is 201's last NAV date
    older = write_csv(
        tmp_path / "b.csv",
        [
            row(201, "cagr_1y", "2026-12-09", "0.5"),
            row(201, "cagr_3y", "2026-12-05", "0.5", inactive="true"),  # last NAV on or before: 2026-12-01, 9 days
        ],
    )
    store(older)
    assert counts(last_run(db_url)) == (2, 0, 0, 0, 2)
    assert dump(db_url) == before


def test_latest_does_not_take_an_older_as_of_even_when_it_is_now_the_last_nav(db_url: str, tmp_path: Path) -> None:
    store(write_csv(tmp_path / "a.csv", [row(201, "cagr_1y", "2026-12-10", "0.125")]))
    before = dump(db_url)
    with psycopg.connect(db_url, autocommit=True) as conn:  # 201's last NAV in ts.nav is now 2026-12-09
        conn.execute("DELETE FROM ts.nav WHERE scheme_code = 201 AND nav_date = '2026-12-10'")
    store(write_csv(tmp_path / "b.csv", [row(201, "cagr_1y", "2026-12-09", "0.5")]))
    # refused, and the stored row (newer as_of, other value) differs from it: skipped, not "unchanged"
    assert counts(last_run(db_url)) == (1, 0, 0, 0, 1)
    assert dump(db_url) == before


# --- 3. Audit: same-as_of changes only -----------------------------------------------------------------------------


def test_same_as_of_change_is_audited_newer_as_of_is_not(db_url: str, tmp_path: Path) -> None:
    store(write_csv(tmp_path / "a.csv", [row(201, "cagr_1y", "2026-12-10", "0.125")]))
    # a NAV correction: same as_of, new value
    store(write_csv(tmp_path / "b.csv", [row(201, "cagr_1y", "2026-12-10", "0.126")]))
    assert counts(last_run(db_url)) == (1, 0, 1, 0, 0)
    audit = dump(db_url)["metric_audit"]
    assert len(audit) == 1
    with psycopg.connect(db_url) as conn:
        src, old_value, old_as_of = conn.execute(
            "SELECT source_table, old_row->>'value', old_row->>'as_of' FROM calc.metric_audit"
        ).fetchone()
    assert (src, old_value, old_as_of) == ("metric_latest", "0.125", "2026-12-10")
    assert latest(db_url)[(201, "cagr_1y")][:2] == (date(2026, 12, 10), "0.126")

    # a new NAV day: the row moves to the newer as_of without an audit row
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO ts.nav (scheme_code, nav_date, nav, source, run_id) "
            "SELECT 201, '2026-12-11', 20, 'history', min(run_id) FROM raw.ingest_runs"
        )
    store(write_csv(tmp_path / "c.csv", [row(201, "cagr_1y", "2026-12-11", "0.2")]), D11)
    assert counts(last_run(db_url)) == (1, 1, 0, 0, 0)
    assert len(dump(db_url)["metric_audit"]) == 1
    assert latest(db_url)[(201, "cagr_1y")][:2] == (date(2026, 12, 11), "0.2")


@pytest.mark.parametrize(
    ("second", "run_date"),
    [
        (row(202, "cagr_1y", "2026-12-03", "0.1", inactive="true"), D11),  # inactive flip only
        (row(202, "cagr_1y", "2026-12-03", "0.1", version="1.4.0"), D10),  # new rulebook version only
        (row(202, "cagr_1y", "2026-12-03", "", "stale_start"), D10),  # value -> reason
    ],
    ids=["inactive_flip", "new_version", "value_to_reason"],
)
def test_other_same_as_of_changes_are_audited(db_url: str, tmp_path: Path, second: list[str], run_date: date) -> None:
    store(write_csv(tmp_path / "a.csv", [row(202, "cagr_1y", "2026-12-03", "0.1")]))
    store(write_csv(tmp_path / "b.csv", [second]), run_date)
    assert counts(last_run(db_url)) == (1, 0, 1, 0, 0)
    d = dump(db_url)
    assert len(d["metric_audit"]) == 1 and len(d["metric_latest"]) == 1


def test_history_change_is_audited(db_url: str, tmp_path: Path) -> None:
    snap = Snapshot("month_end", date(2026, 11, 30))
    store(write_csv(tmp_path / "a.csv", [row(201, "cagr_1y", "2026-11-27", "0.2")]), None, snap)
    store(write_csv(tmp_path / "b.csv", [row(201, "cagr_1y", "2026-11-27", "0.25")]), None, snap)
    assert counts(last_run(db_url)) == (1, 0, 1, 0, 0)
    with psycopg.connect(db_url) as conn:
        audit = conn.execute("SELECT source_table, old_row->>'value' FROM calc.metric_audit").fetchall()
        value = conn.execute("SELECT value::text FROM calc.metric_history").fetchall()
    assert audit == [("metric_history", "0.2")]
    assert value == [("0.25",)]


# --- 4. Inactive: 7 days active, 8 days inactive; a mismatch stores nothing -----------------------------------------


@pytest.mark.parametrize(("run_date", "inactive"), [(D10, "false"), (D11, "true")], ids=["7_days", "8_days"])
def test_inactive_boundary_is_accepted(db_url: str, tmp_path: Path, run_date: date, inactive: str) -> None:
    store(write_csv(tmp_path / "a.csv", [row(202, "cagr_1y", "2026-12-03", inactive=inactive)]), run_date)
    assert latest(db_url)[(202, "cagr_1y")][3] is (inactive == "true")


@pytest.mark.parametrize(("run_date", "inactive"), [(D10, "true"), (D11, "false")], ids=["7_days", "8_days"])
def test_inactive_disagreeing_with_run_date_is_rejected(
    db_url: str, tmp_path: Path, run_date: date, inactive: str
) -> None:
    f = write_csv(
        tmp_path / "a.csv",
        [row(201, "cagr_1y", "2026-12-10"), row(202, "cagr_1y", "2026-12-03", inactive=inactive)],
    )
    with pytest.raises(MetricsFileError, match="inactive does not match"):
        store(f, run_date)
    assert_nothing_stored(db_url)


def assert_nothing_stored(url: str) -> None:
    assert dump(url) == {t: [] for t in CALC_TABLES}
    run = last_run(url)
    assert run["status"] == "failed" and run["error"], run


# --- 5. Month-end snapshots ---------------------------------------------------------------------------------------


def test_month_end_snapshot_stores_each_schemes_last_nav_in_the_month(db_url: str, tmp_path: Path) -> None:
    f = write_csv(
        tmp_path / "me.csv",
        [
            row(201, "cagr_1y", "2026-11-27", "0.2"),
            row(202, "cagr_1y", "2026-11-30", "0.3"),
            row(203, "cagr_1y", "2026-10-28", "0.4", inactive="true"),  # 33 days before 2026-11-30
        ],
    )
    store(f, None, Snapshot("month_end", date(2026, 11, 30)))
    with psycopg.connect(db_url) as conn:
        hist = conn.execute("SELECT scheme_code, as_of, last_nav_date FROM calc.metric_history ORDER BY 1").fetchall()
        snap = conn.execute(
            "SELECT snapshot_date, kind, metrics_version, rows_stored FROM calc.metric_snapshot"
        ).fetchall()
    assert hist == [
        (201, date(2026, 11, 27), date(2026, 11, 27)),
        (202, date(2026, 11, 30), date(2026, 11, 30)),
        (203, date(2026, 10, 28), date(2026, 10, 28)),
    ]
    assert snap == [(date(2026, 11, 30), "month_end", "1.3.0", 3)]


def test_month_end_row_not_on_a_nav_date_is_rejected(db_url: str, tmp_path: Path) -> None:
    f = write_csv(tmp_path / "me.csv", [row(201, "cagr_1y", "2026-11-29", "0.2")])  # last NAV on or before: 11-27
    with pytest.raises(MetricsFileError, match="month-end row"):
        store(f, None, Snapshot("month_end", date(2026, 11, 30)))
    assert_nothing_stored(db_url)


def test_month_end_row_on_an_earlier_nav_date_of_the_month_is_rejected(db_url: str, tmp_path: Path) -> None:
    """2026-11-26 is a NAV date of 201, but not its last NAV in November (2026-11-27). A month-end snapshot is
    engine.compute --as-of <month end>, so each row's as_of must be the scheme's last NAV on or before that day
    (db/005: "each scheme's as_of is its last NAV date on or before that day"). Storing 2026-11-26 would make the
    month-end reader return a figure that is not the month-end figure."""
    f = write_csv(tmp_path / "me.csv", [row(201, "cagr_1y", "2026-11-26", "0.2")])
    with pytest.raises(MetricsFileError):
        store(f, None, Snapshot("month_end", date(2026, 11, 30)))
    assert_nothing_stored(db_url)


@pytest.mark.parametrize("day", ["2026-11-29", "2026-12-01", "2026-02-28x"])
def test_month_end_date_that_is_not_a_last_day_is_refused(day: str) -> None:
    with pytest.raises(SystemExit):
        store_metrics.main(["--csv", "unused.csv", "--snapshot", f"month_end:{day}"])
    if day == "2026-11-29":
        with pytest.raises(ValueError, match="last day of a month"):
            Snapshot("month_end", date(2026, 11, 29))
    Snapshot("month_end", date(2028, 2, 29))  # leap-year month end is accepted


def test_shared_history_row_is_not_rewritten_by_a_later_snapshot(db_url: str, tmp_path: Path) -> None:
    """203 stopped on 2026-10-28: the same history row serves October and November. Loading November (where 203 is
    inactive) must not rewrite the row October stored."""
    store(
        write_csv(tmp_path / "oct.csv", [row(203, "cagr_1y", "2026-10-28", "0.4", run_id="oct")]),
        None,
        Snapshot("month_end", date(2026, 10, 31)),
    )
    before = dump(db_url)["metric_history"]
    store(
        write_csv(tmp_path / "nov.csv", [row(203, "cagr_1y", "2026-10-28", "0.4", run_id="nov", inactive="true")]),
        None,
        Snapshot("month_end", date(2026, 11, 30)),
    )
    assert counts(last_run(db_url)) == (1, 0, 0, 1, 0)
    after = dump(db_url)
    assert after["metric_history"] == before
    assert after["metric_audit"] == []
    assert [r[0] for r in after["metric_snapshot"]] == [date(2026, 10, 31), date(2026, 11, 30)]


# --- 6. Every validation rejects its case with nothing stored -----------------------------------------------------

OLD_7 = HEADER[:7]
WITH_ABSOLUTE_GAIN = tuple("absolute_gain" if c == "gain" else c for c in HEADER)
GOOD = row(201, "cagr_1y", "2026-12-10")


@pytest.mark.parametrize(
    ("header", "rows", "message"),
    [
        (OLD_7, [GOOD[:7]], "missing columns"),
        (WITH_ABSOLUTE_GAIN, [GOOD], "unknown columns"),
        ((*HEADER, "extra"), [[*GOOD, "x"]], "unknown columns"),
        (HEADER, [GOOD, GOOD], None),  # duplicate key (the temp table's primary key)
        (HEADER, [GOOD, row(201, "cagr_1y", "2026-12-10", "0.2")], None),  # same key, different value
        (HEADER, [], "no metric rows"),
        (HEADER, [GOOD, row(201, "cagr_3y", "2026-12-10", version="1.2.1")], "mixes rulebook versions"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", "inf")], "finite decimal"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", "-inf")], "finite decimal"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", "nan")], "finite decimal"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", "Infinity")], "finite decimal"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", "0.1", "stale_start")], "exactly one of value and reason"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", "", "")], "exactly one of value and reason"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", "", "made_up")], "reason is not in"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", "", "nav_not_positive")], "reason is not in"),
        (HEADER, [row(201, "sip_xirr_1y", "2026-12-10", totals=("120000.0", "", ""))], "all set or all empty"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", totals=SIP_TOTALS)], "not a SIP"),
        (
            HEADER,
            [row(201, "sip_xirr_3y", "2026-12-10", "", "insufficient_history", totals=SIP_TOTALS)],
            "reports none",
        ),
        (HEADER, [row(201, "sip_xirr_1y", "2026-12-10", totals=("0", "1", "1"))], "positive"),
        (HEADER, [row(201, "sip_xirr_1y", "2026-12-10", totals=("1", "inf", "1"))], "finite decimal"),
        (HEADER, [row(999, "cagr_1y", "2026-12-10")], "no NAV in ts.nav"),  # unknown scheme
        (HEADER, [row(204, "cagr_1y", "2026-12-10")], "no NAV in ts.nav"),  # scheme with no NAV
        (HEADER, [row(201, "cagr_1y", "2026-12-11")], "after the run date"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", version="1.3")], "N.N.N"),
        (HEADER, [row(201, "Cagr-1y", "2026-12-10")], "lower_snake_case"),
        (HEADER, [row(201, "cagr_1y", "2026-12-10", inactive="")], "true or false"),
    ],
    ids=[
        "old_7_column_header",
        "absolute_gain_header",
        "extra_column",
        "duplicate_row",
        "duplicate_key",
        "header_only",
        "mixed_versions",
        "inf",
        "minus_inf",
        "nan",
        "Infinity",
        "value_and_reason",
        "neither_value_nor_reason",
        "unknown_reason",
        "ingest_reason",
        "partial_totals",
        "totals_on_non_sip",
        "totals_beside_insufficient_history",
        "non_positive_total",
        "infinite_total",
        "unknown_scheme",
        "scheme_without_nav",
        "as_of_after_run_date",
        "bad_version",
        "bad_metric_name",
        "empty_inactive",
    ],
)
def test_bad_file_is_rejected_with_nothing_stored(
    db_url: str, tmp_path: Path, header: tuple[str, ...], rows: list[list[str]], message: str | None
) -> None:
    f = write_csv(tmp_path / "bad.csv", rows, header)
    with pytest.raises(Exception) as info:  # noqa: PT011 - the duplicate key surfaces as a database error
        store(f)
    if message:
        assert info.type is MetricsFileError
        assert message in str(info.value)
    assert_nothing_stored(db_url)


def test_empty_file_is_rejected_with_nothing_stored(db_url: str, tmp_path: Path) -> None:
    f = tmp_path / "empty.csv"
    f.write_bytes(b"")
    with pytest.raises(MetricsFileError, match="empty"):
        store(f)
    assert_nothing_stored(db_url)


def test_one_bad_row_among_good_ones_stores_nothing(db_url: str, tmp_path: Path) -> None:
    store(write_csv(tmp_path / "a.csv", [row(201, "cagr_1y", "2026-12-10", "0.125")]))
    before = dump(db_url)
    f = write_csv(
        tmp_path / "b.csv",
        [row(201, "cagr_1y", "2026-12-10", "0.2"), row(202, "cagr_1y", "2026-12-03", "", "bogus")],
    )
    with pytest.raises(MetricsFileError):
        store(f)
    assert dump(db_url) == before


def test_run_id_label_must_match_the_open_run(db_url: str, tmp_path: Path) -> None:
    with psycopg.connect(db_url, autocommit=True) as conn:
        run_id = conn.execute(
            "INSERT INTO raw.ingest_runs (job, status) VALUES ('metrics', 'running') RETURNING run_id"
        ).fetchone()[0]
    f = write_csv(tmp_path / "a.csv", [row(201, "cagr_1y", "2026-12-10", run_id=str(run_id + 1))])
    with pytest.raises(MetricsFileError, match="run_id is"):
        store_metrics.run(f, run_id=run_id, run_date=D10)
    assert_nothing_stored(db_url)


@pytest.mark.parametrize("table", ["metric_latest", "metric_history"])
@pytest.mark.parametrize(
    ("columns", "values"),
    [
        ("value, reason", "0.1, 'stale_start'"),
        ("value, reason", "NULL, NULL"),
        ("value, reason", "NULL, 'made_up'"),
        ("value, reason", "'NaN', NULL"),
        ("value, reason", "'Infinity', NULL"),
        ("value, reason, total_invested", "0.1, NULL, 1"),
        ("value, reason, total_invested, final_value, gain", "0.1, NULL, 'Infinity', 1, 1"),
        ("value, reason, total_invested, final_value, gain", "0.1, NULL, 0, 1, 1"),
        ("value, reason, total_invested, final_value, gain", "NULL, 'insufficient_history', 1, 1, 0"),
        ("value, reason, metric", "0.1, NULL, 'Bad-Name'"),
        ("value, reason, metrics_version", "0.1, NULL, '1.3'"),
        ("value, reason, metric, total_invested, final_value, gain", "0.1, NULL, 'cagr_1y', 1, 1, 0"),
    ],
    ids=[
        "value_and_reason",
        "neither",
        "unknown_reason",
        "nan",
        "infinity",
        "partial_totals",
        "infinite_total",
        "zero_invested",
        "totals_beside_insufficient_history",
        "bad_metric_name",
        "bad_version",
        "totals_on_non_sip",
    ],
)
def test_database_checks_reject_bad_rows(db_url: str, table: str, columns: str, values: str) -> None:
    """The CHECKs of db/005 are the last line of defence if a writer other than store_metrics appears."""
    defaults = {"scheme_code": "201", "metric": "'sip_xirr_1y'", "as_of": "'2026-12-10'", "metrics_version": "'1.3.0'"}
    if table == "metric_latest":
        defaults["inactive"] = "false"
    else:
        defaults["last_nav_date"] = "'2026-12-10'"
    given = dict(zip([c.strip() for c in columns.split(",")], _split(values), strict=True))
    cols = {**defaults, **given}
    with psycopg.connect(db_url, autocommit=True) as conn:
        run_id = conn.execute("SELECT min(run_id) FROM raw.ingest_runs").fetchone()[0]
        cols["run_id"] = str(run_id)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(f"INSERT INTO calc.{table} ({', '.join(cols)}) VALUES ({', '.join(cols.values())})")


def _split(values: str) -> list[str]:
    return [v.strip() for v in re.split(r",(?=(?:[^']*'[^']*')*[^']*$)", values)]


def test_history_last_nav_after_as_of_is_rejected_by_the_database(db_url: str) -> None:
    with psycopg.connect(db_url, autocommit=True) as conn:
        run_id = conn.execute("SELECT min(run_id) FROM raw.ingest_runs").fetchone()[0]
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO calc.metric_history (scheme_code, metric, as_of, metrics_version, value, last_nav_date,"
                " run_id) VALUES (201, 'cagr_1y', '2026-12-09', '1.3.0', 0.1, '2026-12-10', %s)",
                (run_id,),
            )


# --- 8. Row level security covers calc ----------------------------------------------------------------------------


def test_every_calc_table_has_row_level_security(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        rows = conn.execute(
            """SELECT c.relname, c.relrowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'calc' AND c.relkind IN ('r', 'p') ORDER BY 1"""
        ).fetchall()
    # Every table in schema calc has row level security on (no exceptions), and the set is exactly the four metric
    # tables (db/005) plus calc.site_export (db/006): a new calc table must be added here on purpose.
    assert [r[0] for r in rows] == sorted({*CALC_TABLES, "site_export"})
    assert all(enabled for _, enabled in rows), rows


def test_rls_check_in_db_005_fails_on_a_calc_table_without_rls(db_url: str) -> None:
    text = (ROOT / "db" / "005_metric_rows.sql").read_text(encoding="utf-8")
    do_block = re.search(r"DO \$\$.*?END \$\$;", text, re.S)
    assert do_block is not None
    with psycopg.connect(db_url) as conn:
        conn.execute(do_block.group(0))  # passes on the migrated database
        conn.execute("CREATE TABLE calc.no_rls (x int)")
        with pytest.raises(psycopg.errors.RaiseException, match=r"calc\.no_rls"):
            conn.execute(do_block.group(0))
        conn.rollback()


# --- 9. Stored NUMERIC equals the CSV text exactly -----------------------------------------------------------------


def test_stored_numeric_is_the_csv_text_exactly(db_url: str, tmp_path: Path) -> None:
    values = {
        "abs_1w": "1e-05",
        "abs_1m": "-0.0425",
        "abs_3m": "0.12345678901234567890123",  # more digits than a float64 holds
        "abs_6m": "1.5e+16",
        "cagr_1y": "-0.012261224101655754",
        "cagr_3y": "0.1000",
        "cagr_5y": "0",
        "cagr_10y": "-0.0",  # Python repr of a negative zero; NUMERIC has none, compared as a number
        "since_launch": "2.5E-7",
    }
    sip = ("120000.0", "116210.4224082929", "-3789.5775917071005")
    rows = [row(201, m, "2026-12-10", v) for m, v in values.items()]
    rows.append(row(201, "sip_xirr_1y", "2026-12-10", "-0.06254392528378958", totals=sip))
    rows.append(row(201, "sip_xirr_3y", "2026-12-10", "", "stale_instalment", totals=("360000.0", "3.6e+5", "0.0")))
    store(write_csv(tmp_path / "n.csv", rows))
    with psycopg.connect(db_url) as conn:
        stored = {
            r[0]: r[1:]
            for r in conn.execute(
                "SELECT metric, value::text, total_invested::text, final_value::text, gain::text"
                " FROM calc.metric_latest"
            )
        }
    expected = {m: (v, None, None, None) for m, v in values.items()}
    expected["sip_xirr_1y"] = ("-0.06254392528378958", *sip)
    expected["sip_xirr_3y"] = (None, "360000.0", "3.6e+5", "0.0")
    assert stored.keys() == expected.keys()
    for metric, want in expected.items():
        for got, text in zip(stored[metric], want, strict=True):
            if text is None:
                assert got is None
                continue
            assert Decimal(got) == Decimal(text), (metric, got, text)  # same number, no float on the way
            if "e" not in text.lower() and text != "-0.0":
                assert got == text, (metric, got, text)  # plain decimals keep their digits and scale
