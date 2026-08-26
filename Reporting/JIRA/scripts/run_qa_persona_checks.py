import argparse
import csv
import os
import sys

from jira_shared import safe_token


def read_rows(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def as_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def fail(message, failures):
    failures.append(message)


def check_control_tower(path, failures):
    if not os.path.exists(path):
        fail(f"Missing control tower queue file: {path}", failures)
        return
    rows = read_rows(path)
    required_columns = [
        "issue_key",
        "route_bucket",
        "status",
        "priority_score",
        "link_count",
        "required_min_links",
        "unresolved_link_count",
        "active_delivery_status_flag",
        "relationship_integrity_exception_flag",
    ]
    if rows:
        first = rows[0]
        missing = [c for c in required_columns if c not in first]
        if missing:
            fail(f"Control tower missing columns: {', '.join(missing)}", failures)
            return

    for row in rows:
        score = as_int(row.get("priority_score"), 0)
        if score < 0:
            fail(f"{row.get('issue_key')}: negative priority_score ({score})", failures)

        active_flag = as_int(row.get("active_delivery_status_flag"), 0)
        exception_flag = as_int(row.get("relationship_integrity_exception_flag"), 0)
        link_count = as_int(row.get("link_count"), 0)
        required_links = as_int(row.get("required_min_links"), 0)
        unresolved_count = as_int(row.get("unresolved_link_count"), 0)

        expected_exception = 1 if (active_flag == 1 and ((required_links > 0 and link_count < required_links) or unresolved_count > 0)) else 0
        if exception_flag != expected_exception:
            fail(
                f"{row.get('issue_key')}: relationship_integrity_exception_flag={exception_flag} but expected {expected_exception}",
                failures,
            )


def check_route_snapshot(path, failures):
    if not os.path.exists(path):
        fail(f"Missing route snapshot file: {path}", failures)
        return
    rows = read_rows(path)
    required_routes = {"change", "raid", "defect", "agile"}
    present_routes = {str(row.get("route_bucket", "")).strip().lower() for row in rows}
    missing = sorted(required_routes - present_routes)
    if missing:
        fail(f"Route snapshot missing expected routes: {', '.join(missing)}", failures)


def check_active_worklist(path, failures):
    if not os.path.exists(path):
        fail(f"Missing active worklist file: {path}", failures)
        return
    rows = read_rows(path)
    has_feature = any("feature" in str(row.get("issue_type", "")).strip().lower() for row in rows)
    if not has_feature:
        fail("Active worklist contains no Feature items; verify feature ingestion and route mapping.", failures)


def check_critical_path_rollup(path, failures):
    if not os.path.exists(path):
        fail(f"Missing critical path rollup file: {path}", failures)
        return
    rows = read_rows(path)
    required_columns = [
        "chain_id",
        "priority_score",
        "issue_count",
        "route_mix",
        "governance_issue_keys",
        "defect_issue_keys",
        "unresolved_link_count",
        "recommended_action",
    ]
    if rows:
        first = rows[0]
        missing = [c for c in required_columns if c not in first]
        if missing:
            fail(f"Critical path rollup missing columns: {', '.join(missing)}", failures)
            return

    for row in rows:
        chain_id = str(row.get("chain_id", "")).strip()
        if not chain_id.startswith("CHAIN-"):
            fail(f"Invalid chain_id format: {chain_id}", failures)
        issue_count = as_int(row.get("issue_count"), 0)
        if issue_count < 2:
            fail(f"{chain_id}: issue_count < 2 ({issue_count})", failures)
        route_mix = str(row.get("route_mix", "")).strip().lower()
        if not any(token in route_mix for token in ("change", "raid", "agile")):
            fail(f"{chain_id}: route_mix has no governance route ({route_mix})", failures)


def check_status_dwell_watchlist(path, failures):
    if not os.path.exists(path):
        fail(f"Missing status dwell watchlist file: {path}", failures)
        return
    rows = read_rows(path)
    required_columns = [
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
    if rows:
        first = rows[0]
        missing = [c for c in required_columns if c not in first]
        if missing:
            fail(f"Status dwell watchlist missing columns: {', '.join(missing)}", failures)
            return

    for row in rows:
        issue_key = str(row.get("issue_key", "")).strip()
        dwell_days = as_int(row.get("status_dwell_days"), -1)
        threshold_days = as_int(row.get("status_dwell_threshold_days"), -1)
        at_risk_flag = as_int(row.get("at_risk_flag"), 0)
        stuck_flag = as_int(row.get("stuck_flag"), 0)
        severity = str(row.get("severity", "")).strip().lower()

        if dwell_days < 0:
            fail(f"{issue_key}: status_dwell_days is negative ({dwell_days})", failures)
        if threshold_days <= 0:
            fail(f"{issue_key}: invalid status_dwell_threshold_days ({threshold_days})", failures)

        expected_stuck = 1 if (dwell_days > threshold_days and threshold_days > 0) else 0
        if stuck_flag != expected_stuck:
            fail(f"{issue_key}: stuck_flag={stuck_flag} but expected {expected_stuck}", failures)
        expected_at_risk = 1 if (expected_stuck == 1 or (threshold_days > 0 and dwell_days >= max(0, threshold_days - 2))) else 0
        if at_risk_flag != expected_at_risk:
            fail(f"{issue_key}: at_risk_flag={at_risk_flag} but expected {expected_at_risk}", failures)

        if stuck_flag == 0 and severity:
            fail(f"{issue_key}: non-stuck item should not have severity ({severity})", failures)
        if stuck_flag == 1 and severity not in {"medium", "high"}:
            fail(f"{issue_key}: stuck item severity must be medium/high (found: {severity})", failures)


def check_volatility_and_reopen_watchlist(path, failures):
    if not os.path.exists(path):
        fail(f"Missing volatility and reopen watchlist file: {path}", failures)
        return
    rows = read_rows(path)
    required_columns = [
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
    if rows:
        first = rows[0]
        missing = [c for c in required_columns if c not in first]
        if missing:
            fail(f"Volatility watchlist missing columns: {', '.join(missing)}", failures)
            return

    for row in rows:
        issue_key = str(row.get("issue_key", "")).strip()
        churn_count = as_int(row.get("status_transition_count_21d"), -1)
        churn_threshold = as_int(row.get("churn_threshold"), -1)
        volatility_flag = as_int(row.get("volatility_flag"), 0)
        severity = str(row.get("severity", "")).strip().lower()

        if churn_count < 0:
            fail(f"{issue_key}: status_transition_count_21d is negative ({churn_count})", failures)

        expected_volatility = 1 if (churn_threshold > 0 and churn_count >= churn_threshold) else 0
        if volatility_flag != expected_volatility:
            fail(f"{issue_key}: volatility_flag={volatility_flag} but expected {expected_volatility}", failures)

        if volatility_flag == 0 and severity:
            fail(f"{issue_key}: non-volatile item should not have severity ({severity})", failures)
        if volatility_flag == 1 and severity not in {"low", "medium", "high"}:
            fail(f"{issue_key}: volatile item severity must be low/medium/high (found: {severity})", failures)


def main():
    parser = argparse.ArgumentParser(description="Run QA persona checks for JIRA pipeline outputs.")
    parser.add_argument("--root", required=True, help="Root JIRA folder path.")
    parser.add_argument("--client", default="default_client")
    parser.add_argument("--account", default="default_account")
    args = parser.parse_args()

    safe_client = safe_token(args.client)
    safe_account = safe_token(args.account)
    consumer_dir = os.path.join(os.path.abspath(args.root), "outputs", "consumer")

    control_tower_path = os.path.join(consumer_dir, f"control_tower_priority_queue_{safe_client}_{safe_account}.csv")
    critical_path_path = os.path.join(consumer_dir, f"critical_path_chain_rollup_{safe_client}_{safe_account}.csv")
    route_snapshot_path = os.path.join(consumer_dir, f"route_snapshot_{safe_client}_{safe_account}.csv")
    active_worklist_path = os.path.join(consumer_dir, f"active_worklist_{safe_client}_{safe_account}.csv")
    status_dwell_watchlist_path = os.path.join(consumer_dir, f"status_dwell_watchlist_{safe_client}_{safe_account}.csv")
    volatility_watchlist_path = os.path.join(consumer_dir, f"volatility_and_reopen_watchlist_{safe_client}_{safe_account}.csv")

    failures = []
    check_control_tower(control_tower_path, failures)
    check_critical_path_rollup(critical_path_path, failures)
    check_route_snapshot(route_snapshot_path, failures)
    check_active_worklist(active_worklist_path, failures)
    check_status_dwell_watchlist(status_dwell_watchlist_path, failures)
    check_volatility_and_reopen_watchlist(volatility_watchlist_path, failures)

    if failures:
        print("QA persona checks: FAILED")
        for item in failures:
            print(f"- {item}")
        sys.exit(1)

    print("QA persona checks: PASSED")


if __name__ == "__main__":
    main()
