"""The windowed database read of engine.compute (PR #28, issue #25) against METRICS.md.

The engine reads about 1,840 days of NAV history per scheme (plus one anchor NAV before it), not the whole history.
The rulebook decides what that must not change:

* a windowed read gives the same output as a read of the whole history (the CSV path reads everything);
* §0.3 rule 3: a start date whose last earlier NAV is more than 7 days back is ``stale_start``, however old that NAV is;
* §0.3 rule 4, §2, §4: a scheme with no NAV on or before the start is ``insufficient_history``; a scheme with any
  earlier NAV is not;
* §0.2: with ``--fixed-as-of`` the as-of date is ``--as-of`` itself, so the window is measured back from it.

Expected values below come from those rules and from the series built in this file, not from engine/compute.py.
Skipped when DATABASE_URL is not set. The memory guard also needs FR_RUN_SLOW=1 (marker ``slow``).
"""

from __future__ import annotations

import csv
import os
import resource
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL is not set")

psycopg = pytest.importorskip("psycopg")

from engine import compute  # noqa: E402
from tests.integration.test_engine_compute_db import fresh_db  # noqa: E402,F401  (fixture)

ROOT = Path(__file__).resolve().parents[2]
AS_OF = date(2024, 12, 16)
EPOCH = date(1970, 1, 1)
#: A window a little longer than the longest period (5 years = 1,827 days at most, plus 7 days of lookup rule).
WINDOW = 1840

# (code, first date, last date, dates to leave out as (from, to) inclusive). Daily on business days.
SPECS: dict[int, tuple[str, str, list[tuple[str, str]]]] = {
    # full, ordinary history much longer than the window
    201: ("2015-01-01", "2024-12-16", []),
    # history ends in 2016, resumes in 2020: the only NAV on or before the 5y start is years older than the window
    202: ("2015-06-01", "2024-12-16", [("2016-12-31", "2020-01-01")]),
    # first NAV inside the window, after the 5y start (2019-12-16) and a bit after the window start
    203: ("2021-06-01", "2024-12-16", []),
    204: ("2019-12-20", "2024-12-16", []),
    # last NAV 6 days before as_of: still passes the lookup rule for the end
    205: ("2016-01-04", "2024-12-10", []),
    # last NAV a year and a half before as_of
    206: ("2016-01-04", "2023-06-01", []),
    # NAVs missing 2019-12-12 to 2019-12-17: the 5y start (2019-12-16) uses 2019-12-11, 5 days back, not stale
    207: ("2016-01-04", "2024-12-16", [("2019-12-12", "2019-12-17")]),
}


def _series(code: int, first: str, last: str, holes: list[tuple[str, str]]) -> pd.DataFrame:
    rng = np.random.default_rng(code)
    days = pd.bdate_range(first, last)
    for lo, hi in holes:
        days = days[(days < lo) | (days > hi)]
    navs = 50.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, len(days))))
    return pd.DataFrame(
        {"scheme_code": code, "nav_date": [d.date().isoformat() for d in days], "nav": np.round(navs, 4)}
    )


@pytest.fixture
def window_db(fresh_db: str, tmp_path: Path) -> tuple[str, Path, pd.DataFrame]:  # noqa: F811
    frame = pd.concat([_series(c, *spec) for c, spec in SPECS.items()], ignore_index=True)
    csv_path = tmp_path / "navs.csv"
    frame.to_csv(csv_path, index=False, float_format="%.4f")
    with psycopg.connect(fresh_db) as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO ref.scheme (scheme_code, scheme_name) VALUES (%s, %s)", [(c, f"S{c}") for c in SPECS]
        )
        cur.execute("INSERT INTO raw.ingest_runs (job, status) VALUES ('test', 'success') RETURNING run_id")
        run_id = cur.fetchone()[0]
        with cur.copy("COPY ts.nav (scheme_code, nav_date, nav, source, run_id) FROM STDIN") as copy:
            for r in frame.itertuples(index=False):
                copy.write_row((int(r.scheme_code), r.nav_date, f"{r.nav:.4f}", "history", run_id))
    return fresh_db, csv_path, frame


def _run(out: Path, *args: str, navs: Path | None = None, as_of: str = AS_OF.isoformat()) -> list[dict[str, str]]:
    argv = ["--as-of", as_of, "--run-date", as_of, "--run-id", "w", "--out", str(out), *args]
    if navs is not None:
        argv += ["--navs", str(navs)]
    assert compute.main(argv) == 0
    with out.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _by(rows: list[dict[str, str]]) -> dict[tuple[int, str], dict[str, str]]:
    return {(int(r["scheme_code"]), r["metric"]): r for r in rows}


