"""METRICS.md 1.2.0 on a real PostgreSQL database: the 7-day bound on N (section 8.3.3), the one-off re-check of rows
held under 1.1.0 by a distant N (section 8.3.7), and the backfill pre-step that runs it.

Skipped when DATABASE_URL is not set. Each test creates a fresh, uniquely named database on the same server, applies
every migration in db/ (001 to 003) with scripts/migrate.py, and drops it at the end.

The 1.1.0 incident is rebuilt by inserting quarantine rows and items in the shape the 1.1.0 code wrote them: each
row's detail names the failing reference as "vs N <nav> on <date> (limit ..., gap ...d)". The detail text is built
with pipeline.validate's own display helpers, so it is the text the old code produced for that row (the describe
format is unchanged between 1.1.0 and 1.2.0). Rows the current code still quarantines (held by S, or by an N within
7 days) are produced by running the real ingest, not inserted.
"""

from __future__ import annotations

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

from pipeline import amfi  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DAILY_HEADER = (
    "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date"
)
HISTORY_HEADER = (
    "Scheme Code;Scheme Name;Plan;Option;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Net Asset Value;Date"
)
HEADINGS = {
    "equity": "Open Ended Schemes(Equity Scheme - Large Cap Fund)",
    "debt": "Open Ended Schemes(Debt Scheme - Corporate Bond Fund)",
}
D16, D17 = date(2026, 12, 16), date(2026, 12, 17)
H3, H4, H5 = date(2006, 4, 3), date(2006, 4, 4), date(2006, 4, 5)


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


def _line(code: int, nav: str, d: date, history: bool) -> str:
    dt = amfi.format_amfi_date(d)
    if history:
        return f"{code};Test Fund {code};Direct Plan;Growth;INF000000001;;{nav};{dt}"
    return f"{code};INF000000001;-;Test Fund {code};Direct Plan;Growth;{nav};{dt}"


def _text(rows: list[Row], history: bool = False) -> str:
    lines = [HISTORY_HEADER if history else DAILY_HEADER, ""]
    for code, cat, nav, d in rows:
        lines += [HEADINGS[cat], "", "Test Mutual Fund", "", _line(code, nav, d, history)]
    return "\n".join(lines) + "\n"


def _ingest(tmp_path: Path, rows: list[Row], today: date = D17) -> int:
    from pipeline import ingest_daily

    path = tmp_path / f"navall_{uuid.uuid4().hex[:8]}.txt"
    path.write_text(_text(rows), encoding="utf-8")
    return ingest_daily.run(file_path=path, today=today)


def _backfill(tmp_path: Path, rows: list[Row], start: date, end: date) -> int:
    from pipeline import backfill

    folder = tmp_path / f"hist_{uuid.uuid4().hex[:8]}"
    folder.mkdir()
    (folder / f"{start.isoformat()}_{end.isoformat()}.txt").write_text(_text(rows, history=True), encoding="utf-8")
    return backfill.run(start, end, window_days=(end - start).days + 1, sleep_s=0, file_dir=folder)


def _q(url: str, query: str, params: tuple = ()) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(query, params).fetchall()


def _navs(url: str, code: int) -> dict[date, Decimal]:
    return dict(_q(url, "SELECT nav_date, nav FROM ts.nav WHERE scheme_code = %s", (code,)))


def _qrows(url: str, code: int) -> list[tuple]:
    """(nav_date, nav_text, reason, resolution, loaded_run_id, item_id) of a scheme's quarantine rows."""
    return _q(
        url,
        """SELECT nav_date, nav_text, reason, resolution, loaded_run_id, item_id FROM raw.quarantine
            WHERE scheme_code = %s ORDER BY nav_date, reason, id""",
        (code,),
    )


def _items(url: str, code: int) -> list[tuple]:
    """(item_id, reason, review_mark, resolution) of a scheme's items."""
    return _q(
        url,
        "SELECT item_id, reason, review_mark, resolution FROM raw.quarantine_item WHERE scheme_code = %s ORDER BY 1",
        (code,),
    )


def _snapshot(url: str, with_runs: bool = False) -> dict[str, list[tuple]]:
    tables = ["raw.quarantine", "raw.quarantine_item", "ts.nav", "raw.nav_audit", "ref.scheme"]
    if with_runs:
        tables.append("raw.ingest_runs")
    return {t: _q(url, f"SELECT * FROM {t} ORDER BY 1, 2") for t in tables}


