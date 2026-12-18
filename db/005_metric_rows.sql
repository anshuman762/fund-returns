-- 005_metric_rows.sql: the engine's metric rows (METRICS.md 1.3.0 sections 0.6, 0.7, 1, 2, 4 and 7).
-- Forward-only. The migration runner (scripts/migrate.py) wraps this file in one transaction: no BEGIN/COMMIT here.
-- Never edit this file once it has been applied anywhere; add db/006_... instead.
--
-- Why a new schema calc and not ts: docs/ARCHITECTURE.md names calc as the home of computed outputs. ts holds the
-- validated NAV series (inputs); these rows are derived from it by engine.compute and can be recomputed from it.
--
-- Storage (owner decision 2026-12-17, "latest + month-ends"): keeping every night's rows would grow by about 25 MB a
-- night. Instead:
--   calc.metric_latest   one row per (scheme_code, metric): the scheme's latest as_of under the newest run. Fixed size.
--   calc.metric_history  rows kept only for month-end snapshots and AMFI reconciliation dates (METRICS.md 7).
--   calc.metric_snapshot which snapshots have been computed, under which rulebook version, by which run.
--   calc.metric_audit    the previous row whenever a stored figure changes in place (see below). Never deleted.
-- Written only by pipeline.store_metrics (raw.ingest_runs job 'metrics'). The reconciliation and the public page read
-- these tables.
--
-- Columns shared by calc.metric_latest and calc.metric_history:
-- value: the metric as a fraction (0.125 for 12.50%), NUMERIC without scale, cast from the engine CSV's text (the
--   shortest round-trip text of the engine's float64), never through a float column. NULL when the metric cannot be
--   computed; reason then says why (METRICS.md 0.7). Exactly one of value and reason is set.
-- total_invested, final_value, gain: SIP totals in rupees (METRICS.md 4 step 6 and "Totals when the XIRR is null").
--   Only on SIP metrics; all three set or all three NULL; beside a NULL value only for the reasons 4 lists.
-- run_id: the raw.ingest_runs run (job 'metrics') that last wrote the row. computed_at: when value, reason and totals
--   were last written. updated_at: when any column was last written.


CREATE SCHEMA IF NOT EXISTS calc;

-- The latest figures, one row per scheme and metric. A row is replaced when a newer as_of arrives for the scheme, and
-- only by a row whose as_of is the scheme's last NAV date in ts.nav (METRICS.md 0.2), so a replay of an older date or
-- a fixed-date run (METRICS.md 7) never moves it backwards. The rulebook version is a column, not part of the key: a
-- new version replaces the figures. A row replaced at the same as_of (a NAV correction, an inactive flip or a new
-- rulebook version) is kept in calc.metric_audit first. A row replaced by a newer as_of is not copied: it is not a
-- correction, it is recomputable from ts.nav, and month-end and AMFI-date figures are kept in calc.metric_history.
CREATE TABLE IF NOT EXISTS calc.metric_latest (
    scheme_code     integer     NOT NULL REFERENCES ref.scheme (scheme_code),
    metric          text        NOT NULL CONSTRAINT metric_latest_name_chk CHECK (metric ~ '^[a-z][a-z0-9_]*$'),
    as_of           date        NOT NULL,
    metrics_version text        NOT NULL
                    CONSTRAINT metric_latest_version_chk CHECK (metrics_version ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
    value           numeric,
    reason          text,
    total_invested  numeric,
    final_value     numeric,
    gain            numeric,
    -- METRICS.md 0.6, as the engine wrote it: the scheme's last NAV (= as_of here) is more than 7 calendar days before
    -- the run date (IST date of the run that last wrote the row).
    inactive        boolean     NOT NULL,
    run_id          bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),
    computed_at     timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scheme_code, metric),
    CONSTRAINT metric_latest_value_or_reason_chk CHECK ((value IS NULL) <> (reason IS NULL)),
    -- METRICS.md 0.7. A new reason needs a rulebook change and a new migration.
    CONSTRAINT metric_latest_reason_chk CHECK (reason IN (
        'insufficient_history', 'stale_start', 'no_nav_on_or_after', 'xirr_undefined_single_date',
        'stale_instalment', 'xirr_no_root_in_bracket', 'sparse_series')),
    -- NUMERIC accepts NaN and infinities; a metric value or amount is never one of them.
    CONSTRAINT metric_latest_finite_chk CHECK (
        (value IS NULL OR value NOT IN ('NaN', 'Infinity', '-Infinity'))
        AND (total_invested IS NULL OR total_invested NOT IN ('NaN', 'Infinity', '-Infinity'))
        AND (final_value IS NULL OR final_value NOT IN ('NaN', 'Infinity', '-Infinity'))
        AND (gain IS NULL OR gain NOT IN ('NaN', 'Infinity', '-Infinity'))),
    CONSTRAINT metric_latest_totals_together_chk CHECK (
        (total_invested IS NULL) = (final_value IS NULL) AND (final_value IS NULL) = (gain IS NULL)),
    CONSTRAINT metric_latest_totals_sip_chk CHECK (total_invested IS NULL OR starts_with(metric, 'sip_')),
    CONSTRAINT metric_latest_totals_positive_chk CHECK (
        total_invested IS NULL OR (total_invested > 0 AND final_value > 0)),
    -- METRICS.md 4 "Totals when the XIRR is null": no totals when the instalments or the final NAV are incomplete.
    CONSTRAINT metric_latest_totals_reason_chk CHECK (
        total_invested IS NULL OR reason IS NULL
        OR reason IN ('xirr_undefined_single_date', 'stale_instalment', 'xirr_no_root_in_bracket'))
);

