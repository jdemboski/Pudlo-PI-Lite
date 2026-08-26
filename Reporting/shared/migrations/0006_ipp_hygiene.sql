-- 0006_ipp_hygiene.sql
-- OPS-1: IPP Hygiene Console — Operations section, artifact #1 (Integrated Project Plan).
--
-- ipp_hygiene_finding
--   Objective, machine-detected hygiene issues on the IPP (missing owners,
--   blank dates, stale updates, orphaned/duplicate rows, unflagged overdue
--   items, pending-archive cleanup). One row per (client, account, row_id,
--   check_type); upserted daily by Smartsheet/scripts/ss_hygiene.py, which
--   also prunes rows that no longer reproduce (last_seen_date falls behind
--   the current run date — i.e. the underlying hygiene issue got fixed).
--   pov_* columns are populated separately by ss_hygiene_pov.py: a short,
--   cached AI-drafted point-of-view per finding ("this may be X — please
--   validate"), never asserted as fact. Regenerated only when
--   pov_fingerprint no longer matches the finding's current description.
--
-- ipp_hygiene_routing_decision
--   The human review layer. Detection above is objective/batch; whether a
--   finding is ready to route to its row owner is a PMO judgment call, so
--   it's tracked separately — mirrors ccb_human_decision (0005) exactly.
--   Populated by: platform_server.py (POST /api/hygiene/decision), from the
--                 Artifacts -> IPP Hygiene view.
--   Read by:      platform_server.py (GET /api/hygiene/findings, /package),
--                 to show pending/approved/rejected/routed status.
--   Note: platform_server.py also creates this table defensively (CREATE
--   TABLE IF NOT EXISTS) on first use, since it runs standalone and isn't
--   guaranteed to run after the next full pipeline pass applies this
--   migration.

CREATE TABLE IF NOT EXISTS ipp_hygiene_finding (
    client               TEXT    NOT NULL,
    account              TEXT    NOT NULL,
    row_id               TEXT    NOT NULL,
    check_type           TEXT    NOT NULL,
    theme                TEXT    NOT NULL,
    severity             TEXT    NOT NULL,
    release               TEXT,
    project_milestone    TEXT,
    activity             TEXT,
    activity_owner       TEXT,
    team_responsible     TEXT,
    description          TEXT    NOT NULL,
    first_detected_date  TEXT    NOT NULL,
    last_seen_date       TEXT    NOT NULL,
    pov_text             TEXT,
    pov_fingerprint      TEXT,
    pov_generated_at     TEXT,
    PRIMARY KEY (client, account, row_id, check_type)
);

CREATE INDEX IF NOT EXISTS idx_ihf_theme    ON ipp_hygiene_finding (client, account, theme);
CREATE INDEX IF NOT EXISTS idx_ihf_owner    ON ipp_hygiene_finding (client, account, activity_owner);
CREATE INDEX IF NOT EXISTS idx_ihf_lastseen ON ipp_hygiene_finding (client, account, last_seen_date);

CREATE TABLE IF NOT EXISTS ipp_hygiene_routing_decision (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    client             TEXT NOT NULL,
    account            TEXT NOT NULL,
    row_id             TEXT NOT NULL,
    check_type         TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending',  -- pending | approved | rejected | routed
    reviewed_by        TEXT,
    reviewed_at_utc    TEXT,
    notes              TEXT,
    UNIQUE(client, account, row_id, check_type)
);

CREATE INDEX IF NOT EXISTS idx_ihrd_status ON ipp_hygiene_routing_decision (client, account, status);
