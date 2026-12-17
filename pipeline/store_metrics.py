"""Store the engine's metric rows (an engine.compute CSV) in the calc tables of db/005.

    python -m pipeline.store_metrics --csv FILE [--run-id N] [--run-date YYYY-MM-DD]          # latest figures
    python -m pipeline.store_metrics --csv FILE --snapshot month_end:2026-11-30 [--run-id N]   # a kept snapshot
    python -m pipeline.store_metrics --csv FILE --snapshot amfi:2026-12-12 [--run-id N]

Input: the CSV that ``python -m engine.compute`` writes (METRICS.md 1.3.0): ``scheme_code, metric, as_of, value,
reason, metrics_version, run_id, total_invested, final_value, gain, inactive``, in any order. A missing or unknown
column fails the run: we never guess columns.

Targets (owner decision 2026-12-17, "latest + month-ends"; see db/005):

- **latest** (default): calc.metric_latest, one row per (scheme_code, metric). Only rows whose as_of is the scheme's
  last NAV date in ts.nav (METRICS.md 0.2) are taken; others (a replay of an older date, a fixed-date run) are
  counted as skipped, and so is a row older than the stored as_of. A stored row is replaced by a newer as_of, or at
  the same as_of when a value, reason, total, ``inactive`` or the rulebook version differs; a same-as_of replacement
  keeps the old row in calc.metric_audit.
- **snapshot** ``month_end:D`` or ``amfi:D``: calc.metric_history, keyed (scheme_code, metric, as_of, version), plus
  one calc.metric_snapshot row. ``month_end`` rows must have as_of = the scheme's last NAV date on or before D, the
  last day of a month (engine.compute --as-of D); ``amfi`` rows must have as_of = D (engine.compute --fixed-as-of
  --as-of D). History rows store ``last_nav_date`` (the scheme's last NAV on or before as_of) instead of
  ``inactive``: one row can serve several snapshot dates, and the mark depends on the date. Any change to a stored
  history row is audited.

Steps, all in one transaction and a constant number of round trips whatever the file size: COPY the file's bytes into
a temp table of text columns (no float anywhere: numbers keep the engine's text and are cast to NUMERIC by the
database; Postgres checks the header against the column list); look up last NAV dates set-based; check every row in
one query (any bad row fails the whole load, listing the first ones; nothing is stored); upsert in one statement.

``inactive`` is the engine's (METRICS.md 0.6), stored on latest rows. Cross-check on every row: it must equal
(run date − the scheme's last NAV on or before as_of > 7 days); a mismatch means the engine was given another run
date (or read other NAVs) and fails the load. The run date is today in IST for latest, the snapshot date otherwise.

Run row: one raw.ingest_runs row with job 'metrics'. With ``--run-id`` the run row already exists (opened by
pipeline.nightly_metrics, which passes the same id to the engine); it must be a running 'metrics' run and every CSV
row must carry that id. Without it a new run row is opened, and the CSV's own run id label is kept in the notes.
Counts: rows_read = rows_loaded (new keys, or a latest row moved to a newer as_of) + rows_corrected (changed in place)
+ rows_unchanged + rows_skipped (latest only: not the scheme's last NAV date, or older than the stored as_of).

Re-loading the same file changes nothing. Exit codes: 0 success, non-zero on failure.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg

from pipeline import db
from pipeline.load import record_failure, today_ist

log = logging.getLogger("pipeline.store_metrics")
JOB = "metrics"

#: METRICS.md 0.6: inactive when the run date is more than this many calendar days after the last NAV.
INACTIVE_AFTER_DAYS = 7
#: METRICS.md 0.7: every reason a metric can be null for. Same list as the CHECKs in db/005.
METRIC_REASONS = (
    "insufficient_history",
    "stale_start",
    "no_nav_on_or_after",
    "xirr_undefined_single_date",
    "stale_instalment",
    "xirr_no_root_in_bracket",
    "sparse_series",
)
#: METRICS.md 4 "Totals when the XIRR is null": the null reasons that still report total invested, final value, gain.
TOTALS_REASONS = ("xirr_undefined_single_date", "stale_instalment", "xirr_no_root_in_bracket")

KEY_COLUMNS = ("scheme_code", "metric", "as_of", "metrics_version")
TOTAL_COLUMNS = ("total_invested", "final_value", "gain")
#: engine.compute OUTPUT_COLUMNS (METRICS.md 1.3.0), any order.
CSV_COLUMNS = ("scheme_code", "metric", "as_of", "value", "reason", "metrics_version", "run_id", *TOTAL_COLUMNS,
               "inactive")  # fmt: skip
VALUE_COLUMNS = ("value", "reason", *TOTAL_COLUMNS)  # the figures; compared to decide whether a row changed

LATEST = "latest"
MONTH_END = "month_end"
AMFI = "amfi"
SNAPSHOT_KINDS = (MONTH_END, AMFI)

MAX_PROBLEMS = 10
# A finite decimal as Python's repr(float) writes it (0.125, -0.0425, 1e-05, 1.5e+16). No inf, nan or blanks.
DECIMAL_RE = r"^-?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][-+]?[0-9]+)?$"
COPY_BLOCK = 1 << 20

_TEMP_TYPES = {"scheme_code": "integer", "as_of": "date"}  # everything else stays text until checked


class MetricsFileError(RuntimeError):
    """The engine CSV cannot be loaded as it is (columns, rows or run id). Nothing was stored."""


@dataclass(frozen=True)
class Snapshot:
    kind: str  # MONTH_END or AMFI
    day: date

    def __post_init__(self) -> None:
        if self.kind not in SNAPSHOT_KINDS:
            raise ValueError(f"snapshot kind must be one of {SNAPSHOT_KINDS}, got {self.kind!r}")
        if self.kind == MONTH_END and (self.day + timedelta(days=1)).day != 1:
            raise ValueError(f"a month-end snapshot is dated the last day of a month, not {self.day}")

    def __str__(self) -> str:
        return f"{self.kind}:{self.day.isoformat()}"


@dataclass
class StoreResult:
    target: str
    rows_read: int = 0
    loaded: int = 0  # new keys, plus latest rows moved to a newer as_of
    corrected: int = 0  # changed in place (audited)
    skipped: int = 0  # latest only: as_of is not the scheme's last NAV date, or is older than the stored as_of
    values_changed: int = 0  # of `corrected`: a figure or the version differed (not only inactive or last NAV date)
    first_as_of: date | None = None
    last_as_of: date | None = None
    version: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def unchanged(self) -> int:
        return self.rows_read - self.loaded - self.corrected - self.skipped

    def run_counts(self) -> dict[str, int]:
        return {
            "rows_read": self.rows_read,
            "rows_loaded": self.loaded,
            "rows_unchanged": self.unchanged,
            "rows_corrected": self.corrected,
            "rows_quarantined": 0,
            "rows_skipped": self.skipped,
        }


def add_counts(results: Sequence[StoreResult]) -> dict[str, int]:
    """Run counts of several loads in one run, summed."""
    total: dict[str, int] = {}
    for r in results:
        for k, v in r.run_counts().items():
            total[k] = total.get(k, 0) + v
    return total


def iso_date(text: str) -> date:
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {text!r}") from e


def parse_snapshot(text: str) -> Snapshot:
    kind, _, day = text.partition(":")
    if kind not in SNAPSHOT_KINDS:
        raise argparse.ArgumentTypeError(f"expected month_end:YYYY-MM-DD or amfi:YYYY-MM-DD, got {text!r}")
    try:
        return Snapshot(kind, iso_date(day))
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def read_header(path: Path) -> list[str]:
    """The CSV's column names, checked against the engine's output columns."""
    with path.open("r", encoding="utf-8", newline="") as f:
        first = f.readline()
    if not first.strip():
        raise MetricsFileError(f"{path} is empty: expected an engine.compute CSV with a header line")
    columns = [c.strip() for c in first.rstrip("\r\n").split(",")]
    missing = [c for c in CSV_COLUMNS if c not in columns]
    unknown = [c for c in columns if c not in CSV_COLUMNS]
    dupes = sorted({c for c in columns if columns.count(c) > 1})
    problems = []
    if missing:
        problems.append(f"missing columns {missing}")
    if unknown:
        problems.append(f"unknown columns {unknown} (the calc tables have no place for them; update pipeline first)")
    if dupes:
        problems.append(f"repeated columns {dupes}")
    if problems:
        raise MetricsFileError(f"{path}: " + "; ".join(problems) + f". Header: {first.strip()!r}")
    return columns


def _stage(conn: psycopg.Connection, path: Path, columns: Sequence[str], snap_day: date | None) -> str:
    """COPY the file into temp table _metric, then build _last (each scheme's last NAV date in ts.nav, NULL when it
    has none, and with ``snap_day`` its last NAV date on or before that day) and _asof (per scheme and as_of: the last
    NAV date on or before as_of). Returns the file's SHA-256."""
    # Several loads can share one transaction (pipeline.nightly_metrics): drop the previous load's temp tables.
    conn.execute("DROP TABLE IF EXISTS pg_temp._metric, pg_temp._last, pg_temp._asof")
    cols_def = ", ".join(f"{c} {_TEMP_TYPES.get(c, 'text')}" for c in CSV_COLUMNS)
    conn.execute(f"CREATE TEMP TABLE _metric ({cols_def}, PRIMARY KEY ({', '.join(KEY_COLUMNS)})) ON COMMIT DROP")
    sha = hashlib.sha256()
    # HEADER MATCH (PostgreSQL 15+): the server checks the header names against the column list too.
    with conn.cursor() as cur, path.open("rb") as f:
        with cur.copy(f"COPY _metric ({', '.join(columns)}) FROM STDIN WITH (FORMAT csv, HEADER MATCH)") as copy:
            while block := f.read(COPY_BLOCK):
                sha.update(block)
                copy.write(block)
    conn.execute("ANALYZE _metric")
    conn.execute(
        """CREATE TEMP TABLE _last ON COMMIT DROP AS
           SELECT k.scheme_code,
                  (SELECT max(n.nav_date) FROM ts.nav n WHERE n.scheme_code = k.scheme_code) AS last_nav,
                  CASE WHEN %(snap_day)s::date IS NOT NULL THEN
                       (SELECT max(n.nav_date) FROM ts.nav n
                         WHERE n.scheme_code = k.scheme_code AND n.nav_date <= %(snap_day)s::date) END AS last_nav_snap
             FROM (SELECT DISTINCT scheme_code FROM _metric) k""",
        {"snap_day": snap_day},
    )
    conn.execute(
        """CREATE TEMP TABLE _asof ON COMMIT DROP AS
           SELECT k.scheme_code, k.as_of,
                  (SELECT max(n.nav_date) FROM ts.nav n
                    WHERE n.scheme_code = k.scheme_code AND n.nav_date <= k.as_of) AS nav_le
             FROM (SELECT DISTINCT scheme_code, as_of FROM _metric) k"""
    )
    return sha.hexdigest()


