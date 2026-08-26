-- 0002_pipeline_run_log.sql
-- Adds a pipeline_run_log table for recording per-step orchestrator outcomes
-- directly into reporting.db.  Enables SQL-based queries such as:
--
--   -- Steps that failed more than once in the last 7 days
--   SELECT step_id, COUNT(*) AS failures
--   FROM pipeline_run_log
--   WHERE status = 'FAILED'
--     AND run_ts >= date('now', '-7 days')
--   GROUP BY step_id
--   HAVING failures > 1;
--
-- Written by: shared_lib.log_pipeline_step()  (optional — table exists for future use)
-- Applied by: shared_lib.run_migrations()
-- Tracking:   db_migrations table (version 2)

CREATE TABLE IF NOT EXISTS pipeline_run_log (
    run_log_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_ts      TEXT    NOT NULL,   -- Pipeline run timestamp (UTC): "2026-08-17 14:00:00 UTC"
    step_id     TEXT    NOT NULL,   -- Orchestrator step ID (matches config step.id)
    step_label  TEXT    NOT NULL,   -- Human-readable step label
    status      TEXT    NOT NULL,   -- OK | FAILED | SKIPPED | DRY-RUN
    exit_code   INTEGER,            -- Subprocess exit code (NULL for SKIPPED / DRY-RUN)
    duration_s  REAL,               -- Wall-clock seconds; 0 for skipped steps
    message     TEXT,               -- Step message or error detail
    logged_at   TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Indexes for common query patterns
CREATE INDEX IF NOT EXISTS idx_prl_step_id ON pipeline_run_log (step_id);
CREATE INDEX IF NOT EXISTS idx_prl_run_ts  ON pipeline_run_log (run_ts);
CREATE INDEX IF NOT EXISTS idx_prl_status  ON pipeline_run_log (status, run_ts);
