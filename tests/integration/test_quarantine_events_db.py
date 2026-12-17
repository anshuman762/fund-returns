"""pipeline.db.apply_item_events on a real PostgreSQL database (PR #6: set-based instead of one statement per event).

The set-based version must leave the database exactly as the one-by-one version from commit 9fdb2a6 did (copied in
_old_apply_item_events.py), and must refuse the same things. Most tests drive the events through the real path:
small AMFI history-format files -> amfi.parse -> pipeline.load.load_parsed (which runs validate.py), so the event lists
are ones validation really produces. Behaviour tests run with both implementations ("old" and "new").

Skipped when DATABASE_URL is not set. The module creates one uniquely named database on that server, applies every
migration with scripts/migrate.py, empties the data tables (RESTART IDENTITY, so ids start at 1 as on a fresh
database) before every test and every Hypothesis example, and drops the database at the end.

Expected values come from METRICS.md 8.3.5 and 8.3.6 (v1.1.0), worked by hand: equity schemes, 20% day-change limit,
gaps of at most 7 days, so the plain limit applies. Dates are in November 2026; "today" is fixed at 2026-12-17.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import mock

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL is not set")

psycopg = pytest.importorskip("psycopg")
from _old_apply_item_events import apply_item_events as old_apply_item_events  # noqa: E402
from hypothesis import HealthCheck, event, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402
from psycopg import sql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

from pipeline import amfi, db  # noqa: E402
from pipeline import load as load_module  # noqa: E402
from pipeline.load import load_parsed  # noqa: E402
from pipeline.validate import (  # noqa: E402
    EV_MARK,
    EV_OPEN,
    EV_RELEASE,
    EV_RESOLVE,
    EV_ROW,
    MARK_AMBIGUOUS,
    MARK_EXTREME,
    QUARANTINE,
    R_DAY_CHANGE,
    R_NOT_POSITIVE,
    RES_CONFIRMED,
    RES_REJECTED,
    Decision,
    ItemEvent,
    ValidationResult,
)

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "pipeline" / "samples"
TODAY = date(2026, 12, 17)
IMPLS: dict[str, Callable] = {"old": old_apply_item_events, "new": db.apply_item_events}
DATA_TABLES = ("raw.ingest_runs", "raw.files", "raw.quarantine", "raw.quarantine_item", "raw.nav_audit")
DATA_TABLES += ("ref.scheme", "ts.nav")

HEADER = "Scheme Code;Scheme Name;Plan;Option;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Net Asset Value;Date"
HEADINGS = {
    "equity": "Open Ended Schemes(Equity Scheme - Large Cap Fund)",
    "debt": "Open Ended Schemes(Debt Scheme - Corporate Bond Fund)",
}
DEBT_CODES = {970003}

Line = tuple[int | str, str, date | str]  # (scheme code text, NAV text, date or date text)


def D(day: int) -> date:  # noqa: N802 - reads like the D1, D2 ... of the worked examples
    return date(2026, 11, day)


# --- database -------------------------------------------------------------------------------------------------------


def _with_db(url: str, dbname: str) -> str:
    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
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
        yield url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _reset(conn: psycopg.Connection) -> None:
    """Empty every data table and restart its ids: the state of a freshly migrated database."""
    conn.execute(f"TRUNCATE {', '.join(DATA_TABLES)} RESTART IDENTITY CASCADE")


@pytest.fixture
def conn(db_url: str) -> Iterator[psycopg.Connection]:
    with db.connect(db_url) as c:
        _reset(c)
        yield c


@contextmanager
def _using(impl: str) -> Iterator[None]:
    """Make pipeline.load call the given apply_item_events."""
    with mock.patch.object(db, "apply_item_events", IMPLS[impl]):
        yield


# --- files and loads --------------------------------------------------------------------------------------------------


def _file(lines: Sequence[Line | str]) -> bytes:
    """An AMFI history-format file. A str item is written as a raw line (for malformed or odd lines)."""
    out = [HEADER, ""]
    for item in lines:
        if isinstance(item, str):
            out += [HEADINGS["equity"], "", "Test Mutual Fund", "", item]
            continue
        code, nav, d = item
        cat = "debt" if code in DEBT_CODES else "equity"
        dt = amfi.format_amfi_date(d) if isinstance(d, date) else d
        out += [HEADINGS[cat], "", "Test Mutual Fund", "", f"{code};Test Fund {code};Direct Plan;Growth;;;{nav};{dt}"]
    return ("\n".join(out) + "\n").encode("utf-8")


def _load_bytes(conn: psycopg.Connection, data: bytes) -> load_module.LoadCounts:
    run_id = db.start_run(conn, "test", "quarantine-events")
    try:
        counts = load_parsed(conn, run_id, amfi.parse(data), source="history", today=TODAY, apply_hold_rule=False)
    except BaseException as e:
        load_module.record_failure(conn, run_id, e)
        raise
    db.finish_run(conn, run_id, "success", counts.run_counts())
    return counts


def _load(conn: psycopg.Connection, lines: Sequence[Line | str]) -> load_module.LoadCounts:
    return _load_bytes(conn, _file(lines))


def _last_run_id(conn: psycopg.Connection) -> int:
    return conn.execute("SELECT max(run_id) FROM raw.ingest_runs").fetchone()[0]


def _items(conn: psycopg.Connection, code: int) -> list[tuple]:
    """(item_id, reason, review_mark, detail, opened_run_id, resolution, resolved_run_id) of a scheme's items."""
    return conn.execute(
        """SELECT item_id, reason, review_mark, detail, opened_run_id, resolution, resolved_run_id
             FROM raw.quarantine_item WHERE scheme_code = %s ORDER BY item_id""",
        (code,),
    ).fetchall()


