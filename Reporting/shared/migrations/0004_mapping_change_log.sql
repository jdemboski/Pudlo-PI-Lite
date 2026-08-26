-- 0004_mapping_change_log.sql
-- Audit trail for automatic and manual release-mapping corrections made by the
-- release sentinel.  One row is written each time a mapping is auto-remediated
-- (or proposed but rejected) so that:
--
--   * signal_drift.py can suppress phantom drift alerts for releases whose
--     mapping was corrected within the comparison window.
--   * release_dashboard.py can surface an amber "Mapping Corrected" banner.
--   * Analysts can audit the history of auto-fixes without inspecting logs.
--
-- Populated by: exec_report/scripts/release_sentinel.py
-- Read by:      cross_source/scripts/signal_drift.py
--               release_dashboard/scripts/release_dashboard.py
--
-- Applied by: shared_lib.run_migrations()
-- Tracking:   db_migrations table (version 4)

CREATE TABLE IF NOT EXISTS mapping_change_log (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    corrected_on     TEXT NOT NULL,          -- YYYY-MM-DD the sentinel ran
    ipp_release      TEXT NOT NULL,          -- e.g. "November 2026"
    old_fix_version  TEXT,                   -- what was mapped before (null = new entry)
    new_fix_version  TEXT NOT NULL,          -- what it was corrected to
    confidence       REAL,                   -- similarity score 0-1 (null = manual)
    auto_remediated  INTEGER NOT NULL DEFAULT 1,  -- 1=auto-fixed, 0=proposed/pending
    old_signal       TEXT,                   -- qualification signal at time of fix (informational)
    notes            TEXT,                   -- human-readable description of the fix
    created_utc      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_mcl_corrected_on ON mapping_change_log (corrected_on);
CREATE INDEX IF NOT EXISTS idx_mcl_ipp_release  ON mapping_change_log (ipp_release);
