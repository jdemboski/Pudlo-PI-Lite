import argparse
import csv
import datetime as dt
import json
import os
import re
import zipfile

from insight_workbench import (
    build_issue_packet,
    connect_db,
    ensure_dirs,
    get_extra,
    is_active_status,
    is_change_request_issue,
    is_raid_issue,
    normalize_text,
    utc_stamp,
)
from jira_shared import load_latest_artifact_manifest, load_pipeline_config, safe_token

KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")

# ---------------------------------------------------------------------------
# Prompt loading — template lives in JIRA/config/pm_handoff_prompts.json
# ---------------------------------------------------------------------------
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PROMPTS_CONFIG = os.path.join(_SCRIPT_DIR, "..", "config", "pm_handoff_prompts.json")


def _load_pm_prompt_template():
    """Load PM recommendation prompt template from config.

    Falls back to an inline minimal template if the config file is missing,
    so the script does not hard-fail in unexpected environments. Prefer editing
    JIRA/config/pm_handoff_prompts.json over changing this function.
    """
    config_path = os.path.normpath(_PROMPTS_CONFIG)
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        template = data.get("pm_recommendation", {}).get("template")
        if template:
            return template
    # Fallback: raise with a clear message so the missing config is diagnosed.
    raise FileNotFoundError(
        f"PM prompt config not found or missing 'pm_recommendation.template' key: {config_path}\n"
        "Run from JIRA/ root, or check that JIRA/config/pm_handoff_prompts.json exists."
    )


PM_PROMPT_TEMPLATE = _load_pm_prompt_template()


def load_active_lookup(manifest):
    artifacts = (manifest or {}).get("artifacts", {})
    path = artifacts.get("active_issue_snapshot")
    lookup = {}
    if not path or not os.path.exists(path):
        return lookup
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            key = (row.get("issue_key") or "").strip().upper()
            if key:
                lookup[key] = row
    return lookup


def load_bridge_rows(manifest):
    artifacts = (manifest or {}).get("artifacts", {})
    path = artifacts.get("issue_relationship_bridge")
    if not path or not os.path.exists(path):
        return [], path
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle)), path


def derive_target_key(row):
    target_issue_key = (row.get("target_issue_key") or "").strip().upper()
    if target_issue_key:
        return target_issue_key
    target_value = (row.get("target_value") or "").strip().upper()
    if KEY_PATTERN.match(target_value):
        return target_value
    return ""


def determine_relation_kind(row):
    source_column = (row.get("source_column") or "").strip().lower()
    link_direction = (row.get("link_direction") or "").strip().lower()
    link_type = (row.get("link_type") or "").strip().lower()
    if source_column in {"parent key", "parent id"} or (link_direction == "hierarchy" and link_type == "parent"):
        return "parent"
    return "linked"


def relation_summary_text(item):
    key = item.get("issue_key", "")
    issue_type = item.get("issue_type", "")
    status = item.get("status", "")
    priority = item.get("priority", "")
    summary = normalize_text(item.get("summary", ""))
    relation_note = item.get("relation_note", "")
    bits = [key]
    detail = [part for part in [issue_type, status, priority] if part]
    if detail:
        bits.append("[" + " | ".join(detail) + "]")
    if relation_note:
        bits.append(f"({relation_note})")
    if summary:
        bits.append(summary)
    return " ".join(bits).strip()


def is_open_like(status_text, config=None):
    return is_active_status(status_text or "", config)