def _qrows(conn: psycopg.Connection, code: int) -> list[tuple]:
    """(nav_date, item_id, resolution, loaded_run_id) of a scheme's quarantine rows."""
    return conn.execute(
        """SELECT nav_date, item_id, resolution, loaded_run_id
             FROM raw.quarantine WHERE scheme_code = %s ORDER BY nav_date, id""",
        (code,),
    ).fetchall()


def _navs(conn: psycopg.Connection, code: int) -> dict[date, Decimal]:
    return dict(conn.execute("SELECT nav_date, nav FROM ts.nav WHERE scheme_code = %s", (code,)).fetchall())


# Equivalence snapshot: every column except timestamps; timestamps only as comparisons within a row.
COMPARE_QUERIES = {
    "quarantine_item": """
        SELECT item_id, scheme_code, reason, review_mark, detail, opened_run_id, resolution, resolved_run_id,
               resolved_at IS NULL, resolved_at = created_at, updated_at = created_at
          FROM raw.quarantine_item ORDER BY item_id""",
    "quarantine": """
        SELECT id, run_id, scheme_code, nav_date, nav_text, reason, detail, raw_line, line_key, item_id, resolution,
               loaded_run_id, resolved_at IS NULL, resolved_at = created_at
          FROM raw.quarantine ORDER BY id""",
    "nav": "SELECT scheme_code, nav_date, nav, source, run_id FROM ts.nav ORDER BY 1, 2",
    "nav_audit": "SELECT scheme_code, nav_date, old_nav, new_nav, run_id FROM raw.nav_audit ORDER BY id",
    "runs": """
        SELECT run_id, status, rows_read, rows_loaded, rows_unchanged, rows_corrected, rows_quarantined, rows_skipped,
               rows_released, error
          FROM raw.ingest_runs ORDER BY run_id""",
    "scheme": "SELECT scheme_code, first_nav_date, last_nav_date FROM ref.scheme ORDER BY 1",
}


def _compare_snapshot(conn: psycopg.Connection) -> dict[str, list[tuple]]:
    return {name: conn.execute(q).fetchall() for name, q in COMPARE_QUERIES.items()}


def _full_snapshot(conn: psycopg.Connection) -> dict[str, list[str]]:
    """Every row of every data table that a load writes to, as text, timestamps included."""
    tables = ("raw.quarantine", "raw.quarantine_item", "raw.nav_audit", "ref.scheme", "ts.nav")
    return {t: [r[0] for r in conn.execute(f"SELECT t::text FROM {t} t ORDER BY 1").fetchall()] for t in tables}


def _run_sequence(conn: psycopg.Connection, impl: str, files: Sequence[bytes]) -> tuple[list, dict]:
    """Empty the database, load the files in order with one implementation, and return per-load outcomes (item
    stats or the error) and the equivalence snapshot."""
    _reset(conn)
    outcomes: list = []
    with _using(impl):
        for data in files:
            try:
                outcomes.append(_load_bytes(conn, data).item_stats)
            except Exception as e:  # noqa: BLE001 - compared below
                outcomes.append((type(e).__name__, str(e).splitlines()[0]))
    return outcomes, _compare_snapshot(conn)


# --- 1. resolve and re-open the same (scheme_code, reason) in one run -------------------------------------------------


