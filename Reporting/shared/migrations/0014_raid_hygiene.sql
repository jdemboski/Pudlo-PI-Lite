-- 0014_raid_hygiene.sql
-- RAID Hygiene Console — deterministic data-quality + action-lane detection
-- over the JIRA canonical RAID issues (issue_current / issue_change /
-- issue_history from the JIRA pipeline, route_bucket = 'raid').
--
-- Mirrors the shape of 0006_ipp_hygiene.sql (current findings, upserted and
-- pruned-by-membership on every run) but adds a second table purpose-built
-- for RAID: daily item-level snapshots, so trend charts ("how long has this
-- risk been stuck", "queue depth over time") don't depend on scraping
-- history out of a current-only findings table.
--
-- raid_hygiene_finding
--   Objective, machine-detected findings for a RAID issue. Two families,
--   distinguished by `theme`:
--     theme = 'Action Queue'  — exactly one of owner_action_item /
--       decision_required_item / pmo_remediation_item per active issue
--       (mutually exclusive action-lane/queue classification — see
--       raid_hygiene.py classify_queue()). `queue` is derived from `cohort`
--       plus which fields are missing, NOT the same axis as `cohort` itself
--       (decision_review cohort routes to decision_required; a record whose
--       only gap is centrally-remediable data quality routes to
--       pmo_remediation; otherwise owner_action — see classify_queue()).
--       `action_priority` (Critical/High/Medium/Routine) is computed from
--       age (business days since `created_at`), staleness, and overdue
--       condition against configured thresholds — deliberately independent
--       of the issue's own Jira `priority` field (see
--       raid_hygiene.py compute_action_priority()). `priority` (Jira's own
--       field) is retained only as context, never as an SLA driver.
--       `response_sla_business_days`/`response_due_date` are derived solely
--       from `action_priority` (2/5/10/15 business days for
--       Critical/High/Medium/Routine), never from Jira priority.
--     theme = 'Data Hygiene'  — cross-cutting checks that can co-occur
--       alongside any Action Queue finding on the same issue: duplicate
--       issues (business-key duplicates), duplicate physical rows (same
--       issue_key with more than one is_current history row — a data
--       integrity failure, not a business duplicate), missing/unparseable
--       created_at, unparseable due_date, negative age, insufficient change
--       history to judge staleness, and missing required fields. Data
--       Hygiene is a cross-cutting theme, not a cohort — it never appears
--       in the `cohort` column.
--   `cohort` is the explicit status-based action lane (new_intake,
--   aged_new_intake, decision_review, execution_dependency,
--   monitor_mitigate, or unmapped for a status not mapped by client config)
--   — a different axis from `queue` (the three operating queues above).
--   `clean_compliance_eligible` is 0 when the issue has a data-quality gap
--   that must exclude it from "clean" compliance counts: missing/unparseable
--   created_at, negative age, a business duplicate, or a duplicate physical
--   row.
--   One row per (client, account, issue_key, check_type); upserted daily by
--   JIRA/scripts/raid_hygiene.py, which preserves first_detected_date across
--   runs and prunes findings that no longer reproduce (membership-based,
--   same rationale as ipp_hygiene_finding — see prune_resolved() there).
--
-- raid_hygiene_item_snapshot
--   One row per (client, account, issue_key, snapshot_date) — written for
--   EVERY in-scope RAID issue on every run, INCLUDING closed (Approved/Done)
--   issues, so daily comparisons can derive inflow, closures, reopened items,
--   newly overdue/stale items, and cohort movement without depending on a
--   findings table that only tracks currently-open findings. `is_closed`
--   distinguishes closed rows from active ones. Idempotent per as-of date:
--   re-running for the same snapshot_date replaces that date's row rather
--   than duplicating it (and duplicate physical source rows for the same
--   issue_key are resolved deterministically — see raid_hygiene.py
--   load_canonical_fields() — rather than overwritten nondeterministically).
--
-- raid_hygiene_finding.pov_text / pov_fingerprint / pov_generated_at_utc
--   Cached AI point-of-view for an Action Queue finding, written by
--   JIRA/scripts/raid_hygiene_pov.py (mirrors ipp_hygiene_finding.pov_text /
--   pov_fingerprint from 0006_ipp_hygiene.sql). pov_fingerprint is a hash of
--   the deterministic evidence the POV was drafted from (see
--   raid_hygiene_pov.py's fingerprint()); regeneration is skipped whenever
--   the current fingerprint still matches, so re-running is a cheap no-op
--   until the underlying finding actually changes. Detection (raid_hygiene.py)
--   never reads or writes these columns — the POV is a downstream, optional,
--   tentative annotation, never a driver of cohort/queue/action-priority math.
--
-- raid_hygiene_routing_decision
--   The human review layer, mirroring ipp_hygiene_routing_decision (0006)
--   and ccb_human_decision (0005). Detection above is objective/batch;
--   whether a finding is ready to route, has been acknowledged, or should be
--   held as a deliberate PMO exception is a human judgment call, tracked
--   separately. Includes exception-reserved fields (exception_reason,
--   exception_reserved_by/_at_utc, exception_expires_date) so a PMO can
--   explicitly reserve/suppress a finding for a bounded period (e.g. "known
--   issue, vendor fix due next sprint") without it silently disappearing
--   into "resolved" or nagging every single day until then.

CREATE TABLE IF NOT EXISTS raid_hygiene_finding (
    client                       TEXT    NOT NULL,
    account                      TEXT    NOT NULL,
    issue_key                    TEXT    NOT NULL,
    check_type                   TEXT    NOT NULL,
    theme                        TEXT    NOT NULL,
    severity                     TEXT    NOT NULL,
    queue                        TEXT,
    cohort                       TEXT,
    action_priority              TEXT,
    issue_type                   TEXT,
    route_bucket                 TEXT,
    status                       TEXT,
    priority                     TEXT,
    assignee                     TEXT,
    summary                      TEXT,
    created_at                   TEXT,
    due_date                     TEXT,
    age_business_days            INTEGER,
    staleness_business_days      INTEGER,
    last_meaningful_update_date  TEXT,
    overdue_flag                 INTEGER NOT NULL DEFAULT 0,
    overdue_business_days        INTEGER,
    sla_breach                   INTEGER NOT NULL DEFAULT 0,
    response_sla_business_days   INTEGER,
    response_due_date            TEXT,
    clean_compliance_eligible    INTEGER NOT NULL DEFAULT 1,
    description                  TEXT    NOT NULL,
    first_detected_date          TEXT    NOT NULL,
    last_seen_date               TEXT    NOT NULL,
    pov_text                     TEXT,
    pov_fingerprint              TEXT,
    pov_generated_at_utc         TEXT,
    PRIMARY KEY (client, account, issue_key, check_type)
);

CREATE INDEX IF NOT EXISTS idx_rhf_theme    ON raid_hygiene_finding (client, account, theme);
CREATE INDEX IF NOT EXISTS idx_rhf_queue    ON raid_hygiene_finding (client, account, queue);
CREATE INDEX IF NOT EXISTS idx_rhf_cohort   ON raid_hygiene_finding (client, account, cohort);
CREATE INDEX IF NOT EXISTS idx_rhf_severity ON raid_hygiene_finding (client, account, severity);
CREATE INDEX IF NOT EXISTS idx_rhf_actionpriority ON raid_hygiene_finding (client, account, action_priority);
CREATE INDEX IF NOT EXISTS idx_rhf_lastseen ON raid_hygiene_finding (client, account, last_seen_date);

CREATE TABLE IF NOT EXISTS raid_hygiene_item_snapshot (
    client                       TEXT    NOT NULL,
    account                      TEXT    NOT NULL,
    issue_key                    TEXT    NOT NULL,
    snapshot_date                TEXT    NOT NULL,
    issue_type                   TEXT,
    status                       TEXT,
    priority                     TEXT,
    assignee                     TEXT,
    is_closed                    INTEGER NOT NULL DEFAULT 0,
    cohort                       TEXT,
    queue                        TEXT,
    action_priority              TEXT,
    severity                     TEXT,
    created_at                   TEXT,
    due_date                     TEXT,
    age_business_days            INTEGER,
    staleness_business_days      INTEGER,
    last_meaningful_update_date  TEXT,
    overdue_flag                 INTEGER NOT NULL DEFAULT 0,
    overdue_business_days        INTEGER,
    sla_breach                   INTEGER NOT NULL DEFAULT 0,
    response_sla_business_days   INTEGER,
    response_due_date            TEXT,
    insufficient_history         INTEGER NOT NULL DEFAULT 0,
    is_duplicate                 INTEGER NOT NULL DEFAULT 0,
    is_duplicate_physical_row    INTEGER NOT NULL DEFAULT 0,
    clean_compliance_eligible    INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (client, account, issue_key, snapshot_date)
);

CREATE INDEX IF NOT EXISTS idx_rhis_date   ON raid_hygiene_item_snapshot (client, account, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_rhis_queue  ON raid_hygiene_item_snapshot (client, account, snapshot_date, queue);
CREATE INDEX IF NOT EXISTS idx_rhis_cohort ON raid_hygiene_item_snapshot (client, account, snapshot_date, cohort);
CREATE INDEX IF NOT EXISTS idx_rhis_closed ON raid_hygiene_item_snapshot (client, account, snapshot_date, is_closed);

CREATE TABLE IF NOT EXISTS raid_hygiene_routing_decision (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    client                      TEXT NOT NULL,
    account                     TEXT NOT NULL,
    issue_key                   TEXT NOT NULL,
    check_type                  TEXT NOT NULL,
    status                      TEXT NOT NULL DEFAULT 'pending',  -- pending | acknowledged | exception_reserved | routed | resolved
    queue                       TEXT,
    reviewed_by                 TEXT,
    reviewed_at_utc             TEXT,
    notes                       TEXT,
    exception_reason            TEXT,
    exception_reserved_by       TEXT,
    exception_reserved_at_utc   TEXT,
    exception_expires_date      TEXT,
    UNIQUE(client, account, issue_key, check_type)
);

CREATE INDEX IF NOT EXISTS idx_rhrd_status ON raid_hygiene_routing_decision (client, account, status);
