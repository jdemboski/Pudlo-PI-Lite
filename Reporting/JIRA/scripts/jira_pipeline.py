import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
from collections import Counter, defaultdict

from jira_shared import (
    CanonicalIssueRecord,
    format_validation_messages,
    get_db_path,
    load_json_config,
    resolve_client_account,
    validate_pipeline_config,
    write_artifact_manifest,
)


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def chunked(items, size=500):
    items = list(items)
    for start in range(0, len(items), size):
        yield items[start : start + size]


def to_utc_stamp(ts):
    return ts.strftime("%Y%m%dT%H%M%SZ")


def normalize_name(value):
    text = (value or "").replace("\ufeff", "").strip().lower()
    text = re.sub(r"\(\s*migrated.*?\)", "", text)
    text = re.sub(r"\.\d+$", "", text)
    text = text.replace("_", " ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def normalize_lookup_name(value):
    text = normalize_name(value)
    text = text.replace("custom field ", "").replace("jira field ", "")
    return " ".join(text.split())


def safe_token(value):
    text = (value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text or "unknown"


def sha256_file(path):
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


_EXTRACT_TS_RE = re.compile(r"_(\d{8}T\d{6}Z)\.csv$", re.IGNORECASE)


def _parse_extract_timestamp(filename: str):
    """Return the embedded UTC stamp string from an extract filename, or None."""
    m = _EXTRACT_TS_RE.search(os.path.basename(filename))
    return m.group(1) if m else None


def _filter_new_extract_files(files: list, hwm_utc) -> list:
    """Return only files whose embedded timestamp is strictly after hwm_utc.

    Files with no parseable timestamp are always kept (safe default).
    hwm_utc is an ISO-8601 string as stored in ingest_batch.run_ts_utc, or None
    (meaning no prior ingest — keep everything).
    """
    if not hwm_utc:
        return files
    try:
        hwm = dt.datetime.fromisoformat(hwm_utc)
        if hwm.tzinfo is None:
            hwm = hwm.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return files
    result = []
    for f in files:
        ts_str = _parse_extract_timestamp(f)
        if ts_str is None:
            result.append(f)
            continue
        try:
            ts = dt.datetime.strptime(ts_str, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=dt.timezone.utc
            )
            if ts > hwm:
                result.append(f)
        except ValueError:
            result.append(f)
    return result


def ensure_dirs(root):
    dirs = [
        "active",
        os.path.join("active", "issues"),
        os.path.join("active", "issues", "by_route"),
        "archive",
        os.path.join("archive", "raw"),
        os.path.join("archive", "standardized"),
        "config",
        os.path.join("config", "templates"),
        "db",
        "landing",
        os.path.join("landing", "inbox"),
        "logs",
        "manifests",
        "outputs",
        os.path.join("outputs", "consumer"),
        "processing",
        "quarantine",
        "sql",
    ]
    for item in dirs:
        os.makedirs(os.path.join(root, item), exist_ok=True)


def load_config(config_path):
    return load_json_config(config_path)


def profile_csv(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader)
        col_count = len(header)
        non_empty = [0] * col_count
        distinct_counters = [Counter() for _ in range(col_count)]
        issue_types = Counter()
        statuses = Counter()
        projects = Counter()
        row_count = 0

        issue_type_idx = None
        status_idx = None
        project_idx = None
        for index, col in enumerate(header):
            col_norm = normalize_name(col)
            if col_norm == "issue type":
                issue_type_idx = index
            if col_norm == "status":
                status_idx = index
            if col_norm == "project key":
                project_idx = index

        for row in reader:
            row_count += 1
            if len(row) < col_count:
                row = row + [""] * (col_count - len(row))
            elif len(row) > col_count:
                row = row[:col_count]

            for i, value in enumerate(row):
                val = value.strip()
                if val:
                    non_empty[i] += 1
                    column_counter = distinct_counters[i]
                    if len(column_counter) < 200 or val in column_counter:
                        column_counter[val] += 1

            if issue_type_idx is not None and row[issue_type_idx].strip():
                issue_types[row[issue_type_idx].strip()] += 1
            if status_idx is not None and row[status_idx].strip():
                statuses[row[status_idx].strip()] += 1
            if project_idx is not None and row[project_idx].strip():
                projects[row[project_idx].strip()] += 1

    return {
        "header": header,
        "row_count": row_count,
        "col_count": col_count,
        "non_empty": non_empty,
        "distinct_counters": distinct_counters,
        "issue_types": issue_types,
        "statuses": statuses,
        "projects": projects,
    }


def entropy_norm(counter):
    total = sum(counter.values())
    if total <= 1 or len(counter) <= 1:
        return 0.0
    entropy = 0.0
    for count in counter.values():
        p = count / total
        entropy -= p * math.log(p, 2)
    max_entropy = math.log(len(counter), 2)
    return round(entropy / max_entropy, 6) if max_entropy > 0 else 0.0


def alias_matches(normalized_column, alias):
    alias_norm = normalize_name(alias)
    if "*" not in alias_norm:
        return normalized_column == alias_norm
    pattern = "^" + re.escape(alias_norm).replace("\\*", ".*") + "$"
    return bool(re.match(pattern, normalized_column))


def find_canonical_map(header, non_empty, row_count, canonical_fields):
    normalized_columns = [normalize_name(col) for col in header]
    mapped = {}
    mapped_indices = set()
    for canonical_name, aliases in canonical_fields.items():
        best_index = None
        best_score = -1.0
        for idx, normalized_column in enumerate(normalized_columns):
            if idx in mapped_indices:
                continue
            matched = any(alias_matches(normalized_column, alias) for alias in aliases)
            if not matched:
                continue
            coverage = (non_empty[idx] / row_count) if row_count else 0.0
            score = 1.0 + coverage
            if normalized_column == normalize_name(aliases[0]):
                score += 0.5
            if score > best_score:
                best_score = score
                best_index = idx
        if best_index is not None:
            mapped[canonical_name] = best_index
            mapped_indices.add(best_index)
    return mapped, mapped_indices


def select_dynamic_fields(header, non_empty, distinct_counters, row_count, mapped_indices, config):
    min_coverage = config["dynamic_fields"]["min_coverage"]
    max_fields = config["dynamic_fields"]["max_fields"]
    candidates = []
    for idx, column_name in enumerate(header):
        if idx in mapped_indices:
            continue
        normalized = normalize_name(column_name)
        if not normalized:
            continue
        if "issue link" in normalized or normalized.startswith("attachment"):
            continue
        coverage = (non_empty[idx] / row_count) if row_count else 0.0
        if coverage < min_coverage:
            continue
        info = entropy_norm(distinct_counters[idx])
        utility = round((0.7 * coverage) + (0.3 * info), 6)
        candidates.append(
            {
                "index": idx,
                "column": column_name,
                "coverage": round(coverage, 6),
                "entropy_norm": info,
                "utility": utility,
            }
        )

    candidates.sort(key=lambda item: (item["utility"], item["coverage"]), reverse=True)
    selected = candidates[:max_fields]
    return selected, candidates


def resolve_contextual_field_indexes(header, non_empty, contextual_cfg):
    header_norm = [normalize_lookup_name(col) for col in header]
    route_to_indexes = {}
    for route_name, field_names in contextual_cfg.items():
        indexes = []
        for field_name in field_names:
            target_norm = normalize_lookup_name(field_name)
            matched = [idx for idx, col_norm in enumerate(header_norm) if col_norm == target_norm]
            if not matched:
                continue
            best_index = max(matched, key=lambda idx: non_empty[idx])
            indexes.append(best_index)
        route_to_indexes[route_name] = sorted(set(indexes))
    return route_to_indexes


def analyze_issue_type_context_fields(
    file_path, header, route_rules, canonical_fields, top_n=20, min_coverage=0.15
):
    issue_idx = None
    for i, col in enumerate(header):
        if normalize_name(col) == "issue type":
            issue_idx = i
            break
    if issue_idx is None:
        return {}

    canonical_norm = set()
    for aliases in canonical_fields.values():
        for alias in aliases:
            canonical_norm.add(normalize_name(alias))

    norm_to_indexes = defaultdict(list)
    for idx, col_name in enumerate(header):
        norm_to_indexes[normalize_name(col_name)].append(idx)

    per_type_rows = Counter()
    per_type_nonempty = defaultdict(lambda: Counter())
    per_type_distinct = defaultdict(lambda: defaultdict(Counter))
    per_type_route = {}

    with open(file_path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        next(reader)
        for row in reader:
            if len(row) < len(header):
                row = row + [""] * (len(header) - len(row))
            elif len(row) > len(header):
                row = row[: len(header)]

            issue_type = row[issue_idx].strip() if issue_idx < len(row) else ""
            issue_type = issue_type or "UNKNOWN"
            per_type_rows[issue_type] += 1
            per_type_route[issue_type] = classify_issue_route(issue_type, route_rules)

            for norm_name, idxs in norm_to_indexes.items():
                if not norm_name:
                    continue
                if norm_name in canonical_norm:
                    continue
                if "issue link" in norm_name or norm_name.startswith("attachment"):
                    continue
                values = []
                for idx in idxs:
                    raw = row[idx].strip() if idx < len(row) else ""
                    if raw:
                        values.append(raw)
                if not values:
                    continue
                representative = values[0]
                display_name = header[idxs[0]]
                per_type_nonempty[issue_type][display_name] += 1
                distinct_counter = per_type_distinct[issue_type][display_name]
                if len(distinct_counter) < 200 or representative in distinct_counter:
                    distinct_counter[representative] += 1

    recommendations = {}
    for issue_type, row_count in per_type_rows.items():
        candidates = []
        for column_name, nonempty_count in per_type_nonempty[issue_type].items():
            coverage = nonempty_count / row_count if row_count else 0.0
            if coverage < min_coverage:
                continue
            info = entropy_norm(per_type_distinct[issue_type][column_name])
            utility = round((0.7 * coverage) + (0.3 * info), 6)
            candidates.append(
                {
                    "column": column_name,
                    "coverage": round(coverage, 6),
                    "entropy_norm": info,
                    "utility": utility,
                }
            )
        candidates.sort(key=lambda x: (x["utility"], x["coverage"]), reverse=True)
        recommendations[issue_type] = {
            "route_bucket": per_type_route.get(issue_type, "other"),
            "rows": row_count,
            "recommended_context_fields": candidates[:top_n],
        }
    return recommendations


def derive_extract_type(mapped):
    if "issue_key" in mapped:
        return "issues"
    return "unknown"


def build_archive_name(client, account, extract_type, issue_types, rows, cols, timestamp, file_hash):
    top_type = safe_token(issue_types.most_common(1)[0][0])[:20] if issue_types else "unknown"
    return (
        f"jira_{safe_token(client)}_{safe_token(account)}_{safe_token(extract_type)}_"
        f"{top_type}_{rows}r_{cols}c_{to_utc_stamp(timestamp)}_{file_hash[:12]}.csv"
    )


def classify_issue_route(issue_type, route_rules):
    issue_text = normalize_name(issue_type or "")
    if not issue_text:
        return "unknown"
    for route_name, tokens in route_rules.items():
        for token in tokens:
            if normalize_name(token) and normalize_name(token) in issue_text:
                return route_name
    return "other"


def summarize_routes(issue_types_counter, route_rules):
    route_counts = Counter()
    for issue_type, count in issue_types_counter.items():
        route_name = classify_issue_route(issue_type, route_rules)
        route_counts[route_name] += count
    return dict(route_counts)


def load_json_or_default(path, default_value):
    if not os.path.exists(path):
        return default_value
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path, payload):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def parse_jira_datetime(value):
    text = (value or "").strip()
    if not text:
        return None
    formats = [
        "%d/%b/%y %I:%M %p",
        "%d/%b/%Y %I:%M %p",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
    ]
    for fmt in formats:
        try:
            parsed = dt.datetime.strptime(text, fmt)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc)
        except ValueError:
            continue
    return None


def get_field_value(payload, field_name):
    if field_name in payload and str(payload.get(field_name, "")).strip():
        return str(payload.get(field_name, "")).strip()
    extras = payload.get("extras", {}) if isinstance(payload.get("extras", {}), dict) else {}
    if field_name in extras and str(extras.get(field_name, "")).strip():
        return str(extras.get(field_name, "")).strip()
    target_norm = normalize_lookup_name(field_name)
    for key, value in extras.items():
        if normalize_lookup_name(key) == target_norm and str(value).strip():
            return str(value).strip()
    return ""


def evaluate_status_required_fields(payload, route_bucket, validation_cfg):
    status_text = normalize_name(payload.get("status", ""))
    findings = []
    hard_fail = False
    for rule in validation_cfg.get("status_required_rules", []):
        rule_route = rule.get("route", "any")
        if rule_route not in ("any", route_bucket):
            continue
        triggers = [normalize_name(x) for x in rule.get("status_contains", [])]
        if triggers and not any(token and token in status_text for token in triggers):
            continue
        missing = [f for f in rule.get("required_fields", []) if not get_field_value(payload, f)]
        if not missing:
            continue
        severity = (rule.get("severity", "soft") or "soft").lower()
        findings.append(
            {
                "rule_route": rule_route,
                "status": payload.get("status", ""),
                "missing_fields": missing,
                "severity": severity,
            }
        )
        if severity == "hard":
            hard_fail = True
    return {"findings": findings, "hard_fail": hard_fail}


def evaluate_status_transition_policy(old_status, new_status, issue_type, route_bucket, status_workflow_cfg):
    if not bool(status_workflow_cfg.get("enabled", False)):
        return []
    workflow = []
    issue_type_norm = normalize_name(issue_type)
    by_issue_type = status_workflow_cfg.get("by_issue_type", {})
    for configured_type, configured_workflow in by_issue_type.items():
        if normalize_name(configured_type) == issue_type_norm:
            workflow = configured_workflow or []
            break
    if not workflow:
        workflow = status_workflow_cfg.get("by_route", {}).get(route_bucket, [])
    workflow_norm = [normalize_name(x) for x in workflow]
    old_norm = normalize_name(old_status)
    new_norm = normalize_name(new_status)
    findings = []
    unknown_sev = status_workflow_cfg.get("unknown_status_severity", "medium")
    jump_sev = status_workflow_cfg.get("jump_severity", "medium")

    if old_status and old_norm and old_norm not in workflow_norm:
        findings.append(
            {
                "finding_type": "unknown_status_in_workflow",
                "severity": unknown_sev,
                "details": f"Status '{old_status}' not in configured workflow for route '{route_bucket}'.",
                "issue_type": issue_type,
            }
        )
    if new_norm and new_norm not in workflow_norm:
        findings.append(
            {
                "finding_type": "unknown_status_in_workflow",
                "severity": unknown_sev,
                "details": f"Status '{new_status}' not in configured workflow for route '{route_bucket}'.",
                "issue_type": issue_type,
            }
        )
    if old_norm in workflow_norm and new_norm in workflow_norm:
        old_idx = workflow_norm.index(old_norm)
        new_idx = workflow_norm.index(new_norm)
        if abs(new_idx - old_idx) > 1:
            inferred = workflow[old_idx + 1 : new_idx] if new_idx > old_idx else workflow[new_idx + 1 : old_idx]
            findings.append(
                {
                    "finding_type": "status_jump_detected",
                    "severity": jump_sev,
                    "details": f"Observed jump from '{old_status}' to '{new_status}'.",
                    "issue_type": issue_type,
                    "inferred_missing_states": inferred,
                }
            )
    return findings


def compute_sla_metrics(payload, run_ts, sla_cfg):
    created_dt = parse_jira_datetime(payload.get("created_at", ""))
    updated_dt = parse_jira_datetime(payload.get("updated_at", ""))
    due_dt = parse_jira_datetime(payload.get("due_date", ""))
    active_flag = int(payload.get("active_flag", 1))
    priority = (payload.get("priority", "") or "").strip().lower()
    open_age_map = sla_cfg.get("open_age_days_by_priority", {})
    open_age_threshold = int(open_age_map.get(priority, open_age_map.get("default", 30)))
    stale_threshold = int(sla_cfg.get("stale_no_update_days", 14))

    open_age_days = (run_ts - created_dt).days if created_dt else None
    stale_days = (run_ts - updated_dt).days if updated_dt else None
    overdue_days = (run_ts - due_dt).days if due_dt and active_flag == 1 else None
    breach = False
    if active_flag == 1:
        if open_age_days is not None and open_age_days > open_age_threshold:
            breach = True
        if stale_days is not None and stale_days > stale_threshold:
            breach = True
        if overdue_days is not None and overdue_days > 0:
            breach = True

    return {
        "open_age_days": open_age_days,
        "stale_days_since_update": stale_days,
        "overdue_days": overdue_days,
        "open_age_threshold_days": open_age_threshold,
        "stale_threshold_days": stale_threshold,
        "breach_flag": 1 if breach else 0,
    }


def create_hygiene_finding(issue_key, route_bucket, issue_type, finding_type, severity, owner, details):
    return {
        "issue_key": issue_key,
        "route_bucket": route_bucket,
        "issue_type": issue_type,
        "finding_type": finding_type,
        "severity": severity,
        "owner_hint": owner or "unassigned",
        "details": details,
    }


def detect_schema_drift(root, source_key, header, run_ts, schema_drift_cfg):
    registry_path = os.path.join(root, "manifests", "schema_registry.json")
    registry = load_json_or_default(registry_path, {})
    previous = registry.get(source_key, {})
    previous_header = previous.get("header", [])
    previous_set = set(previous_header)
    current_set = set(header)
    added = sorted(current_set - previous_set)
    removed = sorted(previous_set - current_set)
    if removed:
        severity = schema_drift_cfg.get("removed_columns_alert", "high")
    elif added:
        severity = schema_drift_cfg.get("added_columns_alert", "medium")
    else:
        severity = schema_drift_cfg.get("unchanged_alert", "none")

    drift = {
        "source_key": source_key,
        "previous_column_count": len(previous_header),
        "current_column_count": len(header),
        "added_columns_count": len(added),
        "removed_columns_count": len(removed),
        "added_columns": added[:200],
        "removed_columns": removed[:200],
        "severity": severity,
    }

    registry[source_key] = {
        "updated_utc": run_ts.isoformat(),
        "header": list(header),
        "column_count": len(header),
    }
    write_json(registry_path, registry)

    if severity != "none":
        alert_name = f"schema_drift_{to_utc_stamp(run_ts)}_{safe_token(source_key)}.json"
        alert_path = os.path.join(root, "logs", alert_name)
        write_json(
            alert_path,
            {
                "run_timestamp_utc": run_ts.isoformat(),
                "alert_type": "schema_drift",
                "severity": severity,
                "drift": drift,
            },
        )
        drift["alert_path"] = alert_path
    return drift


def evaluate_required_fields(payload, route_bucket, validation_cfg):
    required_by_route = validation_cfg.get("route_required_fields", {})
    required_fields = required_by_route.get(route_bucket, required_by_route.get("other", []))
    missing = []
    for field_name in required_fields:
        if not str(payload.get(field_name, "")).strip():
            missing.append(field_name)
    total_required = len(required_fields)
    passed_required = total_required - len(missing)
    fill_ratio = (passed_required / total_required) if total_required else 1.0
    return {
        "required_fields": required_fields,
        "missing_fields": missing,
        "fill_ratio": round(fill_ratio, 6),
    }


def build_processed_rows(
    file_path,
    header,
    mapped,
    canonical_fields,
    selected_dynamic_indexes,
    contextual_route_indexes,
    route_rules,
    closed_status_keywords,
    validation_cfg,
):
    processed_rows = []
    route_quality = defaultdict(lambda: {"total": 0, "passed": 0, "failed": 0})
    failed_records = []
    hard_failed_records = []
    issue_counter = 0
    per_record_floor = float(validation_cfg.get("per_record_min_fill_ratio", 0.8))
    validation_enabled = bool(validation_cfg.get("enabled", False))
    status_rule_hard_fail_quarantine = bool(validation_cfg.get("status_rule_hard_fail_quarantine", True))

    with open(file_path, "r", encoding="utf-8-sig", newline="") as in_handle:
        reader = csv.reader(in_handle)
        next(reader)
        for row in reader:
            if len(row) < len(header):
                row = row + [""] * (len(header) - len(row))
            elif len(row) > len(header):
                row = row[: len(header)]

            payload = {}
            for canonical_name, col_idx in mapped.items():
                payload[canonical_name] = row[col_idx].strip() if col_idx < len(row) else ""

            for canonical_name in canonical_fields.keys():
                payload.setdefault(canonical_name, "")

            route_bucket = classify_issue_route(payload.get("issue_type", ""), route_rules)
            candidate_indexes = set(selected_dynamic_indexes)
            candidate_indexes.update(contextual_route_indexes.get(route_bucket, []))

            dynamic_values = {}
            for col_idx in sorted(candidate_indexes):
                val = row[col_idx].strip() if col_idx < len(row) else ""
                if val:
                    dynamic_values[header[col_idx]] = val

            issue_key = payload.get("issue_key", "").strip()
            if not issue_key:
                issue_counter += 1
                issue_key = f"{os.path.basename(file_path)}::row_{issue_counter}"

            active_flag = is_active(payload.get("status", ""), closed_status_keywords)
            payload["active_flag"] = active_flag
            payload["route_bucket"] = route_bucket
            payload["extras"] = dynamic_values
            record_hash = row_hash(payload)
            extras_json = json.dumps(dynamic_values, ensure_ascii=True, sort_keys=True)

            validation = evaluate_required_fields(payload, route_bucket, validation_cfg)
            status_validation = evaluate_status_required_fields(payload, route_bucket, validation_cfg)
            quality_bucket = route_quality[route_bucket]
            quality_bucket["total"] += 1
            if validation_enabled and validation["fill_ratio"] < per_record_floor:
                quality_bucket["failed"] += 1
                failed_records.append(
                    {
                        "issue_key": issue_key,
                        "route_bucket": route_bucket,
                        "fill_ratio": validation["fill_ratio"],
                        "missing_fields": validation["missing_fields"],
                    }
                )
            else:
                quality_bucket["passed"] += 1

            if validation_enabled and status_validation["hard_fail"]:
                hard_failed_records.append(
                    {
                        "issue_key": issue_key,
                        "route_bucket": route_bucket,
                        "status": payload.get("status", ""),
                        "status_rule_findings": status_validation["findings"],
                    }
                )

            processed_rows.append(
                CanonicalIssueRecord(
                    issue_key=issue_key,
                    route_bucket=route_bucket,
                    active_flag=active_flag,
                    payload=payload,
                    row_hash=record_hash,
                    extras_json=extras_json,
                    required_validation=validation,
                    status_required_validation=status_validation,
                    raw_row=row,
                )
            )

    total_rows = len(processed_rows)
    failed_count = len(failed_records)
    pass_rate = ((total_rows - failed_count) / total_rows) if total_rows else 1.0
    file_min_pass_rate = float(validation_cfg.get("file_min_pass_rate", 0.9))
    should_quarantine = validation_enabled and pass_rate < file_min_pass_rate
    if validation_enabled and status_rule_hard_fail_quarantine and hard_failed_records:
        should_quarantine = True
    quality_summary = {
        "enabled": validation_enabled,
        "total_rows": total_rows,
        "failed_rows": failed_count,
        "hard_failed_rows": len(hard_failed_records),
        "pass_rate": round(pass_rate, 6),
        "file_min_pass_rate": file_min_pass_rate,
        "quarantine_due_to_required_fields": should_quarantine,
        "route_quality": {k: v for k, v in route_quality.items()},
        "sample_failed_records": failed_records[:50],
        "sample_hard_failed_records": hard_failed_records[:50],
    }
    return processed_rows, quality_summary


def write_standardized_file(path, canonical_fields, processed_rows):
    standardized_columns = list(canonical_fields.keys()) + [
        "active_flag",
        "route_bucket",
        "row_hash",
        "extras_json",
    ]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as out_handle:
        writer = csv.DictWriter(out_handle, fieldnames=standardized_columns)
        writer.writeheader()
        for item in processed_rows:
            payload = item.payload
            standardized_record = {field: payload.get(field, "") for field in canonical_fields.keys()}
            standardized_record["active_flag"] = item.active_flag
            standardized_record["route_bucket"] = item.route_bucket
            standardized_record["row_hash"] = item.row_hash
            standardized_record["extras_json"] = item.extras_json
            writer.writerow(standardized_record)


def quarantine_file(root, file_path, run_ts, file_hash, reason_code, error_text):
    quarantine_folder = os.path.join(
        root,
        "quarantine",
        run_ts.strftime("%Y"),
        run_ts.strftime("%m"),
        run_ts.strftime("%d"),
    )
    os.makedirs(quarantine_folder, exist_ok=True)
    original_name = os.path.basename(file_path)
    quarantine_name = (
        f"{safe_token(os.path.splitext(original_name)[0])}_{to_utc_stamp(run_ts)}_{file_hash[:12]}.csv"
    )
    quarantined_file_path = os.path.join(quarantine_folder, quarantine_name)
    if os.path.exists(file_path):
        shutil.copy2(file_path, quarantined_file_path)
        metadata_path = quarantined_file_path.replace(".csv", "_error.json")
    else:
        quarantined_file_path = ""
        metadata_name = (
            f"{safe_token(os.path.splitext(original_name)[0])}_{to_utc_stamp(run_ts)}_{file_hash[:12]}_error.json"
        )
        metadata_path = os.path.join(quarantine_folder, metadata_name)
    write_json(
        metadata_path,
        {
            "run_timestamp_utc": run_ts.isoformat(),
            "reason_code": reason_code,
            "source_file": file_path,
            "quarantined_file": quarantined_file_path,
            "source_hash": file_hash,
            "error": error_text,
        },
    )
    return quarantined_file_path, metadata_path


def write_active_exports(conn, root, client, account, route_rules):
    active_rows = list(
        conn.execute(
            """
            SELECT issue_key, issue_type, status, summary, project_key, active_flag,
                   updated_at, resolved_at, row_hash
            FROM issue_current
            WHERE client = ? AND account = ?
            ORDER BY issue_key;
            """,
            (client, account),
        )
    )
    master_path = os.path.join(
        root,
        "active",
        "issues",
        f"issue_current_{safe_token(client)}_{safe_token(account)}.csv",
    )
    headers = [
        "issue_key",
        "issue_type",
        "status",
        "summary",
        "project_key",
        "active_flag",
        "updated_at",
        "resolved_at",
        "row_hash",
    ]
    with open(master_path, "w", encoding="utf-8", newline="") as active_file:
        writer = csv.writer(active_file)
        writer.writerow(headers)
        for row in active_rows:
            writer.writerow(row)

    route_folder = os.path.join(root, "active", "issues", "by_route")
    os.makedirs(route_folder, exist_ok=True)
    route_buckets = defaultdict(list)
    for row in active_rows:
        route_name = classify_issue_route(row[1], route_rules)
        route_buckets[route_name].append(row)

    for route_name, rows in route_buckets.items():
        route_path = os.path.join(
            route_folder,
            f"issue_current_{safe_token(client)}_{safe_token(account)}_{safe_token(route_name)}.csv",
        )
        with open(route_path, "w", encoding="utf-8", newline="") as route_file:
            writer = csv.writer(route_file)
            writer.writerow(headers)
            for row in rows:
                writer.writerow(row)

    return {
        "active_issue_snapshot": master_path,
        "active_issue_snapshots_by_route_dir": route_folder,
    }


def parse_json_dict(value):
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def render_extra_value(value):
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ["title", "name", "value", "text", "displayName"]:
            if str(value.get(key, "")).strip():
                return str(value.get(key, "")).strip()
        return json.dumps(value, ensure_ascii=True, sort_keys=True)
    if isinstance(value, list):
        parts = [render_extra_value(item) for item in value]
        return "; ".join([part for part in parts if part])
    text = str(value).strip()
    if text.startswith("{") or text.startswith("["):
        try:
            parsed = json.loads(text)
            return render_extra_value(parsed)
        except json.JSONDecodeError:
            return text
    return text


def get_extra_value(extras, candidate_names):
    normalized_candidates = [normalize_lookup_name(name) for name in candidate_names]
    for key, value in extras.items():
        value_text = render_extra_value(value)
        if not value_text:
            continue
        key_norm = normalize_lookup_name(key)
        for candidate in normalized_candidates:
            if key_norm == candidate:
                return value_text
    return ""


def priority_sort_rank(priority_value):
    text = normalize_name(priority_value)
    if text.startswith("p1"):
        return 4
    if text.startswith("p2"):
        return 3
    if text.startswith("p3"):
        return 2
    if text.startswith("p4"):
        return 1
    return 0


def is_defect_issue(issue_type, route_bucket):
    route_text = normalize_name(route_bucket)
    issue_text = normalize_name(issue_type)
    return route_text == "defect" or "bug" in issue_text or "defect" in issue_text


def resolve_link_target_issue(target_value, target_key_hint, target_id_hint, issues_by_key, issues_by_id):
    key_candidates = []
    id_candidates = []
    for candidate in [target_key_hint, target_value]:
        value = (candidate or "").strip()
        if re.match(r"^[A-Za-z]+-\d+$", value):
            key_candidates.append(value)
    for candidate in [target_id_hint, target_value]:
        value = (candidate or "").strip()
        if value.isdigit():
            id_candidates.append(value)
    for key in key_candidates:
        if key in issues_by_key:
            return issues_by_key[key]
    for issue_id in id_candidates:
        if issue_id in issues_by_id:
            return issues_by_id[issue_id]
    return None


def write_relationship_outputs(conn, root, client, account, control_tower_cfg):
    consumer_dir = os.path.join(root, "outputs", "consumer")
    os.makedirs(consumer_dir, exist_ok=True)

    current_rows = list(
        conn.execute(
            """
            SELECT issue_key, COALESCE(issue_id, ''), COALESCE(issue_type, ''), COALESCE(status, ''),
                   COALESCE(summary, ''), COALESCE(priority, ''), COALESCE(route_bucket, ''),
                   active_flag, COALESCE(updated_at, ''), COALESCE(extras_json, '{}'),
                   COALESCE(due_date, ''), COALESCE(assignee, ''), COALESCE(project_key, '')
            FROM issue_current
            WHERE client = ? AND account = ?;
            """,
            (client, account),
        )
    )
    issues_by_key = {}
    issues_by_id = {}
    for row in current_rows:
        item = {
            "issue_key": row[0],
            "issue_id": row[1],
            "issue_type": row[2],
            "status": row[3],
            "summary": row[4],
            "priority": row[5],
            "route_bucket": row[6],
            "active_flag": int(row[7] or 0),
            "updated_at": row[8],
            "extras": parse_json_dict(row[9]),
            "due_date": row[10],
            "assignee": row[11],
            "project_key": row[12],
        }
        issues_by_key[item["issue_key"]] = item
        if item["issue_id"]:
            issues_by_id[item["issue_id"]] = item

    link_rows = list(
        conn.execute(
            """
            SELECT src.issue_key, src.issue_type, src.status, src.summary, COALESCE(src.priority, ''),
                   COALESCE(src.route_bucket, ''), src.active_flag, COALESCE(src.updated_at, ''),
                   COALESCE(src.extras_json, '{}'),
                   il.link_direction, il.link_type, il.target_value,
                   COALESCE(il.source_column, ''), COALESCE(il.target_issue_key_hint, ''),
                   COALESCE(il.target_issue_id_hint, '')
            FROM issue_current src
            JOIN issue_link il
              ON il.client = src.client
             AND il.account = src.account
             AND il.issue_key = src.issue_key
             AND il.batch_id = src.last_seen_batch_id
            WHERE src.client = ? AND src.account = ?
            ORDER BY src.issue_key, il.link_type, il.target_value;
            """,
            (client, account),
        )
    )

    bridge_path = os.path.join(
        consumer_dir, f"issue_relationship_bridge_{safe_token(client)}_{safe_token(account)}.csv"
    )
    summary_path = os.path.join(
        consumer_dir, f"relationship_summary_by_type_{safe_token(client)}_{safe_token(account)}.csv"
    )
    cr_rollup_path = os.path.join(
        consumer_dir, f"change_request_dependency_rollup_{safe_token(client)}_{safe_token(account)}.csv"
    )
    raid_rollup_path = os.path.join(
        consumer_dir, f"raid_dependency_rollup_{safe_token(client)}_{safe_token(account)}.csv"
    )
    orphan_defects_path = os.path.join(
        consumer_dir, f"orphan_critical_defects_{safe_token(client)}_{safe_token(account)}.csv"
    )
    control_tower_path = os.path.join(
        consumer_dir, f"control_tower_priority_queue_{safe_token(client)}_{safe_token(account)}.csv"
    )
    critical_path_rollup_path = os.path.join(
        consumer_dir, f"critical_path_chain_rollup_{safe_token(client)}_{safe_token(account)}.csv"
    )

    relationship_summary = Counter()
    cr_rollups = {}
    raid_rollups = {}
    defect_keys_linked_to_governance = set()
    issue_link_metrics = defaultdict(lambda: {"link_count": 0, "unresolved_link_count": 0, "resolved_link_count": 0})
    resolved_edges = set()

    with open(bridge_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(
            [
                "source_issue_key",
                "source_issue_type",
                "source_route_bucket",
                "source_status",
                "source_priority",
                "source_summary",
                "source_team_name",
                "source_product_line",
                "link_direction",
                "link_type",
                "target_value",
                "target_issue_key",
                "target_issue_id",
                "target_issue_type",
                "target_route_bucket",
                "target_status",
                "target_priority",
                "target_summary",
                "target_team_name",
                "target_product_line",
                "resolved_flag",
                "source_column",
            ]
        )
        for row in link_rows:
            source_extras = parse_json_dict(row[8])
            target = resolve_link_target_issue(row[11], row[13], row[14], issues_by_key, issues_by_id)
            target_extras = target.get("extras", {}) if target else {}
            source_team = get_extra_value(source_extras, ["Team Name", "Team", "Customer Team", "Development Team"])
            source_product_line = get_extra_value(
                source_extras,
                ["Product Line", "Product Group", "Product"],
            )
            target_team = get_extra_value(target_extras, ["Team Name", "Team", "Customer Team", "Development Team"])
            target_product_line = get_extra_value(target_extras, ["Product Line", "Product Group", "Product"])
            target_route = target.get("route_bucket", "") if target else ""
            resolved_flag = 1 if target else 0
            source_metrics = issue_link_metrics[row[0]]
            source_metrics["link_count"] += 1
            if resolved_flag == 1:
                source_metrics["resolved_link_count"] += 1
                source_key = row[0]
                target_key = target.get("issue_key", "")
                if source_key and target_key and source_key != target_key:
                    edge = tuple(sorted([source_key, target_key]))
                    resolved_edges.add(edge)
            else:
                source_metrics["unresolved_link_count"] += 1
            writer.writerow(
                [
                    row[0],
                    row[1],
                    row[5],
                    row[2],
                    row[4],
                    row[3],
                    source_team,
                    source_product_line,
                    row[9],
                    row[10],
                    row[11],
                    target.get("issue_key", "") if target else "",
                    target.get("issue_id", "") if target else "",
                    target.get("issue_type", "") if target else "",
                    target_route,
                    target.get("status", "") if target else "",
                    target.get("priority", "") if target else "",
                    target.get("summary", "") if target else "",
                    target_team,
                    target_product_line,
                    resolved_flag,
                    row[12],
                ]
            )
            relationship_summary[(row[5], target_route or "external_or_unresolved", row[9], row[10], resolved_flag)] += 1

            source_issue = {
                "issue_key": row[0],
                "issue_type": row[1],
                "status": row[2],
                "summary": row[3],
                "priority": row[4],
                "route_bucket": row[5],
                "active_flag": int(row[6] or 0),
                "updated_at": row[7],
                "extras": source_extras,
            }
            pairs = []
            if target:
                if is_defect_issue(source_issue["issue_type"], source_issue["route_bucket"]) and target_route in ("change", "raid"):
                    pairs.append((source_issue, target))
                if is_defect_issue(target.get("issue_type", ""), target_route) and source_issue["route_bucket"] in ("change", "raid"):
                    pairs.append((target, source_issue))
            for defect_issue, governance_issue in pairs:
                defect_keys_linked_to_governance.add(defect_issue["issue_key"])
                aggregate = cr_rollups if governance_issue["route_bucket"] == "change" else raid_rollups
                entry = aggregate.setdefault(
                    governance_issue["issue_key"],
                    {
                        "issue_key": governance_issue["issue_key"],
                        "issue_type": governance_issue["issue_type"],
                        "status": governance_issue["status"],
                        "priority": governance_issue["priority"],
                        "summary": governance_issue["summary"],
                        "linked_defects": set(),
                        "open_linked_defects": set(),
                        "linked_p1_p2_defects": set(),
                        "p1_defects": set(),
                        "p2_defects": set(),
                        "link_types": set(),
                        "defect_statuses": set(),
                        "defect_bug_types": set(),
                        "most_recent_defect_update": "",
                        "worst_priority_rank": 0,
                        "worst_priority_label": "",
                    },
                )
                entry["linked_defects"].add(defect_issue["issue_key"])
                if int(defect_issue.get("active_flag", 0)) == 1:
                    entry["open_linked_defects"].add(defect_issue["issue_key"])
                defect_priority = defect_issue.get("priority", "")
                defect_rank = priority_sort_rank(defect_priority)
                if defect_rank >= 3:
                    entry["linked_p1_p2_defects"].add(defect_issue["issue_key"])
                if defect_rank == 4:
                    entry["p1_defects"].add(defect_issue["issue_key"])
                elif defect_rank == 3:
                    entry["p2_defects"].add(defect_issue["issue_key"])
                entry["link_types"].add(row[10])
                if defect_issue.get("status", ""):
                    entry["defect_statuses"].add(defect_issue["status"])
                bug_type = get_extra_value(defect_issue.get("extras", {}), ["Bug Type"])
                if bug_type:
                    entry["defect_bug_types"].add(bug_type)
                defect_updated = defect_issue.get("updated_at", "")
                current_latest = parse_jira_datetime(entry["most_recent_defect_update"]) if entry["most_recent_defect_update"] else None
                defect_updated_ts = parse_jira_datetime(defect_updated) if defect_updated else None
                if defect_updated and (current_latest is None or (defect_updated_ts and defect_updated_ts > current_latest)):
                    entry["most_recent_defect_update"] = defect_updated
                if defect_rank > entry["worst_priority_rank"]:
                    entry["worst_priority_rank"] = defect_rank
                    entry["worst_priority_label"] = defect_priority

    with open(summary_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(["source_route_bucket", "target_route_bucket", "link_direction", "link_type", "resolved_flag", "relationship_count"])
        for key in sorted(relationship_summary.keys()):
            writer.writerow([key[0], key[1], key[2], key[3], key[4], relationship_summary[key]])

    def write_rollup(path, entries):
        with open(path, "w", encoding="utf-8", newline="") as out_file:
            writer = csv.writer(out_file)
            writer.writerow(
                [
                    "issue_key",
                    "issue_type",
                    "status",
                    "priority",
                    "summary",
                    "linked_defect_count",
                    "open_linked_defect_count",
                    "linked_p1_p2_defect_count",
                    "linked_p1_count",
                    "linked_p2_count",
                    "worst_linked_defect_priority",
                    "most_recent_defect_update",
                    "link_types",
                    "defect_statuses",
                    "defect_bug_types",
                    "linked_defect_keys",
                ]
            )
            for issue_key in sorted(entries.keys()):
                entry = entries[issue_key]
                writer.writerow(
                    [
                        entry["issue_key"],
                        entry["issue_type"],
                        entry["status"],
                        entry["priority"],
                        entry["summary"],
                        len(entry["linked_defects"]),
                        len(entry["open_linked_defects"]),
                        len(entry["linked_p1_p2_defects"]),
                        len(entry["p1_defects"]),
                        len(entry["p2_defects"]),
                        entry["worst_priority_label"],
                        entry["most_recent_defect_update"],
                        "; ".join(sorted(entry["link_types"])),
                        "; ".join(sorted(entry["defect_statuses"])),
                        "; ".join(sorted(entry["defect_bug_types"])),
                        "; ".join(sorted(entry["linked_defects"])),
                    ]
                )

    write_rollup(cr_rollup_path, cr_rollups)
    write_rollup(raid_rollup_path, raid_rollups)

    with open(orphan_defects_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(
            [
                "issue_key",
                "issue_type",
                "status",
                "priority",
                "summary",
                "team_name",
                "product_line",
                "bug_type",
                "updated_at",
            ]
        )
        for issue in sorted(issues_by_key.values(), key=lambda item: item["issue_key"]):
            if not is_defect_issue(issue["issue_type"], issue["route_bucket"]):
                continue
            if int(issue.get("active_flag", 0)) != 1:
                continue
            if priority_sort_rank(issue.get("priority", "")) < 3:
                continue
            if issue["issue_key"] in defect_keys_linked_to_governance:
                continue
            extras = issue.get("extras", {})
            writer.writerow(
                [
                    issue["issue_key"],
                    issue["issue_type"],
                    issue["status"],
                    issue["priority"],
                    issue["summary"],
                    get_extra_value(extras, ["Team Name", "Team", "Customer Team", "Development Team"]),
                    get_extra_value(extras, ["Product Line", "Product Group", "Product"]),
                    get_extra_value(extras, ["Bug Type"]),
                    issue["updated_at"],
                ]
            )

    graph = defaultdict(set)
    for left, right in resolved_edges:
        graph[left].add(right)
        graph[right].add(left)

    visited = set()
    chain_rows = []
    today = utc_now().date()

    for issue_key in sorted(graph.keys()):
        if issue_key in visited:
            continue
        stack = [issue_key]
        component = []
        while stack:
            current = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            component.append(current)
            for neighbor in graph.get(current, set()):
                if neighbor not in visited:
                    stack.append(neighbor)

        if len(component) < 2:
            continue

        component_items = [issues_by_key.get(key) for key in component if key in issues_by_key]
        component_items = [item for item in component_items if item]
        if len(component_items) < 2:
            continue

        route_counts = Counter(normalize_name(item.get("route_bucket", "")) or "unknown" for item in component_items)
        has_governance = any(route in route_counts for route in ("change", "raid", "agile"))
        if not has_governance:
            continue

        active_items = [item for item in component_items if int(item.get("active_flag", 0)) == 1]
        defect_items = [item for item in component_items if is_defect_issue(item.get("issue_type", ""), item.get("route_bucket", ""))]
        open_defects = [item for item in defect_items if int(item.get("active_flag", 0)) == 1]
        open_p1p2_defects = [item for item in open_defects if priority_sort_rank(item.get("priority", "")) >= 3]

        min_days_to_due = None
        earliest_due_date = ""
        overdue_issue_count = 0
        for item in active_items:
            due_dt = parse_jira_datetime(item.get("due_date", ""))
            if not due_dt:
                continue
            delta_days = (due_dt.date() - today).days
            if min_days_to_due is None or delta_days < min_days_to_due:
                min_days_to_due = delta_days
                earliest_due_date = item.get("due_date", "")
            if delta_days < 0:
                overdue_issue_count += 1

        total_unresolved_links = sum(int(issue_link_metrics.get(item.get("issue_key", ""), {}).get("unresolved_link_count", 0)) for item in component_items)
        total_links = sum(int(issue_link_metrics.get(item.get("issue_key", ""), {}).get("link_count", 0)) for item in component_items)
        worst_priority_rank = 0
        worst_priority_label = ""
        for item in component_items:
            rank = priority_sort_rank(item.get("priority", ""))
            if rank > worst_priority_rank:
                worst_priority_rank = rank
                worst_priority_label = item.get("priority", "")

        score = 0
        drivers = []
        if worst_priority_rank == 4:
            score += 20
            drivers.append("Contains P1 item")
        elif worst_priority_rank == 3:
            score += 12
            drivers.append("Contains P2 item")
        if overdue_issue_count > 0:
            score += 15
            drivers.append(f"{overdue_issue_count} overdue active issue(s)")
        if min_days_to_due is not None and min_days_to_due >= 0 and min_days_to_due <= 7:
            score += 8
            drivers.append(f"Nearest due in {min_days_to_due} day(s)")
        if total_unresolved_links > 0:
            score += 10
            drivers.append(f"{total_unresolved_links} unresolved link(s)")
        if len(open_p1p2_defects) > 0:
            score += 12
            drivers.append(f"{len(open_p1p2_defects)} open linked P1/P2 defect(s)")

        status_mix = Counter(item.get("status", "") for item in active_items if item.get("status", ""))
        recommended_action = "Review dependency chain and coordinate cross-team updates."
        if total_unresolved_links > 0:
            recommended_action = "Resolve unresolved links and confirm owner-level dependency mapping."
        elif overdue_issue_count > 0:
            recommended_action = "Escalate chain recovery plan and rebaseline delivery expectations."
        elif len(open_p1p2_defects) > 0:
            recommended_action = "Prioritize open P1/P2 defects affecting this chain before approvals."

        route_mix = "; ".join(f"{k}:{route_counts[k]}" for k in sorted(route_counts.keys()))
        governance_keys = sorted(
            item.get("issue_key", "")
            for item in component_items
            if normalize_name(item.get("route_bucket", "")) in ("change", "raid", "agile")
        )
        defect_keys = sorted(item.get("issue_key", "") for item in defect_items)
        chain_rows.append(
            [
                "",  # chain_id placeholder
                score,
                len(component_items),
                len(active_items),
                route_mix,
                "; ".join(sorted(item.get("issue_key", "") for item in component_items)),
                "; ".join(governance_keys),
                "; ".join(defect_keys),
                len(open_defects),
                len(open_p1p2_defects),
                worst_priority_label,
                earliest_due_date,
                "" if min_days_to_due is None else min_days_to_due,
                overdue_issue_count,
                total_unresolved_links,
                total_links,
                "; ".join(f"{k}:{status_mix[k]}" for k in sorted(status_mix.keys())),
                "; ".join(drivers),
                recommended_action,
            ]
        )

    chain_rows.sort(
        key=lambda row: (
            -int(row[1] or 0),
            -int(row[14] or 0),
            -int(row[13] or 0),
            row[5],
        )
    )
    with open(critical_path_rollup_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(
            [
                "chain_id",
                "priority_score",
                "issue_count",
                "active_issue_count",
                "route_mix",
                "issue_keys",
                "governance_issue_keys",
                "defect_issue_keys",
                "open_defect_count",
                "open_p1_p2_defect_count",
                "worst_priority",
                "earliest_due_date",
                "min_days_to_due",
                "overdue_issue_count",
                "unresolved_link_count",
                "total_link_count",
                "active_status_mix",
                "score_drivers",
                "recommended_action",
            ]
        )
        for index, row in enumerate(chain_rows, start=1):
            row[0] = f"CHAIN-{index:04d}"
            writer.writerow(row)

    if bool(control_tower_cfg.get("enabled", True)):
        score_weights = control_tower_cfg.get("score_weights", {})
        due_soon_days = int(control_tower_cfg.get("due_soon_days", 7))
        volatility_window_days = int(control_tower_cfg.get("volatility_window_days", 21))
        volatility_threshold = int(control_tower_cfg.get("volatility_transition_threshold", 3))
        max_rows = int(control_tower_cfg.get("max_rows", 300))
        focus_routes = {normalize_name(x) for x in control_tower_cfg.get("focus_routes", [])}
        required_link_by_route_raw = control_tower_cfg.get("required_link_by_route", {})
        required_link_by_route = {
            normalize_name(key): int(value)
            for key, value in required_link_by_route_raw.items()
        }
        active_delivery_status_tokens = [
            normalize_name(token)
            for token in control_tower_cfg.get("active_delivery_status_contains", [])
            if normalize_name(token)
        ]
        active_delivery_status_by_route_cfg = control_tower_cfg.get("active_delivery_status_by_route", {})
        active_delivery_status_by_route = {}
        for route_name, status_list in active_delivery_status_by_route_cfg.items():
            route_norm = normalize_name(route_name)
            if not route_norm:
                continue
            active_delivery_status_by_route[route_norm] = [
                normalize_name(token) for token in status_list if normalize_name(token)
            ]
        active_delivery_status_by_issue_type_cfg = control_tower_cfg.get("active_delivery_status_by_issue_type", {})
        active_delivery_status_by_issue_type = {}
        for issue_type_name, status_list in active_delivery_status_by_issue_type_cfg.items():
            issue_type_norm = normalize_name(issue_type_name)
            if not issue_type_norm:
                continue
            active_delivery_status_by_issue_type[issue_type_norm] = [
                normalize_name(token) for token in status_list if normalize_name(token)
            ]

        volatility_cutoff = (utc_now() - dt.timedelta(days=volatility_window_days)).isoformat()
        volatility_counts = {
            row[0]: int(row[1] or 0)
            for row in conn.execute(
                """
                SELECT issue_key, COUNT(*) AS transition_count
                FROM issue_status_transition
                WHERE client = ? AND account = ? AND transition_at_utc >= ?
                GROUP BY issue_key;
                """,
                (client, account, volatility_cutoff),
            )
        }

        status_rule_counts = {
            row[0]: int(row[1] or 0)
            for row in conn.execute(
                """
                SELECT hf.issue_key, COUNT(*) AS finding_count
                FROM hygiene_finding hf
                JOIN issue_current ic
                  ON ic.client = hf.client
                 AND ic.account = hf.account
                 AND ic.issue_key = hf.issue_key
                WHERE hf.client = ? AND hf.account = ?
                  AND hf.batch_id = ic.last_seen_batch_id
                  AND hf.finding_type IN ('status_required_field_missing', 'unknown_status_in_workflow', 'status_jump_detected')
                GROUP BY hf.issue_key;
                """,
                (client, account),
            )
        }

        sla_breach_flags = {
            row[0]: int(row[1] or 0)
            for row in conn.execute(
                """
                SELECT sl.issue_key, MAX(COALESCE(sl.breach_flag, 0)) AS breach_flag
                FROM issue_sla_snapshot sl
                JOIN issue_current ic
                  ON ic.client = sl.client
                 AND ic.account = sl.account
                 AND ic.issue_key = sl.issue_key
                WHERE sl.client = ? AND sl.account = ?
                  AND sl.batch_id = ic.last_seen_batch_id
                GROUP BY sl.issue_key;
                """,
                (client, account),
            )
        }

        open_p1p2_linked_defect_counts = {}
        for aggregate in [cr_rollups, raid_rollups]:
            for issue_key, entry in aggregate.items():
                open_p1p2_count = len(entry["open_linked_defects"].intersection(entry["linked_p1_p2_defects"]))
                if open_p1p2_count > 0:
                    open_p1p2_linked_defect_counts[issue_key] = open_p1p2_count

        queue_rows = []
        today = utc_now().date()
        for issue in issues_by_key.values():
            if int(issue.get("active_flag", 0)) != 1:
                continue
            route = normalize_name(issue.get("route_bucket", ""))
            if focus_routes and route not in focus_routes:
                continue

            issue_key = issue.get("issue_key", "")
            issue_type_text = normalize_name(issue.get("issue_type", ""))
            status_text = normalize_name(issue.get("status", ""))
            link_metrics = issue_link_metrics.get(issue_key, {"link_count": 0, "resolved_link_count": 0, "unresolved_link_count": 0})
            min_required_links = int(required_link_by_route.get(route, 0))
            volatility_count = int(volatility_counts.get(issue_key, 0))
            status_rule_count = int(status_rule_counts.get(issue_key, 0))
            sla_breach_flag = int(sla_breach_flags.get(issue_key, 0))
            open_p1p2_linked_defects = int(open_p1p2_linked_defect_counts.get(issue_key, 0))

            due_date_raw = issue.get("due_date", "")
            due_dt = parse_jira_datetime(due_date_raw)
            days_to_due = ""
            overdue_days = 0
            if due_dt:
                days_to_due = (due_dt.date() - today).days
                if days_to_due < 0:
                    overdue_days = abs(days_to_due)

            score = 0
            reasons = []
            priority_rank = priority_sort_rank(issue.get("priority", ""))
            if priority_rank == 4:
                score += int(score_weights.get("p1_priority", 20))
                reasons.append("P1 priority")
            elif priority_rank == 3:
                score += int(score_weights.get("p2_priority", 12))
                reasons.append("P2 priority")

            if overdue_days > 0:
                score += int(score_weights.get("overdue", 15))
                reasons.append(f"Overdue by {overdue_days} day(s)")
            elif isinstance(days_to_due, int) and days_to_due <= due_soon_days:
                score += int(score_weights.get("due_soon", 8))
                reasons.append(f"Due in {days_to_due} day(s)")

            if sla_breach_flag == 1:
                score += int(score_weights.get("sla_breach", 12))
                reasons.append("SLA breach")

            if min_required_links > 0 and int(link_metrics["link_count"]) < min_required_links:
                score += int(score_weights.get("missing_required_links", 14))
                reasons.append(
                    f"Relationship gap: {link_metrics['link_count']} link(s), requires {min_required_links}+"
                )

            if int(link_metrics["unresolved_link_count"]) > 0:
                score += int(score_weights.get("unresolved_links", 10))
                reasons.append(f"{link_metrics['unresolved_link_count']} unresolved link(s)")

            if volatility_count >= volatility_threshold:
                score += int(score_weights.get("volatility", 10))
                reasons.append(f"{volatility_count} status transitions in {volatility_window_days}d")

            if status_rule_count > 0:
                score += int(score_weights.get("status_rule_findings", 8))
                reasons.append(f"{status_rule_count} status-rule finding(s)")

            if route == "change" and "ready for ccb" in status_text and open_p1p2_linked_defects > 0:
                score += int(score_weights.get("ready_for_ccb_with_open_p1p2_defects", 12))
                reasons.append(f"Ready for CCB with {open_p1p2_linked_defects} open linked P1/P2 defect(s)")

            status_tokens_for_issue = (
                active_delivery_status_by_issue_type.get(issue_type_text)
                or active_delivery_status_by_route.get(route)
                or active_delivery_status_tokens
            )
            is_active_delivery_status = 1 if any(token in status_text for token in status_tokens_for_issue) else 0
            relationship_exception_flag = 0
            if is_active_delivery_status == 1:
                if min_required_links > 0 and int(link_metrics["link_count"]) < min_required_links:
                    relationship_exception_flag = 1
                elif int(link_metrics["unresolved_link_count"]) > 0:
                    relationship_exception_flag = 1

            if score <= 0:
                continue

            recommended_action = "Review dependency and status context."
            if min_required_links > 0 and int(link_metrics["link_count"]) < min_required_links:
                recommended_action = "Add/confirm parent and linked issues before progression."
            elif int(link_metrics["unresolved_link_count"]) > 0:
                recommended_action = "Resolve link targets and validate impacted workstreams."
            elif route == "change" and "ready for ccb" in status_text and open_p1p2_linked_defects > 0:
                recommended_action = "Reconcile linked defects before CCB approval."
            elif sla_breach_flag == 1:
                recommended_action = "Recover schedule posture and refresh owner commitments."

            queue_rows.append(
                [
                    issue_key,
                    issue.get("issue_type", ""),
                    issue.get("route_bucket", ""),
                    issue.get("status", ""),
                    issue.get("priority", ""),
                    issue.get("summary", ""),
                    issue.get("assignee", ""),
                    issue.get("project_key", ""),
                    due_date_raw,
                    issue.get("updated_at", ""),
                    score,
                    "; ".join(reasons),
                    link_metrics["link_count"],
                    link_metrics["resolved_link_count"],
                    link_metrics["unresolved_link_count"],
                    min_required_links,
                    open_p1p2_linked_defects,
                    sla_breach_flag,
                    volatility_count,
                    status_rule_count,
                    days_to_due,
                    is_active_delivery_status,
                    relationship_exception_flag,
                    recommended_action,
                ]
            )

        queue_rows.sort(
            key=lambda row: (
                -int(row[10] or 0),
                -(abs(int(row[20])) if isinstance(row[20], int) and int(row[20]) < 0 else 0),
                -int(row[14] or 0),
                -int(row[16] or 0),
                row[0],
            )
        )

        with open(control_tower_path, "w", encoding="utf-8", newline="") as out_file:
            writer = csv.writer(out_file)
            writer.writerow(
                [
                    "issue_key",
                    "issue_type",
                    "route_bucket",
                    "status",
                    "priority",
                    "summary",
                    "assignee",
                    "project_key",
                    "due_date",
                    "updated_at",
                    "priority_score",
                    "score_drivers",
                    "link_count",
                    "resolved_link_count",
                    "unresolved_link_count",
                    "required_min_links",
                    "open_linked_p1_p2_defect_count",
                    "sla_breach_flag",
                    f"status_transitions_{volatility_window_days}d",
                    "status_rule_finding_count",
                    "days_to_due",
                    "active_delivery_status_flag",
                    "relationship_integrity_exception_flag",
                    "recommended_action",
                ]
            )
            for row in queue_rows[:max_rows]:
                writer.writerow(row)

    return {
        "issue_relationship_bridge": bridge_path,
        "relationship_summary_by_type": summary_path,
        "change_request_dependency_rollup": cr_rollup_path,
        "raid_dependency_rollup": raid_rollup_path,
        "orphan_critical_defects": orphan_defects_path,
        "critical_path_chain_rollup": critical_path_rollup_path,
        "control_tower_priority_queue": control_tower_path,
    }


def write_consumer_outputs(conn, root, client, account, route_rules):
    consumer_dir = os.path.join(root, "outputs", "consumer")
    os.makedirs(consumer_dir, exist_ok=True)

    active_worklist_path = os.path.join(
        consumer_dir, f"active_worklist_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(active_worklist_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(
            [
                "issue_key",
                "issue_type",
                "route_bucket",
                "status",
                "summary",
                "project_key",
                "updated_at",
                "resolved_at",
            ]
        )
        for row in conn.execute(
            """
            SELECT issue_key, issue_type, status, summary, project_key, updated_at, resolved_at
            FROM issue_current
            WHERE client = ? AND account = ? AND active_flag = 1
            ORDER BY updated_at DESC, issue_key;
            """,
            (client, account),
        ):
            writer.writerow([row[0], row[1], classify_issue_route(row[1], route_rules), row[2], row[3], row[4], row[5], row[6]])

    route_snapshot_path = os.path.join(
        consumer_dir, f"route_snapshot_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(route_snapshot_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(["route_bucket", "issue_count", "active_count", "inactive_count"])
        route_totals = defaultdict(lambda: {"issue_count": 0, "active_count": 0, "inactive_count": 0})
        for row in conn.execute(
            """
            SELECT issue_type, active_flag
            FROM issue_current
            WHERE client = ? AND account = ?;
            """,
            (client, account),
        ):
            route_bucket = classify_issue_route(row[0], route_rules)
            bucket = route_totals[route_bucket]
            bucket["issue_count"] += 1
            if int(row[1]) == 1:
                bucket["active_count"] += 1
            else:
                bucket["inactive_count"] += 1
        for route_name in sorted(route_totals.keys()):
            bucket = route_totals[route_name]
            writer.writerow([route_name, bucket["issue_count"], bucket["active_count"], bucket["inactive_count"]])

    daily_change_path = os.path.join(
        consumer_dir, f"daily_change_trend_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(daily_change_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(["change_date_utc", "change_type", "change_count"])
        for row in conn.execute(
            """
            SELECT substr(changed_at_utc, 1, 10) AS change_date_utc, change_type, COUNT(*)
            FROM issue_change
            WHERE client = ? AND account = ?
            GROUP BY substr(changed_at_utc, 1, 10), change_type
            ORDER BY change_date_utc DESC, change_type;
            """,
            (client, account),
        ):
            writer.writerow(row)

    status_workflow_path = os.path.join(
        consumer_dir, f"status_workflow_summary_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(status_workflow_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(["issue_type", "from_status", "to_status", "transition_count", "last_transition_utc"])
        for row in conn.execute(
            """
            SELECT ic.issue_type, ist.from_status, ist.to_status, COUNT(*) AS transition_count, MAX(ist.transition_at_utc)
            FROM issue_status_transition ist
            JOIN issue_current ic
              ON ic.client = ist.client
             AND ic.account = ist.account
             AND ic.issue_key = ist.issue_key
            WHERE ist.client = ? AND ist.account = ?
            GROUP BY ic.issue_type, ist.from_status, ist.to_status
            ORDER BY transition_count DESC, ic.issue_type;
            """,
            (client, account),
        ):
            writer.writerow(row)

    return {
        "active_worklist": active_worklist_path,
        "route_snapshot": route_snapshot_path,
        "daily_change_trend": daily_change_path,
        "status_workflow_summary": status_workflow_path,
    }


def write_sla_and_hygiene_outputs(conn, root, client, account, batch_id, status_dwell_cfg):
    consumer_dir = os.path.join(root, "outputs", "consumer")
    os.makedirs(consumer_dir, exist_ok=True)

    sla_summary_path = os.path.join(
        consumer_dir, f"status_sla_summary_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(sla_summary_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(["route_bucket", "priority", "issue_count", "breach_count"])
        for row in conn.execute(
            """
            SELECT route_bucket, COALESCE(priority, ''), COUNT(*) AS issue_count, SUM(breach_flag) AS breach_count
            FROM issue_sla_snapshot
            WHERE client = ? AND account = ? AND batch_id = ?
            GROUP BY route_bucket, COALESCE(priority, '')
            ORDER BY route_bucket, priority;
            """,
            (client, account, batch_id),
        ):
            writer.writerow(row)

    sla_breach_path = os.path.join(
        consumer_dir, f"status_sla_breaches_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(sla_breach_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(
            [
                "issue_key",
                "issue_type",
                "route_bucket",
                "status",
                "priority",
                "open_age_days",
                "stale_days_since_update",
                "overdue_days",
                "open_age_threshold_days",
                "stale_threshold_days",
            ]
        )
        for row in conn.execute(
            """
            SELECT issue_key, issue_type, route_bucket, status, priority, open_age_days, stale_days_since_update,
                   overdue_days, open_age_threshold_days, stale_threshold_days
            FROM issue_sla_snapshot
            WHERE client = ? AND account = ? AND batch_id = ? AND breach_flag = 1
            ORDER BY route_bucket, priority, issue_key;
            """,
            (client, account, batch_id),
        ):
            writer.writerow(row)

    dwell_watchlist_path = os.path.join(
        consumer_dir, f"status_dwell_watchlist_{safe_token(client)}_{safe_token(account)}.csv"
    )
    dwell_rows = []
    if bool(status_dwell_cfg.get("enabled", True)):
        threshold_by_type = {
            normalize_name(k): int(v)
            for k, v in (status_dwell_cfg.get("threshold_days_by_issue_type", {}) or {}).items()
        }
        threshold_by_route = {
            normalize_name(k): int(v)
            for k, v in (status_dwell_cfg.get("threshold_days_by_route", {}) or {}).items()
        }
        default_threshold = int(status_dwell_cfg.get("default_threshold_days", 21))
        max_rows = int(status_dwell_cfg.get("max_rows", 400))
        now_ts = utc_now()
        issue_rows = list(
            conn.execute(
                """
                SELECT ic.issue_key,
                       COALESCE(ic.issue_type, ''),
                       COALESCE(ic.route_bucket, ''),
                       COALESCE(ic.status, ''),
                       COALESCE(ic.priority, ''),
                       COALESCE(ic.updated_at, ''),
                       (
                           SELECT MAX(ist.transition_at_utc)
                           FROM issue_status_transition ist
                           WHERE ist.client = ic.client
                             AND ist.account = ic.account
                             AND ist.issue_key = ic.issue_key
                             AND lower(trim(COALESCE(ist.to_status, ''))) = lower(trim(COALESCE(ic.status, '')))
                       ) AS status_since_utc
                FROM issue_current ic
                WHERE ic.client = ? AND ic.account = ? AND ic.active_flag = 1;
                """,
                (client, account),
            )
        )
        for row in issue_rows:
            issue_key = row[0]
            issue_type = row[1]
            route_bucket = row[2]
            status_value = row[3]
            priority = row[4]
            updated_at = row[5]
            status_since_utc = row[6] or updated_at
            status_since_dt = parse_jira_datetime(status_since_utc)
            if not status_since_dt:
                continue

            type_norm = normalize_name(issue_type)
            route_norm = normalize_name(route_bucket)
            threshold_days = threshold_by_type.get(type_norm, threshold_by_route.get(route_norm, default_threshold))
            dwell_days = max(0, int((now_ts - status_since_dt).total_seconds() // 86400))
            stuck_flag = 1 if dwell_days > threshold_days else 0
            at_risk_flag = 1 if (stuck_flag == 1 or dwell_days >= max(0, threshold_days - 2)) else 0
            severity = ""
            if stuck_flag:
                severity = "high" if dwell_days >= (threshold_days * 2) else "medium"
            recommended_action = "Monitor."
            if at_risk_flag:
                recommended_action = "Confirm next status transition date and validate dependency readiness."
            if stuck_flag:
                recommended_action = (
                    "Hold owner-level triage: confirm blocker, update plan, and set next transition target date."
                )
            priority_rank = priority_sort_rank(priority)
            if at_risk_flag == 0 and priority_rank < 3:
                continue
            dwell_rows.append(
                [
                    issue_key,
                    issue_type,
                    route_bucket,
                    status_value,
                    priority,
                    status_since_utc,
                    dwell_days,
                    threshold_days,
                    at_risk_flag,
                    stuck_flag,
                    severity,
                    recommended_action,
                ]
            )

        dwell_rows.sort(key=lambda item: (-item[9], -item[8], -priority_sort_rank(item[4]), -item[6], item[0]))
        dwell_rows = dwell_rows[:max_rows]

    with open(dwell_watchlist_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(
            [
                "issue_key",
                "issue_type",
                "route_bucket",
                "status",
                "priority",
                "status_since_utc",
                "status_dwell_days",
                "status_dwell_threshold_days",
                "at_risk_flag",
                "stuck_flag",
                "severity",
                "recommended_action",
            ]
        )
        for row in dwell_rows:
            writer.writerow(row)

    hygiene_by_team_path = os.path.join(
        consumer_dir, f"hygiene_findings_by_team_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(hygiene_by_team_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(["owner_hint", "finding_type", "severity", "issue_count"])
        for row in conn.execute(
            """
            SELECT owner_hint, finding_type, severity, COUNT(*) AS issue_count
            FROM hygiene_finding
            WHERE client = ? AND account = ? AND batch_id = ?
            GROUP BY owner_hint, finding_type, severity
            ORDER BY severity DESC, issue_count DESC;
            """,
            (client, account, batch_id),
        ):
            writer.writerow(row)

    hygiene_summary_path = os.path.join(
        consumer_dir, f"hygiene_findings_summary_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(hygiene_summary_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(["finding_type", "severity", "issue_count"])
        for row in conn.execute(
            """
            SELECT finding_type, severity, COUNT(*) AS issue_count
            FROM hygiene_finding
            WHERE client = ? AND account = ? AND batch_id = ?
            GROUP BY finding_type, severity
            ORDER BY severity DESC, issue_count DESC;
            """,
            (client, account, batch_id),
        ):
            writer.writerow(row)

    decision_register_path = os.path.join(
        consumer_dir, f"decision_register_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(decision_register_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(
            [
                "issue_key",
                "issue_type",
                "status",
                "summary",
                "decision_category",
                "impact",
                "type",
                "due_date",
                "owner",
                "missing_required_fields",
            ]
        )
        for row in conn.execute(
            """
            SELECT issue_key, issue_type, status, summary, due_date, assignee, extras_json
            FROM issue_current
            WHERE client = ? AND account = ? AND lower(issue_type) LIKE '%decision%'
            ORDER BY issue_key;
            """,
            (client, account),
        ):
            extras = json.loads(row[6] or "{}")
            impact = extras.get("Custom field (Impact)", "")
            type_field = extras.get("Custom field (Type)", "")
            summary_lower = (row[3] or "").lower()
            decision_category = (
                "KDD" if any(k in summary_lower for k in ("kdd", "key design decision", "architecture decision")) else "RAID Decision"
            )
            missing = []
            if not row[3]:
                missing.append("summary")
            if not impact:
                missing.append("Custom field (Impact)")
            if not type_field:
                missing.append("Custom field (Type)")
            writer.writerow(
                [
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    decision_category,
                    impact,
                    type_field,
                    row[4],
                    row[5],
                    "; ".join(missing),
                ]
            )

    executive_dashboard_path = os.path.join(
        consumer_dir, f"executive_hygiene_dashboard_{safe_token(client)}_{safe_token(account)}.csv"
    )
    with open(executive_dashboard_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(
            [
                "issue_key",
                "issue_type",
                "route_bucket",
                "status",
                "priority",
                "owner_hint",
                "finding_type",
                "severity",
                "severity_rank",
                "open_age_days",
                "stale_days_since_update",
                "overdue_days",
                "detected_at_utc",
                "recommended_action",
                "details",
            ]
        )
        findings = list(
            conn.execute(
                """
                WITH current_issue AS (
                    SELECT issue_key, issue_type, status, priority, route_bucket, last_seen_batch_id
                    FROM issue_current
                    WHERE client = ? AND account = ?
                ),
                latest_finding AS (
                    SELECT hf.issue_key,
                           hf.finding_type,
                           hf.issue_type,
                           hf.route_bucket,
                           hf.owner_hint,
                           hf.severity,
                           hf.details,
                           hf.detected_at_utc,
                           hf.batch_id
                    FROM hygiene_finding hf
                    JOIN current_issue ci
                      ON ci.issue_key = hf.issue_key
                    WHERE hf.client = ? AND hf.account = ?
                      AND hf.batch_id = ci.last_seen_batch_id
                      AND hf.finding_id = (
                          SELECT MAX(hf2.finding_id)
                          FROM hygiene_finding hf2
                          WHERE hf2.client = hf.client
                            AND hf2.account = hf.account
                            AND hf2.issue_key = hf.issue_key
                            AND hf2.finding_type = hf.finding_type
                            AND hf2.batch_id = hf.batch_id
                      )
                ),
                latest_sla AS (
                    SELECT sl.issue_key,
                           sl.open_age_days,
                           sl.stale_days_since_update,
                           sl.overdue_days
                    FROM issue_sla_snapshot sl
                    JOIN current_issue ci
                      ON ci.issue_key = sl.issue_key
                    WHERE sl.client = ? AND sl.account = ?
                      AND sl.batch_id = ci.last_seen_batch_id
                      AND sl.snapshot_id = (
                          SELECT MAX(sl2.snapshot_id)
                          FROM issue_sla_snapshot sl2
                          WHERE sl2.client = sl.client
                            AND sl2.account = sl.account
                            AND sl2.issue_key = sl.issue_key
                            AND sl2.batch_id = sl.batch_id
                      )
                )
                SELECT lf.issue_key,
                       COALESCE(ci.issue_type, lf.issue_type),
                       COALESCE(ci.route_bucket, lf.route_bucket),
                       COALESCE(ci.status, ''),
                       COALESCE(ci.priority, ''),
                       COALESCE(lf.owner_hint, 'unassigned'),
                       lf.finding_type,
                       lf.severity,
                       CASE lower(lf.severity) WHEN 'high' THEN 3 WHEN 'medium' THEN 2 WHEN 'low' THEN 1 ELSE 0 END AS severity_rank,
                       ls.open_age_days,
                       ls.stale_days_since_update,
                       ls.overdue_days,
                       lf.detected_at_utc,
                       lf.details
                FROM latest_finding lf
                LEFT JOIN current_issue ci
                  ON ci.issue_key = lf.issue_key
                LEFT JOIN latest_sla ls
                  ON ls.issue_key = lf.issue_key
                ORDER BY severity_rank DESC, COALESCE(ls.overdue_days, 0) DESC, lf.detected_at_utc DESC, lf.issue_key;
                """,
                (client, account, client, account, client, account),
            )
        )
        for row in findings:
            finding_type = row[6] or ""
            recommended_action = "Review and update Jira item metadata."
            if finding_type == "sla_breach":
                recommended_action = "Prioritize remediation and update status/date fields."
            elif finding_type == "missing_due_date":
                recommended_action = "Assign a realistic due date and owner follow-up."
            elif finding_type == "status_jump_detected":
                recommended_action = "Confirm skipped statuses and add audit comment."
            elif finding_type == "unknown_status_in_workflow":
                recommended_action = "Align status value to approved workflow state."
            elif finding_type == "decision_missing_linkage":
                recommended_action = "Add linked RAIDs/CRs and impacted artifacts."
            elif finding_type == "decision_missing_required_fields":
                recommended_action = "Complete missing decision fields (impact/type/summary)."
            elif finding_type == "status_required_field_missing":
                recommended_action = "Fill required fields for current status state."
            elif finding_type == "potential_duplicate_summary":
                recommended_action = "Confirm duplicate and close/merge duplicate tickets."

            writer.writerow(
                [
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    row[4],
                    row[5],
                    finding_type,
                    row[7],
                    row[8],
                    row[9],
                    row[10],
                    row[11],
                    row[12],
                    recommended_action,
                    row[13],
                ]
            )

    return {
        "status_sla_summary": sla_summary_path,
        "status_sla_breaches": sla_breach_path,
        "status_dwell_watchlist": dwell_watchlist_path,
        "hygiene_findings_by_team": hygiene_by_team_path,
        "hygiene_findings_summary": hygiene_summary_path,
        "decision_register": decision_register_path,
        "executive_hygiene_dashboard": executive_dashboard_path,
    }


def write_volatility_and_reopen_outputs(conn, root, client, account, volatility_cfg):
    consumer_dir = os.path.join(root, "outputs", "consumer")
    os.makedirs(consumer_dir, exist_ok=True)

    volatility_watchlist_path = os.path.join(
        consumer_dir, f"volatility_and_reopen_watchlist_{safe_token(client)}_{safe_token(account)}.csv"
    )
    volatility_rows = []
    if bool(volatility_cfg.get("enabled", True)):
        volatility_window_days = int(volatility_cfg.get("volatility_window_days", 21))
        churn_threshold = int(volatility_cfg.get("churn_transition_threshold", 4))
        max_rows = int(volatility_cfg.get("max_rows", 400))
        severity_by_churn = {int(k): v for k, v in (volatility_cfg.get("severity_by_transition_count", {}) or {}).items()}

        volatility_cutoff = (utc_now() - dt.timedelta(days=volatility_window_days)).isoformat()

        churn_counts = {}
        for row in conn.execute(
            """
            SELECT issue_key, COUNT(*) AS transition_count
            FROM issue_status_transition
            WHERE client = ? AND account = ? AND transition_at_utc >= ?
            GROUP BY issue_key;
            """,
            (client, account, volatility_cutoff),
        ):
            churn_counts[row[0]] = int(row[1])

        issue_rows = list(
            conn.execute(
                """
                SELECT ic.issue_key, ic.issue_type, ic.route_bucket, ic.status, ic.priority, ic.active_flag
                FROM issue_current ic
                WHERE ic.client = ? AND ic.account = ?;
                """,
                (client, account),
            )
        )

        for row in issue_rows:
            issue_key = row[0]
            issue_type = row[1]
            route_bucket = row[2]
            status_value = row[3]
            priority = row[4]
            active_flag = int(row[5] or 0)

            churn_count = int(churn_counts.get(issue_key, 0))

            volatility_flag = 1 if churn_count >= churn_threshold else 0

            if volatility_flag == 0 and active_flag == 1 and priority_sort_rank(priority) < 3:
                continue

            churn_severity = ""
            for threshold in sorted(severity_by_churn.keys(), reverse=True):
                if churn_count >= threshold:
                    churn_severity = severity_by_churn[threshold]
                    break

            recommended_action = "Monitor."
            if volatility_flag == 1:
                recommended_action = "Review workflow gates: reduce status churn by clarifying approval/transition criteria."

            volatility_rows.append(
                [
                    issue_key,
                    issue_type,
                    route_bucket,
                    status_value,
                    priority,
                    churn_count,
                    churn_threshold,
                    volatility_flag,
                    churn_severity,
                    recommended_action,
                ]
            )

        volatility_rows.sort(key=lambda item: (-item[7], -item[5], -priority_sort_rank(item[4]), item[0]))
        volatility_rows = volatility_rows[:max_rows]

    with open(volatility_watchlist_path, "w", encoding="utf-8", newline="") as out_file:
        writer = csv.writer(out_file)
        writer.writerow(
            [
                "issue_key",
                "issue_type",
                "route_bucket",
                "status",
                "priority",
                "status_transition_count_21d",
                "churn_threshold",
                "volatility_flag",
                "severity",
                "recommended_action",
            ]
        )
        for row in volatility_rows:
            writer.writerow(row)

    return {
        "volatility_and_reopen_watchlist": volatility_watchlist_path,
    }


def insert_duplicate_hygiene_findings(conn, client, account, batch_id, run_ts, route_rules):
    duplicate_groups = list(
        conn.execute(
            """
            SELECT issue_type, project_key, lower(trim(summary)) AS summary_norm, COUNT(*) AS issue_count
            FROM issue_current
            WHERE client = ? AND account = ? AND active_flag = 1
              AND trim(COALESCE(summary, '')) <> ''
            GROUP BY issue_type, project_key, lower(trim(summary))
            HAVING COUNT(*) > 1;
            """,
            (client, account),
        )
    )
    inserted = 0
    for issue_type, project_key, summary_norm, issue_count in duplicate_groups:
        keys = [
            row[0]
            for row in conn.execute(
                """
                SELECT issue_key
                FROM issue_current
                WHERE client = ? AND account = ? AND active_flag = 1
                  AND issue_type = ? AND project_key = ? AND lower(trim(summary)) = ?
                ORDER BY issue_key;
                """,
                (client, account, issue_type, project_key, summary_norm),
            )
        ]
        for issue_key in keys:
            conn.execute(
                """
                INSERT INTO hygiene_finding(
                    client, account, batch_id, issue_key, issue_type, route_bucket, owner_hint,
                    finding_type, severity, details, detected_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, 'unassigned', 'potential_duplicate_summary', 'medium', ?, ?);
                """,
                (
                    client,
                    account,
                    batch_id,
                    issue_key,
                    issue_type,
                    classify_issue_route(issue_type, route_rules),
                    f"Potential duplicate summary in project {project_key}: '{summary_norm}' ({issue_count} active items).",
                    run_ts.isoformat(),
                ),
            )
            inserted += 1
    return inserted


def find_existing_hash_batch(conn, file_hash, client, account):
    cursor = conn.execute(
        """
        SELECT ib.batch_id
        FROM source_file sf
        JOIN ingest_batch ib ON ib.batch_id = sf.batch_id
        WHERE sf.file_hash = ?
          AND ib.client = ?
          AND ib.account = ?
          AND ib.status = 'completed'
          AND ib.mode IN ('ingest', 'reprocess')
        ORDER BY ib.batch_id DESC
        LIMIT 1;
        """,
        (file_hash, client, account),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def write_run_summary_logs(root, run_ts, mode, client, account, results, failures):
    status_counts = Counter()
    inserted_total = 0
    updated_total = 0
    unchanged_total = 0
    links_written_total = 0
    status_transitions_total = 0
    status_jump_findings_total = 0
    sla_breaches_total = 0
    hygiene_findings_total = 0
    for result in results:
        status_counts[result.get("status", "unknown")] += 1
        inserted_total += int(result.get("inserted", 0) or 0)
        updated_total += int(result.get("updated", 0) or 0)
        unchanged_total += int(result.get("unchanged", 0) or 0)
        links_written_total += int(result.get("links_written", 0) or 0)
        status_transitions_total += int(result.get("status_transitions_written", 0) or 0)
        status_jump_findings_total += int(result.get("status_jump_findings", 0) or 0)
        sla_breaches_total += int(result.get("sla_breaches", 0) or 0)
        hygiene_findings_total += int(result.get("hygiene_findings_written", 0) or 0)

    payload = {
        "run_timestamp_utc": run_ts.isoformat(),
        "run_date_utc": run_ts.strftime("%Y-%m-%d"),
        "mode": mode,
        "client": client,
        "account": account,
        "result_count": len(results),
        "failure_count": len(failures),
        "status_counts": dict(status_counts),
        "records": {
            "inserted_total": inserted_total,
            "updated_total": updated_total,
            "unchanged_total": unchanged_total,
            "links_written_total": links_written_total,
            "status_transitions_total": status_transitions_total,
            "status_jump_findings_total": status_jump_findings_total,
            "sla_breaches_total": sla_breaches_total,
            "hygiene_findings_total": hygiene_findings_total,
        },
    }

    logs_dir = os.path.join(root, "logs")
    run_file_path = os.path.join(logs_dir, f"run_summary_{to_utc_stamp(run_ts)}.json")
    write_json(run_file_path, payload)

    daily_file_path = os.path.join(logs_dir, f"run_summary_{run_ts.strftime('%Y%m%d')}.jsonl")
    with open(daily_file_path, "a", encoding="utf-8") as daily_file:
        daily_file.write(json.dumps(payload, ensure_ascii=True) + "\n")

    return run_file_path, daily_file_path, payload


def write_dashboard_query_pack(root):
    query_pack_path = os.path.join(root, "sql", "dashboard_query_pack.sql")
    query_pack = """-- Daily pipeline status overview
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
"""
    with open(query_pack_path, "w", encoding="utf-8") as handle:
        handle.write(query_pack)
    return query_pack_path


def ensure_table_columns(conn, table_name, columns):
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table_name});").fetchall()}
    for column_name, column_type in columns:
        if column_name not in existing:
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type};")


def init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_version (
            version TEXT PRIMARY KEY,
            applied_utc TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ingest_batch (
            batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_ts_utc TEXT NOT NULL,
            mode TEXT NOT NULL,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            source_file_path TEXT NOT NULL,
            file_hash TEXT NOT NULL,
            row_count INTEGER NOT NULL,
            col_count INTEGER NOT NULL,
            extract_type TEXT NOT NULL,
            issue_types_json TEXT NOT NULL,
            status TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS source_file (
            source_file_id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            file_hash TEXT NOT NULL,
            original_path TEXT NOT NULL,
            archived_raw_path TEXT,
            standardized_path TEXT,
            manifest_path TEXT NOT NULL,
            UNIQUE(batch_id, file_hash),
            FOREIGN KEY(batch_id) REFERENCES ingest_batch(batch_id)
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_current (
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            issue_key TEXT NOT NULL,
            issue_id TEXT,
            issue_type TEXT,
            status TEXT,
            summary TEXT,
            project_key TEXT,
            priority TEXT,
            assignee TEXT,
            reporter TEXT,
            updated_at TEXT,
            due_date TEXT,
            resolved_at TEXT,
            route_bucket TEXT,
            active_flag INTEGER NOT NULL,
            row_hash TEXT NOT NULL,
            extras_json TEXT NOT NULL,
            last_seen_batch_id INTEGER NOT NULL,
            current_version_id INTEGER,
            PRIMARY KEY(client, account, issue_key)
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_history (
            version_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            issue_key TEXT NOT NULL,
            batch_id INTEGER NOT NULL,
            valid_from_utc TEXT NOT NULL,
            valid_to_utc TEXT,
            is_current INTEGER NOT NULL,
            active_flag INTEGER NOT NULL,
            row_hash TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_change (
            change_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            issue_key TEXT NOT NULL,
            batch_id INTEGER NOT NULL,
            changed_at_utc TEXT NOT NULL,
            change_type TEXT NOT NULL,
            changed_fields_json TEXT NOT NULL,
            from_hash TEXT,
            to_hash TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_link (
            link_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            batch_id INTEGER NOT NULL,
            issue_key TEXT NOT NULL,
            link_direction TEXT NOT NULL,
            link_type TEXT NOT NULL,
            target_value TEXT NOT NULL,
            source_column TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_status_transition (
            transition_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            issue_key TEXT NOT NULL,
            batch_id INTEGER NOT NULL,
            transition_at_utc TEXT NOT NULL,
            source_updated_at TEXT,
            from_status TEXT,
            to_status TEXT NOT NULL,
            transition_type TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS issue_sla_snapshot (
            snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            batch_id INTEGER NOT NULL,
            issue_key TEXT NOT NULL,
            issue_type TEXT,
            route_bucket TEXT,
            status TEXT,
            priority TEXT,
            open_age_days INTEGER,
            stale_days_since_update INTEGER,
            overdue_days INTEGER,
            open_age_threshold_days INTEGER,
            stale_threshold_days INTEGER,
            breach_flag INTEGER NOT NULL,
            measured_at_utc TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hygiene_finding (
            finding_id INTEGER PRIMARY KEY AUTOINCREMENT,
            client TEXT NOT NULL,
            account TEXT NOT NULL,
            batch_id INTEGER NOT NULL,
            issue_key TEXT NOT NULL,
            issue_type TEXT,
            route_bucket TEXT,
            owner_hint TEXT,
            finding_type TEXT NOT NULL,
            severity TEXT NOT NULL,
            details TEXT NOT NULL,
            detected_at_utc TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_issue_history_current
        ON issue_history(client, account, issue_key, is_current);
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_issue_change_key
        ON issue_change(client, account, issue_key, changed_at_utc);
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_issue_status_transition_key
        ON issue_status_transition(client, account, issue_key, transition_at_utc);
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_issue_sla_snapshot_batch
        ON issue_sla_snapshot(client, account, batch_id, breach_flag);
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_hygiene_finding_batch
        ON hygiene_finding(client, account, batch_id, severity, finding_type);
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO schema_version(version, applied_utc)
        VALUES ('v001', ?);
        """,
        (utc_now().isoformat(),),
    )
    ensure_table_columns(
        conn,
        "issue_current",
        [
            ("priority", "TEXT"),
            ("assignee", "TEXT"),
            ("reporter", "TEXT"),
            ("due_date", "TEXT"),
            ("route_bucket", "TEXT"),
        ],
    )
    ensure_table_columns(
        conn,
        "issue_link",
        [
            ("target_issue_key_hint", "TEXT"),
            ("target_issue_id_hint", "TEXT"),
        ],
    )
    conn.commit()
    return conn


def parse_links(row, header, issue_key):
    links = []
    seen = set()

    def add_link(link):
        link_key = (
            link.get("direction", ""),
            link.get("link_type", ""),
            link.get("target_value", ""),
            link.get("target_issue_key_hint", ""),
            link.get("target_issue_id_hint", ""),
        )
        if link_key in seen:
            return
        seen.add(link_key)
        links.append(link)

    for idx, column_name in enumerate(header):
        normalized = normalize_name(column_name)
        raw = row[idx].strip() if idx < len(row) else ""
        if not raw:
            continue
        if normalized == "issue links detail":
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = []
            if not isinstance(parsed, list):
                parsed = []
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                target_key = str(item.get("target_key", "")).strip()
                target_id = str(item.get("target_id", "")).strip()
                target_value = target_key or target_id
                if not target_value:
                    continue
                add_link(
                    {
                        "issue_key": issue_key,
                        "direction": str(item.get("direction", "")).strip() or "unknown",
                        "link_type": str(item.get("link_type", "")).strip() or "unknown",
                        "target_value": target_value,
                        "target_issue_key_hint": target_key,
                        "target_issue_id_hint": target_id,
                        "source_column": column_name,
                    }
                )
            continue
        if normalized in ("parent", "parent key", "parent id"):
            add_link(
                {
                    "issue_key": issue_key,
                    "direction": "hierarchy",
                    "link_type": "Parent",
                    "target_value": raw,
                    "target_issue_key_hint": raw if re.match(r"^[A-Za-z]+-\d+$", raw) else "",
                    "target_issue_id_hint": raw if raw.isdigit() else "",
                    "source_column": column_name,
                }
            )
            continue
        if "issue link" not in normalized:
            continue
        direction = "inward" if normalized.startswith("inward issue link") else "outward"
        match = re.search(r"\(([^)]*)\)", column_name)
        link_type = match.group(1).strip() if match else "unknown"
        for token in re.split(r"[;,|]", raw):
            value = token.strip()
            if value:
                add_link(
                    {
                        "issue_key": issue_key,
                        "direction": direction,
                        "link_type": link_type,
                        "target_value": value,
                        "target_issue_key_hint": value if re.match(r"^[A-Za-z]+-\d+$", value) else "",
                        "target_issue_id_hint": value if value.isdigit() else "",
                        "source_column": column_name,
                    }
                )
    return links


def is_active(status_value, closed_status_keywords):
    status_text = (status_value or "").strip().lower()
    if not status_text:
        return 1
    for keyword in closed_status_keywords:
        if keyword in status_text:
            return 0
    return 1


def row_hash(payload):
    normalized_json = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(normalized_json.encode("utf-8")).hexdigest()


def diff_fields(old_payload, new_payload):
    changed = []
    all_keys = set(old_payload.keys()) | set(new_payload.keys())
    for key in sorted(all_keys):
        if old_payload.get(key) != new_payload.get(key):
            changed.append(key)
    return changed


SQL_ISSUE_CURRENT_INSERT = """
    INSERT INTO issue_current(
        client, account, issue_key, issue_id, issue_type, status, summary, project_key,
        priority, assignee, reporter, updated_at, due_date, resolved_at, route_bucket,
        active_flag, row_hash, extras_json, last_seen_batch_id
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

SQL_ISSUE_CURRENT_UPDATE_CHANGED = """
    UPDATE issue_current
    SET issue_id = ?, issue_type = ?, status = ?, summary = ?, project_key = ?, priority = ?,
        assignee = ?, reporter = ?, updated_at = ?, due_date = ?, resolved_at = ?, route_bucket = ?,
        active_flag = ?, row_hash = ?, extras_json = ?, last_seen_batch_id = ?
    WHERE client = ? AND account = ? AND issue_key = ?;
"""

SQL_ISSUE_CURRENT_UPDATE_UNCHANGED = """
    UPDATE issue_current
    SET active_flag = ?, last_seen_batch_id = ?
    WHERE client = ? AND account = ? AND issue_key = ?;
"""

SQL_ISSUE_HISTORY_INSERT = """
    INSERT INTO issue_history(
        client, account, issue_key, batch_id, valid_from_utc, valid_to_utc,
        is_current, active_flag, row_hash, payload_json
    ) VALUES (?, ?, ?, ?, ?, NULL, 1, ?, ?, ?);
"""

SQL_ISSUE_HISTORY_CLOSE = """
    UPDATE issue_history
    SET valid_to_utc = ?, is_current = 0
    WHERE client = ? AND account = ? AND issue_key = ? AND is_current = 1;
"""

SQL_ISSUE_CHANGE_INSERT = """
    INSERT INTO issue_change(
        client, account, issue_key, batch_id, changed_at_utc, change_type,
        changed_fields_json, from_hash, to_hash
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

SQL_ISSUE_STATUS_TRANSITION_INSERT = """
    INSERT INTO issue_status_transition(
        client, account, issue_key, batch_id, transition_at_utc, source_updated_at,
        from_status, to_status, transition_type
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

SQL_ISSUE_SLA_SNAPSHOT_INSERT = """
    INSERT INTO issue_sla_snapshot(
        client, account, batch_id, issue_key, issue_type, route_bucket, status, priority,
        open_age_days, stale_days_since_update, overdue_days, open_age_threshold_days,
        stale_threshold_days, breach_flag, measured_at_utc
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

SQL_HYGIENE_FINDING_INSERT = """
    INSERT INTO hygiene_finding(
        client, account, batch_id, issue_key, issue_type, route_bucket, owner_hint,
        finding_type, severity, details, detected_at_utc
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

SQL_ISSUE_LINK_INSERT = """
    INSERT INTO issue_link(
        client, account, batch_id, issue_key, link_direction, link_type,
        target_value, source_column, target_issue_key_hint, target_issue_id_hint
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

SQL_CURRENT_VERSION_ID_FIXUP = """
    UPDATE issue_current
    SET current_version_id = (
        SELECT ih.version_id FROM issue_history ih
        WHERE ih.client = issue_current.client AND ih.account = issue_current.account
          AND ih.issue_key = issue_current.issue_key AND ih.is_current = 1
        ORDER BY ih.version_id DESC LIMIT 1
    )
    WHERE client = ? AND account = ? AND last_seen_batch_id = ?;
"""

SQL_ISSUE_HISTORY_DUPLICATE_CURRENT_CHECK = """
    SELECT issue_key, COUNT(*) AS current_row_count
    FROM issue_history
    WHERE client = ? AND account = ? AND is_current = 1
    GROUP BY issue_key
    HAVING COUNT(*) > 1;
"""


class PendingWrites:
    """Collects per-row SQL parameter tuples during an ingest batch so they can be
    flushed via executemany() once per table instead of one conn.execute() per row."""

    def __init__(self):
        self.issue_current_insert = []
        self.issue_current_update_changed = []
        self.issue_current_update_unchanged = []
        self.issue_history_insert = []
        self.issue_history_close = []
        self.issue_change_insert = []
        self.issue_status_transition_insert = []
        self.issue_sla_snapshot_insert = []
        self.hygiene_finding_insert = []
        self.issue_link_insert = []

    def flush(self, conn):
        if self.issue_current_insert:
            conn.executemany(SQL_ISSUE_CURRENT_INSERT, self.issue_current_insert)
        # Close the previous is_current=1 row BEFORE inserting the new one for the same
        # issue_key: SQL_ISSUE_HISTORY_CLOSE's WHERE clause matches on is_current=1 alone
        # (no version_id filter), so if the new row were inserted first, the close statement
        # would also match and immediately un-current the row it was supposed to make current.
        if self.issue_history_close:
            conn.executemany(SQL_ISSUE_HISTORY_CLOSE, self.issue_history_close)
        if self.issue_history_insert:
            conn.executemany(SQL_ISSUE_HISTORY_INSERT, self.issue_history_insert)
        if self.issue_current_update_changed:
            conn.executemany(SQL_ISSUE_CURRENT_UPDATE_CHANGED, self.issue_current_update_changed)
        if self.issue_current_update_unchanged:
            conn.executemany(SQL_ISSUE_CURRENT_UPDATE_UNCHANGED, self.issue_current_update_unchanged)
        if self.issue_change_insert:
            conn.executemany(SQL_ISSUE_CHANGE_INSERT, self.issue_change_insert)
        if self.issue_status_transition_insert:
            conn.executemany(SQL_ISSUE_STATUS_TRANSITION_INSERT, self.issue_status_transition_insert)
        if self.issue_sla_snapshot_insert:
            conn.executemany(SQL_ISSUE_SLA_SNAPSHOT_INSERT, self.issue_sla_snapshot_insert)
        if self.hygiene_finding_insert:
            conn.executemany(SQL_HYGIENE_FINDING_INSERT, self.hygiene_finding_insert)
        if self.issue_link_insert:
            conn.executemany(SQL_ISSUE_LINK_INSERT, self.issue_link_insert)


def prefetch_existing_issues(conn, client, account, issue_keys):
    """Bulk-fetch the issue_current row shape upsert_issue() needs, keyed by issue_key,
    replacing what used to be one SELECT per row."""
    existing_lookup = {}
    for chunk in chunked(list(issue_keys), size=500):
        if not chunk:
            continue
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            SELECT issue_key, issue_id, issue_type, status, summary, project_key, priority, assignee,
                   reporter, updated_at, due_date, resolved_at, route_bucket, active_flag, row_hash,
                   extras_json, current_version_id
            FROM issue_current
            WHERE client = ? AND account = ? AND issue_key IN ({placeholders});
            """,
            [client, account, *chunk],
        ).fetchall()
        for row in rows:
            # Drop the leading issue_key column so the tuple shape matches what upsert_issue's
            # old per-row SELECT returned (issue_id, issue_type, status, ... current_version_id).
            existing_lookup[row[0]] = row[1:]
    return existing_lookup


def upsert_issue(record, batch_id, run_ts, existing, pending):
    payload_json = json.dumps(record["payload"], ensure_ascii=True, sort_keys=True)

    if existing is None:
        pending.issue_current_insert.append(
            (
                record["client"],
                record["account"],
                record["issue_key"],
                record["issue_id"],
                record["issue_type"],
                record["status"],
                record["summary"],
                record["project_key"],
                record["priority"],
                record["assignee"],
                record["reporter"],
                record["updated_at"],
                record["due_date"],
                record["resolved_at"],
                record["route_bucket"],
                record["active_flag"],
                record["row_hash"],
                record["extras_json"],
                batch_id,
            )
        )
        pending.issue_history_insert.append(
            (
                record["client"],
                record["account"],
                record["issue_key"],
                batch_id,
                run_ts.isoformat(),
                record["active_flag"],
                record["row_hash"],
                payload_json,
            )
        )
        pending.issue_change_insert.append(
            (
                record["client"],
                record["account"],
                record["issue_key"],
                batch_id,
                run_ts.isoformat(),
                "INSERT",
                json.dumps(sorted(record["payload"].keys())),
                None,
                record["row_hash"],
            )
        )
        pending.issue_status_transition_insert.append(
            (
                record["client"],
                record["account"],
                record["issue_key"],
                batch_id,
                run_ts.isoformat(),
                record.get("updated_at", ""),
                None,
                record.get("status", ""),
                "INITIAL",
            )
        )
        return {
            "action": "inserted",
            "status_event": {
                "from_status": "",
                "to_status": record.get("status", ""),
                "issue_type": record.get("issue_type", ""),
                "route_bucket": record.get("route_bucket", ""),
            },
        }

    old_hash = existing[13]
    if old_hash == record["row_hash"]:
        pending.issue_current_update_unchanged.append(
            (record["active_flag"], batch_id, record["client"], record["account"], record["issue_key"])
        )
        return {"action": "unchanged", "status_event": None}

    old_payload = json.loads(existing[14]) if existing[14] else {}
    changed_fields = diff_fields(old_payload, record["payload"])

    pending.issue_history_close.append(
        (run_ts.isoformat(), record["client"], record["account"], record["issue_key"])
    )
    pending.issue_history_insert.append(
        (
            record["client"],
            record["account"],
            record["issue_key"],
            batch_id,
            run_ts.isoformat(),
            record["active_flag"],
            record["row_hash"],
            payload_json,
        )
    )
    pending.issue_current_update_changed.append(
        (
            record["issue_id"],
            record["issue_type"],
            record["status"],
            record["summary"],
            record["project_key"],
            record["priority"],
            record["assignee"],
            record["reporter"],
            record["updated_at"],
            record["due_date"],
            record["resolved_at"],
            record["route_bucket"],
            record["active_flag"],
            record["row_hash"],
            record["extras_json"],
            batch_id,
            record["client"],
            record["account"],
            record["issue_key"],
        )
    )
    pending.issue_change_insert.append(
        (
            record["client"],
            record["account"],
            record["issue_key"],
            batch_id,
            run_ts.isoformat(),
            "UPDATE",
            json.dumps(changed_fields),
            old_hash,
            record["row_hash"],
        )
    )
    old_status = existing[2] or ""
    new_status = record.get("status", "") or ""
    status_event = None
    if old_status != new_status:
        pending.issue_status_transition_insert.append(
            (
                record["client"],
                record["account"],
                record["issue_key"],
                batch_id,
                run_ts.isoformat(),
                record.get("updated_at", ""),
                old_status,
                new_status,
                "STATUS_CHANGE",
            )
        )
        status_event = {
            "from_status": old_status,
            "to_status": new_status,
            "issue_type": record.get("issue_type", ""),
            "route_bucket": record.get("route_bucket", ""),
        }
    return {"action": "updated", "status_event": status_event}


def _check_jira_data_staleness(root: str, client: str, account: str, warn_days: int) -> str | None:
    """Query the DB for the most recent completed JIRA ingest batch.

    Returns a human-readable warning string if data is stale, else None.
    """
    try:
        db_path = get_db_path(root)
        if not os.path.exists(db_path):
            return None
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                """
                SELECT run_ts_utc, row_count
                FROM ingest_batch
                WHERE client = ? AND account = ? AND status = 'completed' AND mode IN ('ingest', 'reprocess')
                ORDER BY batch_id DESC
                LIMIT 1
                """,
                (client, account),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return "No completed JIRA ingest batch found in the DB. Data may be uninitialized."
        last_ingest_utc = dt.datetime.fromisoformat(row[0].replace("Z", "+00:00"))
        age_days = (dt.datetime.now(dt.timezone.utc) - last_ingest_utc).days
        if age_days >= warn_days:
            return (
                f"JIRA data is {age_days} day(s) old (last ingested: {row[0][:10]}, {row[1]} rows). "
                f"No new CSV was processed this run. Consider placing a fresh JIRA export in Extracts/."
            )
    except Exception as exc:
        return f"Could not verify JIRA data staleness: {exc}"
    return None


def run_pipeline(args):
    root = os.path.abspath(args.root)
    ensure_dirs(root)

    config_path = os.path.abspath(args.config)
    config = load_config(config_path)
    validation_result = validate_pipeline_config(config)
    if args.mode == "validate-config":
        output = {
            "config_path": config_path,
            "error_count": len(validation_result["errors"]),
            "warning_count": len(validation_result["warnings"]),
            "errors": validation_result["errors"],
            "warnings": validation_result["warnings"],
        }
        print(json.dumps(output, indent=2))
        if validation_result["errors"]:
            raise RuntimeError(
                "Config validation failed:\n" + "\n".join(format_validation_messages(validation_result))
            )
        return
    if validation_result["errors"]:
        raise RuntimeError(
            "Config validation failed:\n" + "\n".join(format_validation_messages(validation_result))
        )
    client, account = resolve_client_account(
        config,
        args.client or "",
        args.account or "",
        context="jira_pipeline.py",
    )
    closed_status_keywords = config.get("closed_status_keywords", [])
    missing_in_batch_policy = str(config.get("missing_in_batch_policy", "preserve_status")).strip().lower()
    canonical_fields = config.get("canonical_fields", {})
    route_rules = config.get("issue_type_routes", {})
    schema_drift_cfg = config.get("schema_drift", {})
    duplicate_cfg = config.get("duplicate_handling", {})
    validation_cfg = config.get("required_field_validation", {})
    contextual_fields_cfg = config.get("contextual_fields_by_route", {})
    status_workflow_cfg = config.get("status_workflow", {})
    sla_cfg = config.get("sla_rules", {})
    decision_cfg = config.get("decision_governance", {})
    hygiene_cfg = config.get("hygiene_rules", {})
    run_ts = utc_now()
    run_stamp = to_utc_stamp(run_ts)
    operation_mode = "ingest" if args.mode in ("ingest", "reprocess") else "dry-run"
    auto_skip_duplicates = bool(duplicate_cfg.get("auto_skip_hash_on_ingest", True))

    if args.mode == "reprocess" and not args.input:
        raise RuntimeError("Reprocess mode requires --input to target a quarantined file.")
    if args.mode == "reprocess" and "\\quarantine\\" not in os.path.abspath(args.input).lower():
        raise RuntimeError("Reprocess mode input must be a file under the quarantine folder.")

    if args.input:
        input_files = [os.path.abspath(args.input)]
    else:
        extracts_dir = os.path.join(root, "Extracts")
        input_files = [
            os.path.join(extracts_dir, name)
            for name in os.listdir(extracts_dir)
            if name.lower().endswith(".csv")
        ]
    input_files.sort()

    # High-water mark: skip files already covered by a prior completed batch.
    # Extract filenames embed a UTC timestamp (_20260909T170352Z.csv); files at or
    # before the last completed run_ts_utc are guaranteed duplicates.
    if operation_mode == "ingest" and not getattr(args, "allow_duplicate_hash", False):
        _hwm = None
        _db_path = get_db_path(root)
        if os.path.exists(_db_path):
            try:
                _hwm_conn = sqlite3.connect(_db_path)
                try:
                    _row = _hwm_conn.execute(
                        """
                        SELECT run_ts_utc FROM ingest_batch
                        WHERE client = ? AND account = ? AND status = 'completed'
                          AND mode IN ('ingest', 'reprocess')
                        ORDER BY batch_id DESC LIMIT 1
                        """,
                        (client, account),
                    ).fetchone()
                    _hwm = _row[0] if _row else None
                finally:
                    _hwm_conn.close()
            except Exception:
                pass
        before_count = len(input_files)
        input_files = _filter_new_extract_files(input_files, _hwm)
        skipped = before_count - len(input_files)
        if skipped:
            print(
                f"[jira_pipeline] High-water mark ({_hwm}): skipped {skipped} already-ingested "
                f"file(s), processing {len(input_files)} new file(s).",
                flush=True,
            )
        if not input_files and before_count > 0:
            print("[jira_pipeline] All extract files already ingested — nothing to do.", flush=True)
            raise SystemExit(0)

    if not input_files:
        raise RuntimeError("No CSV extract files found to process.")

    summary = []
    failures = []
    db_path = get_db_path(root)
    conn = init_db(db_path) if operation_mode == "ingest" else None
    query_pack_path = write_dashboard_query_pack(root)

    try:
        for file_path in input_files:
            try:
                file_hash = sha256_file(file_path)
                if (
                    operation_mode == "ingest"
                    and args.mode == "ingest"
                    and auto_skip_duplicates
                    and not args.allow_duplicate_hash
                ):
                    existing_batch_id = find_existing_hash_batch(conn, file_hash, client, account)
                    if existing_batch_id is not None:
                        summary.append(
                            {
                                "file": file_path,
                                "status": "duplicate_skipped",
                                "reason": "matching file hash already ingested",
                                "source_file_hash": file_hash,
                                "matched_batch_id": existing_batch_id,
                            }
                        )
                        continue
                profile = profile_csv(file_path)
                header = profile["header"]
                if profile["col_count"] == 0 or not any((col or "").strip() for col in header):
                    raise RuntimeError("No header columns detected in extract.")
                mapped, mapped_indices = find_canonical_map(
                    header=header,
                    non_empty=profile["non_empty"],
                    row_count=profile["row_count"],
                    canonical_fields=canonical_fields,
                )
                selected_dynamic, _dynamic_candidates = select_dynamic_fields(
                    header=header,
                    non_empty=profile["non_empty"],
                    distinct_counters=profile["distinct_counters"],
                    row_count=profile["row_count"],
                    mapped_indices=mapped_indices,
                    config=config,
                )
                selected_dynamic_indexes = [item["index"] for item in selected_dynamic]
                contextual_route_indexes = resolve_contextual_field_indexes(
                    header=header, non_empty=profile["non_empty"], contextual_cfg=contextual_fields_cfg
                )
                processed_rows, quality_summary = build_processed_rows(
                    file_path=file_path,
                    header=header,
                    mapped=mapped,
                    canonical_fields=canonical_fields,
                    selected_dynamic_indexes=selected_dynamic_indexes,
                    contextual_route_indexes=contextual_route_indexes,
                    route_rules=route_rules,
                    closed_status_keywords=closed_status_keywords,
                    validation_cfg=validation_cfg,
                )
                issue_type_analysis = analyze_issue_type_context_fields(
                    file_path=file_path,
                    header=header,
                    route_rules=route_rules,
                    canonical_fields=canonical_fields,
                )
                analysis_path = os.path.join(
                    root,
                    "logs",
                    f"issue_type_analysis_{run_stamp}_{safe_token(os.path.basename(file_path))}_{file_hash[:12]}.json",
                )
                write_json(
                    analysis_path,
                    {
                        "run_timestamp_utc": run_ts.isoformat(),
                        "source_file": file_path,
                        "source_file_hash": file_hash,
                        "issue_type_analysis": issue_type_analysis,
                    },
                )
                if quality_summary["quarantine_due_to_required_fields"]:
                    if quality_summary.get("hard_failed_rows", 0) > 0:
                        raise RuntimeError(
                            "Required field validation failed: "
                            f"{quality_summary['hard_failed_rows']} record(s) violated hard status-required rules."
                        )
                    raise RuntimeError(
                        "Required field validation failed: pass_rate "
                        f"{quality_summary['pass_rate']} below minimum {quality_summary['file_min_pass_rate']}"
                    )
                extract_type = derive_extract_type(mapped)
                route_summary = summarize_routes(profile["issue_types"], route_rules)
                archive_name = build_archive_name(
                    client=client,
                    account=account,
                    extract_type=extract_type,
                    issue_types=profile["issue_types"],
                    rows=profile["row_count"],
                    cols=profile["col_count"],
                    timestamp=run_ts,
                    file_hash=file_hash,
                )
                source_key = (
                    f"{safe_token(client)}::{safe_token(account)}::"
                    f"{safe_token(os.path.basename(file_path))}"
                )
                schema_drift = detect_schema_drift(
                    root=root,
                    source_key=source_key,
                    header=header,
                    run_ts=run_ts,
                    schema_drift_cfg=schema_drift_cfg,
                )

                manifest = {
                    "run_timestamp_utc": run_ts.isoformat(),
                    "mode": args.mode,
                    "client": client,
                    "account": account,
                    "source_file": file_path,
                    "source_file_hash": file_hash,
                    "extract_type": extract_type,
                    "issue_types": dict(profile["issue_types"].most_common()),
                    "route_summary": route_summary,
                    "statuses": dict(profile["statuses"].most_common(20)),
                    "projects": dict(profile["projects"].most_common(20)),
                    "rows": profile["row_count"],
                    "columns": profile["col_count"],
                    "mapped_columns": {k: header[v] for k, v in mapped.items()},
                    "selected_dynamic_fields": selected_dynamic,
                    "contextual_route_indexes": contextual_route_indexes,
                    "issue_type_analysis_path": analysis_path,
                    "issue_type_analysis": issue_type_analysis,
                    "required_field_quality": quality_summary,
                    "schema_drift": schema_drift,
                    "archive_file_name": archive_name,
                }

                manifest_path = os.path.join(
                    root,
                    "manifests",
                    f"manifest_{safe_token(args.mode)}_{run_stamp}_{safe_token(os.path.basename(file_path))}_{file_hash[:12]}.json",
                )
                with open(manifest_path, "w", encoding="utf-8") as handle:
                    json.dump(manifest, handle, indent=2)

                if operation_mode == "dry-run":
                    summary.append(
                        {
                            "file": file_path,
                            "status": "profiled",
                            "manifest": manifest_path,
                            "rows": profile["row_count"],
                            "columns": profile["col_count"],
                            "issue_types": dict(profile["issue_types"]),
                            "route_summary": route_summary,
                            "required_field_pass_rate": quality_summary["pass_rate"],
                            "issue_type_analysis_path": analysis_path,
                            "schema_drift_severity": schema_drift["severity"],
                        }
                    )
                    continue

                run_folder = os.path.join(
                    root,
                    "archive",
                    "raw",
                    run_ts.strftime("%Y"),
                    run_ts.strftime("%m"),
                    run_ts.strftime("%d"),
                )
                os.makedirs(run_folder, exist_ok=True)
                archived_raw_path = os.path.join(run_folder, archive_name)
                shutil.copy2(file_path, archived_raw_path)

                standardized_folder = os.path.join(
                    root,
                    "archive",
                    "standardized",
                    run_ts.strftime("%Y"),
                    run_ts.strftime("%m"),
                    run_ts.strftime("%d"),
                )
                os.makedirs(standardized_folder, exist_ok=True)
                standardized_path = os.path.join(
                    standardized_folder, archive_name.replace(".csv", "_standardized.csv")
                )

                batch_cursor = conn.execute(
                    """
                    INSERT INTO ingest_batch(
                        run_ts_utc, mode, client, account, source_file_path, file_hash,
                        row_count, col_count, extract_type, issue_types_json, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running');
                    """,
                    (
                        run_ts.isoformat(),
                        args.mode,
                        client,
                        account,
                        file_path,
                        file_hash,
                        profile["row_count"],
                        profile["col_count"],
                        extract_type,
                        json.dumps(dict(profile["issue_types"])),
                    ),
                )
                batch_id = batch_cursor.lastrowid
                conn.execute(
                    """
                    INSERT INTO source_file(
                        batch_id, file_hash, original_path, archived_raw_path, standardized_path, manifest_path
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (batch_id, file_hash, file_path, archived_raw_path, standardized_path, manifest_path),
                )

                seen_issue_keys = set()
                inserts = 0
                updates = 0
                unchanged = 0
                link_count = 0
                status_jump_findings = 0
                status_rule_findings = 0
                sla_breach_count = 0
                hygiene_findings_written = 0

                write_standardized_file(
                    path=standardized_path,
                    canonical_fields=canonical_fields,
                    processed_rows=processed_rows,
                )

                # Collapse duplicate issue_keys within this file to the last occurrence before any
                # DB operation is planned, so each issue_key is processed exactly once per batch.
                # (A duplicate key within one extract is a data-quality anomaly, not a case where
                # writing two competing history/SLA/hygiene entries for the same batch is desirable.)
                deduped_by_key = {}
                for item in processed_rows:
                    deduped_by_key[item.issue_key] = item
                deduped_rows = list(deduped_by_key.values())
                duplicate_issue_key_count = len(processed_rows) - len(deduped_rows)

                existing_lookup = prefetch_existing_issues(
                    conn, client, account, [item.issue_key for item in deduped_rows]
                )
                pending = PendingWrites()

                for item in deduped_rows:
                    payload = item.payload
                    issue_key = item.issue_key
                    record = {
                        "client": client,
                        "account": account,
                        "issue_key": issue_key,
                        "issue_id": payload.get("issue_id", ""),
                        "issue_type": payload.get("issue_type", ""),
                        "status": payload.get("status", ""),
                        "summary": payload.get("summary", ""),
                        "project_key": payload.get("project_key", ""),
                        "priority": payload.get("priority", ""),
                        "assignee": payload.get("assignee", ""),
                        "reporter": payload.get("reporter", ""),
                        "updated_at": payload.get("updated_at", ""),
                        "due_date": payload.get("due_date", ""),
                        "resolved_at": payload.get("resolved_at", ""),
                        "route_bucket": item.route_bucket,
                        "active_flag": item.active_flag,
                        "row_hash": item.row_hash,
                        "extras_json": item.extras_json,
                        "payload": payload,
                    }

                    if bool(sla_cfg.get("enabled", False)):
                        sla_metrics = compute_sla_metrics(payload, run_ts, sla_cfg)
                        pending.issue_sla_snapshot_insert.append(
                            (
                                client,
                                account,
                                batch_id,
                                issue_key,
                                payload.get("issue_type", ""),
                                item.route_bucket,
                                payload.get("status", ""),
                                payload.get("priority", ""),
                                sla_metrics["open_age_days"],
                                sla_metrics["stale_days_since_update"],
                                sla_metrics["overdue_days"],
                                sla_metrics["open_age_threshold_days"],
                                sla_metrics["stale_threshold_days"],
                                sla_metrics["breach_flag"],
                                run_ts.isoformat(),
                            )
                        )
                        if sla_metrics["breach_flag"] == 1:
                            sla_breach_count += 1
                            pending.hygiene_finding_insert.append(
                                (
                                    client,
                                    account,
                                    batch_id,
                                    issue_key,
                                    payload.get("issue_type", ""),
                                    item.route_bucket,
                                    payload.get("assignee", "") or payload.get("reporter", "") or "unassigned",
                                    "sla_breach",
                                    "medium",
                                    f"SLA breach detected for status '{payload.get('status', '')}'.",
                                    run_ts.isoformat(),
                                )
                            )
                            hygiene_findings_written += 1

                    status_required = item.status_required_validation
                    for finding in status_required.get("findings", []):
                        status_rule_findings += 1
                        severity = finding.get("severity", "soft")
                        pending.hygiene_finding_insert.append(
                            (
                                client,
                                account,
                                batch_id,
                                issue_key,
                                payload.get("issue_type", ""),
                                item.route_bucket,
                                payload.get("assignee", "") or payload.get("reporter", "") or "unassigned",
                                "status_required_field_missing",
                                severity,
                                f"Missing fields for status '{finding.get('status', '')}': {', '.join(finding.get('missing_fields', []))}",
                                run_ts.isoformat(),
                            )
                        )
                        hygiene_findings_written += 1

                    if item.active_flag == 1 and not get_field_value(payload, "due_date"):
                        pending.hygiene_finding_insert.append(
                            (
                                client,
                                account,
                                batch_id,
                                issue_key,
                                payload.get("issue_type", ""),
                                item.route_bucket,
                                payload.get("assignee", "") or payload.get("reporter", "") or "unassigned",
                                "missing_due_date",
                                "medium",
                                "Active issue has no due date.",
                                run_ts.isoformat(),
                            )
                        )
                        hygiene_findings_written += 1

                    result = upsert_issue(record, batch_id, run_ts, existing_lookup.get(issue_key), pending)
                    action = result.get("action")
                    if action == "inserted":
                        inserts += 1
                    elif action == "updated":
                        updates += 1
                    else:
                        unchanged += 1

                    status_event = result.get("status_event")
                    if status_event:
                        transition_findings = evaluate_status_transition_policy(
                            old_status=status_event.get("from_status", ""),
                            new_status=status_event.get("to_status", ""),
                            issue_type=status_event.get("issue_type", ""),
                            route_bucket=status_event.get("route_bucket", ""),
                            status_workflow_cfg=status_workflow_cfg,
                        )
                        for finding in transition_findings:
                            if finding.get("finding_type") == "status_jump_detected":
                                status_jump_findings += 1
                            pending.hygiene_finding_insert.append(
                                (
                                    client,
                                    account,
                                    batch_id,
                                    issue_key,
                                    payload.get("issue_type", ""),
                                    item.route_bucket,
                                    payload.get("assignee", "") or payload.get("reporter", "") or "unassigned",
                                    finding.get("finding_type", "status_policy_finding"),
                                    finding.get("severity", "medium"),
                                    finding.get("details", ""),
                                    run_ts.isoformat(),
                                )
                            )
                            hygiene_findings_written += 1

                    links = parse_links(item.raw_row, header, issue_key)
                    for link in links:
                        pending.issue_link_insert.append(
                            (
                                client,
                                account,
                                batch_id,
                                link["issue_key"],
                                link["direction"],
                                link["link_type"],
                                link["target_value"],
                                link["source_column"],
                                link.get("target_issue_key_hint", ""),
                                link.get("target_issue_id_hint", ""),
                            )
                        )
                    link_count += len(links)

                    if bool(decision_cfg.get("enabled", False)) and "decision" in normalize_name(payload.get("issue_type", "")):
                        required_fields = decision_cfg.get("required_fields", [])
                        missing_decision_fields = [f for f in required_fields if not get_field_value(payload, f)]
                        if missing_decision_fields:
                            pending.hygiene_finding_insert.append(
                                (
                                    client,
                                    account,
                                    batch_id,
                                    issue_key,
                                    payload.get("issue_type", ""),
                                    item.route_bucket,
                                    payload.get("assignee", "") or payload.get("reporter", "") or "unassigned",
                                    "decision_missing_required_fields",
                                    "medium",
                                    f"Missing decision fields: {', '.join(missing_decision_fields)}",
                                    run_ts.isoformat(),
                                )
                            )
                            hygiene_findings_written += 1
                        impact_text = (get_field_value(payload, "Custom field (Impact)") or "").lower()
                        linkage_keywords = [x.lower() for x in decision_cfg.get("linkage_required_if_impact_keywords", [])]
                        if impact_text and any(k in impact_text for k in linkage_keywords) and len(links) == 0:
                            pending.hygiene_finding_insert.append(
                                (
                                    client,
                                    account,
                                    batch_id,
                                    issue_key,
                                    payload.get("issue_type", ""),
                                    item.route_bucket,
                                    payload.get("assignee", "") or payload.get("reporter", "") or "unassigned",
                                    "decision_missing_linkage",
                                    "high",
                                    "Decision impact suggests cross-team effect but no linked issues/RAIDs/CRs were detected.",
                                    run_ts.isoformat(),
                                )
                            )
                            hygiene_findings_written += 1
                    seen_issue_keys.add(issue_key)

                pending.flush(conn)

                if seen_issue_keys and missing_in_batch_policy == "deactivate_not_seen":
                    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _seen_issue_keys(issue_key TEXT PRIMARY KEY);")
                    conn.execute("DELETE FROM _seen_issue_keys;")
                    conn.executemany(
                        "INSERT OR IGNORE INTO _seen_issue_keys(issue_key) VALUES (?);",
                        [(key,) for key in seen_issue_keys],
                    )
                    conn.execute(
                        """
                        UPDATE issue_current
                        SET active_flag = 0
                        WHERE client = ? AND account = ? AND last_seen_batch_id <> ?
                        AND issue_key NOT IN (SELECT issue_key FROM _seen_issue_keys);
                        """,
                        (client, account, batch_id),
                    )
                    conn.execute("DROP TABLE _seen_issue_keys;")

                conn.execute(SQL_CURRENT_VERSION_ID_FIXUP, (client, account, batch_id))

                duplicate_history_rows = conn.execute(
                    SQL_ISSUE_HISTORY_DUPLICATE_CURRENT_CHECK, (client, account)
                ).fetchall()
                if duplicate_history_rows:
                    offending_keys = ", ".join(row[0] for row in duplicate_history_rows[:20])
                    raise RuntimeError(
                        f"Data integrity check failed: {len(duplicate_history_rows)} issue_key(s) have more than "
                        f"one is_current=1 row in issue_history for client={client} account={account}. "
                        f"Offending issue_key(s): {offending_keys}"
                    )

                conn.execute(
                    """
                    UPDATE ingest_batch
                    SET status = 'completed'
                    WHERE batch_id = ?;
                    """,
                    (batch_id,),
                )
                conn.commit()
                duplicate_findings = 0
                if bool(hygiene_cfg.get("enabled", False)):
                    duplicate_findings = insert_duplicate_hygiene_findings(
                        conn=conn,
                        client=client,
                        account=account,
                        batch_id=batch_id,
                        run_ts=run_ts,
                        route_rules=route_rules,
                    )
                    hygiene_findings_written += duplicate_findings
                    conn.commit()
                active_outputs = write_active_exports(conn, root, client, account, route_rules)
                consumer_outputs = write_consumer_outputs(conn, root, client, account, route_rules)
                relationship_outputs = write_relationship_outputs(
                    conn,
                    root,
                    client,
                    account,
                    config.get("control_tower", {}),
                )
                additional_outputs = write_sla_and_hygiene_outputs(
                    conn,
                    root,
                    client,
                    account,
                    batch_id,
                    config.get("status_dwell_sla", {}),
                )
                volatility_outputs = write_volatility_and_reopen_outputs(
                    conn,
                    root,
                    client,
                    account,
                    config.get("volatility_and_reopen_intelligence", {}),
                )
                artifact_manifest_path, latest_artifact_manifest_path, _artifact_manifest = write_artifact_manifest(
                    root=root,
                    run_ts=run_ts,
                    client=client,
                    account=account,
                    config_path=config_path,
                    batch_ids=[batch_id],
                    artifacts={
                        **active_outputs,
                        **consumer_outputs,
                        **relationship_outputs,
                        **additional_outputs,
                        **volatility_outputs,
                    },
                    extra_metadata={
                        "mode": args.mode,
                        "source_file": file_path,
                        "source_file_hash": file_hash,
                    },
                )
                status_transition_count = conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM issue_status_transition
                    WHERE client = ? AND account = ? AND batch_id = ?;
                    """,
                    (client, account, batch_id),
                ).fetchone()[0]

                summary.append(
                    {
                        "file": file_path,
                        "status": "ingested" if args.mode == "ingest" else "reprocessed",
                        "manifest": manifest_path,
                        "archive_raw": archived_raw_path,
                        "archive_standardized": standardized_path,
                        "batch_id": batch_id,
                        "inserted": inserts,
                        "updated": updates,
                        "unchanged": unchanged,
                        "links_written": link_count,
                        "status_transitions_written": status_transition_count,
                        "status_jump_findings": status_jump_findings,
                        "status_rule_findings": status_rule_findings,
                        "sla_breaches": sla_breach_count,
                        "hygiene_findings_written": hygiene_findings_written,
                        "duplicate_hygiene_findings": duplicate_findings,
                        "duplicate_issue_key_rows_collapsed": duplicate_issue_key_count,
                        "route_summary": route_summary,
                        "required_field_pass_rate": quality_summary["pass_rate"],
                        "schema_drift_severity": schema_drift["severity"],
                        "consumer_outputs": {**active_outputs, **consumer_outputs, **relationship_outputs, **additional_outputs, **volatility_outputs},
                        "artifact_manifest": artifact_manifest_path,
                        "latest_artifact_manifest": latest_artifact_manifest_path,
                    }
                )
            except Exception as file_error:
                if conn is not None:
                    conn.rollback()
                file_hash = sha256_file(file_path) if os.path.exists(file_path) else "unknown"
                reason_code = "pipeline_processing_error"
                if "Required field validation failed" in str(file_error):
                    reason_code = "required_field_validation_failed"
                quarantined_file_path, quarantine_metadata_path = quarantine_file(
                    root=root,
                    file_path=file_path,
                    run_ts=run_ts,
                    file_hash=file_hash,
                    reason_code=reason_code,
                    error_text=str(file_error),
                )
                failure = {
                    "file": file_path,
                    "status": "quarantined",
                    "reason": str(file_error),
                    "quarantined_file": quarantined_file_path,
                    "quarantine_metadata": quarantine_metadata_path,
                }
                failures.append(failure)
                summary.append(failure)
                if args.fail_on_error:
                    raise
    except Exception:
        if conn is not None:
            conn.rollback()
        raise
    finally:
        if conn is not None:
            conn.close()

    run_summary_file, daily_summary_file, run_summary_payload = write_run_summary_logs(
        root=root,
        run_ts=run_ts,
        mode=args.mode,
        client=client,
        account=account,
        results=summary,
        failures=failures,
    )

    staleness_warning = None
    if operation_mode == "ingest":
        new_files = [r for r in summary if r.get("status") in ("ingested", "reprocessed")]
        if not new_files:
            staleness_warning = _check_jira_data_staleness(
                root=root,
                client=client,
                account=account,
                warn_days=getattr(args, "stale_warn_days", 3),
            )
            if staleness_warning:
                print(f"[jira_pipeline] WARNING: {staleness_warning}", flush=True)

    output = {
        "run_timestamp_utc": run_ts.isoformat(),
        "mode": args.mode,
        "root": root,
        "dashboard_query_pack": query_pack_path,
        "results": summary,
        "failure_count": len(failures),
        "failures": failures,
        "run_summary_file": run_summary_file,
        "daily_summary_file": daily_summary_file,
        "run_summary": run_summary_payload,
        "staleness_warning": staleness_warning,
    }
    print(json.dumps(output, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Jira extract discovery, routing, and history loader.")
    parser.add_argument("--root", required=True, help="Root JIRA folder path.")
    parser.add_argument(
        "--config",
        required=False,
        help="Config JSON path. Defaults to <root>/config/jira_pipeline_config.json",
    )
    parser.add_argument("--mode", choices=["dry-run", "ingest", "reprocess", "validate-config"], default="dry-run")
    parser.add_argument("--input", required=False, help="Optional single CSV path.")
    parser.add_argument("--client", required=False, help="Client identifier override.")
    parser.add_argument("--account", required=False, help="Account identifier override.")
    parser.add_argument(
        "--allow-duplicate-hash",
        action="store_true",
        help="Process files even when file hash already exists for this client/account.",
    )
    parser.add_argument(
        "--fail-on-error",
        action="store_true",
        help="Fail fast when any file errors. Default is continue and quarantine failed files.",
    )
    parser.add_argument(
        "--stale-warn-days",
        type=int,
        default=3,
        help="Warn if no new JIRA CSV was ingested and the last ingest is older than this many days (default: 3).",
    )
    args = parser.parse_args()

    if not args.config:
        args.config = os.path.join(os.path.abspath(args.root), "config", "jira_pipeline_config.json")
    run_pipeline(args)


if __name__ == "__main__":
    main()
