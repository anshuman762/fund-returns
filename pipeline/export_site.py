"""Publish the finished results the public site shows, into calc.site_export (db/006).

    python -m pipeline.export_site [--schemes CODE ...] [--chunk N]

One raw.ingest_runs row with job 'export'. Runs after pipeline.nightly_metrics in the nightly cron.

Rows written (key -> payload, all JSON objects; numbers are strings at full precision, rounding is done on the site):

- ``fund:<scheme_code>``  one per active Direct or Regular Growth scheme (an active scheme is one whose rows in
  calc.metric_latest are not marked inactive, METRICS.md 0.6): identity, latest NAV, every core metric with its value or
  its reason, SIP totals, the month-end NAV line, the working behind each point metric (METRICS.md 1 and 2: requested
  start date, the start and end NAV dates and NAVs, days, ratio) and the SIP line-up for 1, 3 and 5 years (METRICS.md 4:
  each instalment's scheduled date, NAV date, NAV and units), and the previous month-end's figures
  (calc.metric_history).
- ``index``  the same schemes in a compact table (columns plus rows, AMC and category names listed once) with the
  headline figures, ordered by scheme code, plus ``featured`` (5 scheme codes by a fixed rule) and ``pages``. When the
  rows do not fit in about 1.5 MB, the rest go to ``index:2``, ``index:3`` ... (``page``, ``pages``, ``rows``). A page
  over 2 MB fails the run.
- ``status``  the last runs of each nightly job, totals and quarantine counts by reason, ``rules``, ``computed_at``,
  ``amfi_comparison`` and up to 5 ``held_examples`` (fixed plain-words explanations).
- ``fund:<code>`` also holds, per metric, ``check``: the independent expert calculator's value for the same NAVs and
  as-of date and its relative difference to the engine's stored value. A fund over 1e-7 is not published.

Where the numbers come from. Every figure is read from calc.metric_latest / calc.metric_history (computed by the engine
and stored by pipeline.store_metrics) or from ts.nav as stored text. The dates, lookups and instalment schedules are the
engine's own: this module calls ``engine.metrics.evaluate``, ``sip_schedule`` and ``NavPanel`` and does not re-implement
the rulebook. What this module adds is arithmetic on exact decimals (ratio = end NAV / start NAV, units = 10,000 / NAV,
sums), at 28 significant digits. Each fund is then cross-checked against the stored engine figures (the engine's value
and reason again from the same NAVs, ratio against the value, units against the final value, count against total
invested); a fund that does not agree is not published (the run fails after the others are written) so the site can
never show working that contradicts a number.

Consistency: all reads come from one REPEATABLE READ snapshot on a second connection; all writes go in batches, one
transaction per batch, upserts that rewrite a row only when its payload changed. Re-running changes nothing. Fund rows
are written first, then the index, then the status row. Rows of schemes that are no longer active are left as they are
(nothing is deleted); the index lists only active schemes.

Exit codes: 0 success; non-zero on any failure (the run row says why), so the cron fails and Sentry alerts.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import sys
import time
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import psycopg
from psycopg import IsolationLevel

from engine.metrics import (
    ABSOLUTE_PERIODS,
    CAGR_PERIODS,
    METRICS,
    SIP_AMOUNT,
    SIP_PERIODS,
    STALE_DAYS,
    NavPanel,
    evaluate,
    sip_schedule,
    to_date,
    to_days,
)
from expert import calc as expert_calc
from expert.signoff import TOLERANCE
from pipeline import db
from pipeline.load import error_text
from pipeline.validate import (
    R_BAD_DATE,
    R_DAY_CHANGE,
    R_DUPLICATE,
    R_FIRST_NAV,
    R_FUTURE,
    R_MALFORMED,
    R_NO_CODE,
    R_NOT_A_NUMBER,
    R_NOT_POSITIVE,
    R_PRECISION,
)

log = logging.getLogger("pipeline.export_site")
JOB = "export"
IST = ZoneInfo("Asia/Kolkata")
PAYLOAD_VERSION = 1
DEFAULT_CHUNK = 250  # schemes whose NAVs are in memory at once, and rows per write batch
INDEX_MAX_BYTES = 2_000_000  # the limit for ONE index page (the site's limit)
INDEX_PAGE_BYTES = 1_400_000  # a page is closed before it passes this; stored text is ~6% longer
FEATURED_COUNT = 5
HELD_EXAMPLES = 5
CTX = expert_calc.CTX
PRECISION = 28  # significant digits of exact arithmetic (CLAUDE.md "Numbers and precision")
NO_DATE = -(1 << 61)  # engine sentinel for "no date" is -(1 << 62); anything below this is missing
#: Jobs shown on the status row, and how many recent runs of each.
STATUS_JOBS = ("daily", "amfi_performance", "metrics")
STATUS_RUNS = 14
#: The headline figures of the index, in column order (after the fixed columns).
HEADLINES = ("abs_1m", "cagr_1y", "cagr_3y", "cagr_5y", "sip_xirr_5y")
INDEX_COLUMNS = ("code", "name", "amc", "category", "plan", "option", "nav", "as_of", *HEADLINES)
POINT_METRICS = (*ABSOLUTE_PERIODS, *CAGR_PERIODS)
#: Agreement of the engine's stored figure with the export's own arithmetic: absolute 1e-12 plus relative 1e-7
#: (CLAUDE.md: engine and expert agree to 1e-7).
ABS_TOL = 1e-12
REL_TOL = 1e-7


#: Plain words for each quarantine reason code (validate.py). Fixed text: nothing here is written by a model or taken
#: from the data. A code that is not listed gets ``HELD_DEFAULT``.
HELD_EXPLANATIONS = {
    R_NOT_A_NUMBER: "AMFI published no usable number for this scheme, so nothing was stored.",
    R_NOT_POSITIVE: "The published NAV was zero or negative, which a NAV cannot be.",
    R_FUTURE: "The NAV was dated in the future.",
    R_DAY_CHANGE: "The NAV moved by more than the daily limit since the last stored NAV. It is held until the next "
    "NAV confirms it or a person reviews it.",
    R_FIRST_NAV: "The scheme's first NAV looked implausible, so it is held until it is reviewed.",
    R_NO_CODE: "The line had no usable scheme code.",
    R_BAD_DATE: "The line had a date that could not be read.",
    R_PRECISION: "The NAV has more digits than the database stores, so it was not loaded.",
    R_DUPLICATE: "AMFI listed the same scheme and date twice with different NAVs.",
    R_MALFORMED: "The line did not have the expected layout.",
}
HELD_DEFAULT = "Held back for review."
#: Where finished reconciliation results (AMFI's figures against ours) will be stored. Not created yet.
RECONCILIATION_TABLE = "calc.reconciliation_result"


class ExportError(RuntimeError):
    """The export cannot continue (nothing is wrong with one fund, something is wrong with the whole run)."""


class FundCheckError(RuntimeError):
    """One fund's stored figures and its NAVs do not agree; the fund is not published."""


