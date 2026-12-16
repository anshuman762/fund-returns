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

from pipeline.amfi import SchemeInfo, parse_nav
from pipeline.validate import (
    CORRECT,
    EV_MARK,
    EV_OPEN,
    EV_RELEASE,
    EV_RESOLVE,
    EV_ROW,
    HOLD_EXCLUDED_CLASS,
    INSERT,
    R_DAY_CHANGE,
    SKIPPED,
    SKIPPED_RESOLUTION,
    Decision,
    ItemEvent,
    Key,
    OpenItem,
    QRow,
    QuarantineKey,
    Release,
)

INGEST_LOCK_KEY = 727_274_001  # pg advisory lock: one ingest transaction at a time
# rows_read = rows_loaded + rows_unchanged + rows_corrected + rows_quarantined + rows_skipped
COUNT_FIELDS = ("rows_read", "rows_loaded", "rows_unchanged", "rows_corrected", "rows_quarantined", "rows_skipped")
# Outside the identity: quarantined rows from earlier runs that this run loaded (METRICS.md 8.3.5). Needs db/002.
EXTRA_COUNT_FIELDS = ("rows_released",)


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
    allowed = {"window_start", "window_end", "raw_sha256", "notes", *COUNT_FIELDS, *EXTRA_COUNT_FIELDS}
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
    notes: str | None = None,
) -> None:
    """Close the run. Count columns not given are set to 0; notes is only written when given."""
    counts = counts or {}
    fields = (*COUNT_FIELDS, *EXTRA_COUNT_FIELDS)
    values = [int(counts.get(f, 0)) for f in fields]
    sets = ", ".join(f"{f} = %s" for f in fields)
    note_set, note_val = (", notes = %s", (notes[:4000],)) if notes else ("", ())
    conn.execute(
        f"""UPDATE raw.ingest_runs
               SET status = %s, finished_at = now(), error = %s, {sets}{note_set}
             WHERE run_id = %s""",
        (status, error[:4000] if error else None, *values, *note_val, run_id),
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


def business_day_counts(conn: psycopg.Connection, first: date, last: date) -> dict[date, int]:
    """METRICS.md 8.4 c(d) from stored data: distinct scheme codes outside the overnight, liquid and money-market
    class with a NAV dated d, for first <= d <= last."""
    rows = conn.execute(
        """SELECT n.nav_date, count(DISTINCT n.scheme_code)
             FROM ts.nav n JOIN ref.scheme s USING (scheme_code)
            WHERE n.nav_date BETWEEN %s AND %s AND s.category_class <> %s
            GROUP BY n.nav_date""",
        (first, last, HOLD_EXCLUDED_CLASS),
    ).fetchall()
    return {r[0]: int(r[1]) for r in rows}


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


def stage_keys(conn: psycopg.Connection, keys: Iterable[Key]) -> None:
    """Put the file's (scheme_code, nav_date) keys in temp table _keys for the lookups below."""
    conn.execute(
        """CREATE TEMP TABLE _keys (scheme_code integer, nav_date date, PRIMARY KEY (scheme_code, nav_date))
           ON COMMIT DROP"""
    )
    with conn.cursor() as cur:
        with cur.copy("COPY _keys (scheme_code, nav_date) FROM STDIN") as copy:
            for k in set(keys):
                copy.write_row(k)
    conn.execute("ANALYZE _keys")


def nav_context(
    conn: psycopg.Connection,
) -> tuple[dict[Key, Decimal], dict[Key, tuple[date, Decimal]], dict[Key, tuple[date, Decimal]]]:
    """For each staged key: the NAV stored on that date, the latest stored NAV strictly before it (S) and the earliest
    stored NAV strictly after it (N)."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT k.scheme_code, k.nav_date, e.nav, p.nav_date, p.nav, f.nav_date, f.nav
                 FROM _keys k
                 LEFT JOIN ts.nav e ON e.scheme_code = k.scheme_code AND e.nav_date = k.nav_date
                 LEFT JOIN LATERAL (
                       SELECT n.nav_date, n.nav FROM ts.nav n
                        WHERE n.scheme_code = k.scheme_code AND n.nav_date < k.nav_date
                        ORDER BY n.nav_date DESC LIMIT 1) p ON true
                 LEFT JOIN LATERAL (
                       SELECT n.nav_date, n.nav FROM ts.nav n
                        WHERE n.scheme_code = k.scheme_code AND n.nav_date > k.nav_date
                        ORDER BY n.nav_date LIMIT 1) f ON true"""
        )
        existing: dict[Key, Decimal] = {}
        previous: dict[Key, tuple[date, Decimal]] = {}
        following: dict[Key, tuple[date, Decimal]] = {}
        for code, d, e_nav, p_date, p_nav, f_date, f_nav in cur:
            if e_nav is not None:
                existing[(code, d)] = e_nav
            if p_date is not None:
                previous[(code, d)] = (p_date, p_nav)
            if f_date is not None:
                following[(code, d)] = (f_date, f_nav)
    return existing, previous, following


