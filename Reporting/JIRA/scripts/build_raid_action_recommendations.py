import argparse
import datetime as dt
import json
import os
import re
from collections import defaultdict

from insight_workbench import (
    connect_db,
    first_nonempty,
    get_extra,
    parse_extras,
    select_best_payload,
)
from jira_shared import (
    get_stale_threshold_days,
    is_terminal_status,
    load_json_config,
    normalize_name,
    safe_token,
)
from jira_shared import (
    parse_jira_datetime as parse_datetime,
)
from openpyxl import Workbook
from openpyxl.styles import Font


def days_since(now_utc, value):
    parsed = parse_datetime(value)
    if not parsed:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    delta = now_utc - parsed.astimezone(dt.timezone.utc)
    return max(0, int(delta.total_seconds() // 86400))


def atlassian_doc_to_text(value):
    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        payload = json.loads(raw)
    except Exception:
        return raw
    chunks = []
    stack = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            text_value = node.get("text")
            if isinstance(text_value, str):
                chunks.append(text_value)
            content = node.get("content")
            if isinstance(content, list):
                stack.extend(reversed(content))
        elif isinstance(node, list):
            stack.extend(reversed(node))
    return " ".join(chunk.strip() for chunk in chunks if chunk and chunk.strip())


def parse_status_history_timestamp(status_history_text):
    raw = (status_history_text or "").strip()
    if not raw:
        return None
    # This field is Atlassian-document-format JSON (a rich-text history log), not plain text.
    text = atlassian_doc_to_text(raw)
    # Jira renders a narrow no-break space before AM/PM; normalize all whitespace variants.
    text = text.replace(" ", " ").replace(" ", " ")

    parsed = []
    for candidate in re.findall(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{4}|[+-]\d{2}:\d{2})?", text):
        value = parse_datetime(candidate)
        if value:
            parsed.append(value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc))

    for candidate in re.findall(r"[A-Za-z]{3} \d{1,2}, \d{4}, \d{1,2}:\d{2}:\d{2}\s*[AaPp][Mm]", text):
        normalized = re.sub(r"\s+", " ", candidate.strip())
        try:
            parsed.append(dt.datetime.strptime(normalized, "%b %d, %Y, %I:%M:%S %p").replace(tzinfo=dt.timezone.utc))
        except ValueError:
            continue

    if not parsed:
        return None
    return max(parsed).isoformat()


def assess_narrative_content(status_text, summary_text, narrative_text, updated_days, stale_threshold_days):
    summary = (summary_text or "").strip()
    body = (narrative_text or "").strip()
    joined = " ".join(item for item in (summary, body) if item).strip()
    joined_lower = joined.lower()
    quality_issues = []
    consistency_flags = []
    stale_substance_flag = False

    if len(summary) < 15:
        quality_issues.append("summary_too_short")
    if len(body) < 40:
        quality_issues.append("description_thin_or_missing")
    if len(joined) < 80:
        quality_issues.append("overall_context_thin")

    placeholders = ("tbd", "to be determined", "to be confirmed", "n/a", "unknown", "placeholder")
    if any(token in joined_lower for token in placeholders):
        quality_issues.append("placeholder_language_present")

    status_norm = normalize_name(status_text)
    resolved_words = ("resolved", "closed", "complete", "completed", "implemented", "done")
    open_words = ("open", "pending", "blocked", "awaiting", "in progress", "mitigation")

    if any(token in status_norm for token in ("monitoring", "open", "in progress", "mitigation", "escalated")) and any(
        token in joined_lower for token in resolved_words
    ):
        consistency_flags.append("open_status_with_resolved_narrative")

    if any(token in status_norm for token in ("resolved", "closed", "done")) and any(token in joined_lower for token in open_words):
        consistency_flags.append("terminal_status_with_open_narrative")

    if updated_days is not None and updated_days > (stale_threshold_days * 2):
        if any(token in joined_lower for token in ("awaiting", "pending", "follow up", "next steps", "tbd")):
            stale_substance_flag = True

    if len(quality_issues) >= 3 or consistency_flags:
        quality_grade = "low"
    elif quality_issues:
        quality_grade = "medium"
    else:
        quality_grade = "high"

    note_parts = []
    if quality_issues:
        note_parts.append("quality issues: " + ", ".join(quality_issues))
    if consistency_flags:
        note_parts.append("status consistency: " + ", ".join(consistency_flags))
    if stale_substance_flag:
        note_parts.append("narrative appears stale in substance")
    if not note_parts:
        note_parts.append("narrative appears coherent and status-aligned")

    return {
        "content_quality_grade": quality_grade,
        "content_quality_issues": "; ".join(quality_issues),
        "status_narrative_consistency_flags": "; ".join(consistency_flags),
        "stale_substance_flag": int(stale_substance_flag),
        "content_quality_consistency_note": " | ".join(note_parts),
    }


def fetch_route_rows(conn, client, account, route_name, include_inactive):
    where_clauses = ["ic.client = ?", "ic.account = ?", "ic.route_bucket = ?"]
    params = [client, account, route_name]
    if not include_inactive:
        where_clauses.append("ic.active_flag = 1")
    where_sql = " AND ".join(where_clauses)
    rows = conn.execute(
        f"""
        SELECT ic.issue_key, COALESCE(ic.issue_id, ''), ic.issue_type, ic.status, ic.summary,
               COALESCE(ic.project_key, ''), COALESCE(ic.priority, ''), COALESCE(ic.assignee, ''), COALESCE(ic.reporter, ''),
               COALESCE(ic.updated_at, ''), COALESCE(ic.resolved_at, ''), COALESCE(ic.due_date, ''),
               COALESCE(ic.route_bucket, ''), COALESCE(ic.extras_json, ''), COALESCE(ih.payload_json, '{{}}'),
               ic.last_seen_batch_id
        FROM issue_current ic
        LEFT JOIN issue_history ih
          ON ih.client = ic.client AND ih.account = ic.account AND ih.issue_key = ic.issue_key AND ih.is_current = 1
        WHERE {where_sql}
        ORDER BY ic.issue_key;
        """,
        params,
    ).fetchall()
    return rows


def fetch_related_issue_lookup(conn, client, account, issue_keys):
    keys = [key for key in issue_keys if key]
    if not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        f"""
        SELECT issue_key, COALESCE(issue_type, ''), COALESCE(status, ''), COALESCE(summary, '')
        FROM issue_current
        WHERE client = ? AND account = ? AND issue_key IN ({placeholders});
        """,
        [client, account, *keys],
    ).fetchall()
    return {
        issue_key: {"issue_type": issue_type, "status": status, "summary": summary}
        for issue_key, issue_type, status, summary in rows
    }


