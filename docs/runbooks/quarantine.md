# Runbook: quarantine

The ingest jobs check every NAV row against `METRICS.md` section 8 (rulebook 1.1.0). A row that fails is not
loaded into `ts.nav`. It is recorded in `raw.quarantine` with a reason. Rows are grouped into **items** in
`raw.quarantine_item`: one open item per (scheme code, reason), so one problem gives one thing to review. A row
without a usable scheme code gets its own item. The review queue, the workbench and GitHub issues count items,
not rows.

Rows and items are never deleted. They are closed by setting a resolution code from `ref.quarantine_resolution`.

Connect as the table owner. Row level security has no policies, so any other role sees no rows
(see `ingest.md`).

## What resolves itself, and what waits for a person

Automatic (the pipeline sets `resolution` and `resolved_run_id`):

| Code | What happened |
| --- | --- |
| `skipped_non_numeric` | NAV is not a number. Not loaded, counted in `rows_skipped`, never reviewed. |
| `confirmed_by_next_nav` | The next NAV agreed with the quarantined jump. The latest quarantined row and the next NAV were loaded (counted in `rows_released` and `rows_loaded`). |
| `rejected_reverted` | The next NAV went back to the stored level. The quarantined rows are never loaded. |

Waits for a person (the item stays open, `resolution IS NULL`):

- reasons `nav_not_positive`, `future_date`, `no_scheme_code`, `first_nav_implausible` (a scheme's first NAV below
  1.0000);
- storage guards: `bad_date`, `nav_exceeds_storage_precision`, `conflicting_duplicate_in_file`, `malformed_line`;
- `day_change_exceeds_limit` items with `review_mark = 'extreme_move'` (the jump is a halving or doubling or
  more, usually a unit error or a corporate action) or `review_mark = 'ambiguous'` (the next NAV fitted both
  levels).

An open `day_change_exceeds_limit` item with no `review_mark` is normal. It is waiting for the scheme's next NAV,
which settles it automatically. A scheme with an open `first_nav_implausible` item treats its next row as a first
NAV again.

## 1. See what is open

Open items needing a person, oldest first:

```sql
SELECT i.item_id, i.scheme_code, s.scheme_name, i.reason, i.review_mark, i.detail,
       i.opened_run_id, i.created_at, count(q.id) AS rows
FROM raw.quarantine_item i
LEFT JOIN raw.quarantine q ON q.item_id = i.item_id
LEFT JOIN ref.scheme s ON s.scheme_code = i.scheme_code
WHERE i.resolution IS NULL
  AND (i.reason <> 'day_change_exceeds_limit' OR i.review_mark IS NOT NULL)
GROUP BY i.item_id, s.scheme_name
ORDER BY i.created_at;
```

The rows behind one item:

```sql
SELECT id, run_id, scheme_code, nav_date, nav_text, reason, detail, raw_line, loaded_run_id
FROM raw.quarantine
WHERE item_id = <item_id>
ORDER BY nav_date, id;
```

What a run did (new rows by reason, and items it resolved):

```sql
SELECT reason, count(*) AS rows, count(DISTINCT item_id) AS items
FROM raw.quarantine
WHERE run_id = <run_id>
GROUP BY reason
ORDER BY rows DESC;

SELECT resolution, count(*) AS items
FROM raw.quarantine_item
WHERE resolved_run_id = <run_id>
GROUP BY resolution;
```

## 2. Many rows quarantined at once

Compare `rows_quarantined` and the new open items with recent runs (queries above and in `ingest.md`).

- **Many `day_change_exceeds_limit` items, no review mark, same category on the same date**: probably a real
  market move bigger than the category limit (for example a debt repricing). Most settle themselves with the next
  NAV (`confirmed_by_next_nav`). Wait one night, then check again.
- **Many `extreme_move` items**: likely a unit or decimal error in AMFI's file, or a batch of corporate actions.
  Open an issue for **fund-expert** with the item list.
- **Many storage-guard or `no_scheme_code` items**: possibly a file format change. See `format-change.md`.
- **Same rows quarantined again every night**: expected. AMFI repeats stale rows. A repeated row is not recorded
  twice, and it never opens a second item. If new items do appear for the same problem each night, open an
  issue for **data-agent**.

## 3. Resolving an item that waits for a person

Ops does not decide these. Deciding whether a value is an AMFI correction, a scheme event or a real error is a
fund-expert judgement, and loading or rejecting rows changes production data, which needs the owner.

Open an issue for **fund-expert** with the item id, scheme, reason, review mark and the rows from the query above.
The person-only codes are `amfi_correction`, `scheme_event` and `real_error` (`ref.quarantine_resolution`, where
`automatic = false`). There is no resolution tool yet. If one is needed, open an issue for **data-agent**.
Do not set `resolution` by hand from an ops session.

## Never

- Delete quarantine rows or items, even resolved ones.
- Insert quarantined values into `ts.nav` by hand.
- Change a category limit or the rules to clear the queue. They live in `METRICS.md`, owned by the fund expert.
