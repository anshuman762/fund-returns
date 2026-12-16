"""AMFI file parsing, written from pipeline/samples/FORMAT_NOTES.md and the sample files.

Expected values are read off the sample files by eye, not from the parser's output.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from pipeline import amfi

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "pipeline" / "samples"

DAILY_HEADER = (
    "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date"
)
HISTORY_HEADER = (
    "Scheme Code;Scheme Name;Plan;Option;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;Net Asset Value;Date"
)


def _parse_sample(name: str) -> amfi.ParseResult:
    return amfi.parse((SAMPLES / name).read_bytes())


def _row(result: amfi.ParseResult, code: int, nav_date: date | None = None) -> amfi.NavRow:
    found = [
        r
        for r in result.rows + result.skipped
        if r.scheme_code == code and (nav_date is None or r.nav_date == nav_date)
    ]
    assert len(found) == 1, f"expected one row for {code} {nav_date}, found {len(found)}"
    return found[0]


def _collapse(text: str | None) -> str | None:
    return " ".join(text.split()) if text is not None else None


@pytest.fixture(scope="module")
def daily() -> amfi.ParseResult:
    return _parse_sample("navall_sample.txt")


@pytest.fixture(scope="module")
def hist2026() -> amfi.ParseResult:
    return _parse_sample("history_2026_sample.txt")


@pytest.fixture(scope="module")
def hist2006() -> amfi.ParseResult:
    return _parse_sample("history_2006_sample.txt")


# --- layouts and delimiter -------------------------------------------------------------------------------------


def test_daily_layout_maps_columns_by_name(daily):
    assert daily.delimiter == ";"
    assert len(daily.rows) + len(daily.skipped) == 20  # 20 data lines in the sample
    assert daily.malformed == []
    r = _row(daily, 119528)
    assert r.scheme_name == "Aditya Birla Sun Life Large Cap Fund"
    assert r.isin_growth == "INF209K01YY7"
    assert r.plan_raw == "Direct Plan"
    assert r.option_raw == "GROWTH"
    assert r.nav == Decimal("609.89")
    assert r.nav_date == date(2026, 12, 16)


def test_history_layout_maps_columns_by_name(hist2026):
    assert hist2026.delimiter == ";"
    assert len(hist2026.rows) == 8
    assert hist2026.skipped == [] and hist2026.malformed == []
    r = _row(hist2026, 148920, date(2026, 12, 2))
    assert r.scheme_name == "Aditya Birla Sun Life Multi-Cap Fund"
    assert r.plan_raw == "Direct Plan"
    assert r.option_raw == "IDCW Payout"
    assert r.isin_growth == "INF209KB1Y56"
    assert r.nav == Decimal("19.30")
    assert r.nav_date == date(2026, 12, 2)


def test_unusual_column_order_is_mapped_by_header_name():
    text = (
        "Date;Net Asset Value;Scheme Name;Scheme Code;Option;Plan;ISIN Div Reinvestment;ISIN Div Payout/ISIN Growth\n"
        "\n"
        "Open Ended Schemes(Debt Scheme - Gilt Fund)\n"
        "Some Mutual Fund\n"
        "05-Jan-2026;12.3456;Some Gilt Fund;123456;Growth;Regular Plan;-;INF000000001\n"
    )
    result = amfi.parse(text.encode("utf-8"))
    (r,) = result.rows
    assert r.scheme_code == 123456
    assert r.scheme_name == "Some Gilt Fund"
    assert r.nav == Decimal("12.3456")
    assert r.nav_date == date(2026, 1, 5)
    assert r.plan_raw == "Regular Plan"
    assert r.option_raw == "Growth"
    assert r.isin_growth == "INF000000001"


def test_colon_inside_scheme_name_is_not_a_delimiter(daily):
    r = _row(daily, 150702)
    assert r.scheme_name == "Aditya Birla Sun Life Crisil IBX 50:50 Gilt Plus SDL Apr 2028 Index Fund"
    assert r.nav == Decimal("13.5135")


# --- section heading and AMC context ---------------------------------------------------------------------------


def test_daily_section_and_amc_context(daily):
    r = _row(daily, 119528)
    assert _collapse(r.section_heading) == "Open Ended Schemes(Equity Scheme - Large Cap Fund)"
    assert _collapse(r.category_raw) == "Equity Scheme - Large Cap Fund"
    assert r.scheme_type == "open"
    assert r.amc_name == "Aditya Birla Sun Life Mutual Fund"

    # A new AMC line inside the same section changes the AMC but keeps the section.
    r = _row(daily, 152783)
    assert r.amc_name == "Bajaj Finserv Mutual Fund"
    assert _collapse(r.category_raw) == "Equity Scheme - Large Cap Fund"

    # A new section with the same AMC as an earlier section.
    r = _row(daily, 150702)
    assert _collapse(r.category_raw) == "Other Scheme - Index Funds"
    assert r.amc_name == "Aditya Birla Sun Life Mutual Fund"

    assert _row(daily, 141950).scheme_type == "close"
    assert _row(daily, 146837).scheme_type == "interval"
    assert _row(daily, 146837).amc_name == "Kotak Mahindra Mutual Fund"


def test_history_heading_with_spaces_and_amc_line_without_blank(hist2006):
    r = _row(hist2006, 102652, date(2006, 4, 3))
    assert _collapse(r.category_raw).strip() == "Income"
    assert r.scheme_type == "open"
    assert _collapse(r.amc_name) == "ABN AMRO Mutual Fund"

    # "Canara Robeco Mutual Fund" sits directly after a data row with no blank line in between.
    r = _row(hist2006, 103273)
    assert r.amc_name == "Canara Robeco Mutual Fund"
    assert _collapse(r.category_raw).strip() == "Income"


def test_every_distinct_heading_is_recorded(daily):
    cats = {_collapse(h) for h in daily.headings}
    assert "Open Ended Schemes(Debt Scheme - Liquid Fund)" in cats
    assert "Close Ended Schemes(ELSS)" in cats
    assert "Interval Fund Schemes(Income)" in cats
    assert len(daily.headings) == 7


@pytest.mark.parametrize(
    "code, expected_class",
    [
        (119528, "equity"),  # Equity Scheme - Large Cap Fund
        (108690, "liquid_mm_overnight"),  # Debt Scheme - Liquid Fund
        (130947, "debt"),  # Debt Scheme - Corporate Bond Fund
        (150702, "index"),  # Other Scheme - Index Funds
        (141950, "equity"),  # Close Ended ELSS
        (146837, "debt"),  # Interval Fund Schemes(Income)
    ],
)
def test_scheme_master_category_class_from_heading(daily, code, expected_class):
    assert daily.schemes[code].category_class == expected_class


# --- non-numeric NAVs -----------------------------------------------------------------------------------------


def test_non_numeric_navs_are_skipped_and_counted(hist2006):
    assert len(hist2006.skipped) == 5
    assert len(hist2006.rows) == 9
    assert sorted(r.nav_text for r in hist2006.skipped) == sorted(["#DIV/0!", "#DIV/0!", "B.C.", "#N/A", "-"])
    assert {r.scheme_code for r in hist2006.skipped} == {103063, 103273, 102680, 102842}
    assert all(r.nav is None for r in hist2006.skipped)
    assert hist2006.rows_read == 14


@pytest.mark.parametrize("nav_text", ["N.A.", "-", "#DIV/0!", "#N/A", "B.C.", "1000(Div0.1817645)", "", "1,000.50"])
def test_other_non_numeric_forms_are_skipped(nav_text):
    text = f"{DAILY_HEADER}\n\nAMC\n100001;-;-;Fund;;;{nav_text};01-Dec-2026\n"
    result = amfi.parse(text.encode())
    assert result.rows == []
    assert len(result.skipped) == 1


@pytest.mark.parametrize("nav_text, expected", [("0", Decimal("0")), ("0.0001", Decimal("0.0001"))])
def test_zero_and_tiny_navs_are_numbers_not_skipped(daily, nav_text, expected):
    matching = [r for r in daily.rows if r.nav_text == nav_text]
    assert len(matching) == 1
    assert matching[0].nav == expected


# --- dates ----------------------------------------------------------------------------------------------------


def test_dates_parsed(daily, hist2006):
    assert _row(daily, 108694).nav_date == date(2008, 10, 2)
    assert _row(daily, 146839).nav_date == date(2019, 4, 17)
    assert _row(daily, 130947).nav_date == date(2020, 4, 24)
    assert {r.nav_date for r in hist2006.rows} == {date(2006, 4, 3), date(2006, 4, 4)}
    assert daily.latest_date == date(2026, 12, 16)
    assert daily.earliest_date == date(2008, 10, 2)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("16-Dec-2026", date(2026, 12, 16)),
        ("01-Jan-2000", date(2000, 1, 1)),
        ("29-Feb-2024", date(2024, 2, 29)),
        ("29-Feb-2023", None),
        ("2026-12-16", None),
        ("16-Xyz-2026", None),
        ("", None),
    ],
)
def test_parse_amfi_date(text, expected):
    assert amfi.parse_amfi_date(text) == expected


# --- plan and option normalisation ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code, plan, option",
    [
        (135762, "direct", "growth"),  # Direct Plan; Growth Option
        (135765, "direct", "idcw"),  # Direct Plan; IDCW Option
        (135759, "regular", "growth"),  # Regular Plan; Growth Option
        (119528, "direct", "growth"),  # GROWTH (upper case)
        (103173, "regular", "idcw"),  # IDCW
        (108692, "regular", "idcw"),  # Daily IDCW
        (150704, "direct", "idcw"),  # IDCW Payout
        (119527, None, None),  # Plan and Option blank, name says neither
        (108694, None, None),  # Plan and Option blank, name says neither
    ],
)
def test_plan_and_option_normalised_daily(daily, code, plan, option):
    s = daily.schemes[code]
    assert s.plan == plan
    assert s.option_class == option


@pytest.mark.parametrize(
    "code, plan, option",
    [
        (148921, "direct", "growth"),
        (148920, "direct", "idcw"),
        (148918, "regular", "growth"),
        (148919, "regular", "idcw"),
    ],
)
def test_plan_and_option_normalised_history(hist2026, code, plan, option):
    s = hist2026.schemes[code]
    assert s.plan == plan
    assert s.option_class == option


def test_blank_plan_and_option_fall_back_to_name(hist2006):
    # Plan and Option are blank in 2006; the scheme name is the only clue.
    assert hist2006.schemes[102259].plan == "regular"  # "HSBC MIP - Regular Plan"
    assert hist2006.schemes[101948].option_class == "idcw"  # "GFRF (Dividend - Weekly)"
    assert hist2006.schemes[102652].plan is None  # "ABN AMRO  Monthly Income Plan"
    assert hist2006.schemes[102652].option_class is None
    assert hist2006.schemes[102652].option_raw is None


def test_blank_isin_dash_is_null(daily):
    assert _row(daily, 135762).isin_reinvest is None  # "-" in the file
    assert _row(daily, 146839).isin_growth is None


# --- errors and encoding --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"<html><body>Service unavailable</body></html>\n",
        b"Scheme Code,Scheme Name,Net Asset Value,Date\n100001,Fund,10.0,01-Dec-2026\n",
    ],
)
def test_file_without_known_header_raises_clear_error(raw):
    with pytest.raises(amfi.ParseError, match=r"(?i)header"):
        amfi.parse(raw)


def test_header_with_unknown_column_raises():
    raw = (HISTORY_HEADER + ";Expense Ratio\n").encode()
    with pytest.raises(amfi.ParseError, match=r"(?i)header"):
        amfi.parse(raw)


def test_parse_error_is_a_value_error():
    assert issubclass(amfi.ParseError, ValueError)


def test_utf8_curly_apostrophe_decodes(daily):
    assert daily.encoding == "utf-8"
    heading = _row(daily, 135762).section_heading
    assert "Children’s Fund" in heading
    assert "â€™" not in heading  # the Latin-1 mojibake "â€™"


def test_utf8_bytes_in_scheme_name_and_bom():
    text = "﻿" + DAILY_HEADER + "\n\nAMC\n100001;-;-;Axis Children’s Fund;;;10.5;01-Dec-2026\n"
    (r,) = amfi.parse(text.encode("utf-8")).rows
    assert r.scheme_name == "Axis Children’s Fund"
    assert r.scheme_code == 100001
