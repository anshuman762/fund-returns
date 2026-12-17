"""Unit tests for engine/compute.py on the CSV path: chunk independence, byte-identical reruns, the as-of rule (§0.2),
the output columns, the SIP totals beside a null XIRR (§4, 1.3.0) and the inactive mark (§0.6, 1.3.0).

Every run pins ``--run-date`` (except the test of its default, which patches ``compute.today_ist``), so no result
depends on the clock. The database path is tested in tests/integration/test_engine_compute_db.py.
"""

from __future__ import annotations

import csv
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from engine import compute
from engine import metrics as m

AS_OF = "2024-12-16"
#: Pinned run date (§0.6). With it, scheme 104 (last NAV 2024-10-31) is inactive and every other scheme is active.
RUN_DATE = "2024-12-16"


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


def run_csv(navs: Path, out: Path, *extra: str, as_of: str = AS_OF) -> bytes:
    """Run engine.compute on a NAV CSV; ``--run-date`` is RUN_DATE unless ``extra`` gives one."""
    pin = [] if "--run-date" in extra else ["--run-date", RUN_DATE]
    args = ["--as-of", as_of, "--navs", str(navs), "--out", str(out), "--run-id", "t1", *pin, *extra]
    assert compute.main(args) == 0
    return out.read_bytes()


def read_out(data: bytes) -> list[dict[str, str]]:
    return list(csv.DictReader(data.decode("utf-8").splitlines()))


@pytest.mark.parametrize("mode", [(), ("--fixed-as-of",)])
@pytest.mark.parametrize("chunk", ["1", "2", "3", "7"])
def test_output_independent_of_chunk(navs_csv: Path, tmp_path: Path, chunk: str, mode: tuple[str, ...]) -> None:
    big = run_csv(navs_csv, tmp_path / "big.csv", "--chunk", "1000", *mode)
    small = run_csv(navs_csv, tmp_path / f"c{chunk}.csv", "--chunk", chunk, *mode)
    assert small == big
    # the new columns are part of what is compared: some totals and both inactive values are present
    rows = read_out(big)
    assert {r["inactive"] for r in rows} == {"true", "false"}
    assert any(r["total_invested"] != "" for r in rows)


def test_same_input_gives_byte_identical_csv(navs_csv: Path, tmp_path: Path) -> None:
    first = run_csv(navs_csv, tmp_path / "a.csv")
    second = run_csv(navs_csv, tmp_path / "b.csv")
    assert first == second
    third = run_csv(write_navs(tmp_path / "navs2.csv"), tmp_path / "c.csv")  # same data, rewritten
    assert third == first
    # an explicit --run-date equal to the pinned one is the same run
    assert run_csv(navs_csv, tmp_path / "d.csv", "--run-date", RUN_DATE) == first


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


# ----------------------------------------------------------------------------------------------------------------------
# Output columns (1.3.0 appends four after the 1.2.1 seven)
# ----------------------------------------------------------------------------------------------------------------------

COLUMNS_1_2_1 = ["scheme_code", "metric", "as_of", "value", "reason", "metrics_version", "run_id"]
NEW_COLUMNS = ["total_invested", "final_value", "gain", "inactive"]


def test_header_is_exactly_eleven_columns_first_seven_unchanged(navs_csv: Path, tmp_path: Path) -> None:
    data = run_csv(navs_csv, tmp_path / "o.csv")
    header = data.decode("utf-8").splitlines()[0]
    assert header == ",".join(COLUMNS_1_2_1 + NEW_COLUMNS)
    assert compute.OUTPUT_COLUMNS == COLUMNS_1_2_1 + NEW_COLUMNS
    # every data row has exactly 11 fields
    assert {len(row) for row in csv.reader(data.decode("utf-8").splitlines())} == {11}


# ----------------------------------------------------------------------------------------------------------------------
# §4 "Totals when the XIRR is null" (1.3.0) through the CSV
# ----------------------------------------------------------------------------------------------------------------------

TOTALS_REPORTED = {m.XIRR_UNDEFINED_SINGLE_DATE, m.STALE_INSTALMENT, m.XIRR_NO_ROOT}
TOTALS_EMPTY = {m.INSUFFICIENT_HISTORY, m.STALE_START, m.NO_NAV_ON_OR_AFTER}


def _bdays(start: str, end: str, base: float = 10.0, growth: float = 0.0004) -> pd.Series:
    days = pd.bdate_range(start, end)
    return pd.Series(base * (1 + growth) ** np.arange(len(days)), index=days)


def _without(navs: pd.Series, first: str, last: str) -> pd.Series:
    return navs[(navs.index < first) | (navs.index > last)]


def _geom() -> pd.Series:
    days = pd.bdate_range("2023-11-01", "2024-12-16")
    return pd.Series(np.geomspace(1.0, 1e6, len(days)), index=days)