def build_relationship_index(bridge_rows, packet_lookup, active_lookup):
    relation_index = {}

    def ensure_entry(issue_key):
        relation_index.setdefault(
            issue_key,
            {
                "parents": {},
                "children": {},
                "linked": {},
                "unresolved": {},
            },
        )
        return relation_index[issue_key]

    def resolve_issue(target_key, row):
        if target_key in packet_lookup:
            packet = packet_lookup[target_key]
            return {
                "issue_key": target_key,
                "issue_type": packet.get("issue_type", ""),
                "status": packet.get("status", ""),
                "priority": packet.get("priority", ""),
                "summary": packet.get("summary", ""),
            }
        if target_key in active_lookup:
            active = active_lookup[target_key]
            return {
                "issue_key": target_key,
                "issue_type": active.get("issue_type", ""),
                "status": active.get("status", ""),
                "priority": "",
                "summary": active.get("summary", ""),
            }
        target_type = (row.get("target_issue_type") or "").strip()
        target_status = (row.get("target_status") or "").strip()
        target_priority = (row.get("target_priority") or "").strip()
        target_summary = (row.get("target_summary") or "").strip()
        if any([target_type, target_status, target_priority, target_summary]):
            return {
                "issue_key": target_key,
                "issue_type": target_type,
                "status": target_status,
                "priority": target_priority,
                "summary": target_summary,
            }
        return None

    for row in bridge_rows:
        source_key = (row.get("source_issue_key") or "").strip().upper()
        if not source_key:
            continue
        target_key = derive_target_key(row)
        relation_kind = determine_relation_kind(row)
        source_entry = ensure_entry(source_key)
        link_type = (row.get("link_type") or "").strip()
        link_direction = (row.get("link_direction") or "").strip()
        relation_note = f"{link_direction}:{link_type}".strip(":")

        if not target_key:
            unresolved_token = (row.get("target_value") or "").strip()
            if unresolved_token:
                source_entry["unresolved"][unresolved_token] = {
                    "issue_key": unresolved_token,
                    "relation_note": relation_note,
                    "summary": "",
                    "status": "",
                    "issue_type": "",
                    "priority": "",
                }
            continue

        resolved = resolve_issue(target_key, row)
        if not resolved:
            source_entry["unresolved"][target_key] = {
                "issue_key": target_key,
                "relation_note": relation_note,
                "summary": "",
                "status": "",
                "issue_type": "",
                "priority": "",
            }
            continue

        resolved["relation_note"] = relation_note
        if relation_kind == "parent":
            source_entry["parents"][target_key] = resolved
            target_entry = ensure_entry(target_key)
            inverse = dict(packet_lookup.get(source_key, {}))
            if inverse:
                child_row = {
                    "issue_key": source_key,
                    "issue_type": inverse.get("issue_type", ""),
                    "status": inverse.get("status", ""),
                    "priority": inverse.get("priority", ""),
                    "summary": inverse.get("summary", ""),
                    "relation_note": "inverse:child",
                }
            else:
                child_row = {
                    "issue_key": source_key,
                    "issue_type": row.get("source_issue_type", ""),
                    "status": row.get("source_status", ""),
                    "priority": row.get("source_priority", ""),
                    "summary": row.get("source_summary", ""),
                    "relation_note": "inverse:child",
                }
            target_entry["children"][source_key] = child_row
        else:
            source_entry["linked"][target_key] = resolved
            target_entry = ensure_entry(target_key)
            inverse = {
                "issue_key": source_key,
                "issue_type": row.get("source_issue_type", ""),
                "status": row.get("source_status", ""),
                "priority": row.get("source_priority", ""),
                "summary": row.get("source_summary", ""),
                "relation_note": "inverse:linked",
            }
            target_entry["linked"][source_key] = inverse

    return relation_index


def build_content_bundle(packet):
    extras = packet.get("extras_json", {}) or {}
    fields = [
        ("Summary", packet.get("summary", "")),
        ("Description", packet.get("description", "")),
        ("Comments", packet.get("comments_context", "")),
        ("Impact", get_extra(extras, "Custom field (Impact)")),
        ("Probability", get_extra(extras, "Custom field (Probability)")),
        ("Risk Exposure Score", get_extra(extras, "Custom field (Risk Exposure Score)")),
        ("Mitigation Plan", get_extra(extras, "Custom field (Mitigation Plan)")),
        ("Contingency Plan", get_extra(extras, "Custom field (Contingency Plan)")),
        ("Reason for Change", get_extra(extras, "Custom field (Reason for Change)")),
        ("Business Value/Benefit", get_extra(extras, "Custom field (Business Value/Benefit)")),
        ("Approvers", get_extra(extras, "Custom field (Approvers)")),
        ("Endorser", get_extra(extras, "Custom field (Endorser)")),
        ("Status Change History", get_extra(extras, "Custom field (Status Change History)")),
        ("Business Unit", get_extra(extras, "Custom field (Business Unit)")),
        ("Region", get_extra(extras, "Custom field (Region)")),
    ]
    lines = []
    for label, value in fields:
        value_text = normalize_text(str(value or ""))
        if value_text:
            lines.append(f"{label}: {value_text}")
    return " | ".join(lines)


