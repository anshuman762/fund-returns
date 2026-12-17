"""The one-statement-per-event ``apply_item_events`` from commit 9fdb2a6 (pipeline/db.py), before PR #6 made it
set-based. Copied verbatim (body unchanged) so tests can check that the set-based version gives the same database
rows and the same refusals. Test helper only: never import this from pipeline/ or engine/.

Source: ``git show 9fdb2a6:pipeline/db.py``, function ``apply_item_events``.
"""

from __future__ import annotations

from collections.abc import Sequence

import psycopg

from pipeline.validate import EV_MARK, EV_OPEN, EV_RELEASE, EV_RESOLVE, EV_ROW, Decision, ItemEvent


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