-- Kept figures: month-end snapshots and AMFI reconciliation dates (see calc.metric_snapshot). Key as for every metric
-- row: a new rulebook version adds rows and keeps the old ones. One row can serve several snapshots (a scheme that
-- stopped publishing has the same as_of at every later month-end), so nothing that depends on the snapshot date is
-- stored on it.
-- last_nav_date: the scheme's last NAV date on or before as_of in ts.nav. Equal to as_of for every month-end row
--   (METRICS.md 0.2); earlier for a fixed-date row of METRICS.md 7 whose end NAV came from the lookup rule.
--   The inactive mark of METRICS.md 0.6 for a snapshot dated S is (S - last_nav_date > 7 days); the loader checks that
--   the engine's mark agrees. It is not stored here because it depends on S, not on the row.
-- A month-end reader for month M takes, per scheme and metric, the newest row with last_nav_date = as_of and
--   as_of <= the last day of M; an AMFI reader for report date A takes the rows with as_of = A.
CREATE TABLE IF NOT EXISTS calc.metric_history (
    scheme_code     integer     NOT NULL REFERENCES ref.scheme (scheme_code),
    metric          text        NOT NULL CONSTRAINT metric_history_name_chk CHECK (metric ~ '^[a-z][a-z0-9_]*$'),
    as_of           date        NOT NULL,
    metrics_version text        NOT NULL
                    CONSTRAINT metric_history_version_chk CHECK (metrics_version ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
    value           numeric,
    reason          text,
    total_invested  numeric,
    final_value     numeric,
    gain            numeric,
    last_nav_date   date        NOT NULL,
    run_id          bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),
    computed_at     timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scheme_code, metric, as_of, metrics_version),
    CONSTRAINT metric_history_last_nav_chk CHECK (last_nav_date <= as_of),
    CONSTRAINT metric_history_value_or_reason_chk CHECK ((value IS NULL) <> (reason IS NULL)),
    CONSTRAINT metric_history_reason_chk CHECK (reason IN (
        'insufficient_history', 'stale_start', 'no_nav_on_or_after', 'xirr_undefined_single_date',
        'stale_instalment', 'xirr_no_root_in_bracket', 'sparse_series')),
    CONSTRAINT metric_history_finite_chk CHECK (
        (value IS NULL OR value NOT IN ('NaN', 'Infinity', '-Infinity'))
        AND (total_invested IS NULL OR total_invested NOT IN ('NaN', 'Infinity', '-Infinity'))
        AND (final_value IS NULL OR final_value NOT IN ('NaN', 'Infinity', '-Infinity'))
        AND (gain IS NULL OR gain NOT IN ('NaN', 'Infinity', '-Infinity'))),
    CONSTRAINT metric_history_totals_together_chk CHECK (
        (total_invested IS NULL) = (final_value IS NULL) AND (final_value IS NULL) = (gain IS NULL)),
    CONSTRAINT metric_history_totals_sip_chk CHECK (total_invested IS NULL OR starts_with(metric, 'sip_')),
    CONSTRAINT metric_history_totals_positive_chk CHECK (
        total_invested IS NULL OR (total_invested > 0 AND final_value > 0)),
    CONSTRAINT metric_history_totals_reason_chk CHECK (
        total_invested IS NULL OR reason IS NULL
        OR reason IN ('xirr_undefined_single_date', 'stale_instalment', 'xirr_no_root_in_bracket'))
);
-- Snapshots are added in date order, so a BRIN index serves "every row as of date D" at almost no storage cost.
CREATE INDEX IF NOT EXISTS metric_history_as_of_brin ON calc.metric_history USING brin (as_of);