def build_deterministic_guardrail_summary(packet, rel_entry, config=None):
    flags = []
    if packet.get("hygiene_context", ""):
        flags.append(f"hygiene={packet.get('hygiene_context', '')}")
    if packet.get("sla_context", ""):
        flags.append(f"sla={packet.get('sla_context', '')}")
    if packet.get("urgency_bucket", ""):
        flags.append(f"urgency_bucket={packet.get('urgency_bucket', '')}")
    if packet.get("time_sensitivity_summary", ""):
        flags.append(packet.get("time_sensitivity_summary", ""))

    parents = list(rel_entry.get("parents", {}).values())
    children = list(rel_entry.get("children", {}).values())
    linked = list(rel_entry.get("linked", {}).values())
    unresolved = list(rel_entry.get("unresolved", {}).values())
    if any(is_open_like(item.get("status", ""), config) for item in children):
        flags.append("open_child_present=true")
    if any(is_open_like(item.get("status", ""), config) for item in linked):
        flags.append("open_linked_item_present=true")
    if any("escalat" in (item.get("status", "") or "").lower() for item in parents):
        flags.append("parent_escalated=true")
    if unresolved:
        flags.append(f"unresolved_related_items={len(unresolved)}")
    return " | ".join(flags)


def build_relationship_context_fields(rel_entry, config=None):
    parents = [relation_summary_text(item) for item in rel_entry.get("parents", {}).values()]
    children = [relation_summary_text(item) for item in rel_entry.get("children", {}).values()]
    linked = [relation_summary_text(item) for item in rel_entry.get("linked", {}).values()]
    unresolved = [relation_summary_text(item) for item in rel_entry.get("unresolved", {}).values()]

    flags = []
    if any(is_open_like(item.get("status", ""), config) for item in rel_entry.get("parents", {}).values()):
        flags.append("open_parent")
    if any(is_open_like(item.get("status", ""), config) for item in rel_entry.get("children", {}).values()):
        flags.append("open_child")
    if any(is_open_like(item.get("status", ""), config) for item in rel_entry.get("linked", {}).values()):
        flags.append("open_linked_item")
    if any("escalat" in (item.get("status", "") or "").lower() for item in rel_entry.get("parents", {}).values()):
        flags.append("parent_escalated")
    if unresolved:
        flags.append("unresolved_related_items")

    closure_blocker = ""
    if "open_child" in flags:
        closure_blocker = "Open child item present."
    elif "open_linked_item" in flags:
        closure_blocker = "Open linked dependency/item present."
    elif "unresolved_related_items" in flags:
        closure_blocker = "Related-item resolution incomplete."

    return {
        "related_parent_context": " | ".join(parents[:8]),
        "related_child_context": " | ".join(children[:12]),
        "related_linked_context": " | ".join(linked[:12]),
        "related_unresolved_context": " | ".join(unresolved[:12]),
        "relationship_impact_flags": "; ".join(flags),
        "closure_blocker_signal": closure_blocker,
    }


def route_sort_key(packet):
    route_order = {"raid": 0, "change": 1}
    urgency_order = {
        "critical_now": 0,
        "action_this_week": 1,
        "watch_stale": 2,
        "monitor": 3,
    }
    return (
        route_order.get(packet.get("route_bucket", ""), 9),
        urgency_order.get(packet.get("urgency_bucket", ""), 9),
        packet.get("days_since_update") if packet.get("days_since_update") is not None else -1,
        packet.get("issue_key", ""),
    )