def _assert_items_consistent(url: str) -> None:
    """No closed item has an open row; no open item lacks an open row (METRICS.md 8.3.6, 8.3.7.4)."""
    closed_with_open = _q(
        url,
        """SELECT i.item_id FROM raw.quarantine_item i JOIN raw.quarantine q ON q.item_id = i.item_id
            WHERE i.resolution IS NOT NULL AND q.resolution IS NULL""",
    )
    open_without_open_row = _q(
        url,
        """SELECT i.item_id FROM raw.quarantine_item i
            WHERE i.resolution IS NULL
              AND NOT EXISTS (SELECT 1 FROM raw.quarantine q WHERE q.item_id = i.item_id AND q.resolution IS NULL)""",
    )
    assert closed_with_open == []
    assert open_without_open_row == []


def _old_detail(nav_text: str, n_nav: str, n_date: date, d: date, cls: str) -> str:
    """The detail 1.1.0 wrote for a row that failed only against a later N, built with pipeline.validate's helpers."""
    from pipeline.validate import DAY_CHANGE_LIMITS, _pct, effective_limit

    nav, ref = Decimal(nav_text), Decimal(n_nav)
    gap = (n_date - d).days
    lim = _pct(effective_limit(DAY_CHANGE_LIMITS[cls], gap), signed=False)
    return f"{nav_text}: {_pct(nav / ref - 1)} vs N {ref.normalize():f} on {n_date} (limit {lim}, gap {gap}d) ({cls})"


def _insert_run(conn, job: str, status: str = "success", ws: date | None = None, we: date | None = None) -> int:
    return conn.execute(
        """INSERT INTO raw.ingest_runs (job, window_start, window_end, status, finished_at)
           VALUES (%s, %s, %s, %s, CASE WHEN %s <> 'running' THEN now() END) RETURNING run_id""",
        (job, ws, we, status, status),
    ).fetchone()[0]


def _insert_held(
    conn,
    run_id: int,
    code: int,
    cls: str,
    rows: list[tuple[str, date]],
    n_nav: str,
    resolution: str | None = None,
    resolved_run_id: int | None = None,
) -> int:
    """One 1.1.0 day-change item with these rows, each held by the distant N (n_nav on 2026-12-16)."""
    item = conn.execute(
        """INSERT INTO raw.quarantine_item (scheme_code, reason, opened_run_id, detail, resolution, resolved_at,
                                            resolved_run_id)
           VALUES (%s, 'day_change_exceeds_limit', %s, '1.1.0 item', %s::text,
                   CASE WHEN %s::text IS NOT NULL THEN now() END, %s) RETURNING item_id""",
        (code, run_id, resolution, resolution, resolved_run_id),
    ).fetchone()[0]
    for nav_text, d in rows:
        conn.execute(
            """INSERT INTO raw.quarantine (run_id, scheme_code, nav_date, nav_text, reason, detail, raw_line, item_id,
                                           resolution, resolved_at)
               VALUES (%s, %s, %s, %s, 'day_change_exceeds_limit', %s, %s, %s, %s::text,
                       CASE WHEN %s::text IS NOT NULL THEN now() END)""",
            (
                run_id,
                code,
                d,
                nav_text,
                _old_detail(nav_text, n_nav, D16, d, cls),
                _line(code, nav_text, d, history=True),
                item,
                resolution,
                resolution,
            ),
        )
    return item


# Schemes of the incident.
PASS2 = 971001  # debt: two 2006 rows; the first is now a first NAV (>= 1), the second passes against it
REQ = 971002  # equity: one 2006 row 0.9000, now a first NAV below 1.0000
FAIL = 971003  # equity: 10.0000 (first NAV, loads) then 20.0000 (+100% against it: fails again)
CONFIRM = 971004  # equity: 20 loads, 30 fails (+50%), 30.1 fails vs S, passes vs Q, Q/S = 1.5: both confirmed
AUTO = 971005  # equity: row closed automatically under 1.1.0 (rejected_reverted by a daily run): re-checked
PERSON = 971006  # equity: row closed by a person (real_error): not re-checked
S_HELD = 971007  # equity: held by S in the 2026 daily file (real ingest): not re-checked
N_NEAR = 971008  # equity: late row held by an N 6 days later (real backfill): not re-checked
SELECTED = (PASS2, REQ, FAIL, CONFIRM, AUTO)