# (1) windowed read == full-history read ------------------------------------------------------------------------


@pytest.mark.parametrize("as_of", ["2024-12-16", "2024-06-30", "2023-03-15"])
@pytest.mark.parametrize("mode", [(), ("--fixed-as-of",)])
@pytest.mark.parametrize("chunk", ["1", "1000"])
def test_windowed_db_output_equals_full_history_output(
    window_db: tuple[str, Path, pd.DataFrame], tmp_path: Path, as_of: str, mode: tuple[str, ...], chunk: str
) -> None:
    _, navs, _ = window_db
    db_out, csv_out = tmp_path / "db.csv", tmp_path / "csv.csv"
    db_rows = _run(db_out, *mode, "--chunk", chunk, as_of=as_of)
    csv_rows = _run(csv_out, *mode, "--chunk", chunk, navs=navs, as_of=as_of)
    assert db_out.read_bytes() == csv_out.read_bytes()
    # not a vacuous comparison: some values and some null reasons are present
    assert any(r["value"] != "" for r in db_rows) and any(r["reason"] != "" for r in db_rows)
    assert len(db_rows) == len(csv_rows) > 0


# (2) a gap before the 5-year start ------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [(), ("--fixed-as-of",)])
def test_gap_before_five_year_start_is_stale_not_insufficient(
    window_db: tuple[str, Path, pd.DataFrame], tmp_path: Path, mode: tuple[str, ...]
) -> None:
    by = _by(_run(tmp_path / "o.csv", *mode))
    # §0.3 rule 3: last NAV on or before 2019-12-16 is in 2016, far more than 7 days back
    cagr = by[(202, "cagr_5y")]
    assert cagr["value"] == "" and cagr["reason"] == "stale_start"
    # §4: the scheme has older NAVs, so rule 1 (insufficient_history) does not apply. The first instalment is the
    # 1st on or after 2019-12-16, i.e. 2020-01-01, which buys on the next NAV date 2020-01-02 (1 day late, within the
    # 7-day limit), so the SIP has a value.
    sip = by[(202, "sip_xirr_5y")]
    assert sip["reason"] != "insufficient_history"
    assert sip["reason"] == "" and sip["value"] != ""
    # shorter periods are untouched by the gap
    assert by[(202, "cagr_3y")]["value"] != "" and by[(202, "cagr_1y")]["value"] != ""


# (3) first NAV inside the window ---------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [(), ("--fixed-as-of",)])
@pytest.mark.parametrize("code", [203, 204])
def test_first_nav_inside_window_is_insufficient_history(
    window_db: tuple[str, Path, pd.DataFrame], tmp_path: Path, mode: tuple[str, ...], code: int
) -> None:
    by = _by(_run(tmp_path / "o.csv", *mode))
    for metric in ("cagr_5y", "sip_xirr_5y"):
        r = by[(code, metric)]
        assert r["value"] == "" and r["reason"] == "insufficient_history", (code, metric, r)
    assert by[(code, "cagr_1y")]["value"] != ""


def test_long_scheme_with_edge_gap_still_has_five_year_values(
    window_db: tuple[str, Path, pd.DataFrame], tmp_path: Path
) -> None:
    """207: the start date's NAV is the one just before the window start. Value checked by hand from the NAVs."""
    _, _, frame = window_db
    by = _by(_run(tmp_path / "o.csv"))
    s = frame[frame.scheme_code == 207].set_index("nav_date")["nav"]
    start_nav, end_nav = s["2019-12-11"], s["2024-12-16"]
    days = (date(2024, 12, 16) - date(2019, 12, 11)).days  # the dates actually used (§2)
    expected = (end_nav / start_nav) ** (365 / days) - 1
    got = by[(207, "cagr_5y")]
    assert got["reason"] == "" and got["value"] != ""
    assert float(got["value"]) == pytest.approx(expected, rel=1e-7)
    assert by[(207, "sip_xirr_5y")]["reason"] != "insufficient_history"


# (4) fixed_as_of measures the window from --as-of -------------------------------------------------------------


