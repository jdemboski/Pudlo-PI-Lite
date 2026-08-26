CREATE TABLE IF NOT EXISTS meeting_session (
    id                   TEXT PRIMARY KEY,
    source_ref           TEXT NOT NULL,
    session_title        TEXT,
    session_date         TEXT,
    meeting_type         TEXT,
    recurring_cadence    TEXT,
    attendees            TEXT,
    attendees_normalized TEXT,
    takeaways            TEXT,
    decisions            TEXT,
    risks                TEXT,
    ai_themes            TEXT,
    raw_text             TEXT,
    brief_text           TEXT,
    brief_fingerprint    TEXT,
    brief_generated_at   TEXT,
    ingested_at          TEXT DEFAULT (datetime('now')),
    extracted_at         TEXT
);

CREATE TABLE IF NOT EXISTS meeting_action_item (
    id                TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL REFERENCES meeting_session(id),
    owner             TEXT,
    description       TEXT NOT NULL,
    due_date          TEXT,
    status            TEXT DEFAULT 'open',
    inferred_priority TEXT,
    confidence        REAL,
    recurrence_count  INTEGER DEFAULT 1,
    first_seen_date   TEXT,
    last_seen_date    TEXT,
    linked_jira_key   TEXT,
    linked_ss_row_id  TEXT
);

CREATE TABLE IF NOT EXISTS meeting_pattern (
    id                TEXT PRIMARY KEY,
    pattern_type      TEXT NOT NULL,
    pattern_label     TEXT,
    occurrence_count  INTEGER,
    affected_sessions TEXT,
    affected_owners   TEXT,
    severity          TEXT,
    detected_at       TEXT,
    summary_text      TEXT
);