#: (case id, NAV series, --as-of, --fixed-as-of, expected sip_xirr_1y reason) for one scheme.
SIP_CASES = [
    ("ok", _bdays("2023-06-01", "2024-12-16"), "2024-12-16", False, None),
    # April instalment buys on 2024-04-09, 8 days late
    (
        "stale_instalment",
        _without(_bdays("2023-06-01", "2024-12-16"), "2024-04-01", "2024-04-08"),
        "2024-12-16",
        False,
        m.STALE_INSTALMENT,
    ),
    # §4 G12 shape: every instalment and the final value on 2024-06-14 (default mode picks that as_of)
    (
        "single_date",
        pd.Series([10.0, 11.0], index=pd.to_datetime(["2023-06-09", "2024-06-14"])),
        "2024-12-16",
        False,
        m.XIRR_UNDEFINED_SINGLE_DATE,
    ),
    ("no_root", _geom(), "2024-12-16", False, m.XIRR_NO_ROOT),
    ("insufficient_history", _bdays("2024-01-02", "2024-12-16"), "2024-12-16", False, m.INSUFFICIENT_HISTORY),
    # last NAV 2024-11-29, 17 days before the fixed as_of
    ("stale_start", _bdays("2023-06-01", "2024-11-29"), "2024-12-16", True, m.STALE_START),
    # as_of 2024-12-05 looks up 2024-11-29 (6 days), but the 2024-12-01 instalment has no NAV up to as_of
    ("no_nav_on_or_after", _bdays("2023-06-01", "2024-11-29"), "2024-12-05", True, m.NO_NAV_ON_OR_AFTER),
]


