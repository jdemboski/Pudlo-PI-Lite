-- Daily pipeline status overview
SELECT run_ts_utc, mode, client, account, status, row_count, col_count
FROM ingest_batch
ORDER BY batch_id DESC
LIMIT 30;

-- File lineage and duplicate detection context
SELECT sf.file_hash, COUNT(*) AS occurrences, MIN(ib.run_ts_utc) AS first_seen_utc, MAX(ib.run_ts_utc) AS last_seen_utc
FROM source_file sf
JOIN ingest_batch ib ON ib.batch_id = sf.batch_id
GROUP BY sf.file_hash
ORDER BY occurrences DESC, last_seen_utc DESC;

-- Current workload by route and status
SELECT
  CASE
    WHEN lower(issue_type) LIKE '%raid%' OR lower(issue_type) LIKE '%risk%' OR lower(issue_type) LIKE '%assumption%' OR lower(issue_type) LIKE '%dependency%' OR lower(issue_type) LIKE '%impediment%' THEN 'raid'
    WHEN lower(issue_type) LIKE '%epic%' OR lower(issue_type) LIKE '%feature%' OR lower(issue_type) LIKE '%story%' OR lower(issue_type) LIKE '%task%' OR lower(issue_type) LIKE '%bug%' THEN 'agile'
    WHEN lower(issue_type) LIKE '%change%' THEN 'change'
    ELSE 'other'
  END AS route_bucket,
  status,
  COUNT(*) AS issue_count
FROM issue_current
GROUP BY route_bucket, status
ORDER BY route_bucket, issue_count DESC;

-- Active vs inactive counts
SELECT active_flag, COUNT(*) AS issue_count
FROM issue_current
GROUP BY active_flag;

-- Recent changes trend (last 30 days)
SELECT substr(changed_at_utc, 1, 10) AS change_date_utc, change_type, COUNT(*) AS change_count
FROM issue_change
WHERE changed_at_utc >= datetime('now', '-30 day')
GROUP BY substr(changed_at_utc, 1, 10), change_type
ORDER BY change_date_utc DESC, change_type;

-- Fields most frequently changed
SELECT changed_fields_json, COUNT(*) AS times_changed
FROM issue_change
GROUP BY changed_fields_json
ORDER BY times_changed DESC
LIMIT 20;

-- Status workflow transitions
SELECT issue_key, from_status, to_status, transition_type, transition_at_utc
FROM issue_status_transition
ORDER BY transition_at_utc DESC
LIMIT 100;

-- Aggregated status transition workflow map
SELECT from_status, to_status, COUNT(*) AS transition_count
FROM issue_status_transition
GROUP BY from_status, to_status
ORDER BY transition_count DESC;

-- SLA breach counts by route and priority
SELECT route_bucket, COALESCE(priority, '') AS priority, COUNT(*) AS issue_count, SUM(breach_flag) AS breach_count
FROM issue_sla_snapshot
GROUP BY route_bucket, COALESCE(priority, '')
ORDER BY route_bucket, priority;

-- Hygiene findings for team routing
SELECT owner_hint, finding_type, severity, COUNT(*) AS issue_count
FROM hygiene_finding
GROUP BY owner_hint, finding_type, severity
ORDER BY severity DESC, issue_count DESC;
