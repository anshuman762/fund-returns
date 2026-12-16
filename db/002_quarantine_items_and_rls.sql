-- 002_quarantine_items_and_rls.sql: quarantine items (METRICS.md 1.1.0 section 8.3.6) and row level security.
-- Forward-only. The migration runner (scripts/migrate.py) wraps this file in one transaction: no BEGIN/COMMIT here.
-- Never edit this file once it has been applied anywhere; add db/003_... instead.


-- Resolution codes a quarantine row or item can be closed with. New codes need a new migration.
CREATE TABLE IF NOT EXISTS ref.quarantine_resolution (
    code        text PRIMARY KEY,
    automatic   boolean NOT NULL,  -- true: set by the pipeline under METRICS.md section 8; false: set at review
    description text    NOT NULL
);
INSERT INTO ref.quarantine_resolution (code, automatic, description) VALUES
    ('skipped_non_numeric',   true,  'NAV is not a number; not loaded, never reviewed (METRICS.md 8.1)'),
    ('confirmed_by_next_nav', true,  'the next NAV agreed with the quarantined value; the latest row and the next '
                                     'NAV were loaded, earlier rows of the item stay unloaded (METRICS.md 8.3.5)'),
    ('rejected_reverted',     true,  'the next NAV returned to the stored level; the item''s rows are never loaded '
                                     '(METRICS.md 8.3.5)'),
    ('amfi_correction',       false, 'AMFI republished a different NAV for the date; the corrected value was '
                                     're-ingested'),
    ('scheme_event',          false, 'explained by a scheme event (merger, split, new scheme, face-value change); '
                                     'handled at review'),
    ('real_error',            false, 'the published value is wrong; it is not loaded')
ON CONFLICT (code) DO NOTHING;