def open_items(conn: psycopg.Connection, codes: Iterable[int]) -> dict[tuple[int, str], OpenItem]:
    """Open quarantine items of these schemes, with the latest-dated unloaded row of each day-change item (Q)."""
    rows = conn.execute(
        """SELECT i.item_id, i.scheme_code, i.reason, i.review_mark, l.id, l.nav_date, l.nav_text
             FROM raw.quarantine_item i
             LEFT JOIN LATERAL (
                   SELECT q.id, q.nav_date, q.nav_text FROM raw.quarantine q
                    WHERE q.item_id = i.item_id AND q.nav_date IS NOT NULL AND q.loaded_run_id IS NULL
                    ORDER BY q.nav_date DESC, q.id DESC LIMIT 1) l ON i.reason = %s
            WHERE i.resolution IS NULL AND i.scheme_code = ANY(%s)""",
        (R_DAY_CHANGE, sorted(set(codes))),
    ).fetchall()
    out: dict[tuple[int, str], OpenItem] = {}
    for item_id, code, reason, mark, qid, q_date, q_text in rows:
        q_nav = parse_nav(q_text) if q_text is not None else None
        latest = QRow(q_date, q_nav, quarantine_id=qid) if qid is not None and q_nav and q_nav > 0 else None
        out[(code, reason)] = OpenItem(item_id, code, reason, mark, latest)
    return out


def recorded_keys(conn: psycopg.Connection, unkeyed_lines: Iterable[str]) -> set[QuarantineKey]:
    """Quarantine rows already recorded for the staged keys, and for these raw lines of rows without a
    (scheme_code, nav_date) key. Key shape: validate.quarantine_key."""
    rows = conn.execute(
        """SELECT q.reason, q.scheme_code, q.nav_date, q.nav_text, q.raw_line
             FROM raw.quarantine q JOIN _keys k USING (scheme_code, nav_date)
           UNION ALL
           SELECT q.reason, q.scheme_code, q.nav_date, q.nav_text, q.raw_line
             FROM raw.quarantine q
            WHERE (q.scheme_code IS NULL OR q.nav_date IS NULL)
              AND md5(q.raw_line) IN (SELECT md5(x) FROM unnest(%s::text[]) AS x)""",
        (sorted(set(unkeyed_lines)),),
    ).fetchall()
    return {(reason, code, d, text, line if code is None else None) for reason, code, d, text, line in rows}


def apply_navs(
    conn: psycopg.Connection,
    decisions: Sequence[Decision],
    releases: Sequence[Release],
    run_id: int,
    source: str,
) -> tuple[int, int]:
    """Upsert accepted rows and released quarantine rows. A stored NAV is replaced only when the value differs, and
    every replacement writes a raw.nav_audit row (old and new value). Returns (inserted, corrected) as counted by the
    database."""
    accepted = [
        (d.row.scheme_code, d.row.nav_date, d.row.nav) for d in decisions if d.outcome in (INSERT, CORRECT) and d.row
    ]
    accepted += [(r.scheme_code, r.nav_date, r.nav) for r in releases]
    if not accepted:
        return 0, 0
    conn.execute("CREATE TEMP TABLE _nav (scheme_code integer, nav_date date, nav numeric(20,8)) ON COMMIT DROP")
    with conn.cursor() as cur:
        with cur.copy("COPY _nav (scheme_code, nav_date, nav) FROM STDIN") as copy:
            for row in accepted:
                copy.write_row(row)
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