@dataclass
class Metric:
    scheme_code: int
    metric: str
    as_of: date
    version: str
    value: str | None
    reason: str | None
    total_invested: str | None
    final_value: str | None
    gain: str | None
    inactive: bool
    run_id: int


@dataclass
class Scheme:
    code: int
    name: str
    amc: str | None
    category: str | None
    category_class: str
    plan: str
    option: str
    isin: str | None


@dataclass
class Result:
    rows_read: int = 0
    loaded: int = 0
    corrected: int = 0
    unchanged: int = 0
    failed: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------------------------------------------------------
# Text and number helpers
# ----------------------------------------------------------------------------------------------------------------------


def plain(text: str) -> str:
    """A decimal as plain text without trailing zeros ('94.93350000' -> '94.9335', '100.00' -> '100')."""
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def dec_text(value: Decimal) -> str:
    """An exact Decimal as plain text (no exponent, no trailing zeros)."""
    return plain(format(value, "f"))


def clean_name(name: str | None) -> str | None:
    return " ".join(name.split()) if name else name


def iso(day: int) -> str:
    return to_date(day).isoformat()


def close(a: float, b: float) -> bool:
    return abs(a - b) <= ABS_TOL + REL_TOL * abs(b)


def ist(ts: datetime | None) -> str | None:
    return ts.astimezone(IST).isoformat(timespec="seconds") if ts else None