-- One row per computed snapshot and rulebook version.
-- kind 'month_end': engine.compute --as-of <last calendar day of the month>; each scheme's as_of is its last NAV
--   date on or before that day (METRICS.md 0.2), so the month-end is per scheme and needs no holiday calendar.
-- kind 'amfi': engine.compute --fixed-as-of --as-of <raw.amfi_performance.report_date> for the scheme codes AMFI
--   listed that day and the metrics METRICS.md 7 compares.
CREATE TABLE IF NOT EXISTS calc.metric_snapshot (
    snapshot_date   date        NOT NULL,
    kind            text        NOT NULL CONSTRAINT metric_snapshot_kind_chk CHECK (kind IN ('month_end', 'amfi')),
    metrics_version text        NOT NULL
                    CONSTRAINT metric_snapshot_version_chk CHECK (metrics_version ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
    rows_stored     integer     NOT NULL CHECK (rows_stored >= 0),
    first_run_id    bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),
    run_id          bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),  -- last run that computed it
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (snapshot_date, kind, metrics_version)
);

-- The previous row whenever a stored figure changes in place: in calc.metric_history any change; in
-- calc.metric_latest a change at the same as_of (NAV correction, inactive flip, new rulebook version). old_row is the
-- whole previous row as JSON. Never deleted.
CREATE TABLE IF NOT EXISTS calc.metric_audit (
    id              bigserial   PRIMARY KEY,
    source_table    text        NOT NULL
                    CONSTRAINT metric_audit_table_chk CHECK (source_table IN ('metric_latest', 'metric_history')),
    scheme_code     integer     NOT NULL,
    metric          text        NOT NULL,
    as_of           date        NOT NULL,
    metrics_version text        NOT NULL,
    old_row         jsonb       NOT NULL,
    run_id          bigint      NOT NULL REFERENCES raw.ingest_runs (run_id),
    changed_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS metric_audit_key_idx ON calc.metric_audit (scheme_code, metric, as_of);

ALTER TABLE calc.metric_latest   ENABLE ROW LEVEL SECURITY;
ALTER TABLE calc.metric_history  ENABLE ROW LEVEL SECURITY;
ALTER TABLE calc.metric_snapshot ENABLE ROW LEVEL SECURITY;
ALTER TABLE calc.metric_audit    ENABLE ROW LEVEL SECURITY;

-- Same check as db/002 and db/004, now including calc: every table in raw, ref, ts and calc has row level security.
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

INSERT INTO raw.schema_migrations (version) VALUES ('005') ON CONFLICT (version) DO NOTHING;