@pytest.mark.parametrize("impl", IMPLS)
@pytest.mark.parametrize(
    "next_nav, resolution", [("13.05", RES_CONFIRMED), ("10.10", RES_REJECTED)], ids=["confirmed", "rejected"]
)
def test_resolve_existing_item_then_open_same_key_in_one_run(conn, impl, next_nav, resolution):
    # S = 10 on D2. Run 2: 13 on D3 is +30% (> 20%): item A opens. Run 3: the D4 row resolves A (13.05 fails S, passes
    # Q, Q / S = 1.3: confirmed; 10.10 passes S, fails Q: rejected), then 20 on D5 is +53% / +98% against the new S:
    # a new item B for the same (scheme, reason) opens in the same run.
    code = 900001
    with _using(impl):
        _load(conn, [(code, "10.00", D(2))])
        _load(conn, [(code, "13.00", D(3))])
        run2 = _last_run_id(conn)
        counts = _load(conn, [(code, next_nav, D(4)), (code, "20.00", D(5))])
    run3 = _last_run_id(conn)
    confirmed = resolution == RES_CONFIRMED

    item_a, item_b = _items(conn, code)
    a, b = item_a[0], item_b[0]
    assert item_a[1:] == (R_DAY_CHANGE, None, item_a[3], run2, resolution, run3)
    assert item_a[3] is not None  # the resolve's detail
    assert item_b[1:] == (R_DAY_CHANGE, None, None, run3, None, None)  # open, unmarked, no detail
    assert b > a
    assert _qrows(conn, code) == [(D(3), a, resolution, run3 if confirmed else None), (D(5), b, None, None)]
    expected_navs = {D(2): Decimal("10"), D(4): Decimal(next_nav)} | ({D(3): Decimal("13")} if confirmed else {})
    assert _navs(conn, code) == expected_navs
    assert counts.item_stats == {
        "rows_recorded": 1,
        "items_opened": 1,
        "items_marked": 0,
        "items_resolved": 1,
        "rows_released": 1 if confirmed else 0,
    }


@pytest.mark.parametrize("impl", IMPLS)
def test_new_item_chain_open_resolve_open_again_in_one_run(conn, impl):
    # S = 10 on D2. One run: 13 (D3) opens item 1; 13.10 (D4) confirms it (Q / S = 1.3), loading 13 and 13.10;
    # 20 (D5) is +53% against 13.10: item 2 opens; 20.20 (D6) confirms it (Q / S = 1.53); 30 (D9, gap 3) is +49%:
    # item 3 opens and stays open. Three items for the same (scheme, reason), all opened in this run.
    code = 900002
    with _using(impl):
        _load(conn, [(code, "10.00", D(2))])
        rows = [("13.00", 3), ("13.10", 4), ("20.00", 5), ("20.20", 6), ("30.00", 9)]
        counts = _load(conn, [(code, nav, D(day)) for nav, day in rows])
    run = _last_run_id(conn)

    items = _items(conn, code)
    assert [(r, m, o, res, rr) for _, r, m, _, o, res, rr in items] == [
        (R_DAY_CHANGE, None, run, RES_CONFIRMED, run),
        (R_DAY_CHANGE, None, run, RES_CONFIRMED, run),
        (R_DAY_CHANGE, None, run, None, None),
    ]
    i1, i2, i3 = (i[0] for i in items)
    assert i1 < i2 < i3
    assert items[2][3] is None  # never marked or resolved: no detail
    assert _qrows(conn, code) == [
        (D(3), i1, RES_CONFIRMED, run),
        (D(5), i2, RES_CONFIRMED, run),
        (D(9), i3, None, None),
    ]
    assert _navs(conn, code) == {
        D(2): Decimal("10"),
        D(3): Decimal("13"),
        D(4): Decimal("13.1"),
        D(5): Decimal("20"),
        D(6): Decimal("20.2"),
    }
    assert counts.item_stats == {
        "rows_recorded": 3,
        "items_opened": 3,
        "items_marked": 0,
        "items_resolved": 2,
        "rows_released": 2,
    }


@pytest.mark.parametrize("impl", IMPLS)
def test_new_item_rejected_then_same_key_opened_again_in_one_run(conn, impl):
    # S = 10 on D2. One run: 13 (D3) opens item 1; 10.10 (D4) passes S, fails Q: item 1 rejected; 13.50 (D5) is +33.7%
    # against 10.10: item 2 opens.
    code = 900003
    with _using(impl):
        _load(conn, [(code, "10.00", D(2))])
        _load(conn, [(code, "13.00", D(3)), (code, "10.10", D(4)), (code, "13.50", D(5))])
    run = _last_run_id(conn)
    items = _items(conn, code)
    assert [(res, rr) for *_, res, rr in items] == [(RES_REJECTED, run), (None, None)]
    i1, i2 = (i[0] for i in items)
    assert _qrows(conn, code) == [(D(3), i1, RES_REJECTED, None), (D(5), i2, None, None)]
    assert _navs(conn, code) == {D(2): Decimal("10"), D(4): Decimal("10.1")}


# --- 2. marks ---------------------------------------------------------------------------------------------------------

# One scheme: S = 10 (D1); 13 (D2) opens the item; 11.5 (D3) passes S (+15%) and Q (-11.5%): loaded, item marked
# 'ambiguous'; 30 (D4) fails S (30 / 11.5 >= 2), Q is not used (S is now after it): joins the item as the new Q;
# 30.5 (D5) fails S, passes Q (+1.7%), Q / S = 30 / 11.5 = 2.61 >= 2: joins, item marked 'extreme_move';
# 11.6 (D6) passes S (+0.9%), fails Q: item resolved 'rejected_reverted'.
MARK_ROWS = {1: "10.00", 2: "13.00", 3: "11.50", 4: "30.00", 5: "30.50", 6: "11.60"}