-- One thing to review per problem (METRICS.md 8.3.6). A row with a usable scheme code joins the open item for its
-- (scheme_code, reason); a row without one gets its own item. Never deleted; closed by setting resolution.
CREATE TABLE IF NOT EXISTS raw.quarantine_item (
    item_id         bigserial PRIMARY KEY,
    scheme_code     integer,
    reason          text        NOT NULL,
    -- Why a day-change item waits for a person (METRICS.md 8.3.5): 'extreme_move' (Q / S outside the open interval
    -- (0.5, 2)) or 'ambiguous' (the next NAV passed against both S and Q). NULL for other items.
    review_mark     text CONSTRAINT quarantine_item_mark_chk CHECK (review_mark IN ('extreme_move', 'ambiguous')),
    detail          text,
    opened_run_id   bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    resolution      text REFERENCES ref.quarantine_resolution (code),
    resolved_at     timestamptz,
    resolved_run_id bigint REFERENCES raw.ingest_runs (run_id),  -- NULL when resolved by a person
    CONSTRAINT quarantine_item_resolution_chk CHECK ((resolution IS NULL) = (resolved_at IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS quarantine_item_open_uq
    ON raw.quarantine_item (scheme_code, reason) WHERE resolution IS NULL AND scheme_code IS NOT NULL;
CREATE INDEX IF NOT EXISTS quarantine_item_open_idx ON raw.quarantine_item (created_at) WHERE resolution IS NULL;

ALTER TABLE raw.quarantine ADD COLUMN IF NOT EXISTS item_id bigint REFERENCES raw.quarantine_item (item_id);
-- Set when a quarantined row was later loaded into ts.nav by a confirming next NAV (METRICS.md 8.3.5).
ALTER TABLE raw.quarantine ADD COLUMN IF NOT EXISTS loaded_run_id bigint REFERENCES raw.ingest_runs (run_id);
CREATE INDEX IF NOT EXISTS quarantine_item_id_idx ON raw.quarantine (item_id);
-- Re-sighting check for rows that have no (scheme_code, nav_date) key.
CREATE INDEX IF NOT EXISTS quarantine_unkeyed_line_idx
    ON raw.quarantine (md5(raw_line)) WHERE scheme_code IS NULL OR nav_date IS NULL;

-- Rows still open from rulebook 1.0.0 become items: one per (scheme_code, reason), one per row without a code.
INSERT INTO raw.quarantine_item (scheme_code, reason, opened_run_id, created_at, detail)
SELECT scheme_code, reason, min(run_id), min(created_at), 'created by db/002 from rows quarantined under rulebook 1.0.0'
  FROM raw.quarantine
 WHERE resolution IS NULL AND item_id IS NULL AND scheme_code IS NOT NULL
 GROUP BY scheme_code, reason;
UPDATE raw.quarantine q
   SET item_id = i.item_id
  FROM raw.quarantine_item i
 WHERE q.resolution IS NULL AND q.item_id IS NULL
   AND i.resolution IS NULL AND i.scheme_code = q.scheme_code AND i.reason = q.reason;
DO $$
DECLARE
    r      record;
    new_id bigint;
BEGIN
    FOR r IN SELECT id, run_id, reason, created_at FROM raw.quarantine
              WHERE resolution IS NULL AND item_id IS NULL AND scheme_code IS NULL ORDER BY id
    LOOP
        INSERT INTO raw.quarantine_item (scheme_code, reason, opened_run_id, created_at, detail)
        VALUES (NULL, r.reason, r.run_id, r.created_at, 'created by db/002 from a row quarantined under rulebook 1.0.0')
        RETURNING item_id INTO new_id;
        UPDATE raw.quarantine SET item_id = new_id WHERE id = r.id;
    END LOOP;
END $$;

-- Every open row belongs to an item. Resolution codes on rows: checked for new and changed rows only (NOT VALID), so
-- rows resolved by hand before this migration are left as they are.
ALTER TABLE raw.quarantine
    ADD CONSTRAINT quarantine_open_has_item_chk CHECK (item_id IS NOT NULL OR resolution IS NOT NULL);
ALTER TABLE raw.quarantine
    ADD CONSTRAINT quarantine_resolution_fk FOREIGN KEY (resolution)
        REFERENCES ref.quarantine_resolution (code) NOT VALID;

-- Run accounting additions. rows_released is not part of the rows_read identity: it counts quarantined rows from
-- earlier runs that this run loaded (METRICS.md 8.3.5). notes holds what the run must record (hold rule baseline,
-- why the rule was not applied, thin dates after the file date: METRICS.md 8.4).
ALTER TABLE raw.ingest_runs
    ADD COLUMN IF NOT EXISTS rows_released integer NOT NULL DEFAULT 0 CHECK (rows_released >= 0);
ALTER TABLE raw.ingest_runs ADD COLUMN IF NOT EXISTS notes text;

-- Row level security on every table in raw, ref and ts, with no policies. Table owners (the pipeline and migration
-- connections) are not affected; any other role without BYPASSRLS sees no rows. Defence in depth: Supabase's anon and
-- authenticated roles already have no access to these schemas. Every later migration that creates a table in these
-- schemas must enable RLS on it too; the check at the end of this file fails if one is missed.
ALTER TABLE raw.schema_migrations     ENABLE ROW LEVEL SECURITY;
ALTER TABLE raw.ingest_runs           ENABLE ROW LEVEL SECURITY;
ALTER TABLE raw.files                 ENABLE ROW LEVEL SECURITY;
ALTER TABLE raw.quarantine            ENABLE ROW LEVEL SECURITY;
ALTER TABLE raw.quarantine_item       ENABLE ROW LEVEL SECURITY;
ALTER TABLE raw.nav_audit             ENABLE ROW LEVEL SECURITY;
ALTER TABLE ref.scheme                ENABLE ROW LEVEL SECURITY;
ALTER TABLE ref.quarantine_resolution ENABLE ROW LEVEL SECURITY;
ALTER TABLE ts.nav                    ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    missing text;
BEGIN
    SELECT string_agg(format('%I.%I', n.nspname, c.relname), ', ' ORDER BY n.nspname, c.relname)
      INTO missing
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname IN ('raw', 'ref', 'ts') AND c.relkind IN ('r', 'p') AND NOT c.relrowsecurity;
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'row level security is not enabled on: %', missing;
    END IF;
END $$;

INSERT INTO raw.schema_migrations (version) VALUES ('002') ON CONFLICT (version) DO NOTHING;