def dumps(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ----------------------------------------------------------------------------------------------------------------------
# Reading (one snapshot)
# ----------------------------------------------------------------------------------------------------------------------


def open_snapshot(dsn: str | None = None) -> psycopg.Connection:
    """A read-only REPEATABLE READ connection: every read of the export sees the same database state."""
    dsn = dsn or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set")
    conn = psycopg.connect(dsn, autocommit=False)
    conn.isolation_level = IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    return conn


def read_schemes(conn: psycopg.Connection, only: Sequence[int] | None) -> list[Scheme]:
    """Active Direct and Regular Growth schemes (METRICS.md 0.1 headline basis, 0.6)."""
    rows = conn.execute(
        """SELECT s.scheme_code, s.scheme_name, s.amc_name, s.category_raw, s.category_class, s.plan, s.option_class,
                  s.isin_growth
             FROM ref.scheme s
            WHERE s.plan IN ('direct', 'regular') AND s.option_class = 'growth'
              AND (%(only)s::int[] IS NULL OR s.scheme_code = ANY(%(only)s))
              AND EXISTS (SELECT 1 FROM calc.metric_latest m WHERE m.scheme_code = s.scheme_code AND NOT m.inactive)
            ORDER BY s.scheme_code""",
        {"only": list(only) if only else None},
    ).fetchall()
    return [
        Scheme(r[0], clean_name(r[1]) or "", clean_name(r[2]), clean_name(r[3]), r[4], r[5], r[6], r[7]) for r in rows
    ]


def read_metrics(conn: psycopg.Connection, codes: Sequence[int]) -> dict[int, dict[str, Metric]]:
    rows = conn.execute(
        """SELECT scheme_code, metric, as_of, metrics_version, value::text, reason, total_invested::text,
                  final_value::text, gain::text, inactive, run_id
             FROM calc.metric_latest WHERE scheme_code = ANY(%s)""",
        (list(codes),),
    ).fetchall()
    out: dict[int, dict[str, Metric]] = defaultdict(dict)
    for r in rows:
        out[r[0]][r[1]] = Metric(*r)
    return out


def read_prior_month_end(conn: psycopg.Connection, codes: Sequence[int]) -> dict[int, dict[str, Metric]]:
    """Per scheme and metric, the newest kept month-end row from before the month of the latest figure
    (db/005: ``last_nav_date = as_of``, same rulebook version)."""
    rows = conn.execute(
        """SELECT DISTINCT ON (h.scheme_code, h.metric)
                  h.scheme_code, h.metric, h.as_of, h.metrics_version, h.value::text, h.reason, h.total_invested::text,
                  h.final_value::text, h.gain::text, false, h.run_id
             FROM calc.metric_history h
             JOIN calc.metric_latest l ON l.scheme_code = h.scheme_code AND l.metric = h.metric
            WHERE h.scheme_code = ANY(%s) AND h.last_nav_date = h.as_of AND h.metrics_version = l.metrics_version
              AND h.as_of < date_trunc('month', l.as_of)::date
            ORDER BY h.scheme_code, h.metric, h.as_of DESC""",
        (list(codes),),
    ).fetchall()
    out: dict[int, dict[str, Metric]] = defaultdict(dict)
    for r in rows:
        out[r[0]][r[1]] = Metric(*r)
    return out


@dataclass
class Navs:
    """One chunk of schemes' NAVs: the engine's panel, plus each row's NAV as the exact text stored."""

    panel: NavPanel
    text: np.ndarray  # object array, one NAV text per panel row, same order as panel.navs


def read_navs(conn: psycopg.Connection, codes: Sequence[int]) -> Navs:
    """The full NAV history of ``codes``. NAVs travel as NUMERIC text; the panel's float64 copy is made from the same
    text exactly as engine.compute does, and is used only to ask the engine for dates, never published."""
    blocks = conn.execute(
        "SELECT string_agg(scheme_code::text || ',' || nav_date::text || ',' || nav::text, E'\\n' ORDER BY nav_date) "
        "FROM ts.nav WHERE scheme_code = ANY(%s) GROUP BY scheme_code ORDER BY scheme_code",
        (list(codes),),
    ).fetchall()
    frame = pd.read_csv(
        io.StringIO("\n".join(b[0] for b in blocks)),
        names=["scheme_code", "nav_date", "nav"],
        header=None,
        dtype=str,
        keep_default_na=False,
    )
    scheme = frame["scheme_code"].to_numpy(np.int64)
    days = to_days(frame["nav_date"].to_numpy())
    text = frame["nav"].to_numpy(object)
    order = np.lexsort((days, scheme))
    scheme, days, text = scheme[order], days[order], text[order]
    panel = NavPanel.from_arrays(scheme, days, text.astype(np.float64))
    return Navs(panel, text)


def read_computed_at(conn: psycopg.Connection) -> str | None:
    """When the figures on the site were computed: the finish time (IST) of the metrics run that wrote the newest
    calc.metric_latest rows. Taken from that run, not from this export, so re-running the export changes nothing."""
    row = conn.execute(
        """SELECT r.finished_at FROM raw.ingest_runs r
            WHERE r.run_id = (SELECT max(run_id) FROM calc.metric_latest)"""
    ).fetchone()
    return ist(row[0]) if row else None


def read_amfi_comparison(conn: psycopg.Connection) -> dict[str, str]:
    """``pending`` until a stored reconciliation result exists (RECONCILIATION_TABLE, not created yet), then
    ``available``. The note is empty: this module does not write words about a result it cannot read."""
    found = conn.execute("SELECT to_regclass(%s)", (RECONCILIATION_TABLE,)).fetchone()
    if found is not None and found[0] is not None:
        has_rows = conn.execute(f"SELECT EXISTS (SELECT 1 FROM {RECONCILIATION_TABLE})").fetchone()  # noqa: S608
        if has_rows is not None and has_rows[0]:
            return {"state": "available", "note": ""}
    return {"state": "pending", "note": ""}


def read_held_examples(conn: psycopg.Connection) -> list[dict[str, object]]:
    """Up to 5 of the rows the newest successful daily run held back (raw.quarantine), newest first: scheme code and
    name, NAV date, reason code and a fixed plain-words explanation. No NAV text, raw line or detail is published.
    Rows skipped as non-numeric are not held, so they are not shown."""
    rows = conn.execute(
        """SELECT q.scheme_code, s.scheme_name, q.nav_date, q.reason
             FROM raw.quarantine q LEFT JOIN ref.scheme s ON s.scheme_code = q.scheme_code
            WHERE q.run_id = (SELECT max(run_id) FROM raw.ingest_runs WHERE job = 'daily' AND status = 'success')
              AND q.resolution IS DISTINCT FROM 'skipped_non_numeric'
            ORDER BY q.created_at DESC, q.id DESC LIMIT %s""",
        (HELD_EXAMPLES,),
    ).fetchall()
    return [
        {
            "scheme_code": r[0],
            "scheme_name": clean_name(r[1]),
            "nav_date": r[2].isoformat() if r[2] else None,
            "reason": r[3],
            "explanation": HELD_EXPLANATIONS.get(r[3], HELD_DEFAULT),
        }
        for r in rows
    ]


def read_status(conn: psycopg.Connection, current_run: int, active_funds: int) -> dict[str, object]:
    runs: dict[str, list[dict[str, object]]] = {job: [] for job in STATUS_JOBS}
    rows = conn.execute(
        """SELECT job, run_id, status, started_at, finished_at, window_start, window_end, rows_read, rows_loaded,
                  rows_unchanged, rows_corrected, rows_quarantined, rows_skipped, error IS NOT NULL
             FROM (SELECT *, row_number() OVER (PARTITION BY job ORDER BY run_id DESC) AS n
                     FROM raw.ingest_runs WHERE job = ANY(%s) AND run_id <> %s) r
            WHERE n <= %s ORDER BY job, run_id DESC""",
        (list(STATUS_JOBS), current_run, STATUS_RUNS),
    ).fetchall()
    for r in rows:
        runs[r[0]].append(
            {
                "run_id": r[1],
                "status": r[2],
                "started_at": ist(r[3]),
                "finished_at": ist(r[4]),
                "window_start": r[5].isoformat() if r[5] else None,
                "window_end": r[6].isoformat() if r[6] else None,
                "read": r[7],
                "loaded": r[8],
                "unchanged": r[9],
                "corrected": r[10],
                "held": r[11],
                "skipped": r[12],
                "had_error": r[13],
            }
        )
    one = conn.execute(
        """SELECT (SELECT count(*) FROM ts.nav), (SELECT count(*) FROM ref.scheme),
                  (SELECT count(DISTINCT scheme_code) FROM calc.metric_latest WHERE NOT inactive),
                  (SELECT min(nav_date) FROM ts.nav), (SELECT max(nav_date) FROM ts.nav),
                  (SELECT max(as_of) FROM calc.metric_latest), (SELECT max(metrics_version) FROM calc.metric_latest)"""
    ).fetchone()
    assert one is not None
    quarantine: dict[str, dict[str, int]] = {}
    for reason, is_open, n in conn.execute(
        "SELECT reason, resolution IS NULL, count(*) FROM raw.quarantine_item GROUP BY 1, 2 ORDER BY 1, 2"
    ):
        quarantine.setdefault(reason, {"open": 0, "resolved": 0})["open" if is_open else "resolved"] = n
    return {
        "v": PAYLOAD_VERSION,
        "metrics_version": one[6],
        "computed_at": read_computed_at(conn),
        "rules": {"tolerance": f"{TOLERANCE:.0e}", "maxStepBackDays": STALE_DAYS},
        "amfi_comparison": read_amfi_comparison(conn),
        "held_examples": read_held_examples(conn),
        "totals": {
            "nav_rows": str(one[0]),
            "schemes": str(one[1]),
            "active_schemes": str(one[2]),
            "fund_pages": str(active_funds),
            "first_nav_date": one[3].isoformat() if one[3] else None,
            "last_nav_date": one[4].isoformat() if one[4] else None,
            "metrics_as_of": one[5].isoformat() if one[5] else None,
        },
        "runs": runs,
        "quarantine_items": quarantine,
    }


# ----------------------------------------------------------------------------------------------------------------------
# Building one chunk's pages
# ----------------------------------------------------------------------------------------------------------------------


def month_end_line(nv: Navs, p: int) -> list[list[str]]:
    """[date, NAV] for the scheme's last NAV of each calendar month, oldest first."""
    panel = nv.panel
    lo, hi = int(panel.first[p]), int(panel.stop[p])
    months = panel.days[lo:hi].astype("datetime64[D]").astype("datetime64[M]").astype(np.int64)
    last = np.append(months[1:] != months[:-1], True)
    idx = np.flatnonzero(last) + lo
    return [[iso(int(panel.days[i])), plain(str(nv.text[i]))] for i in idx]


def metric_entry(m: Metric) -> dict[str, object]:
    out: dict[str, object] = {"value": m.value, "reason": m.reason}
    if m.total_invested is not None:
        out.update(
            total_invested=plain(m.total_invested), final_value=plain(m.final_value or ""), gain=plain(m.gain or "")
        )
    return out


def row_at(nv: Navs, p: int, day: int) -> int:
    """Row of the scheme's NAV dated exactly ``day``."""
    i = int(nv.panel.last_on_or_before(np.array([p]), np.array([day]))[0])
    if i < 0 or int(nv.panel.days[i]) != day:
        raise FundCheckError(f"no NAV on {iso(day)}")
    return i


def point_working(
    nv: Navs, p: int, metric: str, res: dict[str, np.ndarray], k: int, stored: Metric
) -> dict[str, object]:
    """The working of a point metric (METRICS.md 1 and 2), checked against the stored value."""
    start_req = int(res["start_requested"][k])
    out: dict[str, object] = {
        "start_requested": iso(start_req),
        "start_date": None,
        "start_nav": None,
        "end_date": None,
        "end_nav": None,
        "days": None,
        "ratio": None,
    }
    s_day, e_day = int(res["start_date"][k]), int(res["end_date"][k])
    if s_day < NO_DATE or e_day < NO_DATE:  # the metric is null: the engine found no usable start or end NAV
        if stored.value is not None:
            raise FundCheckError(f"{metric}: stored value but the engine found no start or end NAV")
        return out
    si, ei = row_at(nv, p, s_day), row_at(nv, p, e_day)
    start_nav, end_nav = Decimal(str(nv.text[si])), Decimal(str(nv.text[ei]))
    days = e_day - s_day
    if int(res["days"][k]) != days:
        raise FundCheckError(f"{metric}: engine days {int(res['days'][k])} but dates are {days} days apart")
    with localcontext() as ctx:
        ctx.prec = PRECISION
        ratio = end_nav / start_nav
        if metric in ABSOLUTE_PERIODS:
            value = ratio - 1
        else:
            value = ratio ** (Decimal(365) / Decimal(days)) - 1
    if stored.value is None or not close(float(value), float(Decimal(stored.value))):
        raise FundCheckError(f"{metric}: stored value {stored.value} but its NAVs give {float(value)!r}")
    out.update(
        start_date=iso(s_day),
        start_nav=plain(str(nv.text[si])),
        end_date=iso(e_day),
        end_nav=plain(str(nv.text[ei])),
        days=days,
        ratio=dec_text(ratio),
    )
    return out


def sip_lineup(
    nv: Navs, p: int, metric: str, as_of: int, res: dict[str, np.ndarray], k: int, stored: Metric
) -> dict[str, object]:
    """METRICS.md 4: every instalment (scheduled day, NAV date used, NAV, units) and the totals, checked against the
    engine's stored totals. The schedule and the NAV dates are the engine's (sip_schedule, first_on_or_after). The
    rupee totals are the stored engine figures (``metrics``), not repeated here."""
    years = SIP_PERIODS[metric]
    sched, real = sip_schedule(np.array([as_of], dtype=np.int64), years)
    sched, real = sched[0], real[0]
    fwd = nv.panel.first_on_or_after(np.full(len(sched), p, dtype=np.int64), sched)
    amount = Decimal(int(SIP_AMOUNT))
    instalments: list[list[str]] = []
    units_total = Decimal(0)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        for day, ok, row in zip(sched, real, fwd, strict=True):
            if not ok:
                continue
            if row < 0:
                raise FundCheckError(f"{metric}: no NAV on or after {iso(int(day))}")
            nav = Decimal(str(nv.text[row]))
            units = amount / nav
            units_total += units
            instalments.append([iso(int(day)), iso(int(nv.panel.days[row])), plain(str(nv.text[row])), dec_text(units)])
        e_row = row_at(nv, p, int(res["end_date"][k]))
        end_nav = Decimal(str(nv.text[e_row]))
        final_value = units_total * end_nav
        invested = amount * len(instalments)
    if int(res["instalments"][k]) != len(instalments):
        raise FundCheckError(
            f"{metric}: engine counts {int(res['instalments'][k])} instalments, the schedule has {len(instalments)}"
        )
    if stored.total_invested is None or stored.final_value is None:
        raise FundCheckError(f"{metric}: engine reports totals but none are stored")
    if Decimal(stored.total_invested) != invested:
        raise FundCheckError(f"{metric}: stored total invested {stored.total_invested}, schedule gives {invested}")
    if not close(float(final_value), float(Decimal(stored.final_value))):
        raise FundCheckError(f"{metric}: stored final value {stored.final_value}, units give {float(final_value)!r}")
    return {
        "metric": metric,
        "years": years,
        "amount_each": dec_text(amount),
        "count": len(instalments),
        "units_total": dec_text(units_total),
        "end_date": iso(int(res["end_date"][k])),
        "end_nav": plain(str(nv.text[e_row])),
        "instalment_columns": ["scheduled", "nav_date", "nav", "units"],
        "instalments": instalments,
    }


def expert_series(nv: Navs, p: int) -> list[tuple[date, Decimal]]:
    """The scheme's NAVs, exactly the rows the engine was given, as (date, Decimal) for the expert calculator."""
    panel = nv.panel
    lo, hi = int(panel.first[p]), int(panel.stop[p])
    days = panel.days[lo:hi].astype("datetime64[D]").astype(object)
    return [(d, Decimal(str(t))) for d, t in zip(days, nv.text[lo:hi], strict=True)]


def expert_check(name: str, series: list[tuple[date, Decimal]], as_of: date, stored: Metric) -> dict[str, object]:
    """The independent expert's value for the same NAVs and as-of date, and its relative difference to the engine's
    stored value (METRICS.md 0.5: |engine - expert| / |expert|; an expert value of exactly 0 passes only an engine 0;
    both null must give the same reason). Raises FundCheckError when it is not within the tolerance."""
    result = expert_calc.compute(series, name, as_of)
    if result.value is None or stored.value is None:
        if result.value is None and stored.value is None and result.reason == stored.reason:
            return {"value": None, "rel_diff": None}
        raise FundCheckError(
            f"{name}: expert gives {result.value or result.reason}, engine {stored.value or stored.reason}"
        )
    engine, expert = Decimal(stored.value), result.value
    with localcontext(CTX):
        if expert == 0:
            if engine != 0:
                raise FundCheckError(f"{name}: expert value is 0, engine {stored.value}")
            rel = Decimal(0)
        else:
            rel = abs(engine - expert) / abs(expert)
    if rel > TOLERANCE:
        raise FundCheckError(f"{name}: engine {stored.value}, expert {expert}, relative difference {rel:.3e}")
    return {"value": dec_text(expert), "rel_diff": "0" if rel == 0 else f"{rel:.3e}"}


def build_fund(
    scheme: Scheme,
    metrics: dict[str, Metric],
    prior: dict[str, Metric],
    nv: Navs,
    evals: dict[str, tuple[dict[str, np.ndarray], dict[int, int]]],
) -> dict[str, object]:
    """One fund page. Raises FundCheckError when the stored figures and the NAVs disagree."""
    missing = [m for m in METRICS if m not in metrics]
    if missing:
        raise FundCheckError(f"calc.metric_latest has no row for {', '.join(missing)}")
    versions = {m.version for m in metrics.values()}
    as_ofs = {m.as_of for m in metrics.values()}
    if len(versions) != 1 or len(as_ofs) != 1:
        raise FundCheckError(f"metric rows disagree on version {sorted(versions)} or as_of {sorted(map(str, as_ofs))}")
    p = int(nv.panel.positions([scheme.code])[0])
    as_of_d = next(iter(as_ofs))
    as_of = int(to_days([as_of_d])[0])
    if metrics["abs_1m"].inactive:
        raise FundCheckError("scheme is inactive")
    latest = row_at(nv, p, as_of)

    working: dict[str, object] = {}
    sip: dict[str, object] = {}
    series = expert_series(nv, p)
    checks = {name: expert_check(name, series, as_of_d, metrics[name]) for name in METRICS}
    for name in METRICS:
        res, where = evals[name]
        k = where[scheme.code]
        stored = metrics[name]
        # The engine, asked again of the NAVs read now, must give the stored value and reason.
        e_val, e_reason = float(res["value"][k]), res["reason"][k]
        if (e_reason or None) != stored.reason:
            raise FundCheckError(f"{name}: stored reason {stored.reason}, NAVs now give {e_reason}")
        if stored.value is not None and not close(e_val, float(Decimal(stored.value))):
            raise FundCheckError(f"{name}: stored value {stored.value}, NAVs now give {e_val!r}")
        if name in POINT_METRICS:
            working[name] = point_working(nv, p, name, res, k, stored)
        elif stored.total_invested is not None:
            sip[str(SIP_PERIODS[name])] = sip_lineup(nv, p, name, as_of, res, k, stored)
        else:
            sip[str(SIP_PERIODS[name])] = None

    page: dict[str, object] = {
        "v": PAYLOAD_VERSION,
        "metrics_version": next(iter(versions)),
        "metrics_run_id": max(m.run_id for m in metrics.values()),
        "identity": {
            "code": scheme.code,
            "name": scheme.name,
            "amc": scheme.amc,
            "category": scheme.category,
            "category_class": scheme.category_class,
            "plan": scheme.plan,
            "option": scheme.option,
            "isin": scheme.isin,
        },
        "nav": {"date": as_of_d.isoformat(), "value": plain(str(nv.text[latest]))},
        "as_of": as_of_d.isoformat(),
        "metrics": {name: {**metric_entry(metrics[name]), "check": checks[name]} for name in METRICS},
        "working": working,
        "sip": sip,
        "nav_line": month_end_line(nv, p),
    }
    if prior:
        page["previous_month_end"] = {
            "as_of": min(m.as_of for m in prior.values()).isoformat(),
            "metrics": {name: metric_entry(prior[name]) for name in METRICS if name in prior},
        }
    return page


def index_row(
    scheme: Scheme, page: dict[str, object], amcs: dict[str, int], cats: dict[tuple[str, str], int]
) -> list[object]:
    metrics = page["metrics"]
    nav = page["nav"]
    assert isinstance(metrics, dict) and isinstance(nav, dict)
    amc = amcs.setdefault(scheme.amc or "", len(amcs))
    cat = cats.setdefault((scheme.category or "", scheme.category_class), len(cats))
    return [
        scheme.code,
        scheme.name,
        amc,
        cat,
        scheme.plan,
        scheme.option,
        nav["value"],
        page["as_of"],
        *(metrics[h]["value"] for h in HEADLINES),
    ]


def featured_codes(rows: Sequence[Sequence[object]], cats: dict[tuple[str, str], int]) -> list[int]:
    """The 5 featured schemes, by a fixed rule (no hand-picked names): take the 5 categories with the most funds
    in the index (ties: category name, then class, alphabetical) and, in each, the fund with the lowest scheme code."""
    cat_col, code_col = INDEX_COLUMNS.index("category"), INDEX_COLUMNS.index("code")
    names = {i: key for key, i in cats.items()}
    first: dict[int, int] = {}
    count: dict[int, int] = defaultdict(int)
    for r in rows:
        c, code = int(r[cat_col]), int(r[code_col])  # type: ignore[call-overload]
        count[c] += 1
        first[c] = min(first.get(c, code), code)
    ranked = sorted(count, key=lambda c: (-count[c], names[c]))
    return [first[c] for c in ranked[:FEATURED_COUNT]]


def index_pages(
    rows: Sequence[list[object]], amcs: dict[str, int], cats: dict[tuple[str, str], int]
) -> dict[str, dict[str, object]]:
    """The index as one or more pages, rows ordered by scheme code. Page 1 (key ``index``) holds the column list,
    the AMC and category lists, the featured list, the page count and the first rows; pages 2 and up
    (``index:2`` ...) hold ``page``, ``pages`` and ``rows`` only. A page is closed before it passes
    INDEX_PAGE_BYTES, and any page over INDEX_MAX_BYTES fails the run. With few funds there is one page."""
    ordered = sorted(rows, key=lambda r: int(r[0]))  # type: ignore[call-overload]
    groups: list[list[list[object]]] = [[]]
    size = 0
    for r in ordered:
        n = len(dumps(r).encode()) + 1
        if groups[-1] and size + n > INDEX_PAGE_BYTES:
            groups.append([])
            size = 0
        groups[-1].append(r)
        size += n
    head: dict[str, object] = {
        "v": PAYLOAD_VERSION,
        "page": 1,
        "pages": len(groups),
        "columns": list(INDEX_COLUMNS),
        "amcs": [a for a, _ in sorted(amcs.items(), key=lambda kv: kv[1])],
        "categories": [[c, k] for (c, k), _ in sorted(cats.items(), key=lambda kv: kv[1])],
        "featured": featured_codes(ordered, cats),
        "rows": groups[0],
    }
    out: dict[str, dict[str, object]] = {"index": head}
    for n, g in enumerate(groups[1:], start=2):
        out[f"index:{n}"] = {"v": PAYLOAD_VERSION, "page": n, "pages": len(groups), "rows": g}
    return out


def build_chunk(
    schemes: Sequence[Scheme],
    metrics: dict[int, dict[str, Metric]],
    prior: dict[int, dict[str, Metric]],
    nv: Navs,
    failed: list[str],
) -> dict[int, dict[str, object]]:
    """Pages for the chunk. The engine is run once per metric over the chunk (as engine.compute does)."""
    held = [s for s in schemes if s.code in nv.panel.codes]
    for s in schemes:
        if s not in held:
            failed.append(f"fund:{s.code}: no NAVs in ts.nav")
    # One engine call per metric, for the schemes that have every metric row at one as_of.
    usable = [s for s in held if all(m in metrics.get(s.code, {}) for m in METRICS)]
    for s in held:
        if s not in usable:
            failed.append(f"fund:{s.code}: calc.metric_latest does not have every metric")
    evals: dict[str, tuple[dict[str, np.ndarray], dict[int, int]]] = {}
    if usable:
        codes = np.array([s.code for s in usable], dtype=np.int64)
        pos = nv.panel.positions(codes)
        where = {s.code: k for k, s in enumerate(usable)}
        as_of = to_days([metrics[s.code]["abs_1m"].as_of for s in usable])
        for name in METRICS:
            evals[name] = (evaluate(nv.panel, pos, as_of, name), where)
    pages: dict[int, dict[str, object]] = {}
    for s in usable:
        try:
            pages[s.code] = build_fund(s, metrics[s.code], prior.get(s.code, {}), nv, evals)
        except FundCheckError as e:
            failed.append(f"fund:{s.code}: {e}")
    return pages


# ----------------------------------------------------------------------------------------------------------------------
# Writing
# ----------------------------------------------------------------------------------------------------------------------

UPSERT = """
WITH incoming AS (SELECT k AS key, p::jsonb AS payload FROM unnest(%(keys)s::text[], %(payloads)s::text[]) AS t(k, p))
INSERT INTO calc.site_export AS s (key, payload, run_id)
SELECT key, payload, %(run)s FROM incoming
ON CONFLICT (key) DO UPDATE
   SET payload = EXCLUDED.payload, updated_at = now(), run_id = EXCLUDED.run_id
 WHERE s.payload IS DISTINCT FROM EXCLUDED.payload
RETURNING (xmax = 0)
"""


def write_batch(conn: psycopg.Connection, run_id: int, rows: dict[str, object], res: Result) -> None:
    """One transaction: upsert these rows; a row whose payload did not change is not rewritten."""
    if not rows:
        return
    with conn.transaction():
        got = conn.execute(
            UPSERT, {"keys": list(rows), "payloads": [dumps(v) for v in rows.values()], "run": run_id}
        ).fetchall()
    inserted = sum(1 for (x,) in got if x)
    res.loaded += inserted
    res.corrected += len(got) - inserted
    res.unchanged += len(rows) - len(got)
    res.rows_read += len(rows)


def chunks(items: Sequence[Scheme], size: int) -> Iterator[Sequence[Scheme]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


# ----------------------------------------------------------------------------------------------------------------------
# The job
# ----------------------------------------------------------------------------------------------------------------------


def run(only: Sequence[int] | None = None, chunk: int = DEFAULT_CHUNK) -> int:
    started = time.perf_counter()
    with db.connect() as conn:
        run_id = db.start_run(conn, JOB, "calc.site_export")
        log.info("run %d started", run_id)
        res = Result()
        notes: list[str] = []
        try:
            if expert_calc.STALE_DAYS != STALE_DAYS:
                raise ExportError(
                    f"engine and expert disagree on the step-back days: {STALE_DAYS} and {expert_calc.STALE_DAYS}"
                )
            locked = conn.execute("SELECT pg_try_advisory_lock(%s)", (db.EXPORT_LOCK_KEY,)).fetchone()
            if not locked or not locked[0]:
                raise ExportError("another site export is running (advisory lock is held)")
            with open_snapshot() as snap:
                schemes = read_schemes(snap, only)
                if not schemes:
                    raise ExportError(
                        "no active Direct or Regular Growth scheme in calc.metric_latest: nothing to export"
                    )
                log.info("%d active Direct/Regular Growth schemes", len(schemes))
                amcs: dict[str, int] = {}
                cats: dict[tuple[str, str], int] = {}
                rows: list[list[object]] = []
                for part in chunks(schemes, chunk):
                    codes = [s.code for s in part]
                    pages = build_chunk(
                        part,
                        read_metrics(snap, codes),
                        read_prior_month_end(snap, codes),
                        read_navs(snap, codes),
                        res.failed,
                    )
                    write_batch(conn, run_id, {f"fund:{c}": page for c, page in pages.items()}, res)
                    by_code = {s.code: s for s in part}
                    rows += [index_row(by_code[c], page, amcs, cats) for c, page in pages.items()]
                    log.info("%d of %d schemes done", len(rows) + len(res.failed), len(schemes))
                pages_out = index_pages(rows, amcs, cats)
                sizes = {k: len(dumps(v).encode()) for k, v in pages_out.items()}
                notes.append(f"index {len(rows)} rows in {len(sizes)} page(s), bytes {list(sizes.values())}")
                for k, size in sizes.items():
                    if size > INDEX_MAX_BYTES:
                        raise ExportError(f"index page {k} is {size} bytes, over the {INDEX_MAX_BYTES} limit")
                if only is None:  # the index and status describe the whole set; a partial run does not rewrite them
                    write_batch(conn, run_id, pages_out, res)
                    write_batch(conn, run_id, {"status": read_status(snap, run_id, len(rows))}, res)
            conn.execute("SELECT pg_advisory_unlock(%s)", (db.EXPORT_LOCK_KEY,))
            if res.failed:
                shown = "; ".join(res.failed[:10])
                raise ExportError(f"{len(res.failed)} fund(s) not published, the others were: {shown}")
        except BaseException as e:
            counts = {"rows_read": res.rows_read + len(res.failed), "rows_loaded": res.loaded,
                      "rows_corrected": res.corrected, "rows_unchanged": res.unchanged,
                      "rows_skipped": len(res.failed)}  # fmt: skip
            try:
                db.finish_run(conn, run_id, "failed", counts, error=error_text(e))
            except BaseException as secondary:  # noqa: BLE001 - must not mask the original error
                print(f"could not record run {run_id} as failed ({secondary}); original: {e}", file=sys.stderr)
            log.error("run %d failed: %s", run_id, e)
            raise
        counts = {"rows_read": res.rows_read, "rows_loaded": res.loaded, "rows_corrected": res.corrected,
                  "rows_unchanged": res.unchanged}  # fmt: skip
        notes.append(f"{time.perf_counter() - started:.1f}s")
        db.finish_run(conn, run_id, "success", counts, notes="\n".join(notes))
        log.info("run %d success: %s; %s", run_id, counts, "; ".join(notes))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Publish the finished results the public site reads (calc.site_export)."
    )
    parser.add_argument(
        "--schemes", type=int, nargs="+", help="only these fund pages (index and status are not rewritten)"
    )
    parser.add_argument("--chunk", type=int, default=DEFAULT_CHUNK, help="schemes per batch (memory bound)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return run(args.schemes, args.chunk)


if __name__ == "__main__":
    sys.exit(main())