def _mark_runs(code: int, runs: Sequence[Sequence[int]]) -> list[list[Line]]:
    return [[(code, MARK_ROWS[day], D(day)) for day in days] for days in runs]


@pytest.mark.parametrize("impl", IMPLS)
@pytest.mark.parametrize(
    "runs", [[[1], [2, 3, 4, 5]], [[1], [2], [3, 4, 5]]], ids=["item new in the run", "item from an earlier run"]
)
def test_last_mark_wins_when_item_is_marked_twice(conn, impl, runs):
    code = 900011
    with _using(impl):
        for lines in _mark_runs(code, runs):
            counts = _load(conn, lines)
    assert counts.item_stats["items_marked"] == 2  # validation marked it ambiguous, then extreme_move, in this run

    ((item_id, reason, mark, detail, _, resolution, _),) = _items(conn, code)
    assert (reason, mark, resolution) == (R_DAY_CHANGE, MARK_EXTREME, None)
    assert detail.startswith("Q / S = 2.6") and detail.endswith("is not strictly between 0.5 and 2"), detail
    assert _qrows(conn, code) == [(D(2), item_id, None, None), (D(4), item_id, None, None), (D(5), item_id, None, None)]
    assert _navs(conn, code) == {D(1): Decimal("10"), D(3): Decimal("11.5")}


@pytest.mark.parametrize("impl", IMPLS)
@pytest.mark.parametrize(
    "runs",
    [[[1], [2, 3, 4, 5, 6]], [[1], [2], [3, 4, 5, 6]], [[1], [2, 3, 4, 5], [6]]],
    ids=["same run, new item", "same run, item from an earlier run", "resolve in a later run"],
)
def test_resolve_after_mark_keeps_mark_and_takes_resolve_detail(conn, impl, runs):
    code = 900012
    with _using(impl):
        for lines in _mark_runs(code, runs):
            _load(conn, lines)
    run = _last_run_id(conn)

    ((item_id, _, mark, detail, _, resolution, resolved_run),) = _items(conn, code)
    assert (mark, resolution, resolved_run) == (MARK_EXTREME, RES_REJECTED, run)
    assert detail.startswith("next NAV 11.60 on 2026-11-06 reverted: "), detail
    assert _qrows(conn, code) == [(D(d), item_id, RES_REJECTED, None) for d in (2, 4, 5)]
    assert _navs(conn, code) == {D(1): Decimal("10"), D(3): Decimal("11.5"), D(6): Decimal("11.6")}


# --- 3. rows and their item's resolve ---------------------------------------------------------------------------------


@pytest.mark.parametrize("impl", IMPLS)
@pytest.mark.parametrize(
    "split", [[[1], [2, 3, 4]], [[1], [2], [3, 4]], [[1], [2, 3], [4]]], ids=["one run", "mixed", "earlier runs"]
)
@pytest.mark.parametrize(
    "navs, resolution",
    [
        # 20 vs S = 10 is a doubling, vs Q = 13 +53.8%: joins. 10.10 passes S, fails Q = 20: rejected, nothing loads.
        ({1: "10.00", 2: "13.00", 3: "20.00", 4: "10.10"}, RES_REJECTED),
        # 17 fails S (+70%) and Q (+30.8%): joins. 17.20 fails S, passes Q, Q / S = 1.7: confirmed; Q (17) and 17.20
        # load, the earlier row (13) stays unloaded but is resolved.
        ({1: "10.00", 2: "13.00", 3: "17.00", 4: "17.20"}, RES_CONFIRMED),
    ],
    ids=["rejected", "confirmed"],
)
def test_rows_recorded_before_resolve_are_resolved_with_their_item(conn, impl, split, navs, resolution):
    code = 900021
    with _using(impl):
        for days in split:
            _load(conn, [(code, navs[d], D(d)) for d in days])
    run = _last_run_id(conn)

    ((item_id, *_, item_res, resolved_run),) = _items(conn, code)
    assert (item_res, resolved_run) == (resolution, run)
    confirmed = resolution == RES_CONFIRMED
    assert _qrows(conn, code) == [
        (D(2), item_id, resolution, None),
        (D(3), item_id, resolution, run if confirmed else None),
    ]
    expected = {D(1): Decimal("10"), D(4): Decimal(navs[4])} | ({D(3): Decimal("17")} if confirmed else {})
    assert _navs(conn, code) == expected


def _crafted_decisions(code: int, days: Sequence[int]) -> list[Decision]:
    parsed = amfi.parse(_file([(code, f"{20 + d}.00", D(d)) for d in days]))
    return [Decision(QUARANTINE, row=r, reason=R_DAY_CHANGE, detail=f"crafted {r.nav_date}") for r in parsed.rows]


