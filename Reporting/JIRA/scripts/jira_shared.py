import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Shared platform library — make Reporting/shared/scripts/ importable from
# any script that imports jira_shared (all JIRA scripts do).
# ---------------------------------------------------------------------------
_JIRA_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS_DIR = os.path.normpath(
    os.path.join(_JIRA_SCRIPTS_DIR, "..", "..", "shared", "scripts")
)
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)

import shared_lib as _shared_lib  # noqa: E402, I001


LEGACY_DEFAULT_CLIENT = "default_client"
LEGACY_DEFAULT_ACCOUNT = "default_account"


def get_db_path(source_module_root):
    return _shared_lib.get_db_path(source_module_root)


def safe_token(value):
    text = (value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text or "unknown"


def load_json_config(path):
    with open(path, "r", encoding="utf-8-sig") as handle:
        return json.load(handle)


def load_pipeline_config(root):
    path = os.path.join(root, "config", "jira_pipeline_config.json")
    if not os.path.exists(path):
        return {}
    return load_json_config(path)


def resolve_client_account(config, client_override="", account_override="", *, context="JIRA runtime"):
    client = (client_override or config.get("client", "")).strip()
    account = (account_override or config.get("account", "")).strip()
    if not client or not account:
        raise RuntimeError(
            f"{context} requires explicit client/account values. "
            "Populate them in the selected config or pass --client/--account."
        )
    if client == LEGACY_DEFAULT_CLIENT or account == LEGACY_DEFAULT_ACCOUNT:
        raise RuntimeError(
            f"{context} resolved to deprecated legacy defaults "
            f"('{LEGACY_DEFAULT_CLIENT}'/'{LEGACY_DEFAULT_ACCOUNT}'). "
            "Use an engagement-specific config or pass explicit --client/--account values."
        )
    return client, account


def write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def normalize_name(value):
    text = (value or "").replace("\ufeff", "").strip().lower()
    text = re.sub(r"\(\s*migrated.*?\)", "", text)
    text = re.sub(r"\.\d+$", "", text)
    text = text.replace("_", " ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


# Backward-compatible alias for the previous private name.
_normalize_name = normalize_name


def normalize_key(value):
    return "".join(ch.lower() for ch in (value or "") if ch.isalnum())


def parse_jira_datetime(value):
    """Parse a Jira-exported or ISO datetime string. Always returns a UTC-aware
    datetime, or None if the value can't be parsed. Accepts the union of formats
    used across the reporting outputs: ISO 8601 (with/without offset or
    fractional seconds), Jira's UI export style ("15/Jul/26 3:34 PM"), and a
    date-only ISO form."""
    text = (value or "").strip()
    if not text:
        return None

    normalized = text
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    if re.search(r"[+-]\d{4}$", normalized):
        normalized = normalized[:-5] + normalized[-5:-2] + ":" + normalized[-2:]

    for candidate in (normalized, text):
        try:
            parsed = datetime.fromisoformat(candidate)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    for fmt in (
        "%Y-%m-%d",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%d/%b/%y %I:%M %p",
        "%d/%b/%y",
    ):
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    return None


def priority_bucket(priority):
    priority_l = (priority or "").strip().lower()
    if not priority_l:
        return "unknown"
    for bucket in ("p0", "p1", "p2", "p3", "p4"):
        if priority_l.startswith(bucket):
            return bucket
    return "other"


def get_stale_threshold_days(config, route=None, issue_type=None):
    dwell_cfg = (config or {}).get("status_dwell_sla", {}) or {}
    by_type = {
        normalize_name(k): int(v)
        for k, v in (dwell_cfg.get("threshold_days_by_issue_type", {}) or {}).items()
        if str(v).strip()
    }
    by_route = {
        normalize_name(k): int(v)
        for k, v in (dwell_cfg.get("threshold_days_by_route", {}) or {}).items()
        if str(v).strip()
    }
    default_threshold = int(dwell_cfg.get("default_threshold_days", 21))
    if issue_type and normalize_name(issue_type) in by_type:
        return by_type[normalize_name(issue_type)]
    if route and normalize_name(route) in by_route:
        return by_route[normalize_name(route)]
    return default_threshold


_ROUTE_TERMINAL_MARKERS = {
    "change": {
        normalize_name("approved"),
        normalize_name("done / change implemented"),
        normalize_name("abandoned"),
        normalize_name("rejected"),
    },
    "raid": {normalize_name("resolved"), normalize_name("closed"), normalize_name("done")},
}
_DEFAULT_ROUTE_TERMINAL_MARKERS = {normalize_name("resolved"), normalize_name("closed"), normalize_name("done")}

# Safety-net keywords: covers every terminal marker any one of the pre-unification
# scripts checked for that isn't already implied by closed_status_keywords or the
# route-terminal markers above. Keeps this a strict superset of prior behavior.
_TERMINAL_SAFETY_NET = ("complete", "duplicate", "cancelled", "canceled")


def is_terminal_status(status, config, route=None):
    status_text = (status or "").strip()
    if not status_text:
        return False
    status_norm = normalize_name(status_text)

    if route:
        route_norm = str(route).strip().lower()
        status_workflow = (config or {}).get("status_workflow", {}) or {}
        route_vocab = ((status_workflow.get("by_route", {}) or {}).get(route_norm, []) or [])
        route_vocab_norm = {normalize_name(value) for value in route_vocab}
        terminal_markers = _ROUTE_TERMINAL_MARKERS.get(route_norm, _DEFAULT_ROUTE_TERMINAL_MARKERS)
        if status_norm in route_vocab_norm and status_norm in terminal_markers:
            return True

    closed_status_keywords = (config or {}).get("closed_status_keywords", []) or []
    status_l = status_text.lower()
    if any(normalize_name(keyword) in status_norm for keyword in closed_status_keywords):
        return True
    if any(keyword in status_l for keyword in _TERMINAL_SAFETY_NET):
        return True
    return False


def is_effectively_complete_status(status, config):
    if is_terminal_status(status, config):
        return True
    status_l = (status or "").strip().lower()
    completion_markers = ("approved", "approval complete", "approved for deployment", "completed and approved")
    return any(marker in status_l for marker in completion_markers)


@dataclass(frozen=True)
class CanonicalIssueRecord:
    issue_key: str
    route_bucket: str
    active_flag: int
    payload: dict
    row_hash: str
    extras_json: str
    required_validation: dict
    status_required_validation: dict
    raw_row: list


def validate_pipeline_config(config):
    errors = []
    warnings = []

    def require_nonempty_string(path, value):
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{path} must be a non-empty string.")

    def require_dict(path, value):
        if not isinstance(value, dict):
            errors.append(f"{path} must be an object.")
            return False
        return True

    require_nonempty_string("client", config.get("client", ""))
    require_nonempty_string("account", config.get("account", ""))

    canonical_fields = config.get("canonical_fields", {})
    if require_dict("canonical_fields", canonical_fields):
        for field_name, aliases in canonical_fields.items():
            if not isinstance(aliases, list) or not any(str(alias).strip() for alias in aliases):
                errors.append(f"canonical_fields.{field_name} must contain at least one alias.")

    route_rules = config.get("issue_type_routes", {})
    known_routes = set()
    if require_dict("issue_type_routes", route_rules):
        for route_name, tokens in route_rules.items():
            if not isinstance(tokens, list) or not any(str(token).strip() for token in tokens):
                errors.append(f"issue_type_routes.{route_name} must contain at least one match token.")
            known_routes.add(route_name)
    known_routes.update({"other", "unknown"})
    if len(known_routes) <= 2:
        errors.append("issue_type_routes must define at least one route.")

    dynamic_fields = config.get("dynamic_fields", {})
    if require_dict("dynamic_fields", dynamic_fields):
        min_coverage = dynamic_fields.get("min_coverage")
        max_fields = dynamic_fields.get("max_fields")
        if not isinstance(min_coverage, (int, float)) or min_coverage < 0 or min_coverage > 1:
            errors.append("dynamic_fields.min_coverage must be a number between 0 and 1.")
        if not isinstance(max_fields, int) or max_fields < 1:
            errors.append("dynamic_fields.max_fields must be an integer >= 1.")

    jira_api = config.get("jira_api", {})
    if require_dict("jira_api", jira_api):
        auth = jira_api.get("auth", {})
        if require_dict("jira_api.auth", auth):
            mode = str(auth.get("mode", "basic_env")).strip().lower()
            if mode not in {"basic_env", "bearer_env"}:
                errors.append("jira_api.auth.mode must be one of: basic_env, bearer_env.")
            if mode == "basic_env":
                require_nonempty_string("jira_api.auth.username_env", auth.get("username_env", ""))
                require_nonempty_string("jira_api.auth.token_env", auth.get("token_env", ""))
            if mode == "bearer_env":
                require_nonempty_string("jira_api.auth.token_env", auth.get("token_env", ""))

        reports = jira_api.get("reports", [])
        if not isinstance(reports, list) or not reports:
            warnings.append("jira_api.reports is empty; API extraction will not produce any sources.")
        else:
            seen_report_names = set()
            for index, report in enumerate(reports):
                path = f"jira_api.reports[{index}]"
                if not isinstance(report, dict):
                    errors.append(f"{path} must be an object.")
                    continue
                name = str(report.get("name", "")).strip()
                if not name:
                    errors.append(f"{path}.name must be a non-empty string.")
                elif name in seen_report_names:
                    errors.append(f"jira_api.reports contains duplicate name '{name}'.")
                else:
                    seen_report_names.add(name)

                jql_values = [
                    str(report.get("jql", "")).strip(),
                    str(report.get("jql_baseline", "")).strip(),
                    str(report.get("jql_incremental", "")).strip(),
                ]
                if not any(jql_values):
                    errors.append(f"{path} must define jql, jql_baseline, or jql_incremental.")

                fields = report.get("fields", [])
                include_all = bool(report.get("include_all_fields", False))
                include_all_baseline = bool(report.get("include_all_fields_baseline", include_all))
                include_all_incremental = bool(report.get("include_all_fields_incremental", include_all))
                if not isinstance(fields, list):
                    errors.append(f"{path}.fields must be an array.")
                elif not fields and not include_all and not include_all_baseline and not include_all_incremental:
                    warnings.append(f"{path} has no explicit fields and does not enable include_all_fields.")

    def validate_route_block(path, value, allow_list=False):
        if value is None:
            return
        if allow_list:
            if not isinstance(value, list):
                errors.append(f"{path} must be an array.")
                return
            for route_name in value:
                if str(route_name) not in known_routes:
                    errors.append(f"{path} references unknown route '{route_name}'.")
            return
        if not isinstance(value, dict):
            errors.append(f"{path} must be an object.")
            return
        for route_name in value.keys():
            if str(route_name) not in known_routes:
                errors.append(f"{path} references unknown route '{route_name}'.")

    required_validation = config.get("required_field_validation", {})
    if require_dict("required_field_validation", required_validation):
        validate_route_block(
            "required_field_validation.route_required_fields",
            required_validation.get("route_required_fields", {}),
        )
        status_rules = required_validation.get("status_required_rules", [])
        if not isinstance(status_rules, list):
            errors.append("required_field_validation.status_required_rules must be an array.")
        else:
            for index, rule in enumerate(status_rules):
                path = f"required_field_validation.status_required_rules[{index}]"
                if not isinstance(rule, dict):
                    errors.append(f"{path} must be an object.")
                    continue
                route_name = str(rule.get("route", "")).strip()
                if route_name and route_name not in known_routes:
                    errors.append(f"{path}.route references unknown route '{route_name}'.")
                required_fields = rule.get("required_fields", [])
                if not isinstance(required_fields, list) or not any(str(field).strip() for field in required_fields):
                    errors.append(f"{path}.required_fields must contain at least one field.")

    status_workflow = config.get("status_workflow", {})
    if require_dict("status_workflow", status_workflow):
        validate_route_block("status_workflow.by_route", status_workflow.get("by_route", {}))

    contextual_fields = config.get("contextual_fields_by_route", {})
    if require_dict("contextual_fields_by_route", contextual_fields):
        validate_route_block("contextual_fields_by_route", contextual_fields)

    control_tower = config.get("control_tower", {})
    if require_dict("control_tower", control_tower):
        validate_route_block("control_tower.active_delivery_status_by_route", control_tower.get("active_delivery_status_by_route", {}))
        validate_route_block("control_tower.required_link_by_route", control_tower.get("required_link_by_route", {}))
        validate_route_block("control_tower.focus_routes", control_tower.get("focus_routes", []), allow_list=True)

    status_dwell_sla = config.get("status_dwell_sla", {})
    if require_dict("status_dwell_sla", status_dwell_sla):
        validate_route_block("status_dwell_sla.threshold_days_by_route", status_dwell_sla.get("threshold_days_by_route", {}))

    artifacts = config.get("artifacts", {})
    if artifacts:
        if require_dict("artifacts", artifacts):
            role_cheat_sheet_bases = artifacts.get("role_cheat_sheet_base_names", [])
            if role_cheat_sheet_bases:
                if not isinstance(role_cheat_sheet_bases, list) or not any(str(item).strip() for item in role_cheat_sheet_bases):
                    errors.append("artifacts.role_cheat_sheet_base_names must contain at least one non-empty value.")

    outputs = config.get("outputs", {})
    if outputs:
        if require_dict("outputs", outputs):
            dashboard_excel = outputs.get("dashboard_excel", {})
            if dashboard_excel and require_dict("outputs.dashboard_excel", dashboard_excel):
                if "enabled" in dashboard_excel and not isinstance(dashboard_excel.get("enabled"), bool):
                    errors.append("outputs.dashboard_excel.enabled must be true or false.")
                if "build_after_ingest" in dashboard_excel and not isinstance(dashboard_excel.get("build_after_ingest"), bool):
                    errors.append("outputs.dashboard_excel.build_after_ingest must be true or false.")
            insight_workbench = outputs.get("insight_workbench", {})
            if insight_workbench and require_dict("outputs.insight_workbench", insight_workbench):
                if "enabled" in insight_workbench and not isinstance(insight_workbench.get("enabled"), bool):
                    errors.append("outputs.insight_workbench.enabled must be true or false.")
                insight_mode = str(insight_workbench.get("mode", "export")).strip().lower()
                if insight_mode not in {"export", "cr-review-export", "key-review-export"}:
                    errors.append("outputs.insight_workbench.mode must be one of: export, cr-review-export, key-review-export.")
                selection_mode = str(insight_workbench.get("selection_mode", "smart")).strip().lower()
                if selection_mode not in {"smart", "full"}:
                    errors.append("outputs.insight_workbench.selection_mode must be one of: smart, full.")
            recommendation_workbooks = outputs.get("recommendation_workbooks", {})
            if recommendation_workbooks and require_dict("outputs.recommendation_workbooks", recommendation_workbooks):
                if "enabled" in recommendation_workbooks and not isinstance(recommendation_workbooks.get("enabled"), bool):
                    errors.append("outputs.recommendation_workbooks.enabled must be true or false.")
                routes = recommendation_workbooks.get("routes", [])
                if routes:
                    if not isinstance(routes, list):
                        errors.append("outputs.recommendation_workbooks.routes must be an array.")
                    else:
                        allowed_routes = {"raid", "change", "defect", "agile"}
                        for route_name in routes:
                            route_norm = str(route_name).strip().lower()
                            if route_norm not in allowed_routes:
                                errors.append(
                                    f"outputs.recommendation_workbooks.routes contains unsupported route '{route_name}'."
                                )

    workspace = config.get("workspace", {})
    if workspace:
        if require_dict("workspace", workspace):
            if "workspace_slug" in workspace:
                require_nonempty_string("workspace.workspace_slug", workspace.get("workspace_slug", ""))
            if "workspace_dir" in workspace:
                require_nonempty_string("workspace.workspace_dir", workspace.get("workspace_dir", ""))

    deployment = config.get("deployment", {})
    if deployment:
        if require_dict("deployment", deployment):
            if "default_runner" in deployment:
                require_nonempty_string("deployment.default_runner", deployment.get("default_runner", ""))
            if "env_file" in deployment:
                require_nonempty_string("deployment.env_file", deployment.get("env_file", ""))
            if "container_service_name" in deployment:
                require_nonempty_string("deployment.container_service_name", deployment.get("container_service_name", ""))

    placeholder_signals = [
        config.get("client", ""),
        config.get("account", ""),
        str(jira_api.get("base_url", "")),
    ]
    if any("replace_with" in str(value).lower() or "your-domain" in str(value).lower() for value in placeholder_signals):
        warnings.append("Config still contains template placeholder values that must be replaced before live execution.")

    return {
        "errors": errors,
        "warnings": warnings,
    }


def format_validation_messages(result):
    lines = []
    for message in result.get("errors", []):
        lines.append(f"ERROR: {message}")
    for message in result.get("warnings", []):
        lines.append(f"WARNING: {message}")
    return lines


def write_artifact_manifest(root, run_ts, client, account, config_path, batch_ids, artifacts, extra_metadata=None):
    payload = {
        "run_timestamp_utc": run_ts.isoformat() if hasattr(run_ts, "isoformat") else str(run_ts),
        "client": client,
        "account": account,
        "config_path": config_path,
        "batch_ids": list(batch_ids),
        "artifacts": artifacts,
    }
    if extra_metadata:
        payload.update(extra_metadata)

    if hasattr(run_ts, "strftime"):
        stamp = run_ts.strftime("%Y%m%dT%H%M%SZ")
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    manifest_name = f"artifact_manifest_{safe_token(client)}_{safe_token(account)}_{stamp}.json"
    manifest_path = os.path.join(root, "manifests", manifest_name)
    latest_path = os.path.join(
        root,
        "outputs",
        "consumer",
        f"latest_artifacts_{safe_token(client)}_{safe_token(account)}.json",
    )
    write_json(manifest_path, payload)
    write_json(latest_path, payload)
    return manifest_path, latest_path, payload


def load_latest_artifact_manifest(root, client, account):
    path = os.path.join(
        root,
        "outputs",
        "consumer",
        f"latest_artifacts_{safe_token(client)}_{safe_token(account)}.json",
    )
    if not os.path.exists(path):
        return None
    return load_json_config(path)
