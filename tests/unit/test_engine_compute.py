"""Unit tests for engine/compute.py on the CSV path: chunk independence, byte-identical reruns, the as-of rule (§0.2).

The database path is tested in tests/integration/test_engine_compute_db.py.
"""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from engine import compute
from engine import metrics as m

AS_OF = "2024-12-16"


def write_navs(path: Path) -> Path:
    """Seven schemes: long and short histories, gaps, a scheme that stopped early and one that starts after as_of.

    NAVs are written with 4 decimals, as AMFI publishes them.
    """
    rng = np.random.default_rng(20261217)
    lines = ["scheme_code,nav_date,nav"]
    specs = [
        (101, "2017-01-02", "2024-12-16", 1.0),  # long history, NAV on as_of
        (102, "2019-03-01", "2024-12-13", 0.8),  # last NAV the Friday before as_of, with gaps
        (103, "2024-02-01", "2024-12-16", 1.0),  # under one year old
        (104, "2015-06-01", "2024-10-31", 1.0),  # stopped publishing before as_of
        (105, "2025-01-01", "2025-03-01", 1.0),  # starts after as_of: no rows
        (106, "2021-12-15", "2024-12-16", 0.3),  # sparse
        (107, "2020-01-01", "2024-12-16", 1.0),
    ]
    for code, start, end, keep in specs:
        days = pd.bdate_range(start, end)
        days = days[(rng.random(len(days)) < keep) | (days == days[-1]) | (days == days[0])]
        navs = rng.uniform(5, 500) * np.exp(np.cumsum(rng.normal(0.0003, 0.01, len(days))))
        lines += [f"{code},{d.date().isoformat()},{v:.4f}" for d, v in zip(days, navs, strict=True)]
    # input order must not matter
    body = lines[1:]
    rng.shuffle(body)
    path.write_text("\n".join([lines[0], *body]) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def navs_csv(tmp_path: Path) -> Path:
    return write_navs(tmp_path / "navs.csv")


def run_csv(navs: Path, out: Path, *extra: str) -> bytes:
    assert compute.main(["--as-of", AS_OF, "--navs", str(navs), "--out", str(out), "--run-id", "t1", *extra]) == 0
    return out.read_bytes()


def read_out(data: bytes) -> list[dict[str, str]]:
    return list(csv.DictReader(data.decode("utf-8").splitlines()))


@pytest.mark.parametrize("chunk", ["1", "2", "3", "7"])
def test_output_independent_of_chunk(navs_csv: Path, tmp_path: Path, chunk: str) -> None:
    big = run_csv(navs_csv, tmp_path / "big.csv", "--chunk", "1000")
    small = run_csv(navs_csv, tmp_path / f"c{chunk}.csv", "--chunk", chunk)
    assert small == big


def test_same_input_gives_byte_identical_csv(navs_csv: Path, tmp_path: Path) -> None:
    first = run_csv(navs_csv, tmp_path / "a.csv")
    second = run_csv(navs_csv, tmp_path / "b.csv")
    assert first == second
    third = run_csv(write_navs(tmp_path / "navs2.csv"), tmp_path / "c.csv")  # same data, rewritten
    assert third == first


def test_output_shape_and_columns(navs_csv: Path, tmp_path: Path) -> None:
    rows = read_out(run_csv(navs_csv, tmp_path / "o.csv"))
    assert list(rows[0].keys()) == compute.OUTPUT_COLUMNS
    codes = sorted({int(r["scheme_code"]) for r in rows})
    assert codes == [101, 102, 103, 104, 106, 107]  # 105 has no NAV by as_of
    assert len(rows) == len(codes) * len(m.METRICS)
    assert {r["metrics_version"] for r in rows} == {m.METRICS_VERSION}
    assert {r["run_id"] for r in rows} == {"t1"}
    for r in rows:
        assert (r["value"] == "") != (r["reason"] == ""), r  # a value or a reason, never both or neither
    # one block per scheme, metrics in METRICS order
    assert [r["metric"] for r in rows[: len(m.METRICS)]] == list(m.METRICS)


def test_as_of_is_each_schemes_latest_nav_date(navs_csv: Path, tmp_path: Path) -> None:
    """§0.2: by default each scheme's as_of is its latest NAV date on or before --as-of."""
    frame = pd.read_csv(navs_csv)
    rows = read_out(run_csv(navs_csv, tmp_path / "o.csv"))
    as_of = {int(r["scheme_code"]): r["as_of"] for r in rows}
    for code, got in as_of.items():
        dates = frame.loc[(frame.scheme_code == code) & (frame.nav_date <= AS_OF), "nav_date"]
        assert got == dates.max()
    assert as_of[102] == "2024-12-13" and as_of[104] == "2024-10-31"
    by = {(int(r["scheme_code"]), r["metric"]): r for r in rows}
    assert by[(103, "cagr_1y")]["reason"] == m.INSUFFICIENT_HISTORY
    assert by[(103, "sip_xirr_1y")]["reason"] == m.INSUFFICIENT_HISTORY
    assert by[(101, "cagr_5y")]["value"] != ""


def test_fixed_as_of_uses_lookup_rule(navs_csv: Path, tmp_path: Path) -> None:
    rows = read_out(run_csv(navs_csv, tmp_path / "o.csv", "--fixed-as-of"))
    assert {r["as_of"] for r in rows} == {AS_OF}
    by = {(int(r["scheme_code"]), r["metric"]): r for r in rows}
    # 104's last NAV is 2024-10-31, more than 7 days before 2024-12-16
    assert all(by[(104, k)]["reason"] == m.STALE_START for k in m.METRICS)
    # 105 has no NAV by 2024-12-16 at all, so it is not in the panel
    assert not any(code == 105 for code, _ in by)


def test_values_match_metrics_module(navs_csv: Path, tmp_path: Path) -> None:
    """The CSV carries the engine value at full precision (shortest round-trip text)."""
    rows = read_out(run_csv(navs_csv, tmp_path / "o.csv"))
    frame = pd.read_csv(navs_csv, dtype={"nav": str})
    for r in rows[:: len(m.METRICS) // 3 or 1]:
        sub = frame[frame.scheme_code == int(r["scheme_code"])]
        s = pd.Series([float(x) for x in sub.nav], index=pd.to_datetime(sub.nav_date)).sort_index()
        res = m.compute_metric(s, date.fromisoformat(r["as_of"]), r["metric"])
        assert r["value"] == ("" if res.value is None else repr(res.value))
        assert r["reason"] == (res.reason or "")


def test_schemes_filter(navs_csv: Path, tmp_path: Path) -> None:
    rows = read_out(run_csv(navs_csv, tmp_path / "o.csv", "--schemes", "107", "101"))
    assert sorted({int(r["scheme_code"]) for r in rows}) == [101, 107]


def test_missing_database_url_returns_2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert compute.main(["--as-of", AS_OF, "--out", str(tmp_path / "o.csv")]) == 2


def test_duplicate_nav_in_csv_raises(tmp_path: Path) -> None:
    path = tmp_path / "dup.csv"
    path.write_text("scheme_code,nav_date,nav\n1,2024-01-01,10.0\n1,2024-01-01,10.5\n", encoding="utf-8")
    with pytest.raises(ValueError, match="more than one NAV"):
        run_csv(path, tmp_path / "o.csv")


def test_zero_nav_in_csv_raises(tmp_path: Path) -> None:
    path = tmp_path / "zero.csv"
    path.write_text("scheme_code,nav_date,nav\n1,2024-01-01,10.0\n1,2024-01-02,0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="greater than 0"):
        run_csv(path, tmp_path / "o.csv")
