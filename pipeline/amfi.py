"""Parser for AMFI NAV text files: the daily NAVAll.txt and the NAV history report.

Pure function, no I/O: ``parse(raw_bytes) -> ParseResult``.

Facts this relies on (see pipeline/samples/FORMAT_NOTES.md):
- The daily file and the history report have different column orders, so columns are mapped by header name.
- Non-data lines are section headings ("Open Ended Schemes(Equity Scheme - Large Cap Fund)", or with spaces inside
  the brackets in the history report), AMC names, and blank lines.
- NAVs can be non-numeric ("N.A.", "-", "#DIV/0!", "#N/A", "B.C.", "1000(Div0.18...)"). Those rows are skipped and
  counted, never raised.
- Each row's Date column is that row's NAV date. The daily file carries thousands of old (stale) rows.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH_NUM = {m.lower(): i for i, m in enumerate(MONTH_ABBR, start=1)}

# Header column name (lower case, all whitespace removed) -> our field name.
_HEADER_FIELDS = {
    "schemecode": "scheme_code",
    "schemename": "scheme_name",
    "plan": "plan",
    "option": "option",
    "isindivpayout/isingrowth": "isin_growth",
    "isindivreinvestment": "isin_reinvest",
    "netassetvalue": "nav",
    "date": "nav_date",
}
_REQUIRED_FIELDS = ("scheme_code", "scheme_name", "nav", "nav_date")
_DELIMITERS = (";", "|")
_LAYOUTS = {
    ("scheme_code", "isin_growth", "isin_reinvest", "scheme_name", "plan", "option", "nav", "nav_date"): "daily",
    ("scheme_code", "scheme_name", "plan", "option", "isin_growth", "isin_reinvest", "nav", "nav_date"): "history",
}

_NAV_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_DATE_RE = re.compile(r"^(\d{1,2})-([A-Za-z]{3})-(\d{4})$")
_CODE_RE = re.compile(r"^\d{1,10}$")
_HEADING_RE = re.compile(r"^(?P<prefix>.*?\bschemes?)\s*\((?P<cat>.*)\)\s*$", re.IGNORECASE)
_BLANK_ISIN = {"", "-", "na", "n.a.", "n.a"}
_MAX_INT4 = 2_147_483_647


class ParseError(ValueError):
    """The file is not in a format we recognise. Never guess: a human must look (docs/runbooks/format-change.md)."""


@dataclass(frozen=True)
class NavRow:
    line_no: int
    raw_line: str
    scheme_code: int | None  # None when the code column is not a positive integer
    scheme_code_text: str
    scheme_name: str
    amc_name: str | None
    section_heading: str | None
    scheme_type: str | None  # from the heading prefix: open / close / interval
    category_raw: str | None  # the text inside the heading's brackets
    plan_raw: str | None
    option_raw: str | None
    isin_growth: str | None
    isin_reinvest: str | None
    nav_text: str
    nav: Decimal | None  # None when nav_text is not a number
    nav_date: date | None  # None when the date does not parse
    date_text: str


@dataclass(frozen=True)
class MalformedLine:
    line_no: int
    raw_line: str
    reason: str


@dataclass(frozen=True)
class SchemeInfo:
    scheme_code: int
    scheme_name: str
    amc_name: str | None
    section_heading: str | None
    scheme_type: str | None
    category_raw: str | None
    category_class: str
    plan: str | None
    option_raw: str | None
    option_class: str | None
    isin_growth: str | None
    isin_reinvest: str | None
    attrs_as_of: date | None  # NAV date of the file row these attributes came from


@dataclass(frozen=True)
class ParseResult:
    layout: str  # 'daily', 'history', or 'mapped' (known column names in another order)
    delimiter: str
    encoding: str
    columns: tuple[str, ...]
    rows: list[NavRow]  # data rows whose NAV is a number (may still be zero or negative)
    skipped: list[NavRow]  # data rows whose NAV is not a number
    malformed: list[MalformedLine]  # lines with the delimiter but the wrong number of fields
    schemes: dict[int, SchemeInfo]
    headings: tuple[str, ...]

    @property
    def rows_read(self) -> int:
        return len(self.rows) + len(self.skipped) + len(self.malformed)

    @property
    def latest_date(self) -> date | None:
        dates = [r.nav_date for r in self.rows if r.nav_date is not None]
        return max(dates) if dates else None

    @property
    def earliest_date(self) -> date | None:
        dates = [r.nav_date for r in self.rows if r.nav_date is not None]
        return min(dates) if dates else None


# ---------------------------------------------------------------------------------------------------------------
# Small helpers (public so other modules and tests can use them)
# ---------------------------------------------------------------------------------------------------------------


def parse_amfi_date(text: str) -> date | None:
    """Parse AMFI's ``%d-%b-%Y`` dates (``16-Dec-2026``) with a fixed English month table.

    Same format as ``strptime(text, "%d-%b-%Y")`` but independent of the process locale. Returns None if invalid.
    """
    m = _DATE_RE.match(text.strip())
    if not m:
        return None
    month = _MONTH_NUM.get(m.group(2).lower())
    if month is None:
        return None
    try:
        return date(int(m.group(3)), month, int(m.group(1)))
    except ValueError:
        return None


def format_amfi_date(d: date) -> str:
    """``date(2026, 12, 1)`` -> ``01-Dec-2026`` (locale independent)."""
    return f"{d.day:02d}-{MONTH_ABBR[d.month - 1]}-{d.year:04d}"


def parse_nav(text: str) -> Decimal | None:
    """NAV text -> Decimal, or None if it is not a plain decimal number. Never goes through float."""
    t = text.strip()
    if not _NAV_RE.match(t):
        return None
    try:
        return Decimal(t)
    except InvalidOperation:  # pragma: no cover - the regex already guarantees a valid literal
        return None


def normalise_heading(text: str) -> tuple[str, str, str] | None:
    """Return (normalised heading, prefix, category text) if the line is a section heading, else None.

    "Open Ended Schemes ( Income )" and "Open Ended Schemes(Income)" both become "Open Ended Schemes(Income)".
    """
    m = _HEADING_RE.match(_collapse(text))
    if not m:
        return None
    prefix = _collapse(m.group("prefix"))
    cat = _collapse(m.group("cat"))
    return f"{prefix}({cat})", prefix, cat


def scheme_type_for(prefix: str | None) -> str | None:
    if not prefix:
        return None
    p = prefix.lower()
    if p.startswith("open ended"):
        return "open"
    if p.startswith("close ended") or p.startswith("closed ended"):
        return "close"
    if p.startswith("interval"):
        return "interval"
    return None


# Order matters: the first rule that matches wins. Applied to the text inside the heading's brackets.
_CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("liquid_mm_overnight", re.compile(r"\bliquid\b|money\s*market|\bovernight\b", re.I)),
    ("other", re.compile(r"\bfof\b|fund\s*of\s*funds?", re.I)),
    ("index", re.compile(r"\bindex\b|\betfs?\b|exchange\s*traded", re.I)),
    ("hybrid", re.compile(r"hybrid|arbitrage|balanced|equity\s*savings|multi[\s-]*asset", re.I)),
    (
        "equity",
        re.compile(
            r"equity|\belss\b|tax\s*sav|large\s*cap|mid\s*cap|small\s*cap|multi\s*cap|flexi\s*cap|focused|contra"
            r"|\bvalue\b|dividend\s*yield|sectoral|thematic|\bgrowth\b",
            re.I,
        ),
    ),
    (
        "debt",
        re.compile(
            r"debt|income|gilt|bond|duration|credit|floating\s*rate|floater|banking\s*and\s*psu|fixed\s*maturity"
            r"|\bfmp\b",
            re.I,
        ),
    ),
)


def category_class_for(category_raw: str | None) -> str:
    """Map the heading's category text to the validation class used by METRICS.md section 8."""
    if not category_raw:
        return "other"
    for cls, pattern in _CATEGORY_RULES:
        if pattern.search(category_raw):
            return cls
    return "other"