def fetch_relationship_tags(conn, client, account, issue_key, last_seen_batch_id):
    relationship_tags = defaultdict(set)
    one_degree_keys = []

    def resolve_other_key(target_value, target_key_hint):
        return (target_key_hint or target_value or "").strip().upper()

    direct_rows = conn.execute(
        """
        SELECT link_direction, link_type, target_value, COALESCE(target_issue_key_hint, '')
        FROM issue_link
        WHERE client = ? AND account = ? AND issue_key = ? AND batch_id = ?;
        """,
        (client, account, issue_key, last_seen_batch_id),
    ).fetchall()
    for direction, link_type, target_value, target_key_hint in direct_rows:
        other_key = resolve_other_key(target_value, target_key_hint)
        if not other_key:
            continue
        one_degree_keys.append(other_key)
        if str(direction).strip().lower() == "hierarchy" and str(link_type).strip().lower() == "parent":
            relationship_tags[other_key].add("parent")
        else:
            relationship_tags[other_key].add("linked")

    reverse_rows = conn.execute(
        """
        SELECT il.issue_key, il.link_direction, il.link_type
        FROM issue_link il
        JOIN issue_current ic
          ON ic.client = il.client AND ic.account = il.account AND ic.issue_key = il.issue_key
        WHERE il.client = ? AND il.account = ?
          AND il.batch_id = ic.last_seen_batch_id
          AND (il.target_issue_key_hint = ? OR il.target_value = ?);
        """,
        (client, account, issue_key, issue_key),
    ).fetchall()
    for source_key, direction, link_type in reverse_rows:
        other_key = (source_key or "").strip().upper()
        if not other_key or other_key == issue_key:
            continue
        one_degree_keys.append(other_key)
        if str(direction).strip().lower() == "hierarchy" and str(link_type).strip().lower() == "parent":
            relationship_tags[other_key].add("child")
        else:
            relationship_tags[other_key].add("linked")

    return one_degree_keys, relationship_tags