def _panel_dates(url: str, as_of: date, code: int, fixed: bool) -> list[date]:
    panels = list(compute.db_panels(url, as_of, [code], 10, fixed_as_of=fixed))
    assert len(panels) == 1
    p = panels[0]
    return [EPOCH + timedelta(days=int(d)) for d in p.days[p.first[0] : p.stop[0]]]


def test_fixed_as_of_window_is_measured_from_the_as_of_date(window_db: tuple[str, Path, pd.DataFrame]) -> None:
    url, _, _ = window_db
    # 206 stopped on 2023-06-01, 562 days before as_of; daily history from 2016-01-04
    fixed = _panel_dates(url, AS_OF, 206, True)
    free = _panel_dates(url, AS_OF, 206, False)
    assert fixed[-1] == free[-1] == date(2023, 6, 1)
    # not fixed: window back from its own last NAV (2023-06-01) reaches into 2018
    assert free[0] <= date(2023, 6, 1) - timedelta(days=WINDOW - 7)
    assert free[0] < date(2019, 1, 1)
    # fixed: window back from --as-of (2019-12-12 or so), at most one anchor NAV older than that
    lo = AS_OF - timedelta(days=WINDOW)
    assert [d for d in fixed if d < lo] in ([], [fixed[0]])
    assert fixed[0] >= lo - timedelta(days=7)
    assert len(fixed) < len(free)
    # everything inside the window is there: every business day from lo to the last NAV
    inside = [d for d in fixed if d >= lo]
    assert inside == [d.date() for d in pd.bdate_range(inside[0], "2023-06-01")]


def test_fixed_as_of_ignores_later_navs_and_unknown_schemes(window_db: tuple[str, Path, pd.DataFrame]) -> None:
    url, _, _ = window_db
    early = date(2022, 6, 30)
    for fixed in (False, True):
        dates = _panel_dates(url, early, 201, fixed)
        assert max(dates) <= early
        assert min(dates) < early - timedelta(days=WINDOW - 7)


# (5) memory guard (skipped by default) -------------------------------------------------------------------------

SLOW_SCHEMES = int(os.environ.get("FR_SLOW_SCHEMES", "3000"))
SLOW_DAYS = int(os.environ.get("FR_SLOW_DAYS", "3000"))
#: Peak resident memory allowed for the whole engine process, in MB (the Render plan has 512).
SLOW_LIMIT_MB = int(os.environ.get("FR_SLOW_LIMIT_MB", "400"))


@pytest.mark.slow
@pytest.mark.skipif(os.environ.get("FR_RUN_SLOW") != "1", reason="slow memory guard: set FR_RUN_SLOW=1 to run")
def test_memory_stays_under_limit_on_a_large_database(fresh_db: str, tmp_path: Path) -> None:  # noqa: F811
    """SLOW_SCHEMES schemes of SLOW_DAYS daily NAVs, generated in SQL; the engine process stays under the limit."""
    with psycopg.connect(fresh_db) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO raw.ingest_runs (job, status) VALUES ('test', 'success') RETURNING run_id")
        run_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO ref.scheme (scheme_code, scheme_name) SELECT g, 'S' || g FROM generate_series(1, %s) g",
            (SLOW_SCHEMES,),
        )
        cur.execute(
            "INSERT INTO ts.nav (scheme_code, nav_date, nav, source, run_id) "
            "SELECT s, DATE '2024-12-16' - d, round((10 + (s %% 50) + d * 0.001)::numeric, 4), 'history', %s "
            "FROM generate_series(1, %s) s CROSS JOIN generate_series(0, %s - 1) d",
            (run_id, SLOW_SCHEMES, SLOW_DAYS),
        )
    code = (
        "import resource, sys\n"
        "from engine import compute\n"
        "rc = compute.main(sys.argv[1:])\n"
        "print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)\n"
        "sys.exit(rc)\n"
    )
    out = tmp_path / "o.csv"
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            "--as-of",
            "2024-12-16",
            "--run-date",
            "2024-12-16",
            "--run-id",
            "m",
            "--out",
            str(out),
        ],
        env={**os.environ, "DATABASE_URL": fresh_db},
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    peak_mb = int(done.stdout.strip().splitlines()[-1]) / 1024  # Linux reports kB
    assert out.stat().st_size > 0
    assert peak_mb < SLOW_LIMIT_MB, f"peak {peak_mb:.0f} MB for {SLOW_SCHEMES} x {SLOW_DAYS} NAVs"


_ = resource  # used in the subprocess source above only on Linux
