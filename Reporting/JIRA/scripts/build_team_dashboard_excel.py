import argparse
import csv
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from jira_shared import (
    get_db_path,
    get_stale_threshold_days,
    is_effectively_complete_status,
    is_terminal_status,
    load_json_config,
    load_latest_artifact_manifest,
    load_pipeline_config,
    normalize_key,
    parse_jira_datetime,
    resolve_client_account,
)
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


def sanitize_sheet_name(name, used):
    invalid = ['\\', '/', '*', '?', ':', '[', ']']
    cleaned = "".join("_" if ch in invalid else ch for ch in name).strip()
    cleaned = cleaned[:31] if cleaned else "Sheet"
    base = cleaned
    suffix = 1
    while cleaned in used:
        tail = f"_{suffix}"
        cleaned = (base[: 31 - len(tail)] + tail) if len(base) + len(tail) > 31 else (base + tail)
        suffix += 1
    used.add(cleaned)
    return cleaned


def read_csv_rows(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        rows = list(reader)
    return rows


def write_rows_sheet(wb, sheet_name, rows):
    ws = wb.create_sheet(title=sheet_name)
    if not rows:
        ws["A1"] = "No data"
        return 0, 0

    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    for r_idx, row in enumerate(rows, start=1):
        for c_idx, value in enumerate(row, start=1):
            cell = ws.cell(row=r_idx, column=c_idx, value=value)
            if r_idx == 1:
                cell.fill = header_fill
                cell.font = header_font

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    auto_fit_columns(ws)
    return len(rows) - 1, len(rows[0]) if rows else 0


def auto_fit_columns(ws, max_width=60):
    for col in ws.columns:
        max_len = 0
        col_idx = col[0].column
        for cell in col:
            value = "" if cell.value is None else str(cell.value)
            if len(value) > max_len:
                max_len = len(value)
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 2, 10), max_width)


def write_dataset_sheet(wb, sheet_name, csv_path):
    rows = read_csv_rows(csv_path)
    return write_rows_sheet(wb, sheet_name, rows)


def build_relationship_exception_rows(control_tower_csv_path, max_rows=200):
    if not control_tower_csv_path or not os.path.exists(control_tower_csv_path):
        return []
    rows = read_dict_rows(control_tower_csv_path)
    filtered = []
    for row in rows:
        if str(row.get("active_delivery_status_flag", "")).strip() != "1":
            continue
        if str(row.get("relationship_integrity_exception_flag", "")).strip() != "1":
            continue
        filtered.append(row)
    if not filtered:
        return []

    filtered.sort(
        key=lambda row: (
            -to_int(row.get("priority_score"), 0),
            -to_int(row.get("unresolved_link_count"), 0),
            -to_int(row.get("open_linked_p1_p2_defect_count"), 0),
            row.get("issue_key", ""),
        )
    )

    header = [
        "issue_key",
        "issue_type",
        "route_bucket",
        "status",
        "priority",
        "assignee",
        "priority_score",
        "link_count",
        "required_min_links",
        "unresolved_link_count",
        "open_linked_p1_p2_defect_count",
        "days_to_due",
        "recommended_action",
        "score_drivers",
    ]
    normalized = [header]
    for row in filtered[:max_rows]:
        normalized.append([row.get(col, "") for col in header])
    return normalized


