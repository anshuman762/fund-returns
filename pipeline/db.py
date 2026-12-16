"""psycopg 3 helpers for the pipeline.

Connections are opened in autocommit mode: run-row writes (start/finish) commit on their own, so a failed run is
always recorded. All data changes for one run happen inside one explicit ``conn.transaction()`` block.
"""

from __future__ import annotations

import gzip
import os
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal

import psycopg

from pipeline.amfi import SchemeInfo
from pipeline.validate import CORRECT, INSERT, QUARANTINE, SKIPPED, SKIPPED_RESOLUTION, Decision, Key

INGEST_LOCK_KEY = 727_274_001  # pg advisory lock: one ingest transaction at a time
COUNT_FIELDS = ("rows_read", "rows_loaded", "rows_unchanged", "rows_corrected", "rows_quarantined", "rows_skipped")


def connect(dsn: str | None = None) -> psycopg.Connection:
    dsn = dsn or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set")
    return psycopg.connect(dsn, autocommit=True)


# ---------------------------------------------------------------------------------------------------------------
# Run rows (each statement commits on its own: call these outside the data transaction)
# ---------------------------------------------------------------------------------------------------------------


def start_run(
    conn: psycopg.Connection,
    job: str,
    source_url: str | None,
    window_start: date | None = None,
    window_end: date | None = None,
) -> int:
    row = conn.execute(
        """INSERT INTO raw.ingest_runs (job, source_url, window_start, window_end, status)
           VALUES (%s, %s, %s, %s, 'running') RETURNING run_id""",
        (job, source_url, window_start, window_end),
    ).fetchone()
    assert row is not None
    return int(row[0])


def update_run(conn: psycopg.Connection, run_id: int, **fields: object) -> None:
    allowed = {"window_start", "window_end", "raw_sha256", *COUNT_FIELDS}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update run fields {bad}")
    if not fields:
        return
    sets = ", ".join(f"{k} = %s" for k in fields)
    conn.execute(f"UPDATE raw.ingest_runs SET {sets} WHERE run_id = %s", (*fields.values(), run_id))


def finish_run(
    conn: psycopg.Connection,
    run_id: int,
    status: str,
    counts: Mapping[str, int] | None = None,
    error: str | None = None,
) -> None:
    counts = counts or {}
    values = [int(counts.get(f, 0)) for f in COUNT_FIELDS]
    conn.execute(
        f"""UPDATE raw.ingest_runs
               SET status = %s, finished_at = now(), error = %s,
                   {", ".join(f"{f} = %s" for f in COUNT_FIELDS)}
             WHERE run_id = %s""",
        (status, error[:4000] if error else None, *values, run_id),
    )


def land_raw_file(conn: psycopg.Connection, run_id: int, sha256: str, data: bytes, keep_bytes: bool) -> bool:
    """Record the source file. Stores gzip bytes only if keep_bytes and this sha256 has not been stored before.

    Returns True if bytes were stored.
    """
    already = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM raw.files WHERE sha256 = %s AND bytes_gz IS NOT NULL)", (sha256,)
    ).fetchone()
    store = keep_bytes and not (already and already[0])
    conn.execute(
        "INSERT INTO raw.files (run_id, sha256, byte_count, bytes_gz) VALUES (%s, %s, %s, %s)",
        (run_id, sha256, len(data), gzip.compress(data, mtime=0) if store else None),
    )
    update_run(conn, run_id, raw_sha256=sha256)
    return store


