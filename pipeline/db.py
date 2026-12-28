"""psycopg 3 helpers for the pipeline.

Connections are opened in autocommit mode: run-row writes (start/finish) commit on their own, so a failed run is
always recorded. All data changes for one run happen inside one explicit ``conn.transaction()`` block.
"""

from __future__ import annotations

import gzip
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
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
    N_MAX_DAYS,
    R_DAY_CHANGE,
    R_DUPLICATE,
    R_FUTURE,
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
PERFORMANCE_LOCK_KEY = 727_274_002  # pg advisory lock: one AMFI performance load at a time (pipeline.amfi_performance)
METRICS_LOCK_KEY = 727_274_003  # pg advisory lock: one metric-row load at a time (pipeline.store_metrics)
EXPORT_LOCK_KEY = 727_274_004  # pg advisory lock: one site export at a time (pipeline.export_site)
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


def stale_running_runs(conn: psycopg.Connection, job: str, hours: int) -> list[tuple[int, date | None, date | None]]:
    """Runs of this job still 'running' with no finished_at, started more than `hours` ago (orphans left by a
    cancelled job). They never cover a window: covered_windows reads only status 'success'."""
    rows = conn.execute(
        """SELECT run_id, window_start, window_end FROM raw.ingest_runs
            WHERE job = %s AND status = 'running' AND finished_at IS NULL
              AND started_at < now() - make_interval(hours => %s)
            ORDER BY run_id""",
        (job, hours),
    ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


# ---------------------------------------------------------------------------------------------------------------
# Inside the data transaction
# ---------------------------------------------------------------------------------------------------------------


def lock_ingest(conn: psycopg.Connection) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (INGEST_LOCK_KEY,))


def lock_performance(conn: psycopg.Connection) -> None:
    """Serialise AMFI performance loads. A separate key from lock_ingest: the two jobs share no data tables, so a
    performance load never waits for (or holds up) a NAV ingest."""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (PERFORMANCE_LOCK_KEY,))


def lock_metrics(conn: psycopg.Connection) -> None:
    """Serialise metric-row loads into calc.metric (db/005). Separate from the NAV ingest lock: the store reads
    ts.nav only for last NAV dates and must not hold up (or wait for) an ingest."""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (METRICS_LOCK_KEY,))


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
    stored NAV strictly after it if it is at most N_MAX_DAYS (7) calendar days after it (N, METRICS.md 1.2.0 8.3.3)."""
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
                          AND n.nav_date <= k.nav_date + %s::integer
                        ORDER BY n.nav_date LIMIT 1) f ON true""",
            (N_MAX_DAYS,),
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


