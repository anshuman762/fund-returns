"""Load AMFI's published scheme returns (Fund Performance page) for the reconciliation in METRICS.md section 7.

    python -m pipeline.amfi_performance [--report-date YYYY-MM-DD] [--file PATH]

AMFI's page (https://www.amfiindia.com/otherdata/fund-performance) builds its table and its Excel export in the
browser from a JSON API. The endpoints below were read from the open-source client amfipy 0.3.0
(amfipy/fund_performance.py, amfipy/_client.py); they are not documented by AMFI. All three are POST with a JSON body
to https://www.amfiindia.com/gateway/pollingsebi:

    /api/amfi/fundperformancefilters  body {}                    -> maturity types, categories, AMC list
    /api/amfi/getsubcategory          body {"category": <id>}    -> sub-categories of one category
    /api/amfi/fundperformance         body {"maturityType": <id>, "category": <id>, "subCategory": <id>,
                                            "mfid": 0, "reportDate": "DD-Mon-YYYY"}   -> scheme records

Responses are JSON, usually wrapped as {"data": ...}. Values in the records are strings.

Steps: walk every open-ended category and sub-category for all AMCs (mfid 0), put every request and response body
into one JSON envelope, land it in raw.files (gzip + SHA-256) so the run can be replayed with --file, parse, check
each record (scheme code present, numbers parse, report date matches the request), and upsert into
raw.amfi_performance on (report_date, scheme_code, plan). One raw.ingest_runs row with job 'amfi_performance'.

The record layout is detected, not assumed (field names are matched after lower-casing and dropping punctuation):
- 'flat': one record per scheme code with one NAV and one set of returns (amfipy's documented shape: Scheme_Code,
  Scheme_Name, Category, Sub_Category, NAV, Returns_1yr, Returns_3yr, Returns_5yr, benchmark returns, Report_Date).
  Stored with plan 'as_listed'.
- 'split': one record per scheme with Regular and Direct NAVs and returns side by side (the layout AMFI's page shows).
  Split into a 'regular' and a 'direct' row.
A response whose fields match neither, or where two fields mean the same thing, fails the run: we never guess columns.

Re-running the same report date changes nothing (rows_unchanged = rows). A changed figure for a stored key replaces it
and the old row is kept in raw.amfi_performance_audit. Records that fail a check are not loaded; they are counted as
rows_skipped and listed in the run's notes. A run that loads no valid record fails.

Exit codes: 0 success, non-zero traceback on failure.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import psycopg

from pipeline import db, fetch
from pipeline.amfi import format_amfi_date, parse_amfi_date
from pipeline.load import record_failure, today_ist

log = logging.getLogger("pipeline.amfi_performance")

JOB = "amfi_performance"
ENVELOPE_SOURCE = "amfi_performance"
API_BASE = "https://www.amfiindia.com/gateway/pollingsebi"
FILTERS_URL = f"{API_BASE}/api/amfi/fundperformancefilters"
SUBCATEGORY_URL = f"{API_BASE}/api/amfi/getsubcategory"
PERFORMANCE_URL = f"{API_BASE}/api/amfi/fundperformance"
PAGE_URL = "https://www.amfiindia.com/otherdata/fund-performance"
REQUEST_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, */*", "Referer": PAGE_URL}
ALL_AMCS = 0
REQUEST_PAUSE_SECONDS = 1.0
# Without --report-date: start at the weekday before today (IST) and step back over weekdays that return no records
# (not published yet, or a market holiday), at most this many extra weekdays. Recorded in the run's notes.
MAX_STEP_BACK = 4
MAX_NOTE_REJECTS = 20

PLAN_AS_LISTED = "as_listed"
PLAN_REGULAR = "regular"
PLAN_DIRECT = "direct"
LAYOUT_FLAT = "flat"
LAYOUT_SPLIT = "split"

PERIODS = ("1y", "3y", "5y", "10y", "since_launch")
VALUE_COLS = (
    "scheme_name",
    "category",
    "sub_category",
    "benchmark_name",
    "nav_date",
    "nav",
    *(f"return_{p}" for p in PERIODS),
    *(f"benchmark_return_{p}" for p in PERIODS),
)

# Reject reasons (records not loaded).
R_NO_CODE = "no_scheme_code"
R_BAD_NUMBER = "bad_number"
R_BAD_REPORT_DATE = "bad_report_date"
R_REPORT_DATE_MISMATCH = "report_date_mismatch"
R_BAD_NAV_DATE = "bad_nav_date"
R_NO_VALUES = "no_values"
R_DUPLICATE = "duplicate_key"
R_NOT_A_RECORD = "not_a_record"


class PerformanceError(RuntimeError):
    """The API answered in a shape we do not recognise, or the run has nothing valid to load."""


# ---------------------------------------------------------------------------------------------------------------
# JSON that keeps number literals exactly (never float)
# ---------------------------------------------------------------------------------------------------------------


class RawNumber(str):
    """A JSON number literal kept as its text (json.loads parse_float / parse_int). Never converted to float."""


def loads_exact(text: str) -> Any:
    return json.loads(text, parse_float=RawNumber, parse_int=RawNumber)


def dumps_exact(value: Any) -> str:
    """JSON text for values from loads_exact: RawNumber is written back as the same number literal."""
    if isinstance(value, RawNumber):
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(str(k))}:{dumps_exact(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list | tuple):
        return "[" + ",".join(dumps_exact(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


# ---------------------------------------------------------------------------------------------------------------
# Field detection and value parsing
# ---------------------------------------------------------------------------------------------------------------

_NONALNUM = re.compile(r"[^a-z0-9]")
_PERIOD_RE = re.compile(r"(?<!\d)(10|1|3|5)(?:yrs?|years?|y)(?![a-z]*\d)")
_SINCE_RE = re.compile(r"since(?:launch|inception)|sinceinc")
_PLACEHOLDERS = {"", "-", "--", "na", "n.a.", "n.a", "n/a"}
_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_GROUPED_RE = re.compile(r"^[+-]?\d{1,3}(?:,\d{2,3})+(?:\.\d+)?$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ]00:00:00(?:\.0+)?(?:Z|[+-]\d{2}:?\d{2})?)?$")

_SIMPLE_FIELDS = {
    "schemecode": "scheme_code",
    "amfischemecode": "scheme_code",
    "amficode": "scheme_code",
    "schemename": "scheme_name",
    "category": "category",
    "categoryname": "category",
    "schemecategory": "category",
    "subcategory": "sub_category",
    "subcategoryname": "sub_category",
    "schemesubcategory": "sub_category",
    "benchmark": "benchmark_name",
    "benchmarkname": "benchmark_name",
    "benchmarkindex": "benchmark_name",
    "reportdate": "report_date",
    "asondate": "report_date",
    "asofdate": "report_date",
    "navdate": "nav_date",
    "nav": "nav",
}


def normalise_key(key: str) -> str:
    return _NONALNUM.sub("", key.lower())


def _plan_suffix(nk: str) -> tuple[str, str | None]:
    for plan in (PLAN_REGULAR, PLAN_DIRECT):
        if nk.endswith(plan):
            return nk[: -len(plan)], plan
        if nk.startswith(plan):
            return nk[len(plan) :], plan
    return nk, None


def classify_key(key: str) -> tuple[str, str | None] | None:
    """Map a source field name to (field, plan or 'benchmark' or None). None: a field we do not load.

    Examples: Scheme_Code -> ('scheme_code', None); NAV_Direct -> ('nav', 'direct'); Returns_3yr -> ('return_3y',
    None); return1YearRegular -> ('return_1y', 'regular'); Benchmark_Returns_5yr -> ('return_5y', 'benchmark').
    """
    nk = normalise_key(key)
    if nk in _SIMPLE_FIELDS:
        return _SIMPLE_FIELDS[nk], None
    base, plan = _plan_suffix(nk)
    if base in ("schemecode", "nav") and plan:
        return ("scheme_code" if base == "schemecode" else "nav"), plan
    if "return" in nk or "cagr" in nk or (("benchmark" in nk or nk.startswith("bm")) and nk != "benchmark"):
        if _SINCE_RE.search(nk):
            period = "since_launch"
        else:
            m = _PERIOD_RE.search(nk)
            if not m:
                return None
            period = f"{m.group(1)}y"
        who = "benchmark" if ("benchmark" in nk or nk.startswith("bm")) else plan
        return f"return_{period}", who
    return None


def parse_number(value: Any) -> Decimal | None:
    """Published value -> Decimal (never via float). Blank and placeholders -> None. Raises ValueError otherwise."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"not a number: {value!r}")
    if isinstance(value, RawNumber):
        return Decimal(str(value))
    if not isinstance(value, str):
        raise ValueError(f"not a number: {value!r}")
    t = value.strip()
    if t.endswith("%"):
        t = t[:-1].strip()
    if t.lower() in _PLACEHOLDERS:
        return None
    if _GROUPED_RE.match(t):
        t = t.replace(",", "")
    if not _NUMBER_RE.match(t):
        raise ValueError(f"not a number: {value!r}")
    try:
        return Decimal(t)
    except InvalidOperation as e:  # pragma: no cover - the regex guarantees a valid literal
        raise ValueError(f"not a number: {value!r}") from e


