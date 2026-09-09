import argparse
import csv
import datetime as dt
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode

from jira_shared import (
    format_validation_messages,
    load_json_config,
    resolve_client_account,
    safe_token,
    validate_pipeline_config,
)


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def to_utc_stamp(ts):
    return ts.strftime("%Y%m%dT%H%M%SZ")


def load_config(config_path):
    return load_json_config(config_path)


def get_nested(data, path, default=""):
    current = data
    for token in path.split("."):
        if not isinstance(current, dict):
            return default
        current = current.get(token)
        if current is None:
            return default
    return current


def stringify(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=True, sort_keys=True)
    return str(value)


def normalize_name(value):
    text = (value or "").replace("\ufeff", "").strip().lower()
    text = re.sub(r"\(\s*migrated.*?\)", "", text)
    text = re.sub(r"\.\d+$", "", text)
    text = text.replace("_", " ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def make_auth_header(api_cfg):
    auth_cfg = api_cfg.get("auth", {})
    auth_mode = str(auth_cfg.get("mode", "basic_env")).strip().lower()

    if auth_mode == "basic_env":
        user_env = auth_cfg.get("username_env", "JIRA_API_EMAIL")
        token_env = auth_cfg.get("token_env", "JIRA_API_TOKEN")
        username = os.environ.get(user_env, "")
        token = os.environ.get(token_env, "")
        if not username or not token:
            raise RuntimeError(
                f"Missing API credentials in env vars '{user_env}' and/or '{token_env}'."
            )
        credential = b64encode(f"{username}:{token}".encode("utf-8")).decode("ascii")
        return f"Basic {credential}"

    if auth_mode == "bearer_env":
        token_env = auth_cfg.get("token_env", "JIRA_API_BEARER_TOKEN")
        token = os.environ.get(token_env, "")
        if not token:
            raise RuntimeError(f"Missing API bearer token in env var '{token_env}'.")
        return "Bearer " + token

    if auth_mode == "bearer_env":
        token_env = auth_cfg.get("token_env", "JIRA_API_BEARER_TOKEN")
        token = os.environ.get(token_env, "")
        if not token:
            raise RuntimeError(f"Missing API bearer token in env var '{token_env}'.")
        return f"Bearer {token}"

    raise RuntimeError(f"Unsupported jira_api.auth.mode: '{auth_mode}'.")


def verify_auth_identity(api_cfg, auth_header):
    base_url = (api_cfg.get("base_url", "") or "").rstrip("/")
    url = f"{base_url}/rest/api/3/myself"
    req = urllib.request.Request(
        url=url,
        method="GET",
        headers={
            "Authorization": auth_header,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            parsed = json.loads(response.read().decode("utf-8"))
        return {
            "account_id": parsed.get("accountId", ""),
            "display_name": parsed.get("displayName", ""),
        }
    except urllib.error.HTTPError as http_error:
        if http_error.code == 401:
            raise RuntimeError(
                "JIRA API authentication failed (401 Unauthorized). Check JIRA_API_EMAIL/JIRA_API_TOKEN."
            )
        raise


def fetch_jira_fields(api_cfg, auth_header):
    base_url = (api_cfg.get("base_url", "") or "").rstrip("/")
    url = f"{base_url}/rest/api/3/field"
    req = urllib.request.Request(
        url=url,
        method="GET",
        headers={
            "Authorization": auth_header,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, list):
        raise RuntimeError("Unexpected Jira field metadata response shape.")
    return payload


def resolve_additional_field_ids(
    explicit_field_ids,
    display_names,
    jira_fields,
):
    resolved = []
    seen = set()
    for field_id in explicit_field_ids:
        token = str(field_id).strip()
        if token and token not in seen:
            resolved.append(token)
            seen.add(token)

    if not display_names:
        return resolved

    by_name = {}
    for field_meta in jira_fields:
        if not isinstance(field_meta, dict):
            continue
        field_id = str(field_meta.get("id", "")).strip()
        field_name = str(field_meta.get("name", "")).strip()
        if not field_id or not field_name:
            continue
        by_name[normalize_name(field_name)] = field_id

    for display_name in display_names:
        key = normalize_name(display_name)
        field_id = by_name.get(key)
        if field_id and field_id not in seen:
            resolved.append(field_id)
            seen.add(field_id)
    return resolved


def resolve_run_type(raw_value):
    run_type = (raw_value or "baseline").strip().lower()
    return run_type if run_type in ("baseline", "incremental") else "baseline"


def resolve_report_jql(report_cfg, run_type):
    if run_type == "incremental":
        return (report_cfg.get("jql_incremental") or report_cfg.get("jql", "") or "").strip()
    return (report_cfg.get("jql_baseline") or report_cfg.get("jql", "") or "").strip()


def resolve_include_all_fields(report_cfg, api_cfg, run_type):
    base_default = bool(api_cfg.get("include_all_fields", False))
    if run_type == "incremental":
        return bool(report_cfg.get("include_all_fields_incremental", report_cfg.get("include_all_fields", base_default)))
    return bool(report_cfg.get("include_all_fields_baseline", report_cfg.get("include_all_fields", base_default)))


def jira_search(api_cfg, report_cfg, auth_header):
    base_url = (api_cfg.get("base_url", "") or "").rstrip("/")
    if not base_url:
        raise RuntimeError("jira_api.base_url is required.")

    request_cfg = api_cfg.get("request", {})
    timeout_seconds = int(request_cfg.get("timeout_seconds", 60))
    page_size_default = int(request_cfg.get("page_size", 100))
    max_attempts = max(1, int(request_cfg.get("max_attempts", 4)))
    backoff_seconds = max(1, int(request_cfg.get("backoff_seconds", 2)))
    max_backoff_seconds = max(backoff_seconds, int(request_cfg.get("max_backoff_seconds", 30)))
    max_runtime_seconds = int(request_cfg.get("max_runtime_seconds", 1800))
    page_size = int(report_cfg.get("page_size", page_size_default))
    page_size = max(1, min(page_size, 100))
    max_issues = int(report_cfg.get("max_issues", 0))
    search_start = time.monotonic()

    search_path = api_cfg.get("search_path", "/rest/api/3/search")
    url = f"{base_url}{search_path}"
    fallback_url = f"{base_url}/rest/api/3/search/jql"
    run_type = resolve_run_type(report_cfg.get("_run_type", "baseline"))
    jql = resolve_report_jql(report_cfg, run_type)
    if not jql:
        raise RuntimeError("Each jira_api.reports item requires a non-empty JQL (jql_baseline / jql_incremental / jql).")

    include_all_fields = resolve_include_all_fields(report_cfg, api_cfg, run_type)
    if include_all_fields:
        fields = ["*all"]
    else:
        fields = report_cfg.get("fields", [])
    expand = list(report_cfg.get("expand", []))
    if include_all_fields and "names" not in [str(x).strip() for x in expand]:
        expand.append("names")

    issues = []
    names_map = {}
    start_at = 0
    next_page_token = None
    seen_page_tokens = set()
    total = None
    use_fallback_get = False
    seen_page_markers = set()
    while True:
        elapsed = time.monotonic() - search_start
        if elapsed >= max_runtime_seconds:
            print(
                f"  [jira_search] Wall-clock limit reached ({max_runtime_seconds}s) after {len(issues)} issues "
                f"— writing partial results and exiting cleanly.",
                flush=True,
            )
            break
        parsed = None
        switch_to_fallback = False
        for attempt in range(1, max_attempts + 1):
            try:
                if use_fallback_get:
                    query_items = [
                        ("jql", jql),
                        ("maxResults", str(page_size)),
                    ]
                    if next_page_token:
                        query_items.append(("nextPageToken", str(next_page_token)))
                    elif start_at > 0:
                        query_items.append(("startAt", str(start_at)))
                    if fields:
                        query_items.append(("fields", ",".join(fields)))
                    if expand:
                        query_items.append(("expand", ",".join(expand)))
                    query = "&".join(
                        f"{urllib.parse.quote_plus(k)}={urllib.parse.quote_plus(v)}"
                        for k, v in query_items
                    )
                    req = urllib.request.Request(
                        url=f"{fallback_url}?{query}",
                        method="GET",
                        headers={
                            "Authorization": auth_header,
                            "Accept": "application/json",
                        },
                    )
                else:
                    payload = {
                        "jql": jql,
                        "startAt": start_at,
                        "maxResults": page_size,
                    }
                    if fields:
                        payload["fields"] = fields
                    if expand:
                        payload["expand"] = expand
                    req = urllib.request.Request(
                        url=url,
                        method="POST",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={
                            "Authorization": auth_header,
                            "Accept": "application/json",
                            "Content-Type": "application/json",
                        },
                    )
                with urllib.request.urlopen(req, timeout=timeout_seconds) as response:
                    body = response.read().decode("utf-8")
                    parsed = json.loads(body)
                break
            except urllib.error.HTTPError as http_error:
                if not use_fallback_get and http_error.code in (404, 405, 410):
                    switch_to_fallback = True
                    break

                retryable_http_codes = {408, 425, 429, 500, 502, 503, 504}
                if http_error.code in retryable_http_codes and attempt < max_attempts:
                    retry_after_header = http_error.headers.get("Retry-After")
                    retry_after = int(retry_after_header) if retry_after_header and retry_after_header.isdigit() else None
                    delay = retry_after if retry_after is not None else min(
                        max_backoff_seconds, backoff_seconds * (2 ** (attempt - 1))
                    )
                    time.sleep(delay)
                    continue

                error_body = http_error.read().decode("utf-8", errors="ignore")
                raise RuntimeError(
                    f"JIRA API request failed with HTTP {http_error.code}: {error_body[:500]}"
                ) from http_error
            except urllib.error.URLError as url_error:
                if attempt < max_attempts:
                    delay = min(max_backoff_seconds, backoff_seconds * (2 ** (attempt - 1)))
                    time.sleep(delay)
                    continue
                raise RuntimeError(
                    f"JIRA API request failed after {max_attempts} attempts: {url_error}"
                ) from url_error
            except (ConnectionResetError, TimeoutError, OSError) as network_error:
                if attempt < max_attempts:
                    delay = min(max_backoff_seconds, backoff_seconds * (2 ** (attempt - 1)))
                    time.sleep(delay)
                    continue
                raise RuntimeError(
                    f"JIRA API request failed after {max_attempts} attempts: {network_error}"
                ) from network_error

        if switch_to_fallback:
            use_fallback_get = True
            continue
        if parsed is None:
            raise RuntimeError("JIRA API request did not return a parseable response.")

        page_issues = parsed.get("issues", [])
        parsed_names = parsed.get("names", {})
        if isinstance(parsed_names, dict):
            names_map.update(parsed_names)
        total_raw = parsed.get("total")
        total = int(total_raw) if total_raw is not None else None
        is_last = bool(parsed.get("isLast", False))
        if use_fallback_get:
            token = parsed.get("nextPageToken")
            next_page_token = str(token) if token else None
            if next_page_token:
                if next_page_token in seen_page_tokens:
                    break
                seen_page_tokens.add(next_page_token)

        if total is None and page_issues:
            first_key = stringify(page_issues[0].get("key"))
            last_key = stringify(page_issues[-1].get("key"))
            marker = (len(page_issues), first_key, last_key)
            if marker in seen_page_markers:
                break
            seen_page_markers.add(marker)

        issues.extend(page_issues)

        if not page_issues:
            break
        start_at += len(page_issues)
        if max_issues > 0 and len(issues) >= max_issues:
            issues = issues[:max_issues]
            break
        if use_fallback_get:
            if is_last or not next_page_token:
                break
            continue
        if total is not None:
            if start_at >= total:
                break
        else:
            if is_last:
                break
            if len(page_issues) < page_size:
                break

    return issues, total if total is not None else len(issues), url, names_map, jql, include_all_fields


def map_issue_to_row(issue, report_name, jql, base_url, additional_fields, field_name_map, include_all_fields):
    fields = issue.get("fields", {})
    issue_links = fields.get("issuelinks", []) if isinstance(fields.get("issuelinks", []), list) else []
    linked_values = []
    link_details = []
    for link in issue_links:
        if not isinstance(link, dict):
            continue
        outward = get_nested(link, "outwardIssue.key", "")
        inward = get_nested(link, "inwardIssue.key", "")
        link_type = stringify(get_nested(link, "type.name", "")) or "unknown"
        if outward:
            linked_values.append(outward)
            link_details.append(
                {
                    "direction": "outward",
                    "link_type": link_type,
                    "target_key": outward,
                    "target_id": stringify(get_nested(link, "outwardIssue.id", "")),
                }
            )
        if inward:
            linked_values.append(inward)
            link_details.append(
                {
                    "direction": "inward",
                    "link_type": link_type,
                    "target_key": inward,
                    "target_id": stringify(get_nested(link, "inwardIssue.id", "")),
                }
            )

    fix_versions = fields.get("fixVersions", [])
    components = fields.get("components", [])
    labels = fields.get("labels", [])
    comment_value = fields.get("comment", "")
    if isinstance(comment_value, dict):
        comments = comment_value.get("comments", [])
        if isinstance(comments, list):
            rendered_comments = []
            for c in comments:
                if not isinstance(c, dict):
                    continue
                created = stringify(c.get("created", ""))
                author = stringify(get_nested(c, "author.displayName", ""))
                body = stringify(c.get("body", ""))
                rendered_comments.append(f"{created};{author};{body}")
            comment_value = " | ".join(rendered_comments)
        else:
            comment_value = stringify(comment_value)

    row = {
        "Issue key": stringify(issue.get("key", "")),
        "Issue id": stringify(issue.get("id", "")),
        "Issue type": stringify(get_nested(fields, "issuetype.name", "")),
        "Status": stringify(get_nested(fields, "status.name", "")),
        "Summary": stringify(fields.get("summary", "")),
        "Description": stringify(fields.get("description", "")),
        "Comment": stringify(comment_value),
        "Project key": stringify(get_nested(fields, "project.key", "")),
        "Project name": stringify(get_nested(fields, "project.name", "")),
        "Priority": stringify(get_nested(fields, "priority.name", "")),
        "Assignee": stringify(get_nested(fields, "assignee.displayName", "")),
        "Reporter": stringify(get_nested(fields, "reporter.displayName", "")),
        "Creator": stringify(get_nested(fields, "creator.displayName", "")),
        "Created": stringify(fields.get("created", "")),
        "Updated": stringify(fields.get("updated", "")),
        "Resolved": stringify(fields.get("resolutiondate", "")),
        "Due date": stringify(fields.get("duedate", "")),
        "Labels": "; ".join(str(x) for x in labels if str(x).strip()),
        "Fix versions": "; ".join(str(x.get("name", "")) for x in fix_versions if isinstance(x, dict) and str(x.get("name", "")).strip()),
        "Components": "; ".join(str(x.get("name", "")) for x in components if isinstance(x, dict) and str(x.get("name", "")).strip()),
        "Parent id": stringify(get_nested(fields, "parent.id", "")),
        "Parent key": stringify(get_nested(fields, "parent.key", "")),
        "Linked issues": "; ".join(sorted(set(linked_values))),
        "Issue links detail": json.dumps(link_details, ensure_ascii=True, sort_keys=True),
        "Source report": report_name,
        "Source JQL": jql,
        "Source API URL": base_url,
    }

    for field_name in additional_fields:
        value = fields.get(field_name, "")
        rendered = stringify(value)
        row[field_name] = rendered
        display_name = field_name_map.get(field_name, field_name)
        if display_name != field_name and display_name not in row:
            row[display_name] = rendered

    if include_all_fields:
        standard_keys = {
            "issuetype",
            "status",
            "summary",
            "description",
            "comment",
            "project",
            "priority",
            "assignee",
            "reporter",
            "creator",
            "created",
            "updated",
            "resolutiondate",
            "duedate",
            "labels",
            "fixVersions",
            "components",
            "parent",
            "issuelinks",
        }
        additional_set = set(additional_fields)
        for field_key, value in fields.items():
            if field_key in standard_keys or field_key in additional_set:
                continue
            display_name = field_name_map.get(field_key, field_key)
            row[f"jira_field::{display_name}"] = stringify(value)
    return row


def write_csv(path, headers, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def run_api_extract(args):
    root = os.path.abspath(args.root)
    config = load_config(os.path.abspath(args.config))
    validation_result = validate_pipeline_config(config)
    if validation_result["errors"]:
        raise RuntimeError(
            "Config validation failed:\n" + "\n".join(format_validation_messages(validation_result))
        )
    client, account = resolve_client_account(
        config,
        args.client or "",
        args.account or "",
        context="jira_api_extract.py",
    )
    run_ts = utc_now()
    run_stamp = args.run_label or to_utc_stamp(run_ts)

    api_cfg = config.get("jira_api", {})
    if not bool(api_cfg.get("enabled", False)):
        raise RuntimeError("jira_api.enabled is false. Enable it in config to run API extraction.")

    if getattr(args, "max_runtime", None) is not None:
        request_cfg = api_cfg.setdefault("request", {})
        request_cfg["max_runtime_seconds"] = args.max_runtime

    reports = api_cfg.get("reports", [])
    if not reports:
        raise RuntimeError("No jira_api.reports configured.")

    extracts_dir = os.path.join(root, "Extracts")
    os.makedirs(extracts_dir, exist_ok=True)

    auth_header = make_auth_header(api_cfg)
    identity = verify_auth_identity(api_cfg, auth_header)
    default_additional_fields = api_cfg.get("additional_fields", [])
    default_additional_field_names = api_cfg.get("additional_field_display_names", [])
    jira_fields = fetch_jira_fields(api_cfg, auth_header)

    results = []
    failures = []
    run_type = resolve_run_type(getattr(args, "run_type", None))
    print(f"Run type: {run_type}")
    for report in reports:
        report_name = report.get("name", "unnamed_report")
        if not report.get("enabled", True):
            print(f"  Skipping report '{report_name}' (enabled=false).")
            continue
        # Inject run_type so jira_search can resolve the correct JQL
        report_with_run_type = dict(report, _run_type=run_type)
        try:
            issues, total, search_url, names_map, resolved_jql, include_all_fields = jira_search(
                api_cfg=api_cfg, report_cfg=report_with_run_type, auth_header=auth_header
            )
            additional_fields_raw = report.get("additional_fields", default_additional_fields)
            additional_field_names_raw = report.get("additional_field_display_names", default_additional_field_names)
            additional_fields = resolve_additional_field_ids(
                explicit_field_ids=additional_fields_raw,
                display_names=additional_field_names_raw,
                jira_fields=jira_fields,
            )
            rows = [
                map_issue_to_row(
                    issue=item,
                    report_name=report_name,
                    jql=resolved_jql,
                    base_url=search_url,
                    additional_fields=additional_fields,
                    field_name_map=names_map,
                    include_all_fields=include_all_fields,
                )
                for item in issues
            ]

            base_headers = [
                "Issue key",
                "Issue id",
                "Issue type",
                "Status",
                "Summary",
                "Description",
                "Comment",
                "Project key",
                "Project name",
                "Priority",
                "Assignee",
                "Reporter",
                "Creator",
                "Created",
                "Updated",
                "Resolved",
                "Due date",
                "Labels",
                "Fix versions",
                "Components",
                "Parent id",
                "Parent key",
                "Linked issues",
                "Issue links detail",
                "Source report",
                "Source JQL",
                "Source API URL",
            ]
            seen_headers = set(base_headers)
            headers = list(base_headers)
            for h in additional_fields:
                if h not in seen_headers:
                    headers.append(h)
                    seen_headers.add(h)
            for row in rows:
                for key in row.keys():
                    if key not in seen_headers:
                        headers.append(key)
                        seen_headers.add(key)

            file_name = (
                f"jira_api_{safe_token(client)}_{safe_token(account)}_"
                f"{safe_token(report_name)}_{run_stamp}.csv"
            )
            output_path = os.path.join(extracts_dir, file_name)
            write_csv(path=output_path, headers=headers, rows=rows)

            result = {
                "report": report_name,
                "status": "extracted",
                "run_type": run_type,
                "jql": resolved_jql,
                "include_all_fields": include_all_fields,
                "issues_reported_by_api": total,
                "issues_written": len(rows),
                "output_file": output_path,
            }
            results.append(result)
        except Exception as report_error:
            failure = {
                "report": report_name,
                "status": "failed",
                "reason": str(report_error),
            }
            failures.append(failure)
            results.append(failure)
            if args.fail_on_error:
                raise

    summary = {
        "run_timestamp_utc": run_ts.isoformat(),
        "client": client,
        "account": account,
        "mode": "jira_api_extract",
        "auth_identity": identity,
        "results": results,
        "failure_count": len(failures),
        "failures": failures,
    }
    print(json.dumps(summary, indent=2))

    if failures and args.fail_on_error:
        raise RuntimeError("One or more JIRA API reports failed.")


def main():
    parser = argparse.ArgumentParser(description="Pull JIRA reports via API into Extracts CSV files.")
    parser.add_argument("--root", required=True, help="Root JIRA folder path.")
    parser.add_argument("--config", required=True, help="Config JSON path.")
    parser.add_argument("--client", required=False, help="Client identifier override.")
    parser.add_argument("--account", required=False, help="Account identifier override.")
    parser.add_argument("--run-label", required=False, help="Optional run label used in output file names.")
    parser.add_argument(
        "--run-type",
        choices=["baseline", "incremental"],
        default="baseline",
        help="baseline = full-scope JQL (jql_baseline); incremental = changes-only JQL (jql_incremental). Default: baseline.",
    )
    parser.add_argument(
        "--fail-on-error",
        action="store_true",
        help="Fail fast when any report extraction errors.",
    )
    parser.add_argument(
        "--max-runtime",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Hard wall-clock limit for the entire extract (default: max_runtime_seconds from config, or 1800).",
    )
    args = parser.parse_args()
    run_api_extract(args)


if __name__ == "__main__":
    main()
