-- 001_init.sql: data foundation (raw, ref, ts schemas).
-- Forward-only. Plain PostgreSQL 16 (needs 15+ for NULLS NOT DISTINCT); works on Supabase.
-- Idempotent where practical: re-running this file on a database that already has it changes nothing.
-- Never edit this file once it has been applied anywhere; add db/002_... instead.

BEGIN;

CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS ref;
CREATE SCHEMA IF NOT EXISTS ts;

-- Which migrations have been applied.
CREATE TABLE IF NOT EXISTS raw.schema_migrations (
    version    text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

-- One row per job run (daily ingest, or one history window). Written in its own transaction so a failed run is
-- still recorded. rows_read = rows_loaded + rows_unchanged + rows_corrected + rows_quarantined + rows_skipped.
CREATE TABLE IF NOT EXISTS raw.ingest_runs (
    run_id           bigserial PRIMARY KEY,
    job              text        NOT NULL,
    source_url       text,
    window_start     date,
    window_end       date,
    started_at       timestamptz NOT NULL DEFAULT now(),
    finished_at      timestamptz,
    status           text        NOT NULL DEFAULT 'running'
                     CONSTRAINT ingest_runs_status_chk CHECK (status IN ('running', 'success', 'failed', 'held')),
    rows_read        integer     NOT NULL DEFAULT 0 CHECK (rows_read >= 0),
    rows_loaded      integer     NOT NULL DEFAULT 0 CHECK (rows_loaded >= 0),       -- new (scheme_code, nav_date)
    rows_unchanged   integer     NOT NULL DEFAULT 0 CHECK (rows_unchanged >= 0),    -- already stored, same NAV
    rows_corrected   integer     NOT NULL DEFAULT 0 CHECK (rows_corrected >= 0),    -- stored NAV replaced (audited)
    rows_quarantined integer     NOT NULL DEFAULT 0 CHECK (rows_quarantined >= 0),  -- failed METRICS.md section 8
    rows_skipped     integer     NOT NULL DEFAULT 0 CHECK (rows_skipped >= 0),      -- NAV not a number
    raw_sha256       text,
    error            text,
    CONSTRAINT ingest_runs_window_chk CHECK (window_end IS NULL OR window_start IS NULL OR window_end >= window_start)
);
CREATE INDEX IF NOT EXISTS ingest_runs_job_window_idx ON raw.ingest_runs (job, status, window_start, window_end);

-- The landed source file. bytes_gz is kept for daily files only (history: checksum only), and only the first
-- time a given sha256 is seen, so re-running the same file does not store it twice.
CREATE TABLE IF NOT EXISTS raw.files (
    run_id     bigint PRIMARY KEY REFERENCES raw.ingest_runs (run_id),
    sha256     text        NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    byte_count bigint      NOT NULL CHECK (byte_count >= 0),
    bytes_gz   bytea,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS files_sha256_idx ON raw.files (sha256);

-- Rows held back from ts.nav, with the reason. Never deleted; resolved by setting resolution + resolved_at.
-- The same suspicious row seen again (the daily file repeats stale rows every night) is not inserted twice.
CREATE TABLE IF NOT EXISTS raw.quarantine (
    id          bigserial PRIMARY KEY,
    run_id      bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),
    scheme_code integer,
    nav_date    date,
    nav_text    text,
    reason      text        NOT NULL,
    detail      text,
    raw_line    text        NOT NULL,
    line_key    text GENERATED ALWAYS AS (CASE WHEN scheme_code IS NULL THEN md5(raw_line) END) STORED,
    created_at  timestamptz NOT NULL DEFAULT now(),
    resolution  text,
    resolved_at timestamptz,
    CONSTRAINT quarantine_resolution_chk CHECK ((resolution IS NULL) = (resolved_at IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS quarantine_dedupe_uq
    ON raw.quarantine (reason, scheme_code, nav_date, nav_text, line_key) NULLS NOT DISTINCT;
CREATE INDEX IF NOT EXISTS quarantine_open_idx ON raw.quarantine (created_at) WHERE resolution IS NULL;
CREATE INDEX IF NOT EXISTS quarantine_scheme_idx ON raw.quarantine (scheme_code, nav_date);

-- Every change to an already-stored NAV (AMFI corrections).
CREATE TABLE IF NOT EXISTS raw.nav_audit (
    id          bigserial PRIMARY KEY,
    scheme_code integer       NOT NULL,
    nav_date    date          NOT NULL,
    old_nav     numeric(20,8) NOT NULL,
    new_nav     numeric(20,8) NOT NULL,
    run_id      bigint        NOT NULL REFERENCES raw.ingest_runs (run_id),
    changed_at  timestamptz   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS nav_audit_scheme_idx ON raw.nav_audit (scheme_code, nav_date);

-- Scheme master: one row per AMFI scheme code. Attributes come from the newest file row seen for the code
-- (attrs_as_of = that row's NAV date), so an old history window never overwrites newer names.
CREATE TABLE IF NOT EXISTS ref.scheme (
    scheme_code     integer PRIMARY KEY CHECK (scheme_code > 0),
    scheme_name     text        NOT NULL,
    amc_name        text,
    section_heading text,
    scheme_type     text CHECK (scheme_type IN ('open', 'close', 'interval')),
    category_raw    text,
    category_class  text        NOT NULL DEFAULT 'other'
                    CHECK (category_class IN ('equity', 'hybrid', 'index', 'debt', 'liquid_mm_overnight', 'other')),
    plan            text CHECK (plan IN ('direct', 'regular')),
    option_raw      text,
    option_class    text CHECK (option_class IN ('growth', 'idcw', 'bonus', 'other')),
    isin_growth     text,
    isin_reinvest   text,
    first_nav_date  date,
    last_nav_date   date,
    attrs_as_of     date,
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- NAVs exactly as published (NUMERIC, never float).
CREATE TABLE IF NOT EXISTS ts.nav (
    scheme_code integer       NOT NULL REFERENCES ref.scheme (scheme_code),
    nav_date    date          NOT NULL,
    nav         numeric(20,8) NOT NULL CONSTRAINT nav_positive_chk CHECK (nav > 0),
    source      text          NOT NULL CONSTRAINT nav_source_chk CHECK (source IN ('daily', 'history')),
    run_id      bigint        NOT NULL REFERENCES raw.ingest_runs (run_id),
    ingested_at timestamptz   NOT NULL DEFAULT now(),
    PRIMARY KEY (scheme_code, nav_date)
);
CREATE INDEX IF NOT EXISTS nav_date_brin ON ts.nav USING brin (nav_date);

INSERT INTO raw.schema_migrations (version) VALUES ('001') ON CONFLICT (version) DO NOTHING;

COMMIT;
