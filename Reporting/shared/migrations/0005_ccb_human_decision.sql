-- 0005_ccb_human_decision.sql
-- Persists an actual human CCB board decision (Approve / Approve w/ Conditions /
-- Defer / Deny) plus free-text rationale and action-item checklist state against
-- a CR, keyed by run + issue.
--
-- This did not exist anywhere before: reporting.db's issue_cr_review_history
-- tracks *when/how the AI review ran*, and record.json's recommended_decision
-- is *AI output*, not a recorded board decision. Neither is a substitute for
-- this table.
--
-- Populated by: platform_server.py (POST /api/ccb/decision), from the CCB
--               Session facilitation view.
-- Read by:      platform_server.py (GET /api/ccb/decisions), to show decided/
--               pending status in the session queue.
--
-- Applied by: shared_lib.run_migrations()
-- Tracking:   db_migrations table (version 5)
-- Note: platform_server.py also creates this table defensively (CREATE TABLE
-- IF NOT EXISTS) on first use, since it runs standalone and isn't guaranteed
-- to run after the next full pipeline pass applies this migration.

CREATE TABLE IF NOT EXISTS ccb_human_decision (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    client             TEXT NOT NULL,
    account            TEXT NOT NULL,
    run_stamp          TEXT NOT NULL,          -- CCB run folder name, e.g. SW_BIOS_20260813T123919Z_cr_review
    issue_key          TEXT NOT NULL,
    decision           TEXT,                   -- "Approve" | "Approve w/ Conditions" | "Defer" | "Deny"
    rationale          TEXT,                   -- free-text board reasoning
    action_items_json  TEXT,                   -- JSON array: [{text, owner, done}, ...]
    decided_by         TEXT,                   -- optional: who recorded the decision
    decided_at_utc     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(client, account, run_stamp, issue_key)
);

CREATE INDEX IF NOT EXISTS idx_chd_run ON ccb_human_decision (client, account, run_stamp);