@pytest.mark.parametrize("impl", IMPLS)
@pytest.mark.parametrize("which", ["item from an earlier run", "item new in the run"])
def test_row_recorded_after_its_items_resolve_stays_unresolved(conn, impl, which):
    # Validation never produces this order (a resolved item is closed, so a later row opens a new item); the events
    # are crafted to pin down what both implementations do with it.
    code = 900031
    with _using(impl):
        _load(conn, [(code, "10.00", D(1))])
        _load(conn, [(code, "13.00", D(2))])  # existing open day-change item with one row (D2)
    ((existing, *_),) = _items(conn, code)
    decisions = _crafted_decisions(code, [3, 4])
    if which == "item new in the run":
        code = 900032
        decisions = _crafted_decisions(code, [3, 4])
        ref = -1
        events = [ItemEvent(EV_OPEN, -1, scheme_code=code, reason=R_DAY_CHANGE)]
    else:
        ref = existing
        events = []
    events += [
        ItemEvent(EV_ROW, ref, decision=0),
        ItemEvent(EV_RESOLVE, ref, scheme_code=code, value=RES_REJECTED, detail="crafted resolve"),
        ItemEvent(EV_ROW, ref, decision=1),
    ]
    run = db.start_run(conn, "test", "crafted")
    with conn.transaction():
        stats = IMPLS[impl](conn, decisions, events, run)
    assert stats["rows_recorded"] == 2 and stats["items_resolved"] == 1

    ((item_id, *_, res, resolved_run),) = _items(conn, code)
    assert (res, resolved_run) == (RES_REJECTED, run)
    rows = _qrows(conn, code)
    if which == "item from an earlier run":
        assert rows[0] == (D(2), item_id, RES_REJECTED, None)  # recorded in an earlier run, before the resolve
        rows = rows[1:]
    assert rows == [(D(3), item_id, RES_REJECTED, None), (D(4), item_id, None, None)]


# --- 4. refusals roll the whole load back -----------------------------------------------------------------------------

A, B, C, F, H, E = 900101, 900102, 900103, 900104, 900105, 900106
REFUSAL_RUN: list[Line] = [
    (A, "10.10", D(3)),  # passes S = 10, fails Q = 13: A's item resolved rejected_reverted
    (B, "13.05", D(3)),  # fails S, passes Q = 13: B's row from run 2 released, item resolved confirmed_by_next_nav
    (C, "0", D(1)),  # re-sighting of C's recorded nav_not_positive row: counted, not recorded again
    (F, "13.00", D(2)),  # F: new item, opened ...
    (F, "13.10", D(3)),  # ... and confirmed in this run: its row from this run is released
    (E, "10.00", D(3)),  # a new scheme's first NAV: inserted (and must be rolled back with the rest)
]


def _setup_refusal_db(conn: psycopg.Connection) -> dict[str, object]:
    _load(conn, [(A, "10.00", D(1)), (B, "10.00", D(1)), (C, "0", D(1)), (F, "10.00", D(1)), (H, "10.00", D(1))])
    _load(conn, [(A, "13.00", D(2)), (B, "13.00", D(2)), (H, "13.00", D(2)), (H, "10.10", D(3))])
    ids: dict[str, object] = {}
    for name, code in (("A", A), ("B", B), ("C", C), ("H", H)):
        ((item_id, *_rest),) = _items(conn, code)
        ids[f"{name}_item"] = item_id
    assert _items(conn, H)[0][5] == RES_REJECTED  # H's item was closed in run 2
    (ids["B_row"],) = conn.execute("SELECT id FROM raw.quarantine WHERE scheme_code = %s", (B,)).fetchone()
    (ids["C_line"],) = conn.execute("SELECT raw_line FROM raw.quarantine WHERE scheme_code = %s", (C,)).fetchone()
    return ids


def _index(events: list[ItemEvent], kind: str, pred: Callable[[ItemEvent], bool] = lambda e: True) -> int:
    (i,) = [i for i, e in enumerate(events) if e.kind == kind and pred(e)]
    return i


def _resighting(result: ValidationResult, code: int) -> int:
    (i,) = [
        i
        for i, d in enumerate(result.decisions)
        if d.outcome == QUARANTINE and not d.record and d.row is not None and d.row.scheme_code == code
    ]
    return i


def _mut_resolve_twice(r: ValidationResult, ids: dict) -> str:
    i = _index(r.events, EV_RESOLVE, lambda e: e.item == ids["A_item"])
    r.events.insert(i + 1, r.events[i])
    return re.escape(f"could not resolve quarantine item {ids['A_item']}: not open")


def _mut_mark_after_resolve(r: ValidationResult, ids: dict) -> str:
    i = _index(r.events, EV_RESOLVE, lambda e: e.item == ids["A_item"])
    r.events.insert(i + 1, ItemEvent(EV_MARK, ids["A_item"], scheme_code=A, value=MARK_AMBIGUOUS, detail="injected"))
    return re.escape(f"could not mark quarantine item {ids['A_item']}: not open")