def _check(
    conn: psycopg.Connection, run_date: date, label: str | None, snapshot: Snapshot | None
) -> tuple[int, list[tuple]]:
    """Every row that cannot be stored, with the first problem found. Returns (count, first MAX_PROBLEMS)."""
    rows = conn.execute(
        """SELECT count(*) OVER (), scheme_code, metric, as_of, value, reason, problem FROM (
             SELECT s.*, CASE
                 WHEN s.metric !~ '^[a-z][a-z0-9_]*$' THEN 'metric name is not lower_snake_case'
                 WHEN s.metrics_version !~ '^[0-9]+\\.[0-9]+\\.[0-9]+$' THEN 'metrics_version is not N.N.N'
                 WHEN %(label)s::text IS NOT NULL AND s.run_id IS DISTINCT FROM %(label)s::text
                      THEN 'run_id is ' || coalesce(s.run_id, 'empty') || ', expected ' || %(label)s::text
                 WHEN (s.value IS NULL) = (s.reason IS NULL) THEN 'exactly one of value and reason must be set'
                 WHEN s.value !~ %(num)s THEN 'value is not a finite decimal'
                 WHEN s.reason <> ALL(%(reasons)s) THEN 'reason is not in METRICS.md 0.7'
                 WHEN num_nulls(s.total_invested, s.final_value, s.gain) NOT IN (0, 3)
                      THEN 'SIP totals must be all set or all empty'
                 WHEN s.total_invested IS NOT NULL AND NOT starts_with(s.metric, 'sip_')
                      THEN 'totals on a metric that is not a SIP'
                 WHEN s.total_invested IS NOT NULL AND s.reason <> ALL(%(totals_reasons)s)
                      THEN 'totals beside a reason that METRICS.md 4 says reports none'
                 WHEN s.total_invested !~ %(num)s OR s.final_value !~ %(num)s OR s.gain !~ %(num)s
                      THEN 'a SIP total is not a finite decimal'
                 WHEN s.total_invested::numeric <= 0 OR s.final_value::numeric <= 0
                      THEN 'total invested and final value must be positive'
                 WHEN s.inactive IS NULL OR s.inactive NOT IN ('true', 'false')
                      THEN 'inactive must be true or false'
                 WHEN s.as_of > %(run_date)s THEN 'as_of is after the run date'
                 WHEN s.as_of > %(snap_day)s THEN 'as_of is after the snapshot date'
                 WHEN l.last_nav IS NULL THEN 'scheme has no NAV in ts.nav'
                 WHEN a.nav_le IS NULL THEN 'scheme has no NAV on or before as_of in ts.nav'
                 WHEN s.inactive::boolean <> (%(run_date)s::date - a.nav_le > %(days)s)
                      THEN 'inactive does not match run date ' || %(run_date)s::text || ' and last NAV '
                           || a.nav_le::text || ' (engine given another run date?)'
                 WHEN %(kind)s::text = 'month_end' AND s.as_of IS DISTINCT FROM l.last_nav_snap
                      THEN 'month-end row whose as_of is not the scheme''s last NAV date on or before '
                           || %(snap_day)s::text || ' (' || coalesce(l.last_nav_snap::text, 'none')
                           || '; engine not run with --as-of the month end?)'
                 WHEN %(kind)s::text = 'amfi' AND s.as_of <> %(snap_day)s
                      THEN 'AMFI-date row whose as_of is not the report date (engine run without --fixed-as-of?)'
               END AS problem
               FROM _metric s JOIN _last l USING (scheme_code) JOIN _asof a USING (scheme_code, as_of)) p
            WHERE problem IS NOT NULL
            ORDER BY scheme_code, metric, as_of
            LIMIT %(limit)s""",
        {
            "label": label,
            "num": DECIMAL_RE,
            "reasons": list(METRIC_REASONS),
            "totals_reasons": list(TOTALS_REASONS),
            "run_date": run_date,
            "days": INACTIVE_AFTER_DAYS,
            "kind": snapshot.kind if snapshot else None,
            "snap_day": snapshot.day if snapshot else None,
            "limit": MAX_PROBLEMS,
        },
    ).fetchall()
    return (int(rows[0][0]) if rows else 0), [tuple(r[1:]) for r in rows]


