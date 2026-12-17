-- 003_recheck_resolution_codes.sql: resolution codes for the one-off re-check in METRICS.md 1.2.0 section 8.3.7.
-- Forward-only. The migration runner (scripts/migrate.py) wraps this file in one transaction: no BEGIN/COMMIT here.
-- Never edit this file once it has been applied anywhere; add db/004_... instead.
-- Creates no table. If a later migration creates one in raw, ref or ts, it must enable row level security on it
-- (see the check at the end of db/002 and below).


INSERT INTO ref.quarantine_resolution (code, automatic, description) VALUES
    ('recheck_passed',   true, 'held under rulebook 1.1.0 by a later NAV more than 7 days after the row; decided again '
                               'under 1.2.0, it passed and was loaded (METRICS.md 8.3.7). On an item: all its rows '
                               'loaded'),
    ('recheck_requeued', true, 'held under rulebook 1.1.0 by a later NAV more than 7 days after the row; decided again '
                               'under 1.2.0, it is a first NAV below 1.0000 and was recorded as first_nav_implausible '
                               'for review (METRICS.md 8.3.4, 8.3.7)')
ON CONFLICT (code) DO NOTHING;

-- Same check as db/002: every table in raw, ref and ts has row level security enabled.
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

INSERT INTO raw.schema_migrations (version) VALUES ('003') ON CONFLICT (version) DO NOTHING;