def _mut_resolve_item_closed_earlier(r: ValidationResult, ids: dict) -> str:
    r.events.append(ItemEvent(EV_RESOLVE, ids["H_item"], scheme_code=H, value=RES_REJECTED, detail="injected"))
    return re.escape(f"could not resolve quarantine item {ids['H_item']}: not open")


def _mut_mark_item_closed_earlier(r: ValidationResult, ids: dict) -> str:
    r.events.append(ItemEvent(EV_MARK, ids["H_item"], scheme_code=H, value=MARK_EXTREME, detail="injected"))
    return re.escape(f"could not mark quarantine item {ids['H_item']}: not open")


def _mut_release_twice_earlier_row(r: ValidationResult, ids: dict) -> str:
    i = _index(r.events, EV_RELEASE, lambda e: e.quarantine_id == ids["B_row"])
    r.events.insert(i + 1, r.events[i])
    return re.escape(f"could not release quarantine row {ids['B_row']}: missing or already loaded")


def _mut_release_twice_row_of_this_run(r: ValidationResult, ids: dict) -> str:
    i = _index(r.events, EV_RELEASE, lambda e: e.decision is not None)
    r.events.insert(i + 1, r.events[i])
    return r"could not release quarantine row \d+: missing or already loaded"


def _mut_release_unknown_row(r: ValidationResult, ids: dict) -> str:
    r.events.append(ItemEvent(EV_RELEASE, ids["A_item"], quarantine_id=987_654_321))
    return re.escape("could not release quarantine row 987654321: missing or already loaded")


def _mut_record_already_recorded_row(r: ValidationResult, ids: dict) -> str:
    r.events.append(ItemEvent(EV_ROW, ids["C_item"], decision=_resighting(r, C)))
    return re.escape(f"quarantine row for line {ids['C_line']!r} ({R_NOT_POSITIVE}) was already recorded")


def _mut_record_same_row_twice_in_run(r: ValidationResult, ids: dict) -> str:
    i = _index(r.events, EV_ROW)
    r.events.insert(i + 1, r.events[i])
    # Old: "quarantine row for line ... was already recorded"; new: "a quarantined decision was recorded twice in one
    # run". Both refuse; the message differs (validation never produces this order).
    return r"was already recorded|recorded twice in one run"


REFUSALS = {
    "resolve twice": _mut_resolve_twice,
    "mark after resolve": _mut_mark_after_resolve,
    "resolve an item closed in an earlier run": _mut_resolve_item_closed_earlier,
    "mark an item closed in an earlier run": _mut_mark_item_closed_earlier,
    "release twice (row of an earlier run)": _mut_release_twice_earlier_row,
    "release twice (row of this run)": _mut_release_twice_row_of_this_run,
    "release an unknown row": _mut_release_unknown_row,
    "record a row already recorded in an earlier run": _mut_record_already_recorded_row,
    "record the same row twice in one run": _mut_record_same_row_twice_in_run,
}


@contextmanager
def _inject(mutate: Callable[[ValidationResult], object]) -> Iterator[None]:
    """Let validation run as usual, then change its event list before the load applies it."""
    real = load_module.validate

    def validate(*args, **kwargs):
        result = real(*args, **kwargs)
        mutate(result)
        return result

    with mock.patch.object(load_module, "validate", validate):
        yield


@pytest.mark.parametrize("impl", IMPLS)
def test_refusal_run_loads_cleanly_without_injected_events(conn, impl):
    """Control for the refusal tests: the same file, with the events validation produced, loads."""
    with _using(impl):
        _setup_refusal_db(conn)
        counts = _load(conn, REFUSAL_RUN)
    assert counts.item_stats == {
        "rows_recorded": 1,  # F's 13.00
        "items_opened": 1,  # F's item
        "items_marked": 0,
        "items_resolved": 3,  # A rejected, B confirmed, F confirmed
        "rows_released": 2,  # B's row of run 2, F's row of this run
    }
    assert [i[5] for i in _items(conn, A)] == [RES_REJECTED]
    assert [i[5] for i in _items(conn, B)] == [RES_CONFIRMED]
    assert _navs(conn, E) == {D(3): Decimal("10")}


@pytest.mark.parametrize("impl", IMPLS)
@pytest.mark.parametrize("case", REFUSALS)
def test_refused_events_roll_back_the_whole_load(conn, impl, case):
    with _using(impl):
        ids = _setup_refusal_db(conn)
        before = _full_snapshot(conn)
        expected: list[str] = []
        with _inject(lambda r: expected.append(REFUSALS[case](r, ids))):
            with pytest.raises(RuntimeError) as err:
                _load(conn, REFUSAL_RUN)
    assert re.search(expected[0], str(err.value)), str(err.value)
    assert _full_snapshot(conn) == before
    assert _navs(conn, E) == {}  # the new scheme's NAV, written earlier in the same load, is gone
    assert conn.execute("SELECT status FROM raw.ingest_runs ORDER BY run_id DESC LIMIT 1").fetchone() == ("failed",)


