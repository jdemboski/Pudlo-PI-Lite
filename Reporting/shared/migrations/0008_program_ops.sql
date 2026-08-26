-- Program Operations meeting intelligence tables

CREATE TABLE IF NOT EXISTS program_ops_config (
    id                    INTEGER PRIMARY KEY,
    meeting_name          TEXT    NOT NULL DEFAULT 'Program Operations',
    cadence               TEXT    NOT NULL DEFAULT 'weekly',
    active                INTEGER NOT NULL DEFAULT 1,
    scope_releases        TEXT    NOT NULL DEFAULT '[]',
    facilitator           TEXT,
    next_session_date     TEXT,
    hot_topic_window_days INTEGER          DEFAULT 10,
    stale_p1_days         INTEGER          DEFAULT 7,
    stale_defect_days     INTEGER          DEFAULT 14,
    created_at            TEXT             DEFAULT (datetime('now')),
    updated_at            TEXT             DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS program_ops_narration (
    id             INTEGER PRIMARY KEY,
    run_stamp      TEXT    NOT NULL,
    scope          TEXT    NOT NULL,
    narration_text TEXT    NOT NULL,
    signals_used   TEXT    NOT NULL DEFAULT '[]',
    model_used     TEXT,
    generated_at   TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS program_ops_pinned_topic (
    id                INTEGER PRIMARY KEY,
    label             TEXT    NOT NULL,
    body              TEXT,
    source_signal_key TEXT,
    must_discuss      INTEGER          DEFAULT 1,
    display_order     INTEGER          DEFAULT 0,
    created_at        TEXT             DEFAULT (datetime('now')),
    created_by        TEXT
);

-- Seed one default config row (only if none exists)
INSERT INTO program_ops_config (meeting_name, cadence, active, scope_releases)
SELECT 'Program Operations', 'weekly', 1, '[]'
WHERE NOT EXISTS (SELECT 1 FROM program_ops_config);