def _src_select(extra: str = "") -> str:
    """The staged rows cast to their stored types (NUMERIC from text; never a float)."""
    return f"""SELECT s.scheme_code, s.metric, s.as_of, s.metrics_version, s.value::numeric AS value, s.reason,
                      s.total_invested::numeric AS total_invested, s.final_value::numeric AS final_value,
                      s.gain::numeric AS gain, s.inactive::boolean AS inactive{extra}
                 FROM _metric s JOIN _last l USING (scheme_code) JOIN _asof a USING (scheme_code, as_of)"""


def _cols(prefix: str, names: Sequence[str]) -> str:
    return ", ".join(f"{prefix}{c}" for c in names)


def _upsert_latest(conn: psycopg.Connection, run_id: int) -> tuple[int, int, int, int, int]:
    """Rows on the scheme's last NAV date replace calc.metric_latest rows of an older or equal as_of when anything
    differs. Returns (rows taken: on the last NAV date and not older than the stored as_of, inserted or moved to a
    newer as_of, changed in place, audited, figures changed in place) as counted by the database."""
    vals = ", ".join(VALUE_COLUMNS)
    figures = ("metrics_version", *VALUE_COLUMNS)  # with as_of, what changes computed_at
    every = ("as_of", *figures, "inactive")
    t = "calc.metric_latest."
    row = conn.execute(
        f"""WITH src AS ({_src_select()} WHERE s.as_of = l.last_nav),
           old AS (
               SELECT m.*, m.as_of = s.as_of AS same_as_of,
                      ({_cols("m.", figures)}) IS DISTINCT FROM ({_cols("s.", figures)}) AS values_changed
                 FROM calc.metric_latest m JOIN src s USING (scheme_code, metric)
                WHERE s.as_of >= m.as_of AND ({_cols("m.", every)}) IS DISTINCT FROM ({_cols("s.", every)})),
           up AS (
               INSERT INTO calc.metric_latest (scheme_code, metric, as_of, metrics_version, {vals}, inactive, run_id)
               SELECT scheme_code, metric, as_of, metrics_version, {vals}, inactive, %(run_id)s FROM src
               ON CONFLICT (scheme_code, metric) DO UPDATE
                  SET ({", ".join(every)}, run_id, updated_at) = ({_cols("EXCLUDED.", every)}, EXCLUDED.run_id, now()),
                      computed_at = CASE WHEN ({t}as_of, {_cols(t, figures)})
                                              IS DISTINCT FROM (EXCLUDED.as_of, {_cols("EXCLUDED.", figures)})
                                         THEN now() ELSE {t}computed_at END
                WHERE EXCLUDED.as_of >= {t}as_of
                  AND ({_cols(t, every)}) IS DISTINCT FROM ({_cols("EXCLUDED.", every)})
               RETURNING (xmax = 0) AS inserted),
           aud AS (
               INSERT INTO calc.metric_audit
                      (source_table, scheme_code, metric, as_of, metrics_version, old_row, run_id)
               SELECT 'metric_latest', scheme_code, metric, as_of, metrics_version,
                      to_jsonb(o) - 'same_as_of' - 'values_changed', %(run_id)s
                 FROM old o WHERE same_as_of
               RETURNING 1)
           SELECT (SELECT count(*) FROM src),
                  (SELECT count(*) FROM src s JOIN calc.metric_latest m USING (scheme_code, metric)
                    WHERE s.as_of < m.as_of),
                  (SELECT count(*) FROM up WHERE inserted),
                  (SELECT count(*) FROM up WHERE NOT inserted), (SELECT count(*) FROM old WHERE NOT same_as_of),
                  (SELECT count(*) FROM old WHERE same_as_of), (SELECT count(*) FROM aud),
                  (SELECT count(*) FROM old WHERE same_as_of AND values_changed)""",
        {"run_id": run_id},
    ).fetchone()
    assert row is not None
    eligible, older, inserted, updated, moved, corrected, audited, values_changed = (int(x) for x in row)
    if updated != moved + corrected:  # raising here rolls back
        raise RuntimeError(f"latest: updated {updated} rows, expected {moved} moved + {corrected} changed in place")
    # The statement's snapshot is taken before the insert, so `older` counts stored rows with a newer as_of, which the
    # ON CONFLICT ... WHERE refused.
    return eligible - older, inserted + moved, corrected, audited, values_changed