def collect_required_fields(config, route_name):
    cfg = (config or {}).get("required_field_validation", {}) or {}
    route_required = ((cfg.get("route_required_fields", {}) or {}).get(route_name, []) or [])
    status_rules = cfg.get("status_required_rules", []) or []
    return route_required, status_rules


def choose_recommendation(context):
    if context["excluded"]:
        return (
            "Skipped - Terminal Status",
            "Status is terminal per configured workflow/closed keywords; item excluded from active recommendation.",
            "terminal_status",
        )
    if context["related_resolution_limited"]:
        return (
            "Manual Review - Relationship Context Incomplete",
            "One-degree related items could not be fully resolved from available artifacts; verify linked issue state manually.",
            "unresolved_related_context",
        )
    if context["has_open_child_or_dependency"]:
        return (
            "Dependency/Child Follow-up Needed",
            "Related child/dependency items remain open; do not close until linked work is resolved.",
            "open_dependency_or_child",
        )
    if context["parent_escalated_flag"]:
        return (
            "Escalate",
            "Parent context is escalated, increasing delivery risk; escalate ownership and follow-up cadence.",
            "parent_escalated",
        )
    if context["missing_required_fields"]:
        return (
            "Update Required Fields",
            "Required fields for route/status are incomplete and must be populated before closure decisions.",
            "missing_required_fields",
        )
    if context["content_inconsistent_flag"] or context["content_quality_grade"] == "low":
        return (
            "Refresh Narrative / Status Alignment",
            "Narrative quality or status consistency is weak; update summary/description and align status to current reality.",
            "content_quality_or_consistency",
        )
    if context["stuck_by_dwell"] and context["status_since_source"] == "updated_at_fallback":
        return (
            "Manual Review - Dwell Signal Low Confidence",
            "Status dwell appears elevated, but status_since relies on updated timestamp fallback; verify true status-change timing before actioning.",
            "status_dwell_low_confidence",
        )
    if context["stuck_by_dwell"]:
        return (
            "Revisit / Follow Up",
            "Status dwell exceeds configured threshold; perform focused follow-up to unblock movement.",
            "status_dwell",
        )
    if context["stale_by_date"] or context["stale_substance_flag"]:
        return (
            "Revisit / Follow Up",
            "Item appears stale by recency and/or narrative substance; perform owner follow-up and refresh mitigation posture.",
            "stale_or_stale_substance",
        )
    if context["close_candidate_flag"]:
        return (
            "Close Candidate",
            "Narrative indicates action completion and related dependencies are closed or absent.",
            "close_candidate",
        )
    return (
        "Monitor - No Immediate Action",
        "Signals are healthy with no immediate intervention required.",
        "monitor",
    )


def evaluate_confidence(context, primary_driver):
    score = 0.9
    notes = []
    if context["related_resolution_limited"]:
        score -= 0.45
        notes.append("unresolved_related_items")
    if primary_driver in {"status_dwell", "status_dwell_low_confidence"}:
        if context["status_since_source"] == "updated_at_fallback":
            score -= 0.35
            notes.append("dwell_based_on_updated_at_fallback")
    if context["content_quality_grade"] == "low":
        score -= 0.15
        notes.append("low_content_quality")
    if context["content_inconsistent_flag"]:
        score -= 0.1
        notes.append("status_content_inconsistency")
    if context["missing_required_fields"]:
        score -= 0.1
        notes.append("missing_required_fields")
    if context["has_open_child_or_dependency"]:
        score -= 0.1
        notes.append("open_related_dependencies")

    score = max(0.0, min(1.0, score))
    if score >= 0.75:
        label = "high"
    elif score >= 0.5:
        label = "medium"
    else:
        label = "low"
    return label, round(score, 2), "; ".join(notes)


