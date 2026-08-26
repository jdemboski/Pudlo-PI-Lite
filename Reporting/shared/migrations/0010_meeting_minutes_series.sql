-- 0010_meeting_minutes_series.sql
-- Add series_key to meeting_session for grouping recurring cadences.
-- Add UNIQUE constraint to meeting_action_item_pattern to enable upserts.
ALTER TABLE meeting_session ADD COLUMN series_key TEXT;
CREATE INDEX IF NOT EXISTS idx_meeting_session_series ON meeting_session (series_key);

-- Rebuild meeting_action_item_pattern with UNIQUE constraint
CREATE TABLE IF NOT EXISTS meeting_action_item_pattern_v2 (
    id           TEXT PRIMARY KEY,
    pattern_type TEXT NOT NULL,
    description  TEXT NOT NULL,
    occurrences  INTEGER DEFAULT 1,
    sessions_involved TEXT,
    detected_at  TEXT,
    created_at   TEXT,
    UNIQUE (pattern_type, description)
);
DROP TABLE IF EXISTS meeting_action_item_pattern;
ALTER TABLE meeting_action_item_pattern_v2 RENAME TO meeting_action_item_pattern;