def normalise_plan(plan_raw: str | None, scheme_name: str | None) -> str | None:
    """'direct' / 'regular' from the Plan column, else from the scheme name, else None."""
    for text in (plan_raw, scheme_name):
        if not text:
            continue
        t = text.lower()
        direct = re.search(r"\bdirect\b", t) is not None
        regular = re.search(r"\bregular\b", t) is not None
        if direct != regular:
            return "direct" if direct else "regular"
    return None


def _option_from_text(text: str) -> str | None:
    t = re.sub(r"dividend\s*yield", " ", text.lower())
    if re.search(r"idcw|dividend|income\s*distribution|\bpayout\b|re-?invest", t):
        return "idcw"
    if re.search(r"\bbonus\b", t):
        return "bonus"
    if re.search(r"\bgrowth\b", t):
        return "growth"
    return None


def normalise_option(option_raw: str | None, scheme_name: str | None) -> str | None:
    """growth / idcw / bonus / other from the Option column; if that is blank, from the name; else None."""
    if option_raw:
        return _option_from_text(option_raw) or "other"
    if scheme_name:
        return _option_from_text(scheme_name)
    return None


# ---------------------------------------------------------------------------------------------------------------
# The parser
# ---------------------------------------------------------------------------------------------------------------


def parse(raw_bytes: bytes) -> ParseResult:
    """Parse an AMFI daily file or history report. Raises ParseError if no known header is found."""
    text, encoding = _decode(raw_bytes)
    lines = text.splitlines()

    header_idx, delimiter, fields = _find_header(lines)
    n_cols = len(fields)
    index = {f: i for i, f in enumerate(fields)}
    layout = _LAYOUTS.get(tuple(fields), "mapped")

    rows: list[NavRow] = []
    skipped: list[NavRow] = []
    malformed: list[MalformedLine] = []
    headings: list[str] = []
    section: str | None = None
    section_prefix: str | None = None
    category_raw: str | None = None
    amc: str | None = None

    for line_no, line in enumerate(lines[header_idx + 1 :], start=header_idx + 2):
        if not line.strip():
            continue
        if delimiter not in line:
            heading = normalise_heading(line)
            if heading:
                section, section_prefix, category_raw = heading
                amc = None
                if section not in headings:
                    headings.append(section)
            else:
                amc = _collapse(line)
            continue

        parts = line.split(delimiter)
        if len(parts) != n_cols:
            malformed.append(MalformedLine(line_no, line, f"expected {n_cols} fields, found {len(parts)}"))
            continue

        def col(name: str, _parts: list[str] = parts) -> str | None:
            i = index.get(name)
            return _parts[i].strip() if i is not None else None

        code_text = col("scheme_code") or ""
        code = int(code_text) if _CODE_RE.match(code_text) and 0 < int(code_text) <= _MAX_INT4 else None
        nav_text = col("nav") or ""
        date_text = col("nav_date") or ""
        row = NavRow(
            line_no=line_no,
            raw_line=line,
            scheme_code=code,
            scheme_code_text=code_text,
            scheme_name=_collapse(col("scheme_name") or ""),
            amc_name=amc,
            section_heading=section,
            scheme_type=scheme_type_for(section_prefix),
            category_raw=category_raw,
            plan_raw=col("plan") or None,
            option_raw=_collapse(col("option") or "") or None,
            isin_growth=_clean_isin(col("isin_growth")),
            isin_reinvest=_clean_isin(col("isin_reinvest")),
            nav_text=nav_text,
            nav=parse_nav(nav_text),
            nav_date=parse_amfi_date(date_text),
            date_text=date_text,
        )
        (rows if row.nav is not None else skipped).append(row)

    schemes = _build_schemes(rows + skipped)

    return ParseResult(
        layout=layout,
        delimiter=delimiter,
        encoding=encoding,
        columns=tuple(fields),
        rows=rows,
        skipped=skipped,
        malformed=malformed,
        schemes=schemes,
        headings=tuple(headings),
    )