D16_NAVS = {
    PASS2: ("debt", "6525.7655"),
    REQ: ("equity", "1.2000"),
    FAIL: ("equity", "250.0000"),
    CONFIRM: ("equity", "220.0000"),
    AUTO: ("equity", "140.0000"),
    PERSON: ("equity", "160.0000"),
    S_HELD: ("equity", "300.0000"),
    N_NEAR: ("equity", "160.0000"),
}


def _incident(url: str, tmp_path: Path) -> None:
    # 2026-12-16 daily file: every scheme's only stored NAV.
    assert _ingest(tmp_path, [(c, cat, nav, D16) for c, (cat, nav) in D16_NAVS.items()], today=D17) == 0
    # Rows the 1.2.0 code itself holds (nothing to re-check yet, so the backfill's pre-step does nothing).
    assert _ingest(tmp_path, [(S_HELD, "equity", "400.0000", D17)], today=D17) == 0  # +33.33% vs S
    assert _backfill(tmp_path, [(N_NEAR, "equity", "100.0000", date(2026, 12, 10))], date(2026, 12, 10),
                     date(2026, 12, 10)) == 0  # fmt: skip
    assert [r[2:4] for r in _qrows(url, S_HELD)] == [("day_change_exceeds_limit", None)]
    assert [r[2:4] for r in _qrows(url, N_NEAR)] == [("day_change_exceeds_limit", None)]
    assert " vs N 160 on 2026-12-16 " in _q(url, "SELECT detail FROM raw.quarantine WHERE scheme_code = %s",
                                             (N_NEAR,))[0][0]  # fmt: skip

    # The 1.1.0 history backfill: rows held by the 2026-12-16 NAV, 20 years after them.
    with psycopg.connect(url) as conn:
        hist = _insert_run(conn, "history", "success", date(2006, 4, 1), date(2006, 4, 30))
        later_daily = _insert_run(conn, "daily")
        _insert_held(conn, hist, PASS2, "debt", [("15.7196", H3), ("15.7228", H4)], "6525.7655")
        _insert_held(conn, hist, REQ, "equity", [("0.9000", H3)], "1.2000")
        _insert_held(conn, hist, FAIL, "equity", [("10.0000", H3), ("20.0000", H4)], "250.0000")
        _insert_held(conn, hist, CONFIRM, "equity", [("20.0000", H3), ("30.0000", H4), ("30.1000", H5)], "220.0000")
        _insert_held(conn, hist, AUTO, "equity", [("14.0000", H3)], "140.0000", "rejected_reverted", later_daily)
        _insert_held(conn, hist, PERSON, "equity", [("16.0000", H3)], "160.0000", "real_error", None)


def _recheck(dry_run: bool = False):
    from pipeline import db, recheck

    with db.connect() as conn:
        return recheck.run_recheck(conn, D17, dry_run=dry_run)


def _pending() -> tuple[int, int]:
    from pipeline import db, recheck

    with db.connect() as conn:
        return recheck.pending(conn)


# --- 8.3.3: the 7-day bound on N ------------------------------------------------------------------------------------


def test_later_nav_is_a_reference_only_within_7_days(db_url, tmp_path):
    n7_fail, n7_pass, n8, n8_low, years = 970001, 970002, 970003, 970004, 970005
    stored = [(c, "equity", "100.0000", D16) for c in (n7_fail, n7_pass, n8, n8_low)]
    stored.append((years, "debt", "6525.7655", D16))
    assert _ingest(tmp_path, stored) == 0

    d7, d8 = date(2026, 12, 9), date(2026, 12, 8)  # 7 and 8 calendar days before the stored NAV
    late = [
        (n7_fail, "equity", "130.0000", d7),  # +30% vs N 7 days later (limit 20%): fails
        (n7_pass, "equity", "105.0000", d7),  # +5% vs N: passes
        (n8, "equity", "130.0000", d8),  # N 8 days later is not a reference; no S, no Q: first NAV >= 1, loads
        (n8_low, "equity", "0.5000", d8),  # same, but a first NAV below 1.0000
    ]
    assert _backfill(tmp_path, late, d8, d7) == 0

    assert _navs(db_url, n7_fail) == {D16: Decimal("100")}
    ((d, text, reason, res, loaded, _),) = _qrows(db_url, n7_fail)
    assert (d, text, reason, res, loaded) == (d7, "130.0000", "day_change_exceeds_limit", None, None)
    detail = _q(db_url, "SELECT detail FROM raw.quarantine WHERE scheme_code = %s", (n7_fail,))[0][0]
    assert " vs N 100 on 2026-12-16 " in detail and "gap 7d" in detail

    assert _navs(db_url, n7_pass) == {d7: Decimal("105"), D16: Decimal("100")}
    assert _navs(db_url, n8) == {d8: Decimal("130"), D16: Decimal("100")}
    assert _qrows(db_url, n8) == []

    assert _navs(db_url, n8_low) == {D16: Decimal("100")}
    assert [r[2:5] for r in _qrows(db_url, n8_low)] == [("first_nav_implausible", None, None)]
    assert [(r, res) for _, r, _m, res in _items(db_url, n8_low)] == [("first_nav_implausible", None)]

    # History older than the stored data by 20 years (METRICS.md 8.3.3 worked example): a first NAV, not quarantined.
    assert _backfill(tmp_path, [(years, "debt", "15.7196", H3)], H3, H3) == 0
    assert _navs(db_url, years) == {H3: Decimal("15.7196"), D16: Decimal("6525.7655")}
    assert _qrows(db_url, years) == []

    # A row quarantined under 1.2.0 never names an N more than 7 days away: nothing to re-check.
    assert _pending() == (0, 0)
    _assert_items_consistent(db_url)


