-- 0003_qualification_history.sql
-- History tables for week-over-week qualification and IPP readiness tracking.
--
-- One row per (run_date, release) is written by snapshot_history.py after each
-- qualify step.  The two consumer CSV exports derived from these tables are:
--
--   qualification_history_YYYYMMDD.csv  — long-format, last N days
--   qualification_trend_YYYYMMDD.csv    — wide pivot showing ipp_completion_pct
--                                         across the last M run dates
--
-- Applied by: shared_lib.run_migrations()
-- Tracking:   db_migrations table (version 3)

CREATE TABLE IF NOT EXISTS qualification_history (
    run_date           TEXT NOT NULL,   -- YYYY-MM-DD (UTC date of the pipeline run)
    ipp_release        TEXT NOT NULL,   -- IPP release name
    signal             TEXT,            -- significant_gap | qualified | aligned | marginal | no_match | no_jira_data
    ipp_completion_pct REAL,            -- IPP milestone completion %
    jira_done_pct      REAL,            -- JIRA fix-version done %
    delta_pct          REAL,            -- ipp_completion_pct - jira_done_pct
    ipp_at_risk        INTEGER,         -- count of At Risk IPP milestones
    PRIMARY KEY (run_date, ipp_release)
);

CREATE INDEX IF NOT EXISTS idx_qh_run_date    ON qualification_history (run_date);
CREATE INDEX IF NOT EXISTS idx_qh_ipp_release ON qualification_history (ipp_release);

CREATE TABLE IF NOT EXISTS readiness_history (
    run_date                 TEXT NOT NULL,   -- YYYY-MM-DD
    release                  TEXT NOT NULL,   -- IPP release name
    milestone_completion_pct REAL,            -- % milestones complete
    milestone_total          INTEGER,         -- total milestone count
    milestone_at_risk        INTEGER,         -- at-risk milestone count
    overdue_flag_count       INTEGER,         -- rows flagged as overdue
    PRIMARY KEY (run_date, release)
);

CREATE INDEX IF NOT EXISTS idx_rh_run_date ON readiness_history (run_date);
CREATE INDEX IF NOT EXISTS idx_rh_release  ON readiness_history (release);
