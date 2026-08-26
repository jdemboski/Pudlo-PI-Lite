-- 0001_shared_baseline.sql
-- Baseline migration: shared platform tables.
--
-- All DDL uses IF NOT EXISTS / ON CONFLICT so this migration is safe to apply
-- against databases that already have these tables from earlier runs.
--
-- Applied by: shared_lib.run_migrations()
-- Tracking:   db_migrations table (version 1)

-- Source registry: records which data sources have ever written to reporting.db.
-- Created inline by shared_lib.register_data_source() as a bootstrap fallback;
-- this migration is the canonical definition.
CREATE TABLE IF NOT EXISTS data_source (
    source_id      TEXT PRIMARY KEY,
    label          TEXT NOT NULL,
    registered_utc TEXT NOT NULL
);