def _build_schemes(all_rows: Iterable[NavRow]) -> dict[int, SchemeInfo]:
    """One SchemeInfo per scheme code, taken from that code's row with the latest NAV date (ties: last in file)."""
    best: dict[int, NavRow] = {}
    for r in all_rows:
        if r.scheme_code is None:
            continue
        cur = best.get(r.scheme_code)
        if cur is None or (r.nav_date or date.min) >= (cur.nav_date or date.min):
            best[r.scheme_code] = r
    out: dict[int, SchemeInfo] = {}
    for code, r in best.items():
        out[code] = SchemeInfo(
            scheme_code=code,
            scheme_name=r.scheme_name,
            amc_name=r.amc_name,
            section_heading=r.section_heading,
            scheme_type=r.scheme_type,
            category_raw=r.category_raw,
            category_class=category_class_for(r.category_raw),
            plan=normalise_plan(r.plan_raw, r.scheme_name),
            option_raw=r.option_raw,
            option_class=normalise_option(r.option_raw, r.scheme_name),
            isin_growth=r.isin_growth,
            isin_reinvest=r.isin_reinvest,
            attrs_as_of=r.nav_date,
        )
    return out


def _decode(raw: bytes) -> tuple[str, str]:
    try:
        return raw.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
        return text, "cp1252" if "�" not in text else "cp1252-with-replacements"


def _find_header(lines: list[str]) -> tuple[int, str, list[str]]:
    for i, line in enumerate(lines):
        squashed = re.sub(r"\s+", "", line).lower()
        if "schemecode" not in squashed:
            continue
        for delim in _DELIMITERS:
            if delim not in line:
                continue
            names = [re.sub(r"\s+", "", p).lower() for p in line.split(delim)]
            unknown = [n for n in names if n not in _HEADER_FIELDS]
            fields = [_HEADER_FIELDS.get(n, n) for n in names]
            missing = [f for f in _REQUIRED_FIELDS if f not in fields]
            if unknown or missing or len(set(fields)) != len(fields):
                raise ParseError(
                    f"AMFI header on line {i + 1} is not a known layout: unknown columns {unknown}, "
                    f"missing columns {missing}, header {line.strip()!r}"
                )
            return i, delim, fields
    preview = " | ".join(line.strip() for line in lines[:3])[:300]
    raise ParseError(f"no known AMFI header found (looked for 'Scheme Code' with ';' or '|'). File starts: {preview!r}")


def _clean_isin(value: str | None) -> str | None:
    if value is None:
        return None
    v = value.strip()
    return None if v.lower() in _BLANK_ISIN else v


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()