def test_history_row_with_s_and_distant_later_nav_is_checked_against_s_only(db_url, tmp_path):
    code = 970011
    assert _ingest(tmp_path, [(code, "equity", "250.0000", D16)]) == 0
    assert _backfill(tmp_path, [(code, "equity", "10.0000", H3), (code, "equity", "10.0100", H4)], H3, H4) == 0
    assert _navs(db_url, code) == {H3: Decimal("10"), H4: Decimal("10.01"), D16: Decimal("250")}
    assert _qrows(db_url, code) == []


# --- 8.3.7: the re-check --------------------------------------------------------------------------------------------


def test_recheck_decides_held_rows_again(db_url, tmp_path):
    _incident(db_url, tmp_path)
    assert _pending() == (9, len(SELECTED))
    untouched = {c: (_qrows(db_url, c), _items(db_url, c)) for c in (PERSON, S_HELD, N_NEAR)}

    report = _recheck()
    assert report.rows == 9
    (run_id, status) = _q(db_url, "SELECT run_id, status FROM raw.ingest_runs WHERE job = 'recheck'")[0]
    assert status == "success"

    # Passing rows load with the value AMFI published, and are resolved recheck_passed with the loading run.
    assert _navs(db_url, PASS2) == {H3: Decimal("15.7196"), H4: Decimal("15.7228"), D16: Decimal("6525.7655")}
    assert [r[:5] for r in _qrows(db_url, PASS2)] == [
        (H3, "15.7196", "day_change_exceeds_limit", "recheck_passed", run_id),
        (H4, "15.7228", "day_change_exceeds_limit", "recheck_passed", run_id),
    ]
    assert [(r, res) for _, r, _m, res in _items(db_url, PASS2)] == [("day_change_exceeds_limit", "recheck_passed")]
    sources = _q(db_url, "SELECT DISTINCT source, run_id FROM ts.nav WHERE scheme_code = %s AND nav_date < %s",
                 (PASS2, D16))  # fmt: skip
    assert sources == [("history", run_id)]

    # A first NAV below 1.0000 moves to first_nav_implausible; its day-change record is closed recheck_requeued.
    assert _navs(db_url, REQ) == {D16: Decimal("1.2")}
    rows = _qrows(db_url, REQ)
    assert [r[:5] for r in rows] == [
        (H3, "0.9000", "day_change_exceeds_limit", "recheck_requeued", None),
        (H3, "0.9000", "first_nav_implausible", None, None),
    ]
    items = {reason: (iid, res) for iid, reason, _m, res in _items(db_url, REQ)}
    assert items["first_nav_implausible"][1] is None
    assert rows[1][5] == items["first_nav_implausible"][0]
    assert items["day_change_exceeds_limit"][1] is not None  # no open row left in it

    # A row that fails again stays open; its item stays open. The row before it loads as a first NAV.
    assert _navs(db_url, FAIL) == {H3: Decimal("10"), D16: Decimal("250")}
    assert [r[:5] for r in _qrows(db_url, FAIL)] == [
        (H3, "10.0000", "day_change_exceeds_limit", "recheck_passed", run_id),
        (H4, "20.0000", "day_change_exceeds_limit", None, None),
    ]
    assert [res for *_, res in _items(db_url, FAIL)] == [None]

    # 8.3.5 among re-checked rows: 30.0000 fails, 30.1000 confirms it (Q / S = 1.5): all three load.
    assert _navs(db_url, CONFIRM) == {
        H3: Decimal("20"),
        H4: Decimal("30"),
        H5: Decimal("30.1"),
        D16: Decimal("220"),
    }
    assert [r[3:5] for r in _qrows(db_url, CONFIRM)] == [("recheck_passed", run_id)] * 3
    assert [res for *_, res in _items(db_url, CONFIRM)] == ["confirmed_by_next_nav"]

    # Closed automatically under 1.1.0: re-checked and loaded.
    assert _navs(db_url, AUTO) == {H3: Decimal("14"), D16: Decimal("140")}
    assert [r[3:5] for r in _qrows(db_url, AUTO)] == [("recheck_passed", run_id)]

    # Not selected: closed by a person, held by S, held by an N within 7 days.
    for code, before in untouched.items():
        assert (_qrows(db_url, code), _items(db_url, code)) == before
    assert _navs(db_url, PERSON) == {D16: Decimal("160")}
    _assert_items_consistent(db_url)

    # Once only: a second run finds nothing and changes nothing.
    assert _pending() == (0, 0)
    after = _snapshot(db_url)
    again = _recheck()
    assert again.rows == 0
    assert _snapshot(db_url) == after
    assert _q(db_url, "SELECT count(*) FROM raw.ingest_runs WHERE job = 'recheck' AND status = 'success'") == [(2,)]