def _upsert_history(conn: psycopg.Connection, run_id: int) -> tuple[int, int, int, int]:
    """Insert new keys into calc.metric_history; rewrite a stored row only when something differs, keeping the old row
    in the audit table. Returns (inserted, changed, audited, figures changed) as counted by the database."""
    vals = ", ".join(VALUE_COLUMNS)
    key = ", ".join(KEY_COLUMNS)
    every = (*VALUE_COLUMNS, "last_nav_date")
    t = "calc.metric_history."
    row = conn.execute(
        f"""WITH src AS ({_src_select(", a.nav_le AS last_nav_date")}),
           old AS (
               SELECT m.*, ({_cols("m.", VALUE_COLUMNS)}) IS DISTINCT FROM ({_cols("s.", VALUE_COLUMNS)})
                      AS values_changed
                 FROM calc.metric_history m JOIN src s USING ({key})
                WHERE ({_cols("m.", every)}) IS DISTINCT FROM ({_cols("s.", every)})),
           up AS (
               INSERT INTO calc.metric_history ({key}, {vals}, last_nav_date, run_id)
               SELECT {key}, {vals}, last_nav_date, %(run_id)s FROM src
               ON CONFLICT ({key}) DO UPDATE
                  SET ({", ".join(every)}, run_id, updated_at) = ({_cols("EXCLUDED.", every)}, EXCLUDED.run_id, now()),
                      computed_at = CASE WHEN ({_cols(t, VALUE_COLUMNS)})
                                              IS DISTINCT FROM ({_cols("EXCLUDED.", VALUE_COLUMNS)})
                                         THEN now() ELSE {t}computed_at END
                WHERE ({_cols(t, every)}) IS DISTINCT FROM ({_cols("EXCLUDED.", every)})
               RETURNING (xmax = 0) AS inserted),
           aud AS (
               INSERT INTO calc.metric_audit (source_table, {key}, old_row, run_id)
               SELECT 'metric_history', {key}, to_jsonb(o) - 'values_changed', %(run_id)s FROM old o
               RETURNING 1)
           SELECT (SELECT count(*) FROM up WHERE inserted), (SELECT count(*) FROM up WHERE NOT inserted),
                  (SELECT count(*) FROM aud), (SELECT count(*) FROM old WHERE values_changed)""",
        {"run_id": run_id},
    ).fetchone()
    assert row is not None
    inserted, changed, audited, values_changed = (int(x) for x in row)
    return inserted, changed, audited, values_changed