def parse_date(value: Any) -> date | None:
    """'07-May-2026', '2026-05-07' or '2026-05-07T00:00:00' -> date. Blank -> None. Raises ValueError otherwise.
    Slash dates are refused: day-first and month-first cannot be told apart."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"not a date: {value!r}")
    t = value.strip()
    if t.lower() in _PLACEHOLDERS:
        return None
    d = parse_amfi_date(t)
    if d is not None:
        return d
    m = _ISO_DATE_RE.match(t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    raise ValueError(f"not a date: {value!r}")


def parse_scheme_code(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    t = str(value).strip()
    if not re.fullmatch(r"\d{1,9}", t):
        return None
    code = int(t)
    return code if code > 0 else None


# ---------------------------------------------------------------------------------------------------------------
# Parsing the envelope
# ---------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PerfRow:
    report_date: date
    scheme_code: int
    plan: str
    values: dict[str, Any]  # VALUE_COLS -> value (Decimal, date, str or None)
    raw_record: Any

    @property
    def key(self) -> tuple[date, int, str]:
        return (self.report_date, self.scheme_code, self.plan)


@dataclass(frozen=True)
class Reject:
    reason: str
    detail: str
    record: Any


@dataclass
class PerfParse:
    report_date: date
    rows: list[PerfRow] = field(default_factory=list)
    rejects: list[Reject] = field(default_factory=list)
    records: int = 0
    responses: int = 0
    layouts: Counter[str] = field(default_factory=Counter)
    unloaded_fields: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)

    @property
    def rows_read(self) -> int:
        return len(self.rows) + len(self.rejects)


def unwrap(body: Any) -> Any:
    """The API wraps payloads as {"data": ...}; amfipy unwraps the same way."""
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def _records(body: Any) -> list[Any]:
    data = unwrap(body)
    if data is None:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and any(classify_key(k) == ("scheme_code", None) for k in data):
        return [data]
    keys = sorted(data) if isinstance(data, dict) else type(data).__name__
    raise PerformanceError(f"fundperformance response is not a list of records (got {keys})")


def detect_layout(records: Iterable[Any]) -> tuple[str, dict[str, tuple[str, str | None]], set[str]] | None:
    """Return (layout, {source key: (field, who)}, unloaded keys) for one response's records, or None if empty.
    Raises PerformanceError if the fields match no known layout or two fields mean the same thing."""
    keys: dict[str, None] = {}
    for r in records:
        if isinstance(r, dict):
            keys.update(dict.fromkeys(r))
    if not keys:
        return None
    mapping: dict[str, tuple[str, str | None]] = {}
    unloaded: set[str] = set()
    seen: dict[tuple[str, str | None], str] = {}
    for k in keys:
        c = classify_key(k)
        if c is None:
            unloaded.add(k)
            continue
        if c in seen:
            raise PerformanceError(f"fields {seen[c]!r} and {k!r} both look like {c}; refusing to guess")
        seen[c] = k
        mapping[k] = c
    targets = set(mapping.values())
    plans = {who for (_f, who) in targets if who in (PLAN_REGULAR, PLAN_DIRECT)}
    has_code = any(f == "scheme_code" for f, _w in targets)
    has_values = any(f == "nav" or f.startswith("return_") for f, _w in targets)
    if not has_code or not has_values:
        raise PerformanceError(
            f"no known layout: need a scheme code and a NAV or return field; got fields {sorted(keys)}"
        )
    if plans:
        if plans != {PLAN_REGULAR, PLAN_DIRECT}:
            raise PerformanceError(f"fields name only the {plans} plan; expected regular and direct: {sorted(keys)}")
        if any(f.startswith("return_") and who is None for f, who in targets):
            raise PerformanceError(f"mixed layout: plan-split and unsplit return fields: {sorted(keys)}")
        return LAYOUT_SPLIT, mapping, unloaded
    return LAYOUT_FLAT, mapping, unloaded


def _record_rows(
    rec: Any,
    layout: str,
    mapping: Mapping[str, tuple[str, str | None]],
    report_date: date,
    context: Mapping[str, str | None],
) -> tuple[list[PerfRow], Reject | None]:
    if not isinstance(rec, dict):
        return [], Reject(R_NOT_A_RECORD, f"record is a {type(rec).__name__}", rec)
    by_target: dict[tuple[str, str | None], Any] = {}
    for k, v in rec.items():
        if k in mapping:
            by_target[mapping[k]] = v

    rd_present = any(f == "report_date" for f, _w in mapping.values())
    if rd_present:
        try:
            rd = parse_date(by_target.get(("report_date", None)))
        except ValueError as e:
            return [], Reject(R_BAD_REPORT_DATE, str(e), rec)
        if rd is None:
            return [], Reject(R_BAD_REPORT_DATE, "report date is blank", rec)
        if rd != report_date:
            return [], Reject(R_REPORT_DATE_MISMATCH, f"record report date {rd} != requested {report_date}", rec)
    try:
        nav_date = parse_date(by_target.get(("nav_date", None)))
    except ValueError as e:
        return [], Reject(R_BAD_NAV_DATE, str(e), rec)

    def text(name: str) -> str | None:
        v = by_target.get((name, None))
        if v is None or isinstance(v, dict | list):
            return context.get(name)
        t = " ".join(str(v).split())
        return t or context.get(name)

    common = {
        "scheme_name": text("scheme_name"),
        "category": text("category"),
        "sub_category": text("sub_category"),
        "benchmark_name": text("benchmark_name"),
        "nav_date": nav_date,
    }
    plans = (None,) if layout == LAYOUT_FLAT else (PLAN_REGULAR, PLAN_DIRECT)
    rows: list[PerfRow] = []
    for plan in plans:
        code_raw = by_target.get(("scheme_code", plan), by_target.get(("scheme_code", None)))
        code = parse_scheme_code(code_raw)
        values: dict[str, Any] = dict(common)
        try:
            values["nav"] = parse_number(by_target.get(("nav", plan)))
            for p in PERIODS:
                values[f"return_{p}"] = parse_number(by_target.get((f"return_{p}", plan)))
                values[f"benchmark_return_{p}"] = parse_number(by_target.get((f"return_{p}", "benchmark")))
        except ValueError as e:
            return [], Reject(R_BAD_NUMBER, f"{plan or 'record'}: {e}", rec)
        if layout == LAYOUT_SPLIT:
            own = [values["nav"], *(values[f"return_{p}"] for p in PERIODS)]
            if all(v is None for v in own):
                continue  # this plan has no figures in the record (for example no direct plan)
        if code is None:
            return [], Reject(R_NO_CODE, f"scheme code {code_raw!r} is missing or not a positive integer", rec)
        rows.append(PerfRow(report_date, code, plan or PLAN_AS_LISTED, values, rec))
    if not rows:
        return [], Reject(R_NO_VALUES, "neither plan has a NAV or a return", rec)
    return rows, None


def parse_envelope(data: bytes) -> PerfParse:
    """Parse a landed envelope (see collect()). Pure: no network, no database."""
    try:
        env = loads_exact(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise PerformanceError(f"envelope is not UTF-8 JSON: {e}") from e
    if not isinstance(env, dict) or env.get("source") != ENVELOPE_SOURCE:
        raise PerformanceError("not an amfi_performance envelope (missing source)")
    try:
        report_date = date.fromisoformat(str(env["report_date"]))
    except (KeyError, ValueError) as e:
        raise PerformanceError(f"envelope has no valid report_date: {e}") from e
    out = PerfParse(report_date=report_date)
    out.notes.extend(str(n) for n in env.get("notes", []))
    keys_seen: dict[tuple[date, int, str], PerfRow] = {}
    no_report_date_noted = False
    for resp in env.get("responses", []):
        if resp.get("kind") != "performance":
            continue
        out.responses += 1
        try:
            body = loads_exact(resp["body"])
        except (KeyError, TypeError, json.JSONDecodeError) as e:
            raise PerformanceError(f"performance response for {resp.get('payload')} is not JSON: {e}") from e
        records = _records(body)
        out.records += len(records)
        found = detect_layout(records)
        if found is None:
            continue
        layout, mapping, unloaded = found
        out.layouts[layout] += 1
        if not any(f == "report_date" for f, _w in mapping.values()) and not no_report_date_noted:
            out.notes.append("records carry no report-date field; the requested report date is used")
            no_report_date_noted = True
        out.unloaded_fields |= unloaded
        context = {"category": resp.get("category_name"), "sub_category": resp.get("sub_category_name")}
        for rec in records:
            rows, reject = _record_rows(rec, layout, mapping, report_date, context)
            if reject:
                out.rejects.append(reject)
                continue
            for row in rows:
                first = keys_seen.get(row.key)
                if first is not None:
                    same = "same values" if first.values == row.values else "different values"
                    out.rejects.append(
                        Reject(
                            R_DUPLICATE,
                            f"scheme {row.scheme_code} {row.plan} on {row.report_date} already read ({same})",
                            rec,
                        )
                    )
                    continue
                keys_seen[row.key] = row
                out.rows.append(row)
    return out


# ---------------------------------------------------------------------------------------------------------------
# Fetching (network) and the envelope
# ---------------------------------------------------------------------------------------------------------------

Poster = Callable[[str, Mapping[str, Any]], bytes]


def post_json(url: str, payload: Mapping[str, Any]) -> bytes:
    """POST JSON with pipeline.fetch (timeout, 5 attempts with backoff, only https://*.amfiindia.com)."""
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return fetch.fetch(url, data=body, headers=REQUEST_HEADERS)


def default_report_date(today: date) -> date:
    """The weekday before today."""
    d = today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _previous_weekday(d: date) -> date:
    return default_report_date(d)


def _named_ids(items: Any, what: str) -> list[tuple[int, str]]:
    """[(id, name)] from a filter list such as [{"name": "Open Ended", "id": 1}]. Fails loudly on other shapes."""
    if not isinstance(items, list):
        raise PerformanceError(f"{what}: expected a list, got {type(items).__name__}")
    out: list[tuple[int, str]] = []
    for it in items:
        if not isinstance(it, dict):
            raise PerformanceError(f"{what}: expected objects, got {it!r}")
        norm = {normalise_key(k): v for k, v in it.items()}
        id_val = next((norm[k] for k in ("id", "value", "subcategoryid", "categoryid") if k in norm), None)
        name = next((norm[k] for k in ("name", "label", "text", "subcategoryname", "categoryname") if k in norm), None)
        if id_val is None or name is None or not re.fullmatch(r"\d+", str(id_val).strip()):
            raise PerformanceError(f"{what}: cannot find a numeric id and a name in {sorted(it)}")
        out.append((int(str(id_val).strip()), " ".join(str(name).split())))
    return out


def _filter_list(filters: Any, *names: str) -> Any:
    if not isinstance(filters, dict):
        raise PerformanceError(f"fundperformancefilters: expected an object, got {type(filters).__name__}")
    norm = {normalise_key(k): v for k, v in filters.items()}
    for n in names:
        if n in norm:
            return norm[n]
    raise PerformanceError(f"fundperformancefilters: none of {names} in {sorted(filters)}")


def _decode(body: bytes, what: str) -> tuple[str, Any]:
    try:
        text = body.decode("utf-8")
        return text, loads_exact(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise PerformanceError(f"{what}: response is not UTF-8 JSON ({e}); first bytes {body[:200]!r}") from e


def collect(
    report_date: date | None,
    today: date,
    post: Poster = post_json,
    pause: float = REQUEST_PAUSE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> bytes:
    """Fetch filters, sub-categories and every open-ended sub-category's records for one report date, and return the
    envelope bytes (deterministic JSON: the same responses give the same SHA-256)."""
    responses: list[dict[str, Any]] = []
    notes: list[str] = []

    def call(kind: str, url: str, payload: Mapping[str, Any], **ctx: Any) -> Any:
        if responses:
            sleep(pause)
        text, parsed = _decode(post(url, payload), f"{kind} {dict(payload)}")
        responses.append({"kind": kind, "url": url, "payload": dict(payload), **ctx, "body": text})
        return parsed

    filters = unwrap(call("filters", FILTERS_URL, {}))
    maturity = _named_ids(_filter_list(filters, "maturitytypelist"), "maturityTypeList")
    open_ids = [i for i, name in maturity if "open" in name.lower()]
    if len(open_ids) != 1:
        raise PerformanceError(f"expected one open-ended maturity type, got {maturity}")
    open_id = open_ids[0]
    categories = _named_ids(_filter_list(filters, "investmenttypelist", "categorylist"), "categories")
    targets: list[tuple[int, str, int, str]] = []
    for cat_id, cat_name in categories:
        subs = unwrap(call("sub_categories", SUBCATEGORY_URL, {"category": cat_id}, category_name=cat_name))
        for sub_id, sub_name in _named_ids(subs, f"sub-categories of {cat_name}"):
            targets.append((cat_id, cat_name, sub_id, sub_name))
    if not targets:
        raise PerformanceError("no open-ended sub-categories found")

    def perf(target: tuple[int, str, int, str], d: date) -> list[Any]:
        cat_id, cat_name, sub_id, sub_name = target
        payload = {
            "maturityType": open_id,
            "category": cat_id,
            "subCategory": sub_id,
            "mfid": ALL_AMCS,
            "reportDate": format_amfi_date(d),
        }
        body = call("performance", PERFORMANCE_URL, payload, category_name=cat_name, sub_category_name=sub_name)
        return _records(body)

    if report_date is None:
        d = default_report_date(today)
        for step in range(MAX_STEP_BACK + 1):
            if perf(targets[0], d):  # probe: the first sub-category has records for d
                break
            if step == MAX_STEP_BACK:
                raise PerformanceError(
                    f"no records for any weekday from {d} to {default_report_date(today)} "
                    f"(probe: {targets[0][1]} / {targets[0][3]})"
                )
            notes.append(f"no records for {d} (probe {targets[0][1]} / {targets[0][3]}); trying the weekday before")
            d = _previous_weekday(d)
        report_date = d
        rest = targets[1:]
        # Keep only this date's performance responses; the empty probes of later dates are listed in the notes.
        keep = format_amfi_date(d)
        responses[:] = [r for r in responses if r["kind"] != "performance" or r["payload"]["reportDate"] == keep]
    else:
        rest = targets
    for t in rest:
        perf(t, report_date)

    envelope = {
        "source": ENVELOPE_SOURCE,
        "report_date": report_date.isoformat(),
        "maturity_type_id": open_id,
        "mfid": ALL_AMCS,
        "notes": notes,
        "responses": responses,
    }
    return json.dumps(envelope, ensure_ascii=False, sort_keys=True, indent=1).encode("utf-8")


# ---------------------------------------------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------------------------------------------

_TEMP_COLS = ("report_date", "scheme_code", "plan", *VALUE_COLS, "raw_record")
_TEMP_TYPES = {
    "report_date": "date",
    "scheme_code": "integer",
    "plan": "text",
    "scheme_name": "text",
    "category": "text",
    "sub_category": "text",
    "benchmark_name": "text",
    "nav_date": "date",
    "raw_record": "jsonb",
}


def upsert(conn: psycopg.Connection, rows: Iterable[PerfRow], run_id: int) -> tuple[int, int, int]:
    """Insert new keys; replace a stored row only when a loaded value differs (raw_record alone does not count), and
    keep the old row in raw.amfi_performance_audit. Returns (inserted, changed, unchanged) as counted by the
    database. Call inside the data transaction."""
    rows = list(rows)
    if not rows:
        return 0, 0, 0
    cols_def = ", ".join(f"{c} {_TEMP_TYPES.get(c, 'numeric')}" for c in _TEMP_COLS)
    conn.execute(f"CREATE TEMP TABLE _perf ({cols_def}, PRIMARY KEY (report_date, scheme_code, plan)) ON COMMIT DROP")
    with conn.cursor() as cur:
        with cur.copy(f"COPY _perf ({', '.join(_TEMP_COLS)}) FROM STDIN") as copy:
            for r in rows:
                values = (r.values[c] for c in VALUE_COLS)
                copy.write_row((r.report_date, r.scheme_code, r.plan, *values, dumps_exact(r.raw_record)))
        vals = ", ".join(VALUE_COLS)
        old_vals = ", ".join(f"p.{c}" for c in VALUE_COLS)
        new_vals = ", ".join(f"s.{c}" for c in VALUE_COLS)
        tgt_vals = ", ".join(f"raw.amfi_performance.{c}" for c in VALUE_COLS)
        exc_vals = ", ".join(f"EXCLUDED.{c}" for c in VALUE_COLS)
        cur.execute(
            f"""WITH old AS (
                   SELECT p.* FROM raw.amfi_performance p JOIN _perf s USING (report_date, scheme_code, plan)
                    WHERE ({old_vals}) IS DISTINCT FROM ({new_vals})),
               up AS (
                   INSERT INTO raw.amfi_performance
                          (report_date, scheme_code, plan, {vals}, raw_record, first_run_id, run_id)
                   SELECT report_date, scheme_code, plan, {vals}, raw_record, %(run_id)s, %(run_id)s FROM _perf
                   ON CONFLICT (report_date, scheme_code, plan) DO UPDATE
                      SET ({vals}, raw_record, run_id, updated_at) = ({exc_vals}, EXCLUDED.raw_record,
                                                                     EXCLUDED.run_id, now())
                    WHERE ({tgt_vals}) IS DISTINCT FROM ({exc_vals})
                   RETURNING (xmax = 0) AS inserted),
               aud AS (
                   INSERT INTO raw.amfi_performance_audit (report_date, scheme_code, plan, old_row, run_id)
                   SELECT o.report_date, o.scheme_code, o.plan, to_jsonb(o), %(run_id)s FROM old o
                   RETURNING 1)
               SELECT (SELECT count(*) FROM up WHERE inserted), (SELECT count(*) FROM up WHERE NOT inserted),
                      (SELECT count(*) FROM aud)""",
            {"run_id": run_id},
        )
        res = cur.fetchone()
    assert res is not None
    inserted, changed, audited = (int(x) for x in res)
    if audited != changed:
        raise RuntimeError(f"changed {changed} performance rows but audited {audited}; rolled back")
    return inserted, changed, len(rows) - inserted - changed


def _reject_notes(rejects: list[Reject]) -> list[str]:
    if not rejects:
        return []
    by_reason = Counter(r.reason for r in rejects)
    out = [f"records not loaded: {dict(sorted(by_reason.items()))}"]
    for r in rejects[:MAX_NOTE_REJECTS]:
        rec = dumps_exact(r.record)
        out.append(f"  {r.reason}: {r.detail} | {rec[:300]}")
    if len(rejects) > MAX_NOTE_REJECTS:
        out.append(f"  ... and {len(rejects) - MAX_NOTE_REJECTS} more (replay the landed file to see all)")
    return out


def run(report_date: date | None = None, file_path: Path | None = None, today: date | None = None) -> int:
    today = today or today_ist()
    source = f"file:{file_path.resolve()}" if file_path else PERFORMANCE_URL
    with db.connect() as conn:
        run_id = db.start_run(conn, JOB, source, report_date, report_date)
        log.info("run %d started: %s report_date=%s", run_id, source, report_date or "auto")
        try:
            data = file_path.read_bytes() if file_path else collect(report_date, today)
            sha = hashlib.sha256(data).hexdigest()
            stored = db.land_raw_file(conn, run_id, sha, data, keep_bytes=True)
            log.info("landed %d bytes sha256=%s (bytes %s)", len(data), sha, "stored" if stored else "already stored")

            parsed = parse_envelope(data)
            if report_date is not None and parsed.report_date != report_date:
                raise PerformanceError(f"file is for {parsed.report_date}, not the requested {report_date}")
            db.update_run(conn, run_id, window_start=parsed.report_date, window_end=parsed.report_date)
            notes = [
                f"report_date {parsed.report_date}; {parsed.responses} sub-category responses, "
                f"{parsed.records} records, layouts {dict(parsed.layouts)}",
                *parsed.notes,
            ]
            if parsed.unloaded_fields:
                notes.append(f"fields kept only in raw_record: {sorted(parsed.unloaded_fields)}")
            notes.extend(_reject_notes(parsed.rejects))
            log.info(
                "parsed report_date=%s responses=%d records=%d rows=%d rejected=%d layouts=%s",
                parsed.report_date, parsed.responses, parsed.records, len(parsed.rows), len(parsed.rejects),
                dict(parsed.layouts),
            )  # fmt: skip
            if not parsed.rows:
                raise PerformanceError(
                    f"no valid records for {parsed.report_date} ({len(parsed.rejects)} rejected): "
                    + "; ".join(_reject_notes(parsed.rejects)[:3])
                )

            with conn.transaction():
                db.lock_performance(conn)
                inserted, changed, unchanged = upsert(conn, parsed.rows, run_id)
                counts = {
                    "rows_read": parsed.rows_read,
                    "rows_loaded": inserted,
                    "rows_unchanged": unchanged,
                    "rows_corrected": changed,
                    "rows_quarantined": 0,
                    "rows_skipped": len(parsed.rejects),
                }
                accounted = sum(v for k, v in counts.items() if k != "rows_read")
                if unchanged < 0 or accounted != counts["rows_read"]:  # raising here rolls back
                    raise RuntimeError(f"row accounting mismatch: read {counts['rows_read']}, {counts}")
        except BaseException as e:
            record_failure(conn, run_id, e)
            log.error("run %d failed: %s", run_id, e)
            raise
        db.finish_run(conn, run_id, "success", counts, notes="\n".join(notes))
        log.info("run %d success: %s", run_id, counts)
    return 0


def _iso_date(text: str) -> date:
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {text!r}") from e


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load AMFI's published scheme returns (Fund Performance page).")
    parser.add_argument(
        "--report-date", type=_iso_date, help="AMFI report date (default: latest weekday before today with records)"
    )
    parser.add_argument("--file", type=Path, help="replay a landed envelope instead of downloading (offline)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return run(report_date=args.report_date, file_path=args.file)


if __name__ == "__main__":
    sys.exit(main())
