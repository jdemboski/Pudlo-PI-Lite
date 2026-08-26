-- Rebuild meeting_action_item so recurrence is session-agnostic and idempotent.
-- Existing rows are consolidated by a normalized owner+description identity key,
-- then linked back to every source meeting via the new junction table.

CREATE TABLE IF NOT EXISTS meeting_action_item_v2 (
    id                TEXT PRIMARY KEY,
    identity_key      TEXT NOT NULL UNIQUE,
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

INSERT INTO meeting_action_item_v2 (
    id,
    identity_key,
    owner,
    description,
    due_date,
    status,
    inferred_priority,
    confidence,
    recurrence_count,
    first_seen_date,
    last_seen_date,
    linked_jira_key,
    linked_ss_row_id
)
SELECT
    MIN(ai.id) AS id,
    LOWER(TRIM(COALESCE(ai.owner, ''))) || '|' || LOWER(TRIM(ai.description)) AS identity_key,
    MIN(ai.owner) AS owner,
    MIN(ai.description) AS description,
    MAX(ai.due_date) AS due_date,
    CASE
        WHEN SUM(CASE WHEN ai.status = 'open' THEN 1 ELSE 0 END) > 0 THEN 'open'
        ELSE MIN(ai.status)
    END AS status,
    MAX(ai.inferred_priority) AS inferred_priority,
    MAX(ai.confidence) AS confidence,
    COUNT(DISTINCT ai.session_id) AS recurrence_count,
    MIN(ms.session_date) AS first_seen_date,
    MAX(ms.session_date) AS last_seen_date,
    MAX(ai.linked_jira_key) AS linked_jira_key,
    MAX(ai.linked_ss_row_id) AS linked_ss_row_id
FROM meeting_action_item ai
LEFT JOIN meeting_session ms ON ms.id = ai.session_id
GROUP BY LOWER(TRIM(COALESCE(ai.owner, ''))) || '|' || LOWER(TRIM(ai.description));

CREATE TEMP TABLE _meeting_action_item_legacy_map AS
SELECT
    ai.session_id AS session_id,
    LOWER(TRIM(COALESCE(ai.owner, ''))) || '|' || LOWER(TRIM(ai.description)) AS identity_key
FROM meeting_action_item ai
GROUP BY ai.session_id, LOWER(TRIM(COALESCE(ai.owner, ''))) || '|' || LOWER(TRIM(ai.description));

DROP TABLE meeting_action_item;
ALTER TABLE meeting_action_item_v2 RENAME TO meeting_action_item;

CREATE TABLE IF NOT EXISTS meeting_action_item_session (
    action_item_id TEXT NOT NULL REFERENCES meeting_action_item(id),
    session_id     TEXT NOT NULL REFERENCES meeting_session(id),
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (action_item_id, session_id)
);

INSERT INTO meeting_action_item_session (action_item_id, session_id)
SELECT ai.id, map.session_id
FROM _meeting_action_item_legacy_map map
JOIN meeting_action_item ai ON ai.identity_key = map.identity_key;

DROP TABLE _meeting_action_item_legacy_map;

CREATE INDEX IF NOT EXISTS idx_meeting_action_item_identity
    ON meeting_action_item (identity_key);
CREATE INDEX IF NOT EXISTS idx_meeting_action_item_session_session
    ON meeting_action_item_session (session_id);
CREATE INDEX IF NOT EXISTS idx_meeting_action_item_session_item
    ON meeting_action_item_session (action_item_id);