def _record_snapshot(conn: psycopg.Connection, snapshot: Snapshot, version: str, rows: int, run_id: int) -> None:
    conn.execute(
        """INSERT INTO calc.metric_snapshot (snapshot_date, kind, metrics_version, rows_stored, first_run_id, run_id)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (snapshot_date, kind, metrics_version) DO UPDATE
              SET rows_stored = EXCLUDED.rows_stored, run_id = EXCLUDED.run_id, updated_at = now()""",
        (snapshot.day, snapshot.kind, version, rows, run_id, run_id),
    )


def _summary(conn: psycopg.Connection) -> tuple:
    """(rows, schemes, first as_of, last as_of, versions, run id labels, rows by outcome, inactive schemes)."""
    row = conn.execute(
        """SELECT (SELECT count(*) FROM _metric),
                  (SELECT count(*) FROM _last),
                  (SELECT min(as_of) FROM _metric),
                  (SELECT max(as_of) FROM _metric),
                  (SELECT array_agg(DISTINCT metrics_version) FROM _metric),
                  (SELECT string_agg(DISTINCT coalesce(run_id, ''), ',') FROM _metric),
                  (SELECT jsonb_object_agg(r, n) FROM (SELECT coalesce(reason, 'value') AS r, count(*) AS n
                                                         FROM _metric GROUP BY 1) x)::text,
                  (SELECT count(DISTINCT scheme_code) FROM _metric WHERE inactive = 'true')"""
    ).fetchone()
    assert row is not None
    return tuple(row)