def write_workbook(output_path, rows, metadata, route_name):
    wb = Workbook()
    ws = wb.active
    ws.title = "Action Recommendations"
    ws["A1"] = f"{route_name.upper()} Action Recommendations"
    ws["A1"].font = Font(size=14, bold=True)
    ws["A2"] = metadata

    if not rows:
        ws["A4"] = "No in-scope RAID rows found."
        wb.save(output_path)
        return

    headers = list(rows[0].keys())
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=4, column=col_idx, value=header)
        cell.font = Font(bold=True)

    for row_idx, row in enumerate(rows, start=5):
        for col_idx, header in enumerate(headers, start=1):
            ws.cell(row=row_idx, column=col_idx, value=row.get(header))

    for column_cells in ws.columns:
        max_len = 0
        col_letter = column_cells[0].column_letter
        for cell in column_cells:
            cell_len = len(str(cell.value)) if cell.value is not None else 0
            if cell_len > max_len:
                max_len = cell_len
        ws.column_dimensions[col_letter].width = min(80, max(12, max_len + 2))

    ws.freeze_panes = "A5"
    wb.save(output_path)


def build_recommendations(args):
    root = os.path.abspath(args.root)
    config_path = os.path.abspath(args.config) if args.config else os.path.join(root, "config", "jira_pipeline_config.json")
    config = load_json_config(config_path)
    route_name = normalize_name(args.route)
    include_inactive = bool(args.include_inactive)

    conn, db_path = connect_db(root)

    raid_rows = fetch_route_rows(conn, args.client, args.account, route_name, include_inactive)
    if not raid_rows:
        raise RuntimeError(
            f"No issue_current rows found for route '{route_name}' (client={args.client}, account={args.account})."
        )

    now_utc = dt.datetime.now(dt.timezone.utc)
    stale_threshold_days = int(((config.get("hygiene_rules", {}) or {}).get("stale_no_update_days", 14)))
    required_fields, status_required_rules = collect_required_fields(config, route_name)
    contextual_fields = (config.get("contextual_fields_by_route", {}) or {}).get(route_name, [])

    results = []
    for row in raid_rows:
        (
            issue_key,
            issue_id,
            issue_type,
            status,
            summary,
            project_key,
            priority,
            assignee,
            reporter,
            updated_at,
            resolved_at,
            due_date,
            row_route_bucket,
            extras_json,
            payload_json,
            last_seen_batch_id,
        ) = row
        issue_key_u = (issue_key or "").strip().upper()

        payload = select_best_payload(conn, args.client, args.account, issue_key, payload_json)
        payload_extras = payload.get("extras", {})
        if not isinstance(payload_extras, dict):
            payload_extras = {}
        extras = parse_extras(extras_json)
        merged_extras = dict(payload_extras)
        merged_extras.update(extras)

        created_at = first_nonempty([payload.get("created_at", ""), get_extra(payload_extras, "Created")])
        description_raw = first_nonempty([payload.get("description", ""), get_extra(payload_extras, "Description")])
        description = atlassian_doc_to_text(description_raw)
        comment = get_extra(merged_extras, "Comment")

        canonical_row_values = {
            "issue_key": issue_key, "issue_id": issue_id, "issue_type": issue_type, "status": status,
            "summary": summary, "project_key": project_key, "priority": priority, "assignee": assignee,
            "reporter": reporter, "updated_at": updated_at, "resolved_at": resolved_at, "due_date": due_date,
            "created_at": created_at,
        }

        def get_field_value(field_name):
            if field_name in canonical_row_values:
                return (canonical_row_values[field_name] or "").strip()
            return get_extra(merged_extras, field_name)

        narrative_parts = [summary, description, comment]
        for field_name in contextual_fields:
            value = get_field_value(field_name)
            if value:
                narrative_parts.append(atlassian_doc_to_text(value) if value.strip().startswith("{") else value)
        narrative_text = " ".join(part for part in narrative_parts if part).strip()

        updated_days = days_since(now_utc, updated_at)
        created_days = days_since(now_utc, created_at)
        due_days = days_since(now_utc, due_date)
        stale_by_date = int(updated_days is not None and updated_days > stale_threshold_days)

        status_history_text = get_extra(merged_extras, "Custom field (Status Change History)")
        status_history_value = parse_status_history_timestamp(status_history_text)
        status_since_utc = status_history_value or updated_at
        status_since_source = "status_change_history" if status_history_value else "updated_at_fallback"
        status_dwell_days = days_since(now_utc, status_since_utc)
        status_dwell_threshold_days = get_stale_threshold_days(config, route=route_name, issue_type=issue_type)
        stuck_by_dwell = int(
            status_dwell_days is not None and status_dwell_threshold_days is not None and status_dwell_days > status_dwell_threshold_days
        )

        missing_required = []
        for required_field in required_fields:
            if not get_field_value(required_field):
                missing_required.append(required_field)

        status_norm = normalize_name(status)
        for rule in status_required_rules:
            status_contains = [normalize_name(item) for item in rule.get("status_contains", [])]
            if status_contains and any(token in status_norm for token in status_contains):
                for required_field in rule.get("required_fields", []):
                    if not get_field_value(required_field):
                        missing_required.append(required_field)
        missing_required = sorted(set(missing_required))

        semantic = assess_narrative_content(status, summary, narrative_text, updated_days, stale_threshold_days)

        one_degree_keys, relationship_tags = fetch_relationship_tags(
            conn, args.client, args.account, issue_key_u, last_seen_batch_id
        )

        dedup_related = []
        seen_related = set()
        for related_key in one_degree_keys:
            if not related_key or related_key == issue_key_u or related_key in seen_related:
                continue
            seen_related.add(related_key)
            dedup_related.append(related_key)

        related_lookup = fetch_related_issue_lookup(conn, args.client, args.account, dedup_related)

        related_summaries = []
        open_related_count = 0
        closed_related_count = 0
        unresolved_related_count = 0
        parent_escalated_flag = 0
        has_open_child_or_dependency = 0

        for related_key in dedup_related:
            related = related_lookup.get(related_key)
            status_value = (related.get("status") or "").strip() if related else ""
            summary_value = (related.get("summary") or "").strip() if related else ""

            relation_label = ",".join(sorted(relationship_tags.get(related_key, set()))) or "related"
            if not status_value:
                unresolved_related_count += 1
                related_summaries.append(f"{related_key} [{relation_label}] unresolved_in_available_artifacts")
                continue

            if is_terminal_status(status_value, config, route=route_name):
                closed_related_count += 1
            else:
                open_related_count += 1

            if "parent" in relationship_tags.get(related_key, set()) and "escalat" in normalize_name(status_value):
                parent_escalated_flag = 1
            if any(tag in relationship_tags.get(related_key, set()) for tag in ("child", "linked")):
                if not is_terminal_status(status_value, config, route=route_name):
                    has_open_child_or_dependency = 1

            display_summary = summary_value if summary_value else "(no summary)"
            related_summaries.append(f"{related_key} [{relation_label}] {status_value} :: {display_summary}")

        related_summary_text = " | ".join(related_summaries[:8]) if related_summaries else "No one-degree related items found."
        related_resolution_limited = int(unresolved_related_count > 0)
        related_limitation_note = ""
        if related_resolution_limited:
            related_limitation_note = (
                f"{unresolved_related_count} related item(s) could not be resolved to status/summary from the canonical DB layer."
            )

        excluded = is_terminal_status(status, config, route=route_name)
        close_candidate_flag = int(
            not excluded
            and open_related_count == 0
            and unresolved_related_count == 0
            and not missing_required
            and any(token in narrative_text.lower() for token in ("resolved", "completed", "implemented", "closed"))
        )
        content_inconsistent_flag = int(bool(semantic["status_narrative_consistency_flags"]))

        action, rationale, primary_driver = choose_recommendation(
            {
                "excluded": excluded,
                "has_open_child_or_dependency": bool(has_open_child_or_dependency),
                "parent_escalated_flag": bool(parent_escalated_flag),
                "missing_required_fields": bool(missing_required),
                "content_inconsistent_flag": bool(content_inconsistent_flag),
                "content_quality_grade": semantic["content_quality_grade"],
                "related_resolution_limited": bool(related_resolution_limited),
                "stale_by_date": bool(stale_by_date),
                "stale_substance_flag": bool(semantic["stale_substance_flag"]),
                "close_candidate_flag": bool(close_candidate_flag),
                "stuck_by_dwell": bool(stuck_by_dwell),
                "status_since_source": status_since_source,
            }
        )
        confidence_label, confidence_score, confidence_note = evaluate_confidence(
            {
                "related_resolution_limited": bool(related_resolution_limited),
                "status_since_source": status_since_source,
                "content_quality_grade": semantic["content_quality_grade"],
                "content_inconsistent_flag": bool(content_inconsistent_flag),
                "missing_required_fields": bool(missing_required),
                "has_open_child_or_dependency": bool(has_open_child_or_dependency),
            },
            primary_driver,
        )

        results.append(
            {
                "issue_key": issue_key,
                "issue_type": issue_type,
                "status": status,
                "priority": priority,
                "assignee": assignee,
                "created_at": created_at,
                "updated_at": updated_at,
                "resolved_at": resolved_at,
                "due_date": due_date,
                "summary": summary,
                "description_excerpt": description[:500],
                "route_bucket": route_name,
                "excluded_from_evaluation": int(excluded),
                "missing_required_fields": "; ".join(missing_required),
                "stale_days_since_update": updated_days,
                "stale_by_date_flag": stale_by_date,
                "item_age_days": created_days,
                "due_age_days": due_days,
                "status_since_utc": status_since_utc,
                "status_since_source": status_since_source,
                "status_dwell_days": status_dwell_days,
                "status_dwell_threshold_days": status_dwell_threshold_days,
                "stuck_by_dwell_flag": stuck_by_dwell,
                "content_quality_grade": semantic["content_quality_grade"],
                "content_quality_issues": semantic["content_quality_issues"],
                "stale_substance_flag": semantic["stale_substance_flag"],
                "status_narrative_consistency_flags": semantic["status_narrative_consistency_flags"],
                "content_quality_consistency_note": semantic["content_quality_consistency_note"],
                "related_item_count": len(dedup_related),
                "related_open_count": open_related_count,
                "related_closed_count": closed_related_count,
                "related_unresolved_count": unresolved_related_count,
                "parent_escalated_flag": parent_escalated_flag,
                "has_open_child_or_dependency": has_open_child_or_dependency,
                "related_context_resolution_limited": related_resolution_limited,
                "related_context_limitation_note": related_limitation_note,
                "related_item_context_summary": related_summary_text,
                "recommendation_primary_driver": primary_driver,
                "status_dwell_reliability_caveat": (
                    "Status dwell de-weighted: status_since derived from updated_at fallback."
                    if primary_driver in {"status_dwell", "status_dwell_low_confidence"}
                    and status_since_source == "updated_at_fallback"
                    else ""
                ),
                "recommendation_confidence": confidence_label,
                "recommendation_confidence_score": confidence_score,
                "recommendation_confidence_note": confidence_note,
                "recommended_action": action,
                "recommendation_rationale": rationale,
            }
        )

    conn.close()

    output_dir = os.path.join(root, "outputs", "consumer")
    os.makedirs(output_dir, exist_ok=True)
    route_label = {"raid": "RAID", "change": "CR"}.get(route_name, route_name.upper())
    output_path = os.path.join(output_dir, f"{route_label}_Action_Recommendations_{safe_token(args.client)}_{safe_token(args.account)}.xlsx")
    metadata = (
        f"Generated UTC: {now_utc.isoformat()} | Source: SQLite canonical layer (issue_current + issue_link) at {db_path} | "
        f"Config: {config_path} | client={args.client} account={args.account} include_inactive={include_inactive}"
    )
    write_workbook(output_path, results, metadata, route_label)
    return {
        "source_db": db_path,
        "output_workbook": output_path,
        "row_count": len(results),
        "status_since_fallback_count": sum(1 for row in results if row["status_since_source"] == "updated_at_fallback"),
        "status_since_fallback_rate": round(
            (
                sum(1 for row in results if row["status_since_source"] == "updated_at_fallback") / len(results)
                if results
                else 0
            ),
            4,
        ),
    }


def main():
    parser = argparse.ArgumentParser(
        description="Build RAID/CR/Defect/Agile action recommendation workbook from the SQLite canonical layer."
    )
    parser.add_argument("--root", required=True, help="JIRA workspace root.")
    parser.add_argument("--config", default="", help="Optional config path. Defaults to config\\jira_pipeline_config.json.")
    parser.add_argument("--client", default="default_client", help="Client key as stored in the DB.")
    parser.add_argument("--account", default="default_account", help="Account key as stored in the DB.")
    parser.add_argument("--route", default="raid", help="Route bucket to evaluate (default: raid).")
    parser.add_argument(
        "--include-inactive",
        action="store_true",
        help="Include terminal/closed issues in scope (default: active issues only).",
    )
    args = parser.parse_args()

    result = build_recommendations(args)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