def _write_one(path: Path, navs: pd.Series, code: int = 1) -> Path:
    """One scheme's NAVs as shortest round-trip text, so the CSV path reads back the same float64 values."""
    lines = ["scheme_code,nav_date,nav", *(f"{code},{d.date().isoformat()},{v!r}" for d, v in navs.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _num(text: str) -> float | None:
    return None if text == "" else float(text)


@pytest.mark.parametrize(("case", "navs", "as_of", "fixed", "reason"), SIP_CASES, ids=[c[0] for c in SIP_CASES])
def test_sip_totals_per_reason_in_csv(
    tmp_path: Path, case: str, navs: pd.Series, as_of: str, fixed: bool, reason: str | None
) -> None:
    src = _write_one(tmp_path / "navs.csv", navs)
    rows = read_out(run_csv(src, tmp_path / "o.csv", *(["--fixed-as-of"] if fixed else []), as_of=as_of))
    by = {r["metric"]: r for r in rows}
    sip = by["sip_xirr_1y"]
    assert sip["reason"] == (reason or "")
    invested, final, gain = (_num(sip[k]) for k in ("total_invested", "final_value", "gain"))
    if reason in TOTALS_EMPTY:
        assert (sip["value"], sip["total_invested"], sip["final_value"], sip["gain"]) == ("", "", "", "")
    else:
        assert invested is not None and final is not None and gain is not None
        assert invested % 10_000 == 0 and invested >= 120_000  # 12 or 13 instalments of ₹10,000
        assert gain == final - invested  # step 6: absolute gain = final value − total invested
        assert (sip["value"] == "") == (reason is not None)
    if reason == m.XIRR_UNDEFINED_SINGLE_DATE:
        # every instalment buys at the final NAV: V equals the amount invested exactly, gain exactly 0 (§0.5)
        assert invested == 120_000.0 and final == invested and gain == 0.0
        assert sip["gain"] == "0.0"
    # the CSV carries exactly what compute_metric gives for the scheme's as_of
    res = m.compute_metric(navs, date.fromisoformat(sip["as_of"]), "sip_xirr_1y")
    assert (invested, final, gain) == (res.total_invested, res.final_value, res.absolute_gain)
    assert sip["value"] == ("" if res.value is None else repr(res.value))
    # non-SIP metrics never carry totals
    for metric, r in by.items():
        if metric not in m.SIP_PERIODS:
            assert (r["total_invested"], r["final_value"], r["gain"]) == ("", "", ""), metric


@pytest.mark.parametrize("mode", [(), ("--fixed-as-of",)])
def test_totals_rule_holds_on_every_row(navs_csv: Path, tmp_path: Path, mode: tuple[str, ...]) -> None:
    """Over the seven-scheme fixture: totals on a SIP row exactly when it has a value or a totals-reported reason;
    never on a non-SIP row; the three totals present or absent together."""
    rows = read_out(run_csv(navs_csv, tmp_path / "o.csv", *mode))
    seen: set[str] = set()
    for r in rows:
        present = [r[k] != "" for k in ("total_invested", "final_value", "gain")]
        assert len(set(present)) == 1, r
        if r["metric"] not in m.SIP_PERIODS:
            assert not present[0], r
            continue
        seen.add(r["reason"])
        expect = r["reason"] == "" or r["reason"] in TOTALS_REPORTED
        assert present[0] == expect, r
        if present[0]:
            assert float(r["gain"]) == float(r["final_value"]) - float(r["total_invested"]), r
    assert "" in seen and seen & TOTALS_EMPTY  # the fixture exercises both sides


# ----------------------------------------------------------------------------------------------------------------------
# §0.6 inactive (1.3.0)
# ----------------------------------------------------------------------------------------------------------------------


def _two_schemes(path: Path) -> Path:
    """Scheme 1's last NAV is 2024-12-09, scheme 2's is 2024-12-08; both start in 2023."""
    a = _bdays("2023-06-01", "2024-12-09")
    b = pd.concat([_bdays("2023-06-01", "2024-12-06"), pd.Series([12.0], index=pd.to_datetime(["2024-12-08"]))])
    lines = ["scheme_code,nav_date,nav"]
    lines += [f"1,{d.date().isoformat()},{v!r}" for d, v in a.items()]
    lines += [f"2,{d.date().isoformat()},{v!r}" for d, v in b.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _flags(rows: list[dict[str, str]]) -> dict[int, str]:
    flags: dict[int, set[str]] = {}
    for r in rows:
        flags.setdefault(int(r["scheme_code"]), set()).add(r["inactive"])
    assert all(len(v) == 1 for v in flags.values()), flags  # one value on every row of a scheme
    return {k: v.pop() for k, v in flags.items()}


@pytest.mark.parametrize("mode", [(), ("--fixed-as-of",)])
def test_inactive_7_days_is_active_8_days_is_inactive(tmp_path: Path, mode: tuple[str, ...]) -> None:
    src = _two_schemes(tmp_path / "navs.csv")
    rows = read_out(run_csv(src, tmp_path / "o.csv", "--run-date", "2024-12-16", *mode))
    # 2024-12-16 − 2024-12-09 = 7 days: active; 2024-12-16 − 2024-12-08 = 8 days: inactive
    assert _flags(rows) == {1: "false", 2: "true"}
    # one day earlier both are active; one day later both are inactive
    assert _flags(read_out(run_csv(src, tmp_path / "e.csv", "--run-date", "2024-12-15", *mode))) == {
        1: "false",
        2: "false",
    }
    assert _flags(read_out(run_csv(src, tmp_path / "l.csv", "--run-date", "2024-12-17", *mode))) == {
        1: "true",
        2: "true",
    }


def test_inactive_same_in_default_and_fixed_as_of(navs_csv: Path, tmp_path: Path) -> None:
    default = _flags(read_out(run_csv(navs_csv, tmp_path / "d.csv")))
    fixed = _flags(read_out(run_csv(navs_csv, tmp_path / "f.csv", "--fixed-as-of")))
    assert default == fixed
    # with RUN_DATE 2024-12-16: 104 stopped on 2024-10-31; 102's last NAV is the Friday 2024-12-13 (3 days)
    assert default == {101: "false", 102: "false", 103: "false", 104: "true", 106: "false", 107: "false"}


def test_inactive_does_not_change_metric_values(tmp_path: Path) -> None:
    """§0.6: an inactive scheme is still computed as of its last NAV; only the mark differs."""
    src = _two_schemes(tmp_path / "navs.csv")
    early = read_out(run_csv(src, tmp_path / "a.csv", "--run-date", "2024-12-10"))
    late = read_out(run_csv(src, tmp_path / "b.csv", "--run-date", "2026-12-17"))
    drop = "inactive"
    assert [{k: v for k, v in r.items() if k != drop} for r in early] == [
        {k: v for k, v in r.items() if k != drop} for r in late
    ]
    assert {r["inactive"] for r in early} == {"false"} and {r["inactive"] for r in late} == {"true"}


def test_default_run_date_is_today_ist(navs_csv: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "o.csv"
    args = ["--as-of", AS_OF, "--navs", str(navs_csv), "--out", str(out), "--run-id", "t1"]
    calls: list[int] = []

    def fake(day: date) -> object:
        def today() -> date:
            calls.append(1)
            return day

        return today

    # today in IST = the pinned run date: same bytes as an explicit --run-date
    monkeypatch.setattr(compute, "today_ist", fake(date.fromisoformat(RUN_DATE)))
    assert compute.main(args) == 0
    assert calls and out.read_bytes() == run_csv(navs_csv, tmp_path / "pinned.csv")
    # a later "today" marks every scheme inactive (all last NAVs are on or before 2024-12-16)
    monkeypatch.setattr(compute, "today_ist", fake(date(2025, 1, 1)))
    assert compute.main(args) == 0
    assert set(_flags(read_out(out.read_bytes())).values()) == {"true"}
    # an explicit --run-date does not consult the clock
    calls.clear()
    run_csv(navs_csv, tmp_path / "x.csv")
    assert not calls


def test_today_ist_is_the_date_in_asia_kolkata(monkeypatch: pytest.MonkeyPatch) -> None:
    """At 2026-12-16 20:00 UTC it is already 2026-12-17 01:30 in IST."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def, override]
            return datetime(2026, 12, 16, 20, 0, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(compute, "datetime", Clock)
    assert compute.today_ist() == date(2026, 12, 17)
