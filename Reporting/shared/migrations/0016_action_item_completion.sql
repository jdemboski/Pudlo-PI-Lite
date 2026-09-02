-- Migration 0016: action item completion detection
-- closed_by: which signal closed the item (jira | ai | manual)
-- closed_signal: evidence text (JIRA key, session title, or "manual")
-- closed_date: ISO date when closed
-- manual_override: 1 = human decision; pipeline skips this item unconditionally

ALTER TABLE meeting_action_item ADD COLUMN closed_by       TEXT;
ALTER TABLE meeting_action_item ADD COLUMN closed_signal   TEXT;
ALTER TABLE meeting_action_item ADD COLUMN closed_date     TEXT;
ALTER TABLE meeting_action_item ADD COLUMN manual_override INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS mm_qualify_session_cache (
    session_id    INTEGER NOT NULL,
    item_ids_hash TEXT    NOT NULL,
    result_json   TEXT    NOT NULL,
    created_at    TEXT    NOT NULL,
    PRIMARY KEY (session_id, item_ids_hash)
);
