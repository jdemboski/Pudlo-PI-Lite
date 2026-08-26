-- 0011_fix_cost_log_constraint.sql
-- Fix call_method CHECK to include 'unavailable' per spec.
CREATE TABLE IF NOT EXISTS ai_cost_log_v2 (
    id                    TEXT PRIMARY KEY,
    task                  TEXT NOT NULL,
    model                 TEXT NOT NULL,
    script                TEXT,
    run_id                TEXT,
    call_method           TEXT NOT NULL CHECK (call_method IN ('sdk', 'cli_fallback', 'unavailable')),
    input_tokens          INTEGER DEFAULT 0,
    output_tokens         INTEGER DEFAULT 0,
    cache_creation_tokens INTEGER DEFAULT 0,
    cache_read_tokens     INTEGER DEFAULT 0,
    estimated_cost_usd    REAL DEFAULT 0.0,
    created_at            TEXT NOT NULL
);
INSERT OR IGNORE INTO ai_cost_log_v2 SELECT * FROM ai_cost_log;
DROP TABLE ai_cost_log;
ALTER TABLE ai_cost_log_v2 RENAME TO ai_cost_log;
CREATE INDEX IF NOT EXISTS idx_ai_cost_log_created ON ai_cost_log (created_at);
CREATE INDEX IF NOT EXISTS idx_ai_cost_log_run_id  ON ai_cost_log (run_id);
