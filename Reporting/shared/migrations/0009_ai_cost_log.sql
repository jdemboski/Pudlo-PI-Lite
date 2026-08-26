-- Token usage and cost telemetry for every AI call across the platform.
CREATE TABLE IF NOT EXISTS ai_cost_log (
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

CREATE INDEX IF NOT EXISTS idx_ai_cost_log_created ON ai_cost_log (created_at);
CREATE INDEX IF NOT EXISTS idx_ai_cost_log_run_id  ON ai_cost_log (run_id);
