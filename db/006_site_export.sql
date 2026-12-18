-- 006_site_export.sql: the one table the public site reads (finished per-fund results, nothing else).
-- Forward-only. The migration runner (scripts/migrate.py) wraps this file in one transaction: no BEGIN/COMMIT here.
-- Never edit this file once it has been applied anywhere; add db/007_... instead.
--
-- Owner decision 2026-12-18: the site is static pages on GitHub Pages; it reads its data from ONE table that anonymous
-- users can read and nobody but the pipeline can write. This file creates that table and nothing else readable.
--
-- Written only by pipeline.export_site (raw.ingest_runs job 'export'), which connects with the owner's DATABASE_URL
-- (a role that bypasses row level security). Readers connect as the roles anon or authenticated (Supabase's API roles).
--
-- Keys (one row each):
--   status         last runs of each job, totals, quarantine counts by reason, up to 5 held-row examples
--   index          active Direct and Regular Growth schemes with their headline numbers (page 1)
--   index:<n>      pages 2 and up of the index, only when it does not fit in one page of 2 MB
--   fund:<code>    one page of results per such scheme
-- Payloads hold numbers as strings at full precision; rounding is done on the site. They hold no raw NAV file, no
-- error text, no raw quarantined line (a few held rows appear as scheme, date, reason and a fixed sentence) and nothing from raw, ref or ts that the site does not show.


CREATE SCHEMA IF NOT EXISTS calc;

-- Supabase has the roles anon and authenticated already. A plain PostgreSQL database (local development, CI) does
-- not: create them there, without login and without any privilege, so this file runs the same everywhere.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        CREATE ROLE anon NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        CREATE ROLE authenticated NOLOGIN;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS calc.site_export (
    key        text        PRIMARY KEY,
    payload    jsonb       NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),   -- when the payload last changed (an unchanged payload is not rewritten)
    run_id     bigint      REFERENCES raw.ingest_runs (run_id),  -- the 'export' run that last wrote the payload
    CONSTRAINT site_export_key_chk CHECK (key IN ('status', 'index') OR key ~ '^(fund:[1-9][0-9]*|index:([2-9]|[1-9][0-9]+))$'),
    CONSTRAINT site_export_object_chk CHECK (jsonb_typeof(payload) = 'object'),
    -- A page is a few tens of kilobytes and the index is at most 2 MB; anything near this limit is a bug.
    CONSTRAINT site_export_size_chk CHECK (octet_length(payload::text) <= 4000000)
);

ALTER TABLE calc.site_export ENABLE ROW LEVEL SECURITY;

-- Exactly one policy: read. There is no policy for insert, update or delete, so with row level security on, those are
-- refused for anon and authenticated even if a grant were added by mistake later.
DROP POLICY IF EXISTS site_export_public_read ON calc.site_export;
CREATE POLICY site_export_public_read ON calc.site_export
    FOR SELECT TO anon, authenticated USING (true);

-- Privileges. Start from nothing for the public roles everywhere in the data schemas, then give back SELECT on this one
-- table (and the right to look inside the calc schema at all). Nothing else is granted: a person who adds a table to
-- raw, ref, ts or calc later gets no public access unless a migration says so.
REVOKE ALL ON ALL TABLES    IN SCHEMA raw, ref, ts, calc FROM anon, authenticated, PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA raw, ref, ts, calc FROM anon, authenticated, PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA raw, ref, ts, calc FROM anon, authenticated, PUBLIC;
REVOKE ALL ON SCHEMA raw, ref, ts FROM anon, authenticated, PUBLIC;
REVOKE ALL ON SCHEMA calc FROM anon, authenticated, PUBLIC;
GRANT USAGE ON SCHEMA calc TO anon, authenticated;
GRANT SELECT ON calc.site_export TO anon, authenticated;

-- Same check as db/002, db/004 and db/005: every table in raw, ref, ts and calc has row level security enabled.
DO $$
DECLARE
    missing text;
BEGIN
    SELECT string_agg(format('%I.%I', n.nspname, c.relname), ', ' ORDER BY n.nspname, c.relname)
      INTO missing
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname IN ('raw', 'ref', 'ts', 'calc') AND c.relkind IN ('r', 'p') AND NOT c.relrowsecurity;
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'row level security is not enabled on: %', missing;
    END IF;
END $$;

-- Public exposure check. The migration fails (and is rolled back) unless the public roles can do exactly this and
-- no more: SELECT on calc.site_export, behind exactly one policy that only allows reading.
DO $$
DECLARE
    role_name text;
    leaked    text;
    policies  integer;
BEGIN
    SELECT count(*) INTO policies FROM pg_policies WHERE schemaname = 'calc' AND tablename = 'site_export';
    IF policies <> 1 THEN
        RAISE EXCEPTION 'calc.site_export must have exactly one policy, found %', policies;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_policies
                WHERE schemaname = 'calc' AND tablename = 'site_export'
                  AND (cmd <> 'SELECT' OR NOT (roles @> ARRAY['anon', 'authenticated']::name[]))) THEN
        RAISE EXCEPTION 'the policy on calc.site_export must be SELECT only, for anon and authenticated';
    END IF;

    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        -- Any privilege at all on any table, view or sequence in the data schemas other than SELECT on site_export.
        SELECT string_agg(format('%I.%I', n.nspname, c.relname), ', ' ORDER BY n.nspname, c.relname)
          INTO leaked
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname IN ('raw', 'ref', 'ts', 'calc')
           AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
           AND NOT (n.nspname = 'calc' AND c.relname = 'site_export')
           AND (CASE WHEN c.relkind = 'S'
                     THEN has_sequence_privilege(role_name, c.oid, 'USAGE, SELECT, UPDATE')
                     ELSE has_table_privilege(role_name, c.oid,
                              'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') END);
        IF leaked IS NOT NULL THEN
            RAISE EXCEPTION 'role % can reach: %', role_name, leaked;
        END IF;
        IF NOT has_table_privilege(role_name, 'calc.site_export', 'SELECT') THEN
            RAISE EXCEPTION 'role % cannot read calc.site_export', role_name;
        END IF;
        IF has_table_privilege(role_name, 'calc.site_export', 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') THEN
            RAISE EXCEPTION 'role % can write to calc.site_export', role_name;
        END IF;
        IF has_any_column_privilege(role_name, 'calc.site_export', 'INSERT, UPDATE, REFERENCES') THEN
            RAISE EXCEPTION 'role % has a column privilege that writes calc.site_export', role_name;
        END IF;
        IF has_schema_privilege(role_name, 'raw', 'USAGE, CREATE') OR has_schema_privilege(role_name, 'ref', 'USAGE, CREATE')
           OR has_schema_privilege(role_name, 'ts', 'USAGE, CREATE') OR has_schema_privilege(role_name, 'calc', 'CREATE') THEN
            RAISE EXCEPTION 'role % can use raw, ref or ts or create objects in calc', role_name;
        END IF;
    END LOOP;
END $$;

INSERT INTO raw.schema_migrations (version) VALUES ('006') ON CONFLICT (version) DO NOTHING;
