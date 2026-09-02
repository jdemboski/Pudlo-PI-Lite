-- Migration 0015: add reporter and product_line to raid_hygiene_finding
-- reporter: the Jira reporter field (already in issue_current, not previously stored here)
-- product_line: custom field from extras_json (already extracted during processing for
--               missing-field checks, not previously persisted to the finding row)

ALTER TABLE raid_hygiene_finding ADD COLUMN reporter     TEXT;
ALTER TABLE raid_hygiene_finding ADD COLUMN product_line TEXT;