def load(
    conn: psycopg.Connection,
    run_id: int,
    csv_path: Path,
    run_date: date,
    expected_label: str | None,
    snapshot: Snapshot | None = None,
) -> StoreResult:
    """Load one engine CSV, in one transaction (a savepoint when the caller already has one open): into
    calc.metric_latest, or with ``snapshot`` into calc.metric_history plus its calc.metric_snapshot row. Raises
    MetricsFileError (nothing stored) when the file or any row cannot be stored. ``run_date``: the run date the engine
    was given. ``expected_label``: the run id every row must carry, or None to accept any."""
    columns = read_header(csv_path)
    res = StoreResult(target=str(snapshot) if snapshot else LATEST)
    with conn.transaction():
        db.lock_metrics(conn)
        sha = _stage(conn, csv_path, columns, snapshot.day if snapshot else None)
        rows, schemes, first, last, versions, labels, by_reason, inactive = _summary(conn)
        res.rows_read, res.first_as_of, res.last_as_of = int(rows), first, last
        if res.rows_read == 0:
            raise MetricsFileError(f"{csv_path} has a header but no metric rows")
        if len(versions) != 1:
            raise MetricsFileError(f"{csv_path} mixes rulebook versions {sorted(versions)}; expected one")
        res.version = versions[0]
        bad, examples = _check(conn, run_date, expected_label, snapshot)
        if bad:
            lines = [f"  {code} {metric} {as_of} value={value!r} reason={reason!r}: {problem}"
                     for code, metric, as_of, value, reason, problem in examples]  # fmt: skip
            raise MetricsFileError(
                f"{bad} of {res.rows_read} rows cannot be stored in {res.target}; nothing was loaded. "
                f"First {len(lines)}:\n" + "\n".join(lines)
            )
        if snapshot is None:
            eligible, res.loaded, res.corrected, audited, res.values_changed = _upsert_latest(conn, run_id)
            res.skipped = res.rows_read - eligible
        else:
            res.loaded, res.corrected, audited, res.values_changed = _upsert_history(conn, run_id)
            _record_snapshot(conn, snapshot, res.version, res.rows_read, run_id)
        if audited != res.corrected:  # raising here rolls back
            raise RuntimeError(f"{res.target}: changed {res.corrected} rows in place but audited {audited}")
        if res.unchanged < 0:
            raise RuntimeError(f"{res.target}: row accounting mismatch: {res.run_counts()}")
    res.notes = [
        f"{res.target}: {res.rows_read} rows, {schemes} schemes ({inactive} inactive), as_of {first}..{last}, "
        f"METRICS.md {res.version}, engine run id label {labels}, run date {run_date}; outcomes {by_reason}",
        f"{res.target}: {res.run_counts()}; changed in place {res.corrected} ({res.values_changed} with a figure "
        f"changed); csv sha256 {sha}",
    ]
    if snapshot is None and res.skipped:
        res.notes.append(
            f"latest: {res.skipped} rows skipped, their as_of is not the scheme's last NAV date or is older than the "
            "stored as_of"
        )
    return res


