-- 004_amfi_performance.sql: AMFI's published scheme returns, for the reconciliation in METRICS.md section 7.
-- Forward-only. The migration runner (scripts/migrate.py) wraps this file in one transaction: no BEGIN/COMMIT here.
-- Never edit this file once it has been applied anywhere; add db/005_... instead.
--
-- Why raw and not ref or ts: these are another publisher's figures kept verbatim (values exactly as published,
-- the source record as JSON, no foreign key to ref.scheme because AMFI may list codes we do not hold), and they are
-- replayable from the landed response in raw.files. ref holds our master data and ts holds the NAV series we
-- validated; neither describes "AMFI's numbers as received". Reconciliation reads this table and the engine output.


-- One row per scheme, plan and report date as published on AMFI's Fund Performance page.
-- plan: 'as_listed' when AMFI's record is not split by plan (the scheme code then names one plan and option, like a
-- NAV-file code); 'regular' or 'direct' when one record carries both plans' figures side by side and the loader
-- splits it into two rows under the record's scheme code.
-- Values are NUMERIC without scale, so "12.30" is kept as 12.30. Blank and placeholder values ("", "-", "NA",
-- "N.A.") are NULL. Returns are in percent, as AMFI shows them; AMFI labels 3, 5 and 10 years as CAGR.
CREATE TABLE IF NOT EXISTS raw.amfi_performance (
    report_date                   date        NOT NULL,
    scheme_code                   integer     NOT NULL CHECK (scheme_code > 0),
    plan                          text        NOT NULL
                                  CONSTRAINT amfi_performance_plan_chk CHECK (plan IN ('as_listed', 'regular', 'direct')),
    scheme_name                   text,
    category                      text,
    sub_category                  text,
    benchmark_name                text,
    nav_date                      date,
    nav                           numeric,
    return_1y                     numeric,
    return_3y                     numeric,
    return_5y                     numeric,
    return_10y                    numeric,
    return_since_launch           numeric,
    benchmark_return_1y           numeric,
    benchmark_return_3y           numeric,
    benchmark_return_5y           numeric,
    benchmark_return_10y          numeric,
    benchmark_return_since_launch numeric,
    raw_record                    jsonb       NOT NULL,  -- the source record exactly as received
    first_run_id                  bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),
    run_id                        bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),  -- last run that changed it
    ingested_at                   timestamptz NOT NULL DEFAULT now(),
    updated_at                    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (report_date, scheme_code, plan)
);
CREATE INDEX IF NOT EXISTS amfi_performance_scheme_idx ON raw.amfi_performance (scheme_code, report_date);

-- Every change to a stored row (AMFI republished different figures for the same report date). old_row is the whole
-- previous row as JSON. Never deleted.
CREATE TABLE IF NOT EXISTS raw.amfi_performance_audit (
    id          bigserial PRIMARY KEY,
    report_date date        NOT NULL,
    scheme_code integer     NOT NULL,
    plan        text        NOT NULL,
    old_row     jsonb       NOT NULL,
    run_id      bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),
    changed_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS amfi_performance_audit_key_idx
    ON raw.amfi_performance_audit (scheme_code, report_date, plan);

ALTER TABLE raw.amfi_performance       ENABLE ROW LEVEL SECURITY;
ALTER TABLE raw.amfi_performance_audit ENABLE ROW LEVEL SECURITY;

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

INSERT INTO raw.schema_migrations (version) VALUES ('004') ON CONFLICT (version) DO NOTHING;