def read_dict_rows(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def business_days_until(start_date, end_date):
    if start_date is None or end_date is None:
        return None
    s = start_date.date() if isinstance(start_date, datetime) else start_date
    e = end_date.date() if isinstance(end_date, datetime) else end_date
    if e < s:
        # Negative = overdue
        return -business_days_until(e, s)
    days = 0
    cur = s
    while cur < e:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            days += 1
    return days


def parse_extras(extras_json):
    if not extras_json:
        return {}
    try:
        data = json.loads(extras_json)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_extra_value(extras, candidates):
    if not isinstance(extras, dict):
        return ""
    normalized_map = {normalize_key(k): v for k, v in extras.items()}
    for c in candidates:
        v = normalized_map.get(normalize_key(c), "")
        if str(v).strip():
            return str(v).strip()
    return ""


def load_contextual_fields(root):
    cfg_path = os.path.join(root, "config", "jira_pipeline_config.json")
    if not os.path.exists(cfg_path):
        return {}
    try:
        with open(cfg_path, "r", encoding="utf-8") as handle:
            cfg = json.load(handle)
        route_map = cfg.get("contextual_fields_by_route", {})
        return route_map if isinstance(route_map, dict) else {}
    except Exception:
        return {}


def build_executive_focus_rows(db_path, client, account, root, max_rows=200):
    if not os.path.exists(db_path):
        return []
    config = load_pipeline_config(root)
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            """
            WITH latest_sla AS (
                SELECT s.issue_key, s.open_age_days, s.stale_days_since_update, s.overdue_days, s.breach_flag
                FROM issue_sla_snapshot s
                JOIN (
                    SELECT issue_key, MAX(snapshot_id) AS max_snapshot_id
                    FROM issue_sla_snapshot
                    WHERE client = ? AND account = ?
                    GROUP BY issue_key
                ) x
                  ON x.issue_key = s.issue_key
                 AND x.max_snapshot_id = s.snapshot_id
                WHERE s.client = ? AND s.account = ?
            )
            SELECT ic.issue_key, ic.issue_type, ic.route_bucket, ic.status, ic.priority, ic.summary,
                   ic.assignee, ic.updated_at, ic.due_date,
                   COALESCE(ls.open_age_days, 0), COALESCE(ls.stale_days_since_update, 0),
                   COALESCE(ls.overdue_days, 0), COALESCE(ls.breach_flag, 0)
            FROM issue_current ic
            LEFT JOIN latest_sla ls
              ON ls.issue_key = ic.issue_key
            WHERE ic.client = ?
              AND ic.account = ?
              AND ic.active_flag = 1
            ORDER BY ic.issue_key;
            """,
            (client, account, client, account, client, account),
        ).fetchall()
    finally:
        conn.close()

    today = datetime.now().date()
    focus = []
    for r in rows:
        issue_key, issue_type, route_bucket, status, priority, summary, assignee, updated_at, due_date, open_age, stale_days, overdue_days, breach_flag = r
        status_l = (status or "").lower()
        priority_l = (priority or "").lower()
        due_dt = parse_jira_datetime(due_date)
        due_business_days = business_days_until(today, due_dt.date()) if due_dt else None
        due_calendar_days = (due_dt.date() - today).days if due_dt else None
        stale_days_int = to_int(stale_days, 0)
        breach_flag_int = to_int(breach_flag, 0)

        if is_terminal_status(status_l, config, route=route_bucket):
            continue
        if is_effectively_complete_status(status_l, config) and stale_days_int >= 7:
            continue

        flags = []
        score = 0

        if "p1" in priority_l or "critical" in priority_l:
            flags.append("P1/Critical")
            score += 5
        if ("new" in status_l or "open" in status_l or "to do" in status_l) and (
            "p1" in priority_l or "critical" in priority_l or "p2" in priority_l or "high" in priority_l
        ):
            flags.append("New + High Priority")
            score += 4
        if due_business_days is not None and due_business_days <= 5 and due_business_days >= 0:
            flags.append("Due in <=5 business days")
            score += 8
        if due_calendar_days is not None and due_calendar_days < 0:
            flags.append("Overdue to due date")
            score += 5
        if breach_flag_int == 1:
            flags.append("SLA breach")
            score += 4
        stale_threshold = get_stale_threshold_days(config, route=route_bucket, issue_type=issue_type)
        is_stale = stale_days_int >= stale_threshold
        if is_stale:
            flags.append(f"Stale {stale_threshold}+ days")
            score += 2

        if not flags:
            continue

        recommended_action = " | ".join(flags)
        focus.append(
            {
                "issue_key": issue_key,
                "issue_type": issue_type,
                "route_bucket": route_bucket,
                "status": status,
                "priority": priority,
                "assignee": assignee,
                "open_age_days": open_age,
                "stale_days_since_update": stale_days,
                "overdue_days": overdue_days,
                "due_in_business_days": "" if due_business_days is None else due_business_days,
                "due_in_calendar_days": "" if due_calendar_days is None else due_calendar_days,
                "updated_at": updated_at,
                "due_date": due_date,
                "executive_flag_reason": "; ".join(flags),
                "flag_p1_critical": "Y" if "P1/Critical" in flags else "",
                "flag_new_high_priority": "Y" if "New + High Priority" in flags else "",
                "flag_due_5bd": "Y" if "Due in <=5 business days" in flags else "",
                "flag_overdue_due_date": "Y" if "Overdue to due date" in flags else "",
                "flag_sla_breach": "Y" if "SLA breach" in flags else "",
                "flag_stale_14d": "Y" if is_stale else "",
                "recommended_action": recommended_action,
                "summary": summary,
                "_score": score,
            }
        )

    focus.sort(
        key=lambda x: (
            -x["_score"],
            -to_int(x.get("overdue_days"), 0),
            to_int(x.get("due_in_calendar_days"), 9999),
            -to_int(x.get("stale_days_since_update"), 0),
            x.get("issue_key", ""),
        )
    )
    # Ensure executive view includes near-term and priority signals, not only overdue/SLA.
    selected = []
    seen_keys = set()

    def add_items(predicate, cap):
        for item in focus:
            if len(selected) >= cap:
                break
            if item["issue_key"] in seen_keys:
                continue
            if predicate(item):
                selected.append(item)
                seen_keys.add(item["issue_key"])

    half_cap = max_rows // 2
    add_items(
        lambda x: x.get("flag_p1_critical") == "Y"
        or x.get("flag_new_high_priority") == "Y"
        or x.get("flag_due_5bd") == "Y",
        half_cap,
    )
    add_items(lambda x: True, max_rows)
    header = [
        "issue_key",
        "issue_type",
        "route_bucket",
        "status",
        "priority",
        "assignee",
        "open_age_days",
        "stale_days_since_update",
        "overdue_days",
        "due_in_business_days",
        "due_in_calendar_days",
        "updated_at",
        "due_date",
        "executive_flag_reason",
        "flag_p1_critical",
        "flag_new_high_priority",
        "flag_due_5bd",
        "flag_overdue_due_date",
        "flag_sla_breach",
        "flag_stale_14d",
        "recommended_action",
        "summary",
    ]
    rows = [header]
    for item in selected[:max_rows]:
        rows.append([item.get(col, "") for col in header])
    return rows