def check_open_run(conn: psycopg.Connection, run_id: int) -> None:
    """``run_id`` must be a 'metrics' run that is still running (opened by pipeline.nightly_metrics)."""
    row = conn.execute("SELECT job, status FROM raw.ingest_runs WHERE run_id = %s", (run_id,)).fetchone()
    if row is None:
        raise MetricsFileError(f"run {run_id} does not exist in raw.ingest_runs")
    if row[0] != JOB or row[1] != "running":
        raise MetricsFileError(f"run {run_id} is a {row[1]} {row[0]!r} run, not a running {JOB!r} run")


def run(
    csv_path: Path, run_id: int | None = None, run_date: date | None = None, snapshot: Snapshot | None = None
) -> int:
    """Load ``csv_path`` and record the run. With ``run_id``, finish that existing run; else open a new one."""
    run_date = run_date or (snapshot.day if snapshot else today_ist())
    with db.connect() as conn:
        if run_id is None:
            run_id = db.start_run(conn, JOB, f"file:{csv_path.resolve()}")
            label = None
        else:
            check_open_run(conn, run_id)  # not recorded as a failure: the run may not be ours
            label = str(run_id)
        log.info("run %d: storing %s into %s (run date %s)", run_id, csv_path, snapshot or LATEST, run_date)
        try:
            res = load(conn, run_id, csv_path, run_date, label, snapshot)
            db.update_run(conn, run_id, window_start=res.first_as_of, window_end=res.last_as_of)
        except BaseException as e:
            record_failure(conn, run_id, e)
            log.error("run %d failed: %s", run_id, e)
            raise
        db.finish_run(conn, run_id, "success", res.run_counts(), notes="\n".join(res.notes))
        log.info("run %d success: %s", run_id, res.run_counts())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Store an engine.compute CSV in the calc tables (db/005).")
    parser.add_argument("--csv", type=Path, required=True, help="the engine.compute output CSV")
    parser.add_argument("--run-id", type=int, help="an open 'metrics' run to finish (default: open a new run)")
    parser.add_argument(
        "--snapshot", type=parse_snapshot, help="month_end:YYYY-MM-DD or amfi:YYYY-MM-DD (default: latest figures)"
    )
    parser.add_argument(
        "--run-date", type=iso_date, help="run date the engine was given (default: today in IST; snapshot: its date)"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return run(args.csv, run_id=args.run_id, run_date=args.run_date, snapshot=args.snapshot)


if __name__ == "__main__":
    sys.exit(main())