def write_skipped(conn: psycopg.Connection, decisions: Sequence[Decision], run_id: int) -> int:
    """Record skipped (non-numeric) rows, already resolved. A row already recorded (any run) is not inserted again.
    Returns the number of new rows."""
    held = [d for d in decisions if d.outcome == SKIPPED and d.record]
    if not held:
        return 0
    conn.execute(
        """CREATE TEMP TABLE _q (scheme_code integer, nav_date date, nav_text text, reason text, detail text,
                                 raw_line text) ON COMMIT DROP"""
    )
    with conn.cursor() as cur:
        with cur.copy("COPY _q FROM STDIN") as copy:
            for d in held:
                r = d.row
                assert r is not None
                copy.write_row((r.scheme_code, r.nav_date, r.nav_text, d.reason, d.detail, d.raw_line))
        cur.execute(
            """INSERT INTO raw.quarantine
                      (run_id, scheme_code, nav_date, nav_text, reason, detail, raw_line, resolution, resolved_at)
               SELECT DISTINCT ON (reason, scheme_code, nav_date, nav_text, CASE WHEN scheme_code IS NULL
                                   THEN md5(raw_line) END)
                      %s, scheme_code, nav_date, nav_text, reason, detail, raw_line, %s, now()
                 FROM _q
               ON CONFLICT DO NOTHING""",
            (run_id, SKIPPED_RESOLUTION),
        )
        return cur.rowcount


def apply_item_events(
    conn: psycopg.Connection, decisions: Sequence[Decision], events: Sequence[ItemEvent], run_id: int
) -> dict[str, int]:
    """Apply quarantine item events in order (METRICS.md 8.3.5 and 8.3.6): open items, record rows in them, mark,
    resolve (the item and its open rows), and mark released rows as loaded. Any disagreement with the database raises,
    which rolls the whole load back. Returns counts for the log."""
    item_ids: dict[int, int] = {}  # new item ref (< 0) -> item_id
    row_ids: dict[int, int] = {}  # decision index -> raw.quarantine id
    stats = {"rows_recorded": 0, "items_opened": 0, "items_marked": 0, "items_resolved": 0, "rows_released": 0}

    def item(ref: int) -> int:
        return ref if ref > 0 else item_ids[ref]

    with conn.cursor() as cur:
        for e in events:
            if e.kind == EV_OPEN:
                cur.execute(
                    """INSERT INTO raw.quarantine_item (scheme_code, reason, opened_run_id)
                       VALUES (%s, %s, %s) RETURNING item_id""",
                    (e.scheme_code, e.reason, run_id),
                )
                item_ids[e.item] = cur.fetchone()[0]  # type: ignore[index]
                stats["items_opened"] += 1
            elif e.kind == EV_ROW:
                assert e.decision is not None
                d = decisions[e.decision]
                r = d.row
                cur.execute(
                    """INSERT INTO raw.quarantine
                              (run_id, scheme_code, nav_date, nav_text, reason, detail, raw_line, item_id)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT DO NOTHING RETURNING id""",
                    (
                        run_id,
                        r.scheme_code if r else None,
                        r.nav_date if r else None,
                        r.nav_text if r else None,
                        d.reason,
                        d.detail,
                        d.raw_line,
                        item(e.item),
                    ),
                )
                got = cur.fetchone()
                if got is None:
                    raise RuntimeError(f"quarantine row for line {d.raw_line!r} ({d.reason}) was already recorded")
                row_ids[e.decision] = got[0]
                stats["rows_recorded"] += 1
            elif e.kind == EV_MARK:
                cur.execute(
                    """UPDATE raw.quarantine_item SET review_mark = %s, detail = %s, updated_at = now()
                        WHERE item_id = %s AND resolution IS NULL""",
                    (e.value, e.detail, item(e.item)),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(f"could not mark quarantine item {item(e.item)}: not open")
                stats["items_marked"] += 1
            elif e.kind == EV_RESOLVE:
                iid = item(e.item)
                cur.execute(
                    """UPDATE raw.quarantine_item
                          SET resolution = %s, resolved_at = now(), resolved_run_id = %s, detail = %s,
                              updated_at = now()
                        WHERE item_id = %s AND resolution IS NULL""",
                    (e.value, run_id, e.detail, iid),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(f"could not resolve quarantine item {iid}: not open")
                cur.execute(
                    """UPDATE raw.quarantine SET resolution = %s, resolved_at = now()
                        WHERE item_id = %s AND resolution IS NULL""",
                    (e.value, iid),
                )
                stats["items_resolved"] += 1
            elif e.kind == EV_RELEASE:
                qid = e.quarantine_id if e.quarantine_id is not None else row_ids[e.decision]  # type: ignore[index]
                cur.execute(
                    "UPDATE raw.quarantine SET loaded_run_id = %s WHERE id = %s AND loaded_run_id IS NULL",
                    (run_id, qid),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(f"could not release quarantine row {qid}: missing or already loaded")
                stats["rows_released"] += 1
            else:  # pragma: no cover - validate only emits the kinds above
                raise ValueError(f"unknown item event {e.kind!r}")
    return stats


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