def fetch_master_rows(db_path, client, account, route_bucket, contextual_fields=None, top_extra_fields=25, min_coverage=0.05):
    if not os.path.exists(db_path):
        return []
    contextual_fields = contextual_fields or []
    conn = sqlite3.connect(db_path)
    try:
        cursor = conn.execute(
            """
            SELECT ic.issue_key, ic.issue_type, ic.route_bucket, ic.status, ic.priority, ic.summary,
                   ic.assignee, ic.reporter, ic.updated_at, ic.due_date, ic.resolved_at,
                   ic.active_flag, ic.project_key, ic.last_seen_batch_id, ic.extras_json, ih.payload_json
            FROM issue_current ic
            LEFT JOIN issue_history ih
              ON ih.version_id = ic.current_version_id
            WHERE ic.client = ? AND ic.account = ? AND ic.route_bucket = ?
            ORDER BY ic.active_flag DESC, ic.updated_at DESC, ic.issue_key;
            """,
            (client, account, route_bucket),
        )
        raw_rows = cursor.fetchall()
    finally:
        conn.close()

    total = len(raw_rows)
    if total == 0:
        return []

    parsed_rows = []
    field_counts = {}
    for r in raw_rows:
        extras = parse_extras(r[14] if len(r) > 14 else "")
        payload = parse_extras(r[15] if len(r) > 15 else "")
        parsed_rows.append((r, extras))
        for k, v in extras.items():
            if str(v).strip():
                field_counts[k] = field_counts.get(k, 0) + 1
        for k, v in payload.items():
            if str(v).strip():
                field_counts[k] = field_counts.get(k, 0) + 1

    prioritized = []
    for f in contextual_fields:
        if field_counts.get(f, 0) > 0:
            prioritized.append(f)

    excluded_dynamic_keys = {
        "issue_key",
        "issue_type",
        "route_bucket",
        "status",
        "priority",
        "summary",
        "assignee",
        "reporter",
        "creator",
        "created_at",
        "updated_at",
        "due_date",
        "resolved_at",
        "active_flag",
        "project_key",
        "project_name",
        "last_seen_batch_id",
        "extras_json",
        "payload_json",
    }
    excluded_norm = {normalize_key(x) for x in excluded_dynamic_keys}
    frequent = [
        k
        for k, _ in sorted(field_counts.items(), key=lambda x: (-x[1], x[0]))
        if (field_counts.get(k, 0) / float(total)) >= min_coverage and k not in prioritized and normalize_key(k) not in excluded_norm
    ]
    selected_extras = (prioritized + frequent)[:top_extra_fields]

    header = [
        "issue_key",
        "issue_type",
        "route_bucket",
        "status",
        "priority",
        "summary",
        "assignee",
        "reporter",
        "creator",
        "created_at",
        "updated_at",
        "due_date",
        "resolved_at",
        "active_flag",
        "project_key",
        "project_name",
        "last_seen_batch_id",
    ] + [f"jira_field::{x}" for x in selected_extras]
    normalized_rows = [header]
    for r, extras in parsed_rows:
        payload = parse_extras(r[15] if len(r) > 15 else "")
        creator = payload.get("creator", "") or get_extra_value(extras, ["Creator", "creator", "Creator Id"])
        created_at = payload.get("created_at", "") or get_extra_value(extras, ["Created", "created", "Created at"])
        project_name = payload.get("project_name", "") or get_extra_value(extras, ["Project name", "Project Name"])
        row = [
            r[0],
            r[1],
            r[2],
            r[3],
            r[4],
            r[5],
            r[6],
            r[7],
            creator,
            created_at,
            r[8],
            r[9],
            r[10],
            r[11],
            r[12],
            project_name,
            r[13],
        ]
        dynamic_values = []
        for field in selected_extras:
            value = payload.get(field, extras.get(field, ""))
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            dynamic_values.append(value)
        row.extend(dynamic_values)
        normalized_rows.append(row)
    return normalized_rows