# --- 5. same rows as one by one ---------------------------------------------------------------------------------------


def _synthetic_files(n: int) -> list[bytes]:
    """Nightly-like files that exercise every item event: confirmations and rejections of items from earlier runs and
    from the same run, marks, resolve-then-reopen, rows without a scheme code, a non-positive NAV, and re-runs."""
    codes = [900_500 + i for i in range(n)]
    chain = [950_500 + i for i in range(max(n // 10, 4))]
    a = [(c, "10.00", D(2)) for c in codes + chain]
    b: list[Line | str] = []
    for i, c in enumerate(codes):
        g = i % 5
        b.append((c, {0: "13.00", 1: "13.00", 2: "30.00", 3: "13.00", 4: "10.10"}[g], D(3)))
        if g == 0:
            b.append((c, "13.10", D(4)))  # confirms the item opened just above
    b += [f"X{j};Test Fund X{j};Direct Plan;Growth;;;11.00;03-Nov-2026" for j in range(max(n // 10, 2))]
    b += [(codes[-1] + 1, "0", D(3)), "900500;malformed line"]
    c_: list[Line] = []
    for i, c in enumerate(codes):
        g = i % 5
        if g == 1:
            c_.append((c, "13.05", D(4)))  # confirms an item from run b
            if i % 10 == 1:
                c_.append((c, "20.00", D(5)))  # and a new item opens for the same key
        elif g == 2:
            c_.append((c, "30.50", D(4)))  # Q / S = 3: extreme_move
            if i % 10 == 2:
                c_.append((c, "10.10", D(5)))  # then rejected in the same run
        elif g == 3:
            c_.append((c, "11.50" if i % 2 == 0 else "10.05", D(4)))  # ambiguous / rejected
        elif g == 4:
            c_.append((c, "10.20", D(4)))
    d_: list[Line] = []
    for i, c in enumerate(chain):
        if i % 2 == 0:
            for nav, day in (("13.00", 3), ("13.10", 4), ("20.00", 5), ("20.20", 6), ("30.00", 9)):
                d_.append((c, nav, D(day)))
        else:
            for nav, day in (("30.00", 3), ("30.50", 4), ("10.10", 5), ("14.00", 6)):
                d_.append((c, nav, D(day)))
    files = [_file(x) for x in (a, b, c_, d_)]
    samples = [(SAMPLES / n).read_bytes() for n in ("history_2006_sample.txt", "history_2026_sample.txt")]
    return samples + files + files[1:] + samples


def test_synthetic_nightly_sequence_gives_same_rows_as_one_by_one(conn):
    files = _synthetic_files(40)
    old_outcomes, old_rows = _run_sequence(conn, "old", files)
    new_outcomes, new_rows = _run_sequence(conn, "new", files)
    assert all(isinstance(o, dict) for o in old_outcomes), old_outcomes
    assert new_outcomes == old_outcomes
    for table in COMPARE_QUERIES:
        assert new_rows[table] == old_rows[table], table
    # The sequence really exercised the paths under test.
    total = {k: sum(o[k] for o in new_outcomes) for k in new_outcomes[0]}
    assert all(v > 0 for v in total.values()), total
    assert {MARK_AMBIGUOUS, MARK_EXTREME} <= {r[3] for r in new_rows["quarantine_item"]}  # r[3]: review_mark


def _crafted_cases(existing: int, code: int) -> dict[str, list[ItemEvent]]:
    new = 900_202
    return {
        "row after resolve, existing item": [
            ItemEvent(EV_ROW, existing, decision=0),
            ItemEvent(EV_RESOLVE, existing, scheme_code=code, value=RES_REJECTED, detail="r"),
            ItemEvent(EV_ROW, existing, decision=1),
        ],
        "row after resolve, new item": [
            ItemEvent(EV_OPEN, -1, scheme_code=new, reason=R_DAY_CHANGE),
            ItemEvent(EV_ROW, -1, decision=0),
            ItemEvent(EV_MARK, -1, scheme_code=new, value=MARK_AMBIGUOUS, detail="m"),
            ItemEvent(EV_RESOLVE, -1, scheme_code=new, value=RES_REJECTED, detail="r"),
            ItemEvent(EV_ROW, -1, decision=1),
        ],
        "resolve existing, then open the same key": [
            ItemEvent(EV_RESOLVE, existing, scheme_code=code, value=RES_REJECTED, detail="r"),
            ItemEvent(EV_OPEN, -1, scheme_code=code, reason=R_DAY_CHANGE),
            ItemEvent(EV_ROW, -1, decision=0),
        ],
        "mark existing twice, then resolve": [
            ItemEvent(EV_MARK, existing, scheme_code=code, value=MARK_AMBIGUOUS, detail="m1"),
            ItemEvent(EV_ROW, existing, decision=0),
            ItemEvent(EV_MARK, existing, scheme_code=code, value=MARK_EXTREME, detail="m2"),
            ItemEvent(EV_RESOLVE, existing, scheme_code=code, value=RES_CONFIRMED, detail="r"),
        ],
        "record a row of this run, release it, resolve": [
            ItemEvent(EV_ROW, existing, decision=0),
            ItemEvent(EV_RELEASE, existing, decision=0),
            ItemEvent(EV_RESOLVE, existing, scheme_code=code, value=RES_CONFIRMED, detail="c"),
        ],
        "two new items for one key, the first resolved before the second opens": [
            ItemEvent(EV_OPEN, -1, scheme_code=new, reason=R_DAY_CHANGE),
            ItemEvent(EV_ROW, -1, decision=0),
            ItemEvent(EV_RESOLVE, -1, scheme_code=new, value=RES_REJECTED, detail="r"),
            ItemEvent(EV_OPEN, -2, scheme_code=new, reason=R_DAY_CHANGE),
            ItemEvent(EV_ROW, -2, decision=1),
            ItemEvent(EV_MARK, -2, scheme_code=new, value=MARK_EXTREME, detail="m"),
        ],
    }


@pytest.mark.parametrize("case", list(_crafted_cases(0, 0)))
def test_crafted_event_lists_give_same_rows_as_one_by_one(conn, case):
    code = 900_201
    results = {}
    for impl in IMPLS:
        _reset(conn)
        with _using(impl):
            _load(conn, [(code, "10.00", D(1))])
            _load(conn, [(code, "13.00", D(2))])
        ((existing, *_),) = _items(conn, code)
        events = _crafted_cases(existing, code)[case]
        decisions = _crafted_decisions(code, [3, 4])
        run = db.start_run(conn, "test", "crafted")
        with conn.transaction():
            stats = IMPLS[impl](conn, decisions, events, run)
        results[impl] = (stats, _compare_snapshot(conn))
    assert results["new"] == results["old"]


# Hypothesis: each of up to three schemes (970003 is debt, 5% limit) gets a NAV path that starts at 10.00 (the first
# NAV, so S exists) and moves through levels chosen to make jumps, confirmations, reversions, halvings, doublings and
# ambiguous passes likely, on increasing dates. The path's rows are spread over 1 to 4 files, mostly in date order
# (sometimes not, which makes late rows); a file may get an odd line; the first file may be loaded again at the end.
NAV_LEVELS = ["10.00", "10.10", "11.50", "13.00", "13.10", "17.00", "30.00", "30.50", "4.00", "0", "N.A."]
SCHEMES = (970001, 970002, 970003)
ODD_LINES = [
    "X1;Test Fund X;Direct Plan;Growth;;;11.00;03-Nov-2026",  # no scheme code
    "970001;malformed line",  # wrong number of fields
    "970002;Test Fund 970002;Direct Plan;Growth;;;10.00;31-Feb-2026",  # bad date, with a code
]


@st.composite
def _file_sequences(draw: st.DrawFn) -> list[list[Line | str]]:
    n_files = draw(st.integers(1, 4))
    files: list[list[Line | str]] = [[] for _ in range(n_files)]
    for code in draw(st.lists(st.sampled_from(SCHEMES), min_size=1, max_size=3, unique=True)):
        navs = ["10.00", *draw(st.lists(st.sampled_from(NAV_LEVELS), min_size=1, max_size=7))]
        day = 1
        path: list[Line] = []
        for nav in navs:
            day += draw(st.integers(1, 3))
            path.append((code, nav, D(day)))
        where = draw(st.lists(st.integers(0, n_files - 1), min_size=len(path), max_size=len(path)))
        if draw(st.integers(0, 3)) > 0:
            where.sort()  # three times in four: the scheme's rows arrive in date order
        for line, f in zip(path, where, strict=True):
            files[f].append(line)
    for f in files:
        f += draw(st.lists(st.sampled_from(ODD_LINES), max_size=1))
    if draw(st.booleans()):
        files.append(list(files[0]))  # a re-run of the first file changes nothing
    return files


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(files=_file_sequences())
def test_property_validated_files_give_same_rows_as_one_by_one(db_url, files):
    data = [_file(f) for f in files]
    with db.connect(db_url) as c:
        old_outcomes, old_rows = _run_sequence(c, "old", data)
        new_outcomes, new_rows = _run_sequence(c, "new", data)
    assert new_outcomes == old_outcomes
    assert new_rows == old_rows
    # Events produced by validation are always applicable.
    assert all(isinstance(o, dict) for o in new_outcomes), new_outcomes
    # What the example exercised (pytest --hypothesis-show-statistics).
    for o in new_outcomes:
        for k, v in o.items():
            if v:
                event(k)
        if o["items_resolved"] and o["items_opened"]:
            event("a run that both resolved and opened items")
    if {MARK_AMBIGUOUS, MARK_EXTREME} & {r[3] for r in new_rows["quarantine_item"]}:
        event("an item was marked")
