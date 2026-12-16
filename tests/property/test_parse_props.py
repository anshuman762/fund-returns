"""Property tests for the AMFI parser: data lines round-trip exactly, and NAV text never goes through float."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest import mock

from hypothesis import given, settings
from hypothesis import strategies as st

from pipeline import amfi

DAILY_HEADER = (
    "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date"
)
HISTORY_HEADER = (
    "Scheme Code;Scheme Name;Plan;Option;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Net Asset Value;Date"
)

codes = st.integers(min_value=1, max_value=2_147_483_647)
dates = st.dates(min_value=date(1990, 1, 1), max_value=date(2099, 12, 31))


@st.composite
def nav_texts(draw: st.DrawFn) -> str:
    """Plain decimal NAV text as AMFI writes it, including trailing zeros and long fractions."""
    int_part = str(draw(st.integers(min_value=0, max_value=10**12 - 1)))
    frac = draw(st.text(alphabet="0123456789", min_size=0, max_size=12))
    return f"{int_part}.{frac}" if frac else int_part


name_chars = st.characters(whitelist_categories=("L", "N", "Zs"), whitelist_characters="-&().,'/’:+%")
names = st.text(name_chars, min_size=1, max_size=60).map(lambda s: " ".join(s.split())).filter(bool)
plans = st.sampled_from(["", "Direct Plan", "Regular Plan"])
options = st.sampled_from(["", "Growth", "GROWTH", "IDCW", "IDCW Payout", "Daily IDCW", "Bonus Option"])


@st.composite
def data_rows(draw: st.DrawFn) -> tuple[int, str, str, str, str, date]:
    return draw(codes), draw(names), draw(plans), draw(options), draw(nav_texts()), draw(dates)


def _daily_line(row: tuple[int, str, str, str, str, date]) -> str:
    code, name, plan, option, nav, d = row
    return f"{code};INF000000001;-;{name};{plan};{option};{nav};{amfi.format_amfi_date(d)}"


def _history_line(row: tuple[int, str, str, str, str, date]) -> str:
    code, name, plan, option, nav, d = row
    return f"{code};{name};{plan};{option};INF000000001;;{nav};{amfi.format_amfi_date(d)}"


def _file(header: str, lines: list[str]) -> bytes:
    text = header + "\n\nOpen Ended Schemes(Equity Scheme - Flexi Cap Fund)\n\nSome Mutual Fund\n\n"
    return (text + "\n".join(lines) + "\n").encode("utf-8")


def _serialise(r: amfi.NavRow) -> str:
    return f"{r.scheme_code};-;-;{r.scheme_name};{r.plan_raw or ''};{r.option_raw or ''};{r.nav_text};" + (
        amfi.format_amfi_date(r.nav_date) if r.nav_date else r.date_text
    )


@settings(max_examples=300)
@given(st.lists(data_rows(), min_size=1, max_size=20))
def test_daily_line_round_trips_code_date_and_nav_exactly(rows):
    parsed = amfi.parse(_file(DAILY_HEADER, [_daily_line(r) for r in rows]))
    assert parsed.skipped == [] and parsed.malformed == []
    assert len(parsed.rows) == len(rows)
    for (code, name, _plan, _opt, nav, d), got in zip(rows, parsed.rows, strict=True):
        assert got.scheme_code == code
        assert got.nav_date == d
        assert got.scheme_name == name
        assert got.nav_text == nav
        assert got.nav == Decimal(nav)
        assert got.nav.as_tuple() == Decimal(nav).as_tuple()  # same digits and exponent, trailing zeros kept

    # Re-serialise what was parsed and parse again: identical code, date and NAV.
    again = amfi.parse(_file(DAILY_HEADER, [_serialise(r) for r in parsed.rows]))
    first = [(r.scheme_code, r.nav_date, r.nav.as_tuple()) for r in parsed.rows]
    second = [(r.scheme_code, r.nav_date, r.nav.as_tuple()) for r in again.rows]
    assert first == second


@settings(max_examples=200)
@given(st.lists(data_rows(), min_size=1, max_size=10))
def test_history_layout_gives_same_values_as_daily_layout(rows):
    daily = amfi.parse(_file(DAILY_HEADER, [_daily_line(r) for r in rows]))
    history = amfi.parse(_file(HISTORY_HEADER, [_history_line(r) for r in rows]))
    key = [(r.scheme_code, r.nav_date, r.nav.as_tuple(), r.scheme_name, r.plan_raw, r.option_raw) for r in daily.rows]
    assert key == [
        (r.scheme_code, r.nav_date, r.nav.as_tuple(), r.scheme_name, r.plan_raw, r.option_raw) for r in history.rows
    ]


def _no_float(*_args, **_kwargs):
    raise AssertionError("NAV text must not be converted through float")


@settings(max_examples=300)
@given(data_rows())
def test_nav_text_never_goes_through_float(row):
    # Any float() call inside pipeline.amfi resolves to this module global before the builtin.
    with mock.patch.object(amfi, "float", _no_float, create=True):
        (got,) = amfi.parse(_file(DAILY_HEADER, [_daily_line(row)])).rows
    assert got.nav == Decimal(row[4])
    assert isinstance(got.nav, Decimal)


@given(
    st.integers(min_value=0, max_value=10**6),
    st.text(alphabet="0123456789", min_size=17, max_size=25).filter(lambda s: s[-1] != "0"),
)
def test_more_digits_than_float_can_hold_are_kept(int_part, frac):
    nav = f"{int_part}.{frac}"
    (got,) = amfi.parse(_file(DAILY_HEADER, [_daily_line((100001, "Fund", "", "", nav, date(2026, 1, 1)))])).rows
    assert str(got.nav) == nav
    assert got.nav == Decimal(nav)