def find_file(consumer_dir, base_name, manifest_artifacts=None):
    if manifest_artifacts:
        manifest_path = manifest_artifacts.get(base_name)
        if manifest_path and os.path.exists(manifest_path):
            return manifest_path
    exact = os.path.join(consumer_dir, f"{base_name}.csv")
    if os.path.exists(exact):
        return exact
    legacy_suffix = "_default_client_default_account.csv"
    matches = [
        f for f in os.listdir(consumer_dir)
        if f.startswith(base_name)
        and f.endswith(".csv")
        and not f.endswith(legacy_suffix)
    ]
    if not matches:
        return None
    matches.sort(reverse=True)
    return os.path.join(consumer_dir, matches[0])


def build_workbook(root, client_label, account_label, client_key="default_client", account_key="default_account"):
    consumer_dir = os.path.join(root, "outputs", "consumer")
    db_path = get_db_path(root)
    if not os.path.isdir(consumer_dir):
        raise RuntimeError(f"Consumer folder not found: {consumer_dir}")
    cfg_path = os.path.join(root, "config", "jira_pipeline_config.json")
    control_tower_cfg = {}
    artifact_manifest = load_latest_artifact_manifest(root, client_key, account_key)
    manifest_artifacts = artifact_manifest.get("artifacts", {}) if artifact_manifest else {}
    if os.path.exists(cfg_path):
        control_tower_cfg = (load_json_config(cfg_path).get("control_tower", {}) or {})

    # Core operational datasets (CSV-backed sheets)
    datasets = [
        ("Executive Dashboard", "executive_hygiene_dashboard"),
        ("Control Tower Queue", "control_tower_priority_queue"),
        ("Active AI Queue", "smart_review_queue_active_only"),
        ("Full AI Queue", "smart_review_queue"),
        ("Active Worklist", "active_worklist"),
        ("SLA Breaches", "status_sla_breaches"),
        ("SLA Summary", "status_sla_summary"),
        ("Status Dwell Watchlist", "status_dwell_watchlist"),
        ("Volatility & Reopen Watchlist", "volatility_and_reopen_watchlist"),
        ("Hygiene by Team", "hygiene_findings_by_team"),
        ("Decision Register", "decision_register"),
        ("Insight Register", "insight_register"),
        ("Workflow Summary", "status_workflow_summary"),
        ("Daily Change Trend", "daily_change_trend"),
        ("Route Snapshot", "route_snapshot"),
        # Relationship / defect intelligence outputs
        ("Issue Relationship Bridge", "issue_relationship_bridge"),
        ("Relationship Summary", "relationship_summary_by_type"),
        ("Critical Path Chains", "critical_path_chain_rollup"),
        ("CR Dependency Rollup", "change_request_dependency_rollup"),
        ("RAID Dependency Rollup", "raid_dependency_rollup"),
        ("Orphan Critical Defects", "orphan_critical_defects"),
        ("Role Cheat Sheet", "file_opening_cheat_sheet_by_role"),
    ]

    wb = Workbook()
    overview = wb.active
    overview.title = "Overview"
    overview["A1"] = f"JIRA Team Dashboard ({client_label} / {account_label})"
    overview["A1"].font = Font(size=14, bold=True)
    overview["A2"] = f"Generated UTC: {datetime.now(timezone.utc).isoformat()}"
    overview["A4"] = "Sheet"
    overview["B4"] = "Source File"
    overview["C4"] = "Rows"
    overview["D4"] = "Columns"
    for cell in ("A4", "B4", "C4", "D4"):
        overview[cell].font = Font(bold=True)

    def add_overview_row(idx, sheet_name, source_name, rows, cols):
        overview.cell(row=idx, column=1, value=sheet_name)
        overview.cell(row=idx, column=2, value=source_name)
        overview.cell(row=idx, column=3, value=rows)
        overview.cell(row=idx, column=4, value=cols)
        overview.cell(row=idx, column=1).hyperlink = f"#'{sheet_name}'!A1"
        overview.cell(row=idx, column=1).style = "Hyperlink"

    used = {"Overview"}
    row_idx = 5
    contextual_fields = load_contextual_fields(root)

    # Curated executive sheet (multi-signal, not SLA-only)
    exec_focus_rows = build_executive_focus_rows(db_path, client_key, account_key, root, max_rows=200)
    if exec_focus_rows:
        exec_focus_name = sanitize_sheet_name("Executive Focus (Top)", used)
        r, c = write_rows_sheet(wb, exec_focus_name, exec_focus_rows)
        add_overview_row(row_idx, exec_focus_name, "issue_current + issue_sla_snapshot (db)", r, c)
        row_idx += 1

    # Master route tabs with core + frequency-based Jira contextual fields
    master_raid_rows = fetch_master_rows(
        db_path,
        client_key,
        account_key,
        "raid",
        contextual_fields=contextual_fields.get("raid", []),
        top_extra_fields=30,
        min_coverage=0.03,
    )
    if master_raid_rows:
        name = sanitize_sheet_name("Master RAID", used)
        r, c = write_rows_sheet(wb, name, master_raid_rows)
        add_overview_row(row_idx, name, "issue_current (db)", r, c)
        row_idx += 1
    master_change_rows = fetch_master_rows(
        db_path,
        client_key,
        account_key,
        "change",
        contextual_fields=contextual_fields.get("change", []),
        top_extra_fields=30,
        min_coverage=0.03,
    )
    if master_change_rows:
        name = sanitize_sheet_name("Master Change Requests", used)
        r, c = write_rows_sheet(wb, name, master_change_rows)
        add_overview_row(row_idx, name, "issue_current (db)", r, c)
        row_idx += 1
    master_defect_rows = fetch_master_rows(
        db_path,
        client_key,
        account_key,
        "defect",
        contextual_fields=contextual_fields.get("defect", []),
        top_extra_fields=25,
        min_coverage=0.03,
    )
    if master_defect_rows:
        name = sanitize_sheet_name("Master Defects", used)
        r, c = write_rows_sheet(wb, name, master_defect_rows)
        add_overview_row(row_idx, name, "issue_current (db)", r, c)
        row_idx += 1
    master_agile_rows = fetch_master_rows(
        db_path,
        client_key,
        account_key,
        "agile",
        contextual_fields=contextual_fields.get("agile", []),
        top_extra_fields=25,
        min_coverage=0.03,
    )
    if master_agile_rows:
        name = sanitize_sheet_name("Master Agile (Feature/Epic)", used)
        r, c = write_rows_sheet(wb, name, master_agile_rows)
        add_overview_row(row_idx, name, "issue_current (db)", r, c)
        row_idx += 1

    control_tower_path = find_file(
        consumer_dir,
        "control_tower_priority_queue",
        manifest_artifacts=manifest_artifacts,
    )
    rel_exception_rows = build_relationship_exception_rows(
        control_tower_path,
        max_rows=int(control_tower_cfg.get("relationship_exception_max_rows", 200)),
    )
    if rel_exception_rows:
        rel_exception_name = sanitize_sheet_name("Relationship Integrity Actions", used)
        r, c = write_rows_sheet(wb, rel_exception_name, rel_exception_rows)
        source_name = os.path.basename(control_tower_path) if control_tower_path else "control_tower_priority_queue"
        add_overview_row(row_idx, rel_exception_name, f"{source_name} (derived)", r, c)
        row_idx += 1

    for label, file_base in datasets:
        path = find_file(consumer_dir, file_base, manifest_artifacts=manifest_artifacts)
        if not path:
            continue
        sheet_name = sanitize_sheet_name(label, used)
        rows, cols = write_dataset_sheet(wb, sheet_name, path)
        add_overview_row(row_idx, sheet_name, os.path.basename(path), rows, cols)
        row_idx += 1

    auto_fit_columns(overview, max_width=80)
    output_path = os.path.join(consumer_dir, f"JIRA_Team_Dashboard_{client_label}_{account_label}.xlsx")
    try:
        wb.save(output_path)
        return output_path
    except PermissionError:
        fallback = os.path.join(
            consumer_dir,
            f"JIRA_Team_Dashboard_{client_label}_{account_label}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.xlsx",
        )
        wb.save(fallback)
        return fallback


def main():
    parser = argparse.ArgumentParser(description="Build Excel workbook from JIRA consumer outputs.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--client-label", default="", help="Display label for client (used in filename and title).")
    parser.add_argument("--account-label", default="", help="Display label for account (used in filename and title).")
    parser.add_argument("--client", default="", help="Client key as stored in the DB.")
    parser.add_argument("--account", default="", help="Account key as stored in the DB.")
    args = parser.parse_args()

    config = load_pipeline_config(args.root)
    client, account = resolve_client_account(
        config,
        args.client or "",
        args.account or "",
        context="build_team_dashboard_excel.py",
    )
    client_label = (args.client_label or client).strip()
    account_label = (args.account_label or account).strip()
    output = build_workbook(args.root, client_label, account_label, client, account)
    print(output)


if __name__ == "__main__":
    main()
