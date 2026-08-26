-- 0012_health_report.sql
-- Program Health Report: cycle tracking, per-section payloads, milestone snapshots, NL scope cache

CREATE TABLE IF NOT EXISTS health_report_cycle (
  cycle_id          TEXT PRIMARY KEY,
  generated_utc     TEXT NOT NULL,
  window_start      TEXT NOT NULL,
  window_end        TEXT NOT NULL,
  payload_path      TEXT,
  html_path         TEXT,
  status            TEXT NOT NULL DEFAULT 'draft',
  config_snapshot   TEXT
);

CREATE TABLE IF NOT EXISTS health_report_section (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  cycle_id        TEXT    NOT NULL REFERENCES health_report_cycle(cycle_id),
  section_id      TEXT    NOT NULL,
  section_label   TEXT,
  section_payload TEXT,
  generated_utc   TEXT,
  review_status   TEXT    NOT NULL DEFAULT 'pending',
  review_notes    TEXT,
  UNIQUE(cycle_id, section_id)
);

CREATE TABLE IF NOT EXISTS health_report_milestone_snapshot (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  cycle_id        TEXT NOT NULL,
  section_id      TEXT NOT NULL,
  milestone_label TEXT NOT NULL,
  planned_start   TEXT,
  planned_end     TEXT,
  actual_end      TEXT,
  rag_flag        TEXT,
  ipp_status      TEXT,
  UNIQUE(cycle_id, section_id, milestone_label)
);

CREATE TABLE IF NOT EXISTS health_report_nl_scope_cache (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  nl_description    TEXT NOT NULL,
  resolved_filters  TEXT NOT NULL,
  resolved_utc      TEXT,
  UNIQUE(nl_description)
);