def covered_windows(conn: psycopg.Connection, job: str) -> list[tuple[date, date]]:
    rows = conn.execute(
        """SELECT window_start, window_end FROM raw.ingest_runs
            WHERE job = %s AND status = 'success' AND window_start IS NOT NULL AND window_end IS NOT NULL""",
        (job,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


# ---------------------------------------------------------------------------------------------------------------
# Inside the data transaction
# ---------------------------------------------------------------------------------------------------------------


def lock_ingest(conn: psycopg.Connection) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (INGEST_LOCK_KEY,))


def previous_trading_day(conn: psycopg.Connection, before: date, lookback_days: int = 30) -> tuple[date | None, int]:
    """Latest date before ``before`` (within lookback_days) that has NAVs in ts.nav, and how many schemes it has."""
    row = conn.execute(
        """SELECT nav_date, count(*) FROM ts.nav
            WHERE nav_date < %s AND nav_date >= %s::date - %s
            GROUP BY nav_date ORDER BY nav_date DESC LIMIT 1""",
        (before, before, lookback_days),
    ).fetchone()
    return (row[0], int(row[1])) if row else (None, 0)


_SCHEME_COLS = (
    "scheme_code",
    "scheme_name",
    "amc_name",
    "section_heading",
    "scheme_type",
    "category_raw",
    "category_class",
    "plan",
    "option_raw",
    "option_class",
    "isin_growth",
    "isin_reinvest",
    "attrs_as_of",
)


def upsert_schemes(conn: psycopg.Connection, schemes: Iterable[SchemeInfo]) -> tuple[int, int]:
    """Insert new scheme codes; update attributes only from rows at least as new as the stored ones, and only when
    something actually differs (so re-running a file changes nothing). Returns (inserted, updated)."""
    cols = ", ".join(_SCHEME_COLS)
    conn.execute(
        """CREATE TEMP TABLE _scheme (
               scheme_code integer PRIMARY KEY, scheme_name text NOT NULL, amc_name text, section_heading text,
               scheme_type text, category_raw text, category_class text NOT NULL, plan text, option_raw text,
               option_class text, isin_growth text, isin_reinvest text, attrs_as_of date) ON COMMIT DROP"""
    )
    with conn.cursor() as cur:
        with cur.copy(f"COPY _scheme ({cols}) FROM STDIN") as copy:
            for s in schemes:
                copy.write_row(tuple(getattr(s, c) for c in _SCHEME_COLS))
        cur.execute(f"INSERT INTO ref.scheme ({cols}) SELECT {cols} FROM _scheme ON CONFLICT (scheme_code) DO NOTHING")
        inserted = cur.rowcount
        merged = {
            "scheme_name": "COALESCE(NULLIF(n.scheme_name, ''), o.scheme_name)",
            "amc_name": "COALESCE(n.amc_name, o.amc_name)",
            "section_heading": "COALESCE(n.section_heading, o.section_heading)",
            "scheme_type": "CASE WHEN n.section_heading IS NULL THEN o.scheme_type ELSE n.scheme_type END",
            "category_raw": "COALESCE(n.category_raw, o.category_raw)",
            "category_class": "CASE WHEN n.section_heading IS NULL THEN o.category_class ELSE n.category_class END",
            "plan": "COALESCE(n.plan, o.plan)",
            "option_raw": "COALESCE(n.option_raw, o.option_raw)",
            "option_class": "COALESCE(n.option_class, o.option_class)",
            "isin_growth": "COALESCE(n.isin_growth, o.isin_growth)",
            "isin_reinvest": "COALESCE(n.isin_reinvest, o.isin_reinvest)",
            "attrs_as_of": "n.attrs_as_of",
        }
        select = ", ".join(f"{expr} AS {name}" for name, expr in merged.items())
        names = list(merged)
        cur.execute(
            f"""UPDATE ref.scheme s
                   SET {", ".join(f"{c} = m.{c}" for c in names)}, updated_at = now()
                  FROM (SELECT n.scheme_code, {select}
                          FROM _scheme n JOIN ref.scheme o USING (scheme_code)
                         WHERE o.attrs_as_of IS NULL OR n.attrs_as_of >= o.attrs_as_of) m
                 WHERE s.scheme_code = m.scheme_code
                   AND ({", ".join(f"s.{c}" for c in names)}) IS DISTINCT FROM ({", ".join(f"m.{c}" for c in names)})"""
        )
        updated = cur.rowcount
    return inserted, updated


def scheme_categories(conn: psycopg.Connection, codes: Iterable[int]) -> dict[int, str]:
    rows = conn.execute(
        "SELECT scheme_code, category_class FROM ref.scheme WHERE scheme_code = ANY(%s)", (list(codes),)
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def nav_context(
    conn: psycopg.Connection, keys: Iterable[Key]
) -> tuple[dict[Key, Decimal], dict[Key, tuple[date, Decimal]]]:
    """For each (scheme_code, nav_date): the NAV stored on that date, and the latest stored NAV strictly before it."""
    conn.execute("CREATE TEMP TABLE _keys (scheme_code integer, nav_date date) ON COMMIT DROP")
    with conn.cursor() as cur:
        with cur.copy("COPY _keys (scheme_code, nav_date) FROM STDIN") as copy:
            for k in set(keys):
                copy.write_row(k)
        cur.execute(
            """SELECT k.scheme_code, k.nav_date, e.nav, p.nav_date, p.nav
                 FROM _keys k
                 LEFT JOIN ts.nav e ON e.scheme_code = k.scheme_code AND e.nav_date = k.nav_date
                 LEFT JOIN LATERAL (
                       SELECT n.nav_date, n.nav FROM ts.nav n
                        WHERE n.scheme_code = k.scheme_code AND n.nav_date < k.nav_date
                        ORDER BY n.nav_date DESC LIMIT 1) p ON true"""
        )
        existing: dict[Key, Decimal] = {}
        previous: dict[Key, tuple[date, Decimal]] = {}
        for code, d, e_nav, p_date, p_nav in cur:
            if e_nav is not None:
                existing[(code, d)] = e_nav
            if p_date is not None:
                previous[(code, d)] = (p_date, p_nav)
    return existing, previous


def apply_navs(conn: psycopg.Connection, decisions: Sequence[Decision], run_id: int, source: str) -> tuple[int, int]:
    """Upsert accepted rows. A stored NAV is replaced only when the value differs, and every replacement writes a
    raw.nav_audit row (old and new value). Returns (inserted, corrected) as counted by the database."""
    accepted = [d for d in decisions if d.outcome in (INSERT, CORRECT)]
    if not accepted:
        return 0, 0
    conn.execute("CREATE TEMP TABLE _nav (scheme_code integer, nav_date date, nav numeric(20,8)) ON COMMIT DROP")
    with conn.cursor() as cur:
        with cur.copy("COPY _nav (scheme_code, nav_date, nav) FROM STDIN") as copy:
            for d in accepted:
                assert d.row is not None
                copy.write_row((d.row.scheme_code, d.row.nav_date, d.row.nav))
        cur.execute(
            """WITH old AS (
                   SELECT n.scheme_code, n.nav_date, n.nav
                     FROM ts.nav n JOIN _nav s USING (scheme_code, nav_date)
                    WHERE n.nav IS DISTINCT FROM s.nav),
               up AS (
                   INSERT INTO ts.nav (scheme_code, nav_date, nav, source, run_id)
                   SELECT scheme_code, nav_date, nav, %(source)s, %(run_id)s FROM _nav
                   ON CONFLICT (scheme_code, nav_date) DO UPDATE
                      SET nav = EXCLUDED.nav, source = EXCLUDED.source, run_id = EXCLUDED.run_id, ingested_at = now()
                    WHERE ts.nav.nav IS DISTINCT FROM EXCLUDED.nav
                   RETURNING scheme_code, nav_date, nav),
               aud AS (
                   INSERT INTO raw.nav_audit (scheme_code, nav_date, old_nav, new_nav, run_id)
                   SELECT o.scheme_code, o.nav_date, o.nav, u.nav, %(run_id)s
                     FROM old o JOIN up u USING (scheme_code, nav_date)
                   RETURNING 1)
               SELECT (SELECT count(*) FROM up), (SELECT count(*) FROM aud)""",
            {"source": source, "run_id": run_id},
        )
        written, audited = cur.fetchone()  # type: ignore[misc]
    return int(written) - int(audited), int(audited)


def write_quarantine(conn: psycopg.Connection, decisions: Sequence[Decision], run_id: int) -> int:
    """Record quarantined and skipped rows. The same row already recorded (any run) is not inserted again.
    Skipped (non-numeric) rows are recorded already resolved. Returns the number of new quarantine rows."""
    held = [d for d in decisions if d.outcome in (QUARANTINE, SKIPPED)]
    if not held:
        return 0
    conn.execute(
        """CREATE TEMP TABLE _q (scheme_code integer, nav_date date, nav_text text, reason text, detail text,
                                 raw_line text, resolution text) ON COMMIT DROP"""
    )
    with conn.cursor() as cur:
        with cur.copy("COPY _q FROM STDIN") as copy:
            for d in held:
                r = d.row
                copy.write_row(
                    (
                        r.scheme_code if r else None,
                        r.nav_date if r else None,
                        r.nav_text if r else None,
                        d.reason,
                        d.detail,
                        d.raw_line,
                        SKIPPED_RESOLUTION if d.outcome == SKIPPED else None,
                    )
                )
        cur.execute(
            """INSERT INTO raw.quarantine
                      (run_id, scheme_code, nav_date, nav_text, reason, detail, raw_line, resolution, resolved_at)
               SELECT DISTINCT ON (reason, scheme_code, nav_date, nav_text, CASE WHEN scheme_code IS NULL
                                   THEN md5(raw_line) END)
                      %s, scheme_code, nav_date, nav_text, reason, detail, raw_line, resolution,
                      CASE WHEN resolution IS NOT NULL THEN now() END
                 FROM _q
               ON CONFLICT DO NOTHING""",
            (run_id,),
        )
        return cur.rowcount


def refresh_nav_dates(conn: psycopg.Connection, codes: Iterable[int]) -> None:
    codes = sorted(set(codes))
    if not codes:
        return
    conn.execute(
        """UPDATE ref.scheme s
              SET first_nav_date = a.f, last_nav_date = a.l, updated_at = now()
             FROM (SELECT scheme_code, min(nav_date) AS f, max(nav_date) AS l
                     FROM ts.nav WHERE scheme_code = ANY(%s) GROUP BY scheme_code) a
            WHERE s.scheme_code = a.scheme_code
              AND (s.first_nav_date, s.last_nav_date) IS DISTINCT FROM (a.f, a.l)""",
        (codes,),
    )