def test_recheck_dry_run_writes_nothing_and_predicts_the_real_run(db_url, tmp_path):
    _incident(db_url, tmp_path)
    before = _snapshot(db_url, with_runs=True)
    dry = _recheck(dry_run=True)
    assert _snapshot(db_url, with_runs=True) == before
    assert dry.rows == 9
    assert _pending() == (9, len(SELECTED))

    real = _recheck()
    assert real.rows == dry.rows
    assert real.schemes == dry.schemes
    assert real.c == dry.c


def test_recheck_refuses_without_db003_codes(db_url, tmp_path):
    from pipeline import recheck

    _incident(db_url, tmp_path)
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "DELETE FROM ref.quarantine_resolution WHERE code IN (%s, %s)", (recheck.RES_PASSED, recheck.RES_REQUEUED)
        )
    before = _snapshot(db_url, with_runs=True)
    with pytest.raises(RuntimeError, match="db/003"):
        _recheck()
    assert _snapshot(db_url, with_runs=True) == before

    # The backfill runs the re-check first, so it refuses too and loads no window.
    with pytest.raises(RuntimeError, match="db/003"):
        _backfill(tmp_path, [(PASS2, "debt", "15.7300", date(2006, 5, 2))], date(2006, 5, 1), date(2006, 5, 5))
    assert _snapshot(db_url, with_runs=True) == before


# --- backfill pre-step ------------------------------------------------------------------------------------------------


def test_backfill_rechecks_before_windows_and_ignores_orphan_running_row(db_url, tmp_path):
    _incident(db_url, tmp_path)
    ws, we = date(2006, 5, 1), date(2006, 5, 5)
    with psycopg.connect(db_url) as conn:
        orphan = conn.execute(
            """INSERT INTO raw.ingest_runs (job, window_start, window_end, status, started_at)
               VALUES ('history', %s, %s, 'running', now() - interval '7 hours') RETURNING run_id""",
            (ws, we),
        ).fetchone()[0]

    # 15.7300 on 2006-05-02 vs S 15.7228 on 2006-04-04 (stored only by the re-check), gap 28 days: passes.
    assert _backfill(tmp_path, [(PASS2, "debt", "15.7300", date(2006, 5, 2))], ws, we) == 0

    runs = _q(db_url, "SELECT run_id, job, status FROM raw.ingest_runs WHERE run_id > %s ORDER BY 1", (orphan,))
    assert [(j, s) for _, j, s in runs] == [("recheck", "success"), ("history", "success")]
    assert _pending() == (0, 0)
    assert _navs(db_url, PASS2)[date(2006, 5, 2)] == Decimal("15.73")
    assert _q(db_url, "SELECT status FROM raw.ingest_runs WHERE run_id = %s", (orphan,)) == [("running",)]
    # The window is now covered by the successful run, not by the orphan.
    window_runs = _q(
        db_url, "SELECT status FROM raw.ingest_runs WHERE job = 'history' AND window_start = %s ORDER BY run_id", (ws,)
    )
    assert window_runs == [("running",), ("success",)]
    _assert_items_consistent(db_url)