def stored_and_held(
    conn: psycopg.Connection, keys: Iterable[Key]
) -> tuple[dict[Key, Decimal], set[tuple[int, date, Decimal]]]:
    """For these (scheme_code, nav_date) keys: the NAVs in ts.nav, and every (code, date, NAV) ever quarantined, open
    or resolved. Left out are open rows whose reason was not the NAV itself and can pass: a date that was still in the
    future, and two values for one date in one file. In its own transaction; for use outside the data transaction."""
    with conn.transaction():
        stage_keys(conn, keys)
        stored = conn.execute(
            "SELECT n.scheme_code, n.nav_date, n.nav FROM ts.nav n JOIN _keys USING (scheme_code, nav_date)"
        )
        existing = {(code, d): nav for code, d, nav in stored}
        held = set()
        for code, d, text in conn.execute(
            """SELECT q.scheme_code, q.nav_date, q.nav_text
                 FROM raw.quarantine q JOIN _keys USING (scheme_code, nav_date)
                WHERE q.resolution IS NOT NULL OR q.reason <> ALL(%s)""",
            ([R_FUTURE, R_DUPLICATE],),
        ):
            nav = parse_nav(text or "")
            if nav is not None:
                held.add((code, d, nav))
    return existing, held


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
    temp_table: str = "_nav",
) -> tuple[int, int]:
    """Upsert accepted rows and released quarantine rows. A stored NAV is replaced only when the value differs, and
    every replacement writes a raw.nav_audit row (old and new value). Returns (inserted, corrected) as counted by the
    database. temp_table names the staging table (dropped at commit); a caller that writes rows of two sources in one
    transaction passes a different name for each call."""
    if not temp_table.isidentifier():
        raise ValueError(f"bad temp table name {temp_table!r}")
    accepted = [
        (d.row.scheme_code, d.row.nav_date, d.row.nav) for d in decisions if d.outcome in (INSERT, CORRECT) and d.row
    ]
    accepted += [(r.scheme_code, r.nav_date, r.nav) for r in releases]
    if not accepted:
        return 0, 0
    conn.execute(
        f"CREATE TEMP TABLE {temp_table} (scheme_code integer, nav_date date, nav numeric(20,8)) ON COMMIT DROP"
    )
    with conn.cursor() as cur:
        with cur.copy(f"COPY {temp_table} (scheme_code, nav_date, nav) FROM STDIN") as copy:
            for row in accepted:
                copy.write_row(row)
        cur.execute(
            f"""WITH old AS (
                   SELECT n.scheme_code, n.nav_date, n.nav
                     FROM ts.nav n JOIN {temp_table} s USING (scheme_code, nav_date)
                    WHERE n.nav IS DISTINCT FROM s.nav),
               up AS (
                   INSERT INTO ts.nav (scheme_code, nav_date, nav, source, run_id)
                   SELECT scheme_code, nav_date, nav, %(source)s, %(run_id)s FROM {temp_table}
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


@dataclass
class _ItemPlan:
    """The state an item ends the run in, worked out by replaying the events in order."""

    mark: str | None = None  # last mark set in this run
    detail: str | None = None  # detail of the last mark or resolve in this run
    resolution: str | None = None
    first_kind: str = ""  # first mark or resolve event: names the error if the item turns out not to be open
    resolve_at: int | None = None  # event index of the resolve


@dataclass
class _EventPlan:
    item_ids: dict[int, int]  # new item ref (< 0) -> item_id
    row_ids: dict[int, int]  # decision index -> raw.quarantine id
    new_items: dict[int, tuple[ItemEvent, int]]  # item_id -> (open event, event index), in event order
    changed: dict[int, _ItemPlan]  # item_id -> final state, for items marked or resolved in this run
    row_resolution: dict[int, str | None]  # decision index -> resolution, for rows recorded before their item's resolve
    released: list[int]  # raw.quarantine ids, in event order


def _decision_of(e: ItemEvent) -> int:
    if e.decision is None:
        raise RuntimeError(f"{e.kind} event for item {e.item} has no decision")
    return e.decision


def _plan_item_events(events: Sequence[ItemEvent], item_ids: dict[int, int], row_ids: dict[int, int]) -> _EventPlan:
    """Replay the events in order without touching the database. Raises where the one-by-one application raised
    without needing the database (an item resolved twice, marked after its resolve, a row released twice, or a ref or
    row used before it exists), and where it would have hit the open-item unique index between items of this run."""
    plan = _EventPlan(item_ids, row_ids, {}, {}, {}, [])
    opened: set[int] = set()
    recorded: set[int] = set()
    unresolved_rows: dict[int, list[int]] = {}  # item_id -> decisions recorded and not yet resolved
    open_new: dict[tuple[int, str], int] = {}  # (scheme_code, reason) -> new item of this run that is still open
    seen_release: set[int] = set()

    def item(ref: int) -> int:
        if ref > 0:
            return ref
        if ref not in opened:
            raise RuntimeError(f"quarantine item ref {ref} used before it was opened")
        return item_ids[ref]

    for idx, e in enumerate(events):
        if e.kind == EV_OPEN:
            opened.add(e.item)
            iid = item_ids[e.item]
            plan.new_items[iid] = (e, idx)
            if e.scheme_code is not None and e.reason is not None:
                key = (e.scheme_code, e.reason)
                if key in open_new:
                    raise RuntimeError(f"quarantine item for {key} opened while item {open_new[key]} is still open")
                open_new[key] = iid
        elif e.kind == EV_ROW:
            d = _decision_of(e)
            recorded.add(d)
            unresolved_rows.setdefault(item(e.item), []).append(d)
        elif e.kind == EV_MARK:
            iid = item(e.item)
            st = plan.changed.setdefault(iid, _ItemPlan(first_kind=EV_MARK))
            if st.resolve_at is not None:
                raise RuntimeError(f"could not mark quarantine item {iid}: not open")
            st.mark, st.detail = e.value, e.detail
        elif e.kind == EV_RESOLVE:
            iid = item(e.item)
            st = plan.changed.setdefault(iid, _ItemPlan(first_kind=EV_RESOLVE))
            if st.resolve_at is not None:
                raise RuntimeError(f"could not resolve quarantine item {iid}: not open")
            st.resolution, st.detail, st.resolve_at = e.value, e.detail, idx
            for d in unresolved_rows.pop(iid, []):
                plan.row_resolution[d] = e.value
            if iid in plan.new_items:
                o = plan.new_items[iid][0]
                if o.scheme_code is not None and o.reason is not None:
                    open_new.pop((o.scheme_code, o.reason), None)
        elif e.kind == EV_RELEASE:
            if e.quarantine_id is not None:
                qid = e.quarantine_id
            else:
                d = _decision_of(e)
                if d not in recorded:
                    raise RuntimeError(f"quarantine row of decision {d} released before it was recorded")
                qid = row_ids[d]
            if qid in seen_release:
                raise RuntimeError(f"could not release quarantine row {qid}: missing or already loaded")
            seen_release.add(qid)
            plan.released.append(qid)
        else:  # pragma: no cover - validate only emits the kinds above
            raise ValueError(f"unknown item event {e.kind!r}")
    return plan


def _allocate_ids(
    cur: psycopg.Cursor, opens: Sequence[ItemEvent], rows: Sequence[ItemEvent]
) -> tuple[dict[int, int], dict[int, int]]:
    """Take ids for new items and new rows from their sequences in one query. Ids are handed out in event order, as
    one INSERT per event would have taken them."""
    if not opens and not rows:
        return {}, {}
    cur.execute(
        """SELECT ARRAY(SELECT nextval(pg_get_serial_sequence('raw.quarantine_item', 'item_id'))
                          FROM generate_series(1, %s)),
                  ARRAY(SELECT nextval(pg_get_serial_sequence('raw.quarantine', 'id'))
                          FROM generate_series(1, %s))""",
        (len(opens), len(rows)),
    )
    got = cur.fetchone()
    assert got is not None
    item_ids = {e.item: iid for e, iid in zip(opens, sorted(got[0]), strict=True)}
    row_ids = {_decision_of(e): qid for e, qid in zip(rows, sorted(got[1]), strict=True)}
    if len(item_ids) != len(opens):
        raise RuntimeError("a new quarantine item ref was opened twice in one run")
    if len(row_ids) != len(rows):
        raise RuntimeError("a quarantined decision was recorded twice in one run")
    return item_ids, row_ids


def apply_item_events(
    conn: psycopg.Connection, decisions: Sequence[Decision], events: Sequence[ItemEvent], run_id: int
) -> dict[str, int]:
    """Apply quarantine item events (METRICS.md 8.3.5 and 8.3.6): open items, record rows in them, mark, resolve (the
    item and its open rows), and mark released rows as loaded. Any disagreement with the database raises, which rolls
    the whole load back. Returns counts for the log.

    The events are applied set-based in at most five statements, so the number of round trips does not grow with the
    number of quarantined rows (the backfill runs far from the database). The result is the same as applying the
    events one by one in order. To get there, the events are first replayed in Python (no database) to work out the
    state every item and row ends in, and then written:

    1. ids for new items and rows are taken from their sequences, in event order, so they match the one-by-one ids;
    2. items that already existed are marked and/or resolved (their final mark, detail and resolution), together with
       their rows from earlier runs that were still open. This runs before new items are inserted: in one run an
       existing day-change item can be resolved and then a new item opened for the same scheme, and the open-item
       unique index allows that only in this order;
    3. new items are inserted already in their final state (marked, resolved, or open);
    4. rows are inserted with the resolution of their item if the item was resolved after the row was recorded (a row
       recorded after its item's resolve stays open, as it did one by one; validate does not produce that order);
    5. released rows are marked loaded.

    now() is fixed for the transaction, so timestamps are the same as one by one. Where the one-by-one application
    raised, this raises too, with the same message, except for event orders validate never produces and that one by
    one would have failed on differently (a ref used before it was opened, a second open item for the same key while
    the first is still open, which the unique index rejected); those raise a plain RuntimeError.
    """
    stats = {"rows_recorded": 0, "items_opened": 0, "items_marked": 0, "items_resolved": 0, "rows_released": 0}
    if not events:
        return stats
    opens = [e for e in events if e.kind == EV_OPEN]
    rows = [e for e in events if e.kind == EV_ROW]

    with conn.cursor() as cur:
        plan = _plan_item_events(events, *_allocate_ids(cur, opens, rows))

        # 2. Items that already existed: final mark, detail and resolution; then their still-open earlier rows.
        existing = [iid for iid in plan.changed if iid not in plan.new_items]
        if existing:
            sts = [plan.changed[i] for i in existing]
            cur.execute(
                """WITH t AS (
                       SELECT * FROM unnest(%s::bigint[], %s::text[], %s::text[], %s::text[])
                                  AS t(item_id, mark, detail, resolution)),
                   i AS (
                       UPDATE raw.quarantine_item i
                          SET review_mark = COALESCE(t.mark, i.review_mark), detail = t.detail,
                              resolution = t.resolution,
                              resolved_at = CASE WHEN t.resolution IS NULL THEN i.resolved_at ELSE now() END,
                              resolved_run_id = CASE WHEN t.resolution IS NULL THEN i.resolved_run_id
                                                     ELSE %s::bigint END,
                              updated_at = now()
                         FROM t
                        WHERE i.item_id = t.item_id AND i.resolution IS NULL
                       RETURNING i.item_id, i.scheme_code, i.reason, i.resolution),
                   q AS (
                       UPDATE raw.quarantine q SET resolution = i.resolution, resolved_at = now()
                         FROM i
                        WHERE i.resolution IS NOT NULL AND q.item_id = i.item_id AND q.resolution IS NULL
                       RETURNING 1)
                   SELECT item_id, scheme_code, reason FROM i""",
                (existing, [s.mark for s in sts], [s.detail for s in sts], [s.resolution for s in sts], run_id),
            )
            keys = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
            for iid, st in zip(existing, sts, strict=True):
                if iid not in keys:
                    verb = "resolve" if st.first_kind == EV_RESOLVE else "mark"
                    raise RuntimeError(f"could not {verb} quarantine item {iid}: not open")
            # One by one, a new item opened before an existing item with the same key was resolved hit the unique index.
            for iid, st in zip(existing, sts, strict=True):
                for o, at in plan.new_items.values():
                    if st.resolve_at is not None and at < st.resolve_at and (o.scheme_code, o.reason) == keys[iid]:
                        raise RuntimeError(f"quarantine item for {keys[iid]} opened while item {iid} is still open")

        # 3. New items, in their final state.
        if plan.new_items:
            ids = list(plan.new_items)
            os_ = [plan.new_items[i][0] for i in ids]
            sts = [plan.changed.get(i, _ItemPlan()) for i in ids]
            cur.execute(
                """INSERT INTO raw.quarantine_item
                          (item_id, scheme_code, reason, opened_run_id, review_mark, detail, resolution, resolved_at,
                           resolved_run_id)
                   SELECT t.item_id, t.scheme_code, t.reason, %s, t.mark, t.detail, t.resolution,
                          CASE WHEN t.resolution IS NOT NULL THEN now() END,
                          CASE WHEN t.resolution IS NOT NULL THEN %s::bigint END
                     FROM unnest(%s::bigint[], %s::integer[], %s::text[], %s::text[], %s::text[], %s::text[])
                          AS t(item_id, scheme_code, reason, mark, detail, resolution)
                    ORDER BY t.item_id""",
                (
                    run_id,
                    run_id,
                    ids,
                    [o.scheme_code for o in os_],
                    [o.reason for o in os_],
                    [s.mark for s in sts],
                    [s.detail for s in sts],
                    [s.resolution for s in sts],
                ),
            )
            if cur.rowcount != len(ids):
                raise RuntimeError(f"opened {cur.rowcount} quarantine items, expected {len(ids)}")

        # 4. Rows, in their items, resolved if their item was resolved after them.
        if rows:
            idx = [_decision_of(e) for e in rows]
            ds = [decisions[i] for i in idx]
            cur.execute(
                """INSERT INTO raw.quarantine
                          (id, run_id, scheme_code, nav_date, nav_text, reason, detail, raw_line, item_id, resolution,
                           resolved_at)
                   SELECT t.id, %s, t.scheme_code, t.nav_date, t.nav_text, t.reason, t.detail, t.raw_line, t.item_id,
                          t.resolution, CASE WHEN t.resolution IS NOT NULL THEN now() END
                     FROM unnest(%s::bigint[], %s::integer[], %s::date[], %s::text[], %s::text[], %s::text[],
                                 %s::text[], %s::bigint[], %s::text[])
                          AS t(id, scheme_code, nav_date, nav_text, reason, detail, raw_line, item_id, resolution)
                    ORDER BY t.id
                   ON CONFLICT DO NOTHING RETURNING id""",
                (
                    run_id,
                    [plan.row_ids[i] for i in idx],
                    [d.row.scheme_code if d.row else None for d in ds],
                    [d.row.nav_date if d.row else None for d in ds],
                    [d.row.nav_text if d.row else None for d in ds],
                    [d.reason for d in ds],
                    [d.detail for d in ds],
                    [d.raw_line for d in ds],
                    [e.item if e.item > 0 else plan.item_ids[e.item] for e in rows],
                    [plan.row_resolution.get(i) for i in idx],
                ),
            )
            written = {r[0] for r in cur.fetchall()}
            for i, d in zip(idx, ds, strict=True):
                if plan.row_ids[i] not in written:
                    raise RuntimeError(f"quarantine row for line {d.raw_line!r} ({d.reason}) was already recorded")

        # 5. Released rows.
        if plan.released:
            cur.execute(
                """UPDATE raw.quarantine SET loaded_run_id = %s
                    WHERE id = ANY(%s::bigint[]) AND loaded_run_id IS NULL
                RETURNING id""",
                (run_id, plan.released),
            )
            done = {r[0] for r in cur.fetchall()}
            for qid in plan.released:
                if qid not in done:
                    raise RuntimeError(f"could not release quarantine row {qid}: missing or already loaded")

    stats["rows_recorded"] = len(rows)
    stats["items_opened"] = len(opens)
    stats["items_marked"] = sum(1 for e in events if e.kind == EV_MARK)
    stats["items_resolved"] = sum(1 for e in events if e.kind == EV_RESOLVE)
    stats["rows_released"] = len(plan.released)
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