def write_csv(path, headers, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def zip_run_directory(run_dir, zip_path):
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for current_root, _, files in os.walk(run_dir):
            for name in files:
                full_path = os.path.join(current_root, name)
                rel_path = os.path.relpath(full_path, run_dir)
                zf.write(full_path, arcname=rel_path)


def fetch_target_issue_rows(conn, client, account, include_inactive, limit):
    where_clauses = [
        "ic.client = ?",
        "ic.account = ?",
        "COALESCE(ic.route_bucket, '') IN ('raid', 'change')",
    ]
    params = [client, account]
    if not include_inactive:
        where_clauses.append("ic.active_flag = 1")

    sql = f"""
        SELECT ic.issue_key, COALESCE(ic.issue_id, ''), ic.issue_type, ic.status, ic.summary,
               COALESCE(ic.project_key, ''), COALESCE(ic.priority, ''), COALESCE(ic.assignee, ''), COALESCE(ic.reporter, ''),
               COALESCE(ic.updated_at, ''), COALESCE(ic.resolved_at, ''), COALESCE(ic.due_date, ''),
               COALESCE(ic.route_bucket, ''), COALESCE(ic.extras_json, ''), COALESCE(ih.payload_json, '{{}}')
        FROM issue_current ic
        LEFT JOIN issue_history ih
          ON ih.client = ic.client AND ih.account = ic.account AND ih.issue_key = ic.issue_key AND ih.is_current = 1
        WHERE {" AND ".join(where_clauses)}
        ORDER BY ic.active_flag DESC, ic.updated_at DESC, ic.issue_key
    """
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(limit)
    sql += ";"
    return conn.execute(sql, params).fetchall()


def export_pm_handoff(args):
    root = os.path.abspath(args.root)
    ensure_dirs(root)
    config = load_pipeline_config(root)
    conn, db_path = connect_db(root)
    try:
        rows = fetch_target_issue_rows(conn, args.client, args.account, args.include_inactive, args.limit)
        now_utc = dt.datetime.now(dt.timezone.utc)

        packets = []
        packet_lookup = {}
        for row in rows:
            packet = build_issue_packet(conn, args.client, args.account, row, now_utc, config)
            if not (is_raid_issue(packet.get("issue_type", ""), packet.get("route_bucket", "")) or is_change_request_issue(packet.get("issue_type", ""), packet.get("route_bucket", ""))):
                continue
            packets.append(packet)
            packet_lookup[packet.get("issue_key", "").upper()] = packet

        manifest = load_latest_artifact_manifest(root, args.client, args.account)
        active_lookup = load_active_lookup(manifest)
        bridge_rows, bridge_path = load_bridge_rows(manifest)
        relation_index = build_relationship_index(bridge_rows, packet_lookup, active_lookup)

        packets = sorted(packets, key=route_sort_key)
        export_rows = []
        for packet in packets:
            issue_key = packet.get("issue_key", "").upper()
            rel_entry = relation_index.get(issue_key, {"parents": {}, "children": {}, "linked": {}, "unresolved": {}})
            rel_fields = build_relationship_context_fields(rel_entry, config)
            export_rows.append(
                {
                    "issue_key": packet.get("issue_key", ""),
                    "route_bucket": packet.get("route_bucket", ""),
                    "issue_type": packet.get("issue_type", ""),
                    "status": packet.get("status", ""),
                    "priority": packet.get("priority", ""),
                    "assignee": packet.get("assignee", ""),
                    "project_key": packet.get("project_key", ""),
                    "updated_at": packet.get("updated_at", ""),
                    "created_at": packet.get("created_at", ""),
                    "due_date": packet.get("due_date", ""),
                    "days_since_update": packet.get("days_since_update", ""),
                    "days_to_due": packet.get("days_to_due", ""),
                    "overdue_days": packet.get("overdue_days", ""),
                    "urgency_bucket": packet.get("urgency_bucket", ""),
                    "time_sensitivity_summary": packet.get("time_sensitivity_summary", ""),
                    "content_review_bundle": build_content_bundle(packet),
                    "summary": packet.get("summary", ""),
                    "description": packet.get("description", ""),
                    "comments_context": packet.get("comments_context", ""),
                    "governance_signals_json": json.dumps(packet.get("governance_signals", {}), ensure_ascii=True),
                    "recent_change_context": packet.get("recent_change_context", ""),
                    "hygiene_context": packet.get("hygiene_context", ""),
                    "sla_context": packet.get("sla_context", ""),
                    "related_parent_context": rel_fields["related_parent_context"],
                    "related_child_context": rel_fields["related_child_context"],
                    "related_linked_context": rel_fields["related_linked_context"],
                    "related_unresolved_context": rel_fields["related_unresolved_context"],
                    "relationship_impact_flags": rel_fields["relationship_impact_flags"],
                    "closure_blocker_signal": rel_fields["closure_blocker_signal"],
                    "deterministic_guardrail_summary": build_deterministic_guardrail_summary(packet, rel_entry, config),
                    "analysis_question_pack": packet.get("analysis_question_pack", ""),
                    "all_extra_fields_json": json.dumps(packet.get("extras_json", {}), ensure_ascii=True),
                }
            )

        stamp = utc_stamp()
        run_folder_name = f"{safe_token(args.client)}_{safe_token(args.account)}_{stamp}_pm_recommendation"
        run_dir = os.path.join(root, "outputs", "insight", "runs", run_folder_name)
        os.makedirs(run_dir, exist_ok=True)
        batch_dir = os.path.join(run_dir, "batches")
        os.makedirs(batch_dir, exist_ok=True)

        headers = list(export_rows[0].keys()) if export_rows else []
        all_csv = os.path.join(run_dir, "pm_recommendation_input_pack.csv")
        if export_rows:
            write_csv(all_csv, headers, export_rows)
        else:
            write_csv(all_csv, ["issue_key"], [])

        prompt_path = os.path.join(run_dir, "pm_recommendation_prompt_template.txt")
        with open(prompt_path, "w", encoding="utf-8") as handle:
            handle.write(
                PM_PROMPT_TEMPLATE.format(
                    current_date=now_utc.date().isoformat(),
                    source_csv=all_csv,
                )
            )

        handoff_email_path = os.path.join(run_dir, "handoff_email.txt")
        with open(handoff_email_path, "w", encoding="utf-8") as handle:
            handle.write(
                "\n".join(
                    [
                        f"Subject: {args.client} {args.account} PM Recommendation Review Handoff",
                        "",
                        "Hi [Name],",
                        "",
                        "Attached are the PM recommendation review input batches for Jira RAID and Change Request items.",
                        "This is a separate activity from the existing executive review prompt flow.",
                        "",
                        "Use the attached batch CSV and the prompt text file to run Claude locally.",
                        "Return CSV only using the exact output schema defined in the prompt.",
                        "",
                        "Attachments to use:",
                        "- pm_recommendation_prompt_template.txt",
                        "- batches\\pm_recommendation_input_batch_001.csv (and remaining batches)",
                        "",
                        "Please return one output CSV per batch with the same row count as the input batch.",
                        "",
                        "Thanks,",
                        "[Your Name]",
                    ]
                )
            )

        batch_manifest = []
        for index in range(0, len(export_rows), args.batch_size):
            batch_number = (index // args.batch_size) + 1
            batch_rows = export_rows[index : index + args.batch_size]
            batch_csv = os.path.join(batch_dir, f"pm_recommendation_input_batch_{batch_number:03d}.csv")
            write_csv(batch_csv, headers, batch_rows)
            batch_prompt = os.path.join(batch_dir, f"pm_recommendation_prompt_batch_{batch_number:03d}.txt")
            with open(batch_prompt, "w", encoding="utf-8") as handle:
                handle.write(
                    PM_PROMPT_TEMPLATE.format(
                        current_date=now_utc.date().isoformat(),
                        source_csv=batch_csv,
                    )
                )
            batch_manifest.append(
                {
                    "batch_number": batch_number,
                    "record_count": len(batch_rows),
                    "input_csv": batch_csv,
                    "prompt_template_txt": batch_prompt,
                }
            )

        selection_summary = {
            "client": args.client,
            "account": args.account,
            "stamp": stamp,
            "include_inactive": bool(args.include_inactive),
            "input_record_count": len(rows),
            "selected_record_count": len(export_rows),
            "route_counts": {
                "raid": sum(1 for row in export_rows if row.get("route_bucket") == "raid"),
                "change": sum(1 for row in export_rows if row.get("route_bucket") == "change"),
            },
            "artifact_sources": {
                "relationship_bridge": bridge_path,
                "active_snapshot_present": bool(active_lookup),
            },
        }
        selection_summary_path = os.path.join(run_dir, "pm_recommendation_selection_summary.json")
        with open(selection_summary_path, "w", encoding="utf-8") as handle:
            json.dump(selection_summary, handle, indent=2)

        batch_manifest_path = os.path.join(run_dir, "pm_recommendation_batch_manifest.json")
        with open(batch_manifest_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": args.client,
                    "account": args.account,
                    "stamp": stamp,
                    "batch_size": args.batch_size,
                    "batch_count": len(batch_manifest),
                    "selected_records": len(export_rows),
                    "batches": batch_manifest,
                },
                handle,
                indent=2,
            )

        run_manifest_path = os.path.join(run_dir, "run_manifest_pm_recommendation.json")
        with open(run_manifest_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "client": args.client,
                    "account": args.account,
                    "stamp": stamp,
                    "db_path": db_path,
                    "record_count": len(export_rows),
                    "batch_count": len(batch_manifest),
                    "artifacts": {
                        "input_pack_csv": all_csv,
                        "prompt_template_txt": prompt_path,
                        "handoff_email_txt": handoff_email_path,
                        "selection_summary_json": selection_summary_path,
                        "batch_manifest_json": batch_manifest_path,
                    },
                },
                handle,
                indent=2,
            )

        zip_path = os.path.join(root, "outputs", "insight", "packages", f"insight_run_{run_folder_name}.zip")
        zip_run_directory(run_dir, zip_path)

        print(
            json.dumps(
                {
                    "status": "pm_recommendation_handoff_exported",
                    "run_dir": run_dir,
                    "run_bundle_zip": zip_path,
                    "record_count": len(export_rows),
                    "batch_count": len(batch_manifest),
                    "selection_summary_json": selection_summary_path,
                    "batch_manifest_json": batch_manifest_path,
                },
                indent=2,
            )
        )
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Build PM-specific LLM handoff package for RAID and Change Request recommendations.")
    parser.add_argument("--root", required=True, help="Root JIRA folder path.")
    parser.add_argument("--client", default="default_client")
    parser.add_argument("--account", default="default_account")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--include-inactive", action="store_true")
    args = parser.parse_args()
    export_pm_handoff(args)


if __name__ == "__main__":
    main()
