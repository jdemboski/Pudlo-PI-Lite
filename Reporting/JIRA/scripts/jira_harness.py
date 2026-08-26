import argparse
import json
import os
import re
import subprocess
import sys

from jira_api_extract import fetch_jira_fields, jira_search, make_auth_header, verify_auth_identity
from jira_pipeline import find_canonical_map, normalize_name, profile_csv
from jira_shared import (
    format_validation_messages,
    load_json_config,
    resolve_client_account,
    safe_token,
    validate_pipeline_config,
    write_json,
)


def list_presets(root):
    preset_dir = os.path.join(root, "config", "presets")
    if not os.path.isdir(preset_dir):
        return []
    names = []
    for file_name in os.listdir(preset_dir):
        if file_name.lower().endswith(".json"):
            names.append(os.path.splitext(file_name)[0])
    return sorted(names)


def load_preset(root, preset_name):
    preset_path = os.path.join(root, "config", "presets", f"{preset_name}.json")
    if not os.path.exists(preset_path):
        raise RuntimeError(f"Preset not found: {preset_path}")
    return load_json_config(preset_path), preset_path


def prompt_text(prompt, default="", required=False, help_text="", example="", validator=None, transform=None):
    if help_text:
        print(help_text)
    if example:
        print(f"Example: {example}")
    suffix = f" [{default}]" if default else ""
    while True:
        value = input(f"{prompt}{suffix}: ").strip()
        if value:
            if transform:
                value = transform(value)
            if validator:
                valid, error_message = validator(value)
                if not valid:
                    print(error_message)
                    continue
            return value
        if default:
            resolved = default
            if transform:
                resolved = transform(resolved)
            if validator:
                valid, error_message = validator(resolved)
                if not valid:
                    print(error_message)
                    continue
            return resolved
        if not required:
            return ""
        print("A value is required.")


def prompt_bool(prompt, default):
    hint = "Y/n" if default else "y/N"
    while True:
        value = input(f"{prompt} [{hint}]: ").strip().lower()
        if not value:
            return default
        if value in {"y", "yes"}:
            return True
        if value in {"n", "no"}:
            return False
        print("Enter y or n.")


def prompt_choice(prompt, options, default_key=None, help_text=""):
    if help_text:
        print(help_text)
    normalized = {}
    for index, option in enumerate(options, start=1):
        key = option["key"]
        normalized[str(index)] = key
        normalized[str(key).lower()] = key
        normalized[str(option["label"]).lower()] = key
        description = option.get("description", "")
        if description:
            print(f"  {index}) {option['label']} ({key}) - {description}")
        else:
            print(f"  {index}) {option['label']} ({key})")
    default_label = ""
    if default_key:
        default_label = f" [{default_key}]"
    while True:
        raw = input(f"{prompt}{default_label}: ").strip().lower()
        if not raw and default_key:
            return default_key
        selected = normalized.get(raw)
        if selected:
            return selected
        print("Please choose one of the listed options by number or key.")


def prompt_route_selection(default_routes):
    route_catalog = [
        {"key": "change", "label": "Change Requests", "description": "Governance/change-control items"},
        {"key": "raid", "label": "RAID", "description": "Risks, assumptions, issues, and dependencies"},
        {"key": "defect", "label": "Defects", "description": "Bugs and defect remediation"},
        {"key": "agile", "label": "Agile", "description": "Features, epics, stories, and tasks"},
    ]
    print("Choose which workstream routes to include.")
    for index, route in enumerate(route_catalog, start=1):
        print(f"  {index}) {route['label']} ({route['key']}) - {route['description']}")
    default_display = ",".join(default_routes)
    print("Enter a comma-separated list of numbers or route keys.")
    while True:
        raw = input(f"Enabled routes [{default_display}]: ").strip()
        if not raw:
            return default_routes
        tokens = [token.strip().lower() for token in raw.split(",") if token.strip()]
        selected = []
        for token in tokens:
            if token.isdigit():
                idx = int(token)
                if 1 <= idx <= len(route_catalog):
                    selected.append(route_catalog[idx - 1]["key"])
                    continue
            selected.append(safe_token(token))
        selected_unique = []
        for route_name in selected:
            if route_name not in selected_unique:
                selected_unique.append(route_name)
        unknown = [route_name for route_name in selected_unique if route_name not in {item["key"] for item in route_catalog}]
        if unknown:
            print(f"Unknown routes: {', '.join(unknown)}. Please use the listed route keys or numbers.")
            continue
        if not selected_unique:
            print("Select at least one route.")
            continue
        return selected_unique


def validate_jira_url(value):
    if value.startswith("https://") and "." in value:
        return True, ""
    return False, "Please enter a valid HTTPS Jira URL (example: https://acme.atlassian.net)."


def validate_project_key(value):
    if re.match(r"^[A-Za-z][A-Za-z0-9_\\-]{1,29}$", value):
        return True, ""
    return False, "Project key should start with a letter and use letters/numbers/_/- (2-30 chars)."


def validate_env_var_name(value):
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", value):
        return True, ""
    return False, "Environment variable names can only use letters, numbers, and underscores."


def validate_simple_mode(value, allowed):
    if value in allowed:
        return True, ""
    return False, f"Please choose one of: {', '.join(allowed)}."


def ensure_directory(path):
    os.makedirs(path, exist_ok=True)


def infer_route(issue_type, route_rules):
    normalized_issue_type = normalize_name(issue_type)
    for route_name, tokens in route_rules.items():
        for token in tokens:
            if normalize_name(token) == normalized_issue_type:
                return route_name
    return "unknown"


def analyze_sample_export(path, config):
    profile = profile_csv(path)
    route_rules = config.get("issue_type_routes", {})
    canonical_map, mapped_indices = find_canonical_map(
        profile["header"],
        profile["non_empty"],
        profile["row_count"],
        config.get("canonical_fields", {}),
    )
    resolved_canonical_matches = {
        field_name: {
            "column_index": column_index,
            "header": profile["header"][column_index],
        }
        for field_name, column_index in canonical_map.items()
    }
    route_statuses = {}
    for issue_type, count in profile["issue_types"].items():
        route_name = infer_route(issue_type, route_rules)
        route_statuses.setdefault(route_name, {"issue_types": [], "count": 0})
        route_statuses[route_name]["issue_types"].append({"issue_type": issue_type, "count": count})
        route_statuses[route_name]["count"] += count
    missing_canonical_fields = sorted(
        field_name for field_name in config.get("canonical_fields", {}).keys() if field_name not in canonical_map
    )
    return {
        "sample_export_path": os.path.abspath(path),
        "row_count": profile["row_count"],
        "column_count": profile["col_count"],
        "headers": profile["header"],
        "issue_types": dict(profile["issue_types"]),
        "statuses": dict(profile["statuses"]),
        "projects": dict(profile["projects"]),
        "canonical_field_matches": resolved_canonical_matches,
        "mapped_column_indices": sorted(mapped_indices),
        "missing_canonical_fields": missing_canonical_fields,
        "route_suggestions": route_statuses,
    }


def replace_placeholders(value, replacements):
    if isinstance(value, dict):
        return {key: replace_placeholders(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [replace_placeholders(item, replacements) for item in value]
    if isinstance(value, str):
        text = value
        for token, replacement in replacements.items():
            text = text.replace(token, replacement)
        return text
    return value


def filter_routes(config, enabled_routes):
    enabled = set(enabled_routes)

    def filter_route_dict(section_name):
        value = config.get(section_name, {})
        if isinstance(value, dict):
            config[section_name] = {key: item for key, item in value.items() if key in enabled}

    required_validation = config.get("required_field_validation", {})
    if isinstance(required_validation, dict):
        route_required_fields = required_validation.get("route_required_fields", {})
        if isinstance(route_required_fields, dict):
            required_validation["route_required_fields"] = {
                key: item for key, item in route_required_fields.items() if key in enabled or key in {"other", "unknown"}
            }
        status_rules = required_validation.get("status_required_rules", [])
        if isinstance(status_rules, list):
            required_validation["status_required_rules"] = [
                rule for rule in status_rules if rule.get("route", "") in enabled or not rule.get("route")
            ]

    status_workflow = config.get("status_workflow", {})
    if isinstance(status_workflow, dict):
        by_route = status_workflow.get("by_route", {})
        if isinstance(by_route, dict):
            status_workflow["by_route"] = {key: item for key, item in by_route.items() if key in enabled}

    filter_route_dict("contextual_fields_by_route")

    control_tower = config.get("control_tower", {})
    if isinstance(control_tower, dict):
        by_route = control_tower.get("active_delivery_status_by_route", {})
        if isinstance(by_route, dict):
            control_tower["active_delivery_status_by_route"] = {key: item for key, item in by_route.items() if key in enabled}
        required_link = control_tower.get("required_link_by_route", {})
        if isinstance(required_link, dict):
            control_tower["required_link_by_route"] = {key: item for key, item in required_link.items() if key in enabled}
        focus_routes = control_tower.get("focus_routes", [])
        if isinstance(focus_routes, list):
            control_tower["focus_routes"] = [route_name for route_name in focus_routes if route_name in enabled]

    status_dwell_sla = config.get("status_dwell_sla", {})
    if isinstance(status_dwell_sla, dict):
        thresholds = status_dwell_sla.get("threshold_days_by_route", {})
        if isinstance(thresholds, dict):
            status_dwell_sla["threshold_days_by_route"] = {key: item for key, item in thresholds.items() if key in enabled}

    report_names_by_route = {
        "change": "change_requests_daily",
        "raid": "raid_items_daily",
        "defect": "defects_daily",
        "agile": "features_daily",
    }
    api_cfg = config.get("jira_api", {})
    reports = api_cfg.get("reports", [])
    if isinstance(reports, list):
        enabled_report_names = {report_names_by_route[route_name] for route_name in enabled if route_name in report_names_by_route}
        api_cfg["reports"] = [report for report in reports if report.get("name") in enabled_report_names]

    issue_type_routes = config.get("issue_type_routes", {})
    if isinstance(issue_type_routes, dict):
        config["issue_type_routes"] = {key: item for key, item in issue_type_routes.items() if key in enabled}


def scaffold_workspace(root, workspace_dir, config_path, config, sample_export_analysis=None):
    ensure_directory(workspace_dir)
    env_file = os.path.join(workspace_dir, ".env.example")
    auth = config.get("jira_api", {}).get("auth", {})
    env_lines = []
    if str(auth.get("mode", "basic_env")).strip().lower() == "basic_env":
        env_lines.append(f"{auth.get('username_env', 'JIRA_API_EMAIL')}=")
    env_lines.append(f"{auth.get('token_env', 'JIRA_API_TOKEN')}=")
    with open(env_file, "w", encoding="utf-8") as handle:
        handle.write("\n".join(env_lines) + "\n")

    relative_config = os.path.relpath(config_path, root)
    run_script_path = os.path.join(workspace_dir, "run_engagement.ps1")
    run_script = "\n".join(
        [
            "param(",
            "    [string]$Mode = \"api-pull-ingest\",",
            "    [string]$RunType = \"incremental\",",
            "    [string]$InputFile = \"\"",
            ")",
            "",
            "$root = Split-Path -Parent $PSScriptRoot",
            "$root = Split-Path -Parent $root",
            "$scriptPath = Join-Path $root \"scripts\\jira_harness.py\"",
            "$configPath = Join-Path $root \"" + relative_config.replace("/", "\\") + "\"",
            '$argsList = @("run", "--root", $root, "--config", $configPath, "--mode", $Mode, "--run-type", $RunType)',
            'if ($InputFile -ne "") { $argsList += @("--input", $InputFile) }',
            "python $scriptPath @argsList",
        ]
    )
    with open(run_script_path, "w", encoding="utf-8") as handle:
        handle.write(run_script + "\n")

    validate_script_path = os.path.join(workspace_dir, "validate_engagement.ps1")
    validate_script = "\n".join(
        [
            "$root = Split-Path -Parent $PSScriptRoot",
            "$root = Split-Path -Parent $root",
            "$scriptPath = Join-Path $root \"scripts\\jira_harness.py\"",
            "$configPath = Join-Path $root \"" + relative_config.replace("/", "\\") + "\"",
            'python $scriptPath validate --root $root --config $configPath --check-connectivity',
        ]
    )
    with open(validate_script_path, "w", encoding="utf-8") as handle:
        handle.write(validate_script + "\n")

    workspace_manifest = {
        "workspace_dir": workspace_dir,
        "config_path": config_path,
        "env_example": env_file,
        "run_script": run_script_path,
        "validate_script": validate_script_path,
    }
    if sample_export_analysis:
        workspace_manifest["sample_export_analysis"] = sample_export_analysis
    manifest_path = os.path.join(workspace_dir, "engagement_workspace.json")
    write_json(manifest_path, workspace_manifest)
    return workspace_manifest


def choose_value(value, prompt, default="", required=False, non_interactive=False):
    if value is not None:
        return value
    if non_interactive:
        if required and not default:
            raise RuntimeError(f"Missing required argument for non-interactive mode: {prompt}")
        return default
    return prompt_text(prompt, default=default, required=required)


def choose_bool(true_flag, false_flag, prompt, default, non_interactive=False):
    if true_flag:
        return True
    if false_flag:
        return False
    if non_interactive:
        return default
    return prompt_bool(prompt, default)


def apply_init_answers(config, answers):
    slug = f"{safe_token(answers['client'])}_{safe_token(answers['account'])}"
    replacements = {
        "replace_with_client_name": answers["client"],
        "replace_with_account_name": answers["account"],
        "replace_with_workspace_slug": slug,
        "https://your-domain.atlassian.net": answers["jira_base_url"],
        "YOUR_PROJECT_KEY": answers["project_key"],
        "YOUR_PROJECT_NAME": answers["project_name"] or answers["project_key"],
    }
    updated = replace_placeholders(config, replacements)
    updated["client"] = answers["client"]
    updated["account"] = answers["account"]
    updated["jira_api"]["enabled"] = answers["enable_api"]
    updated["jira_api"]["base_url"] = answers["jira_base_url"]
    updated["jira_api"]["auth"]["mode"] = answers["auth_mode"]
    if answers["auth_mode"] == "basic_env":
        updated["jira_api"]["auth"]["username_env"] = answers["username_env"]
    elif "username_env" in updated["jira_api"]["auth"]:
        updated["jira_api"]["auth"].pop("username_env", None)
    updated["jira_api"]["auth"]["token_env"] = answers["token_env"]
    updated.setdefault("artifacts", {})["role_cheat_sheet_base_names"] = ["file_opening_cheat_sheet_by_role"]
    updated.setdefault("outputs", {}).setdefault("dashboard_excel", {})
    updated["outputs"]["dashboard_excel"]["enabled"] = answers["enable_dashboard"]
    updated["outputs"]["dashboard_excel"]["build_after_ingest"] = answers["enable_dashboard"]
    updated.setdefault("outputs", {}).setdefault("insight_workbench", {})
    updated["outputs"]["insight_workbench"]["enabled"] = answers["enable_insight"]
    updated["outputs"]["insight_workbench"]["mode"] = answers["insight_mode"]
    updated["outputs"]["insight_workbench"]["selection_mode"] = answers["selection_mode"]
    workspace_dir = os.path.join(answers["workspace_root"], slug)
    updated.setdefault("workspace", {})
    updated["workspace"]["workspace_slug"] = slug
    updated["workspace"]["workspace_dir"] = workspace_dir
    updated.setdefault("deployment", {})
    updated["deployment"]["env_file"] = os.path.join(workspace_dir, ".env")
    updated["deployment"]["container_service_name"] = "jira-runner"
    filter_routes(updated, answers["enabled_routes"])
    return updated, slug


def handle_init(args):
    root = os.path.abspath(args.root)
    presets = list_presets(root)
    if not presets:
        raise RuntimeError("No presets found under config\\presets.")

    preset = args.preset
    if preset is None:
        if args.non_interactive:
            preset = presets[0]
        else:
            preset = presets[0]
    if preset not in presets:
        raise RuntimeError(f"Unknown preset '{preset}'. Available presets: {', '.join(presets)}")

    config, preset_path = load_preset(root, preset)
    if not args.non_interactive:
        print("")
        print("JIRA Delivery-Intelligence Setup Wizard")
        print("You can press Enter to accept defaults where shown.")
        print("")

    if args.non_interactive:
        client = choose_value(args.client, "Client name", required=True, non_interactive=True)
        account = choose_value(args.account, "Account / engagement name", required=True, non_interactive=True)
        project_key = choose_value(args.project_key, "Primary Jira project key", required=True, non_interactive=True)
        project_name = choose_value(args.project_name, "Primary Jira project name", default=project_key, non_interactive=True)
        jira_base_url = choose_value(
            args.jira_base_url,
            "Jira base URL",
            default="https://your-domain.atlassian.net",
            required=True,
            non_interactive=True,
        )
        auth_mode = choose_value(
            args.auth_mode,
            "Auth mode (basic_env or bearer_env)",
            default="basic_env",
            required=True,
            non_interactive=True,
        ).strip().lower()
    else:
        if args.preset is None:
            preset_options = [
                {
                    "key": "delivery_full",
                    "label": "Full Delivery",
                    "description": "Change + RAID + Defect + Agile routes",
                },
                {
                    "key": "agile_change_control",
                    "label": "Agile + Change Control",
                    "description": "Change + Defect + Agile routes",
                },
            ]
            preset = prompt_choice(
                "Select engagement preset",
                preset_options,
                default_key=presets[0],
                help_text="Preset determines the default reports, route families, and status workflow scaffolding.",
            )
            config, preset_path = load_preset(root, preset)
        client = args.client or prompt_text(
            "Client name",
            required=True,
            help_text="Business/client display name used in outputs and run summaries.",
            example="Acme Co",
        )
        account = args.account or prompt_text(
            "Engagement/account name",
            required=True,
            help_text="Portfolio, account, or program label used to partition outputs.",
            example="NorthAmerica",
        )
        project_key = args.project_key or prompt_text(
            "Primary Jira project key",
            required=True,
            help_text="Main Jira project key used in default report queries.",
            example="ACME",
            validator=validate_project_key,
            transform=lambda text: text.upper(),
        )
        project_name = args.project_name or prompt_text(
            "Primary Jira project name",
            default=project_key,
            help_text="Friendly project name for documentation and prompts.",
            example="Acme Delivery Program",
        )
        jira_base_url = args.jira_base_url or prompt_text(
            "Jira base URL",
            default="https://your-domain.atlassian.net",
            required=True,
            help_text="Base URL for your Jira Cloud or Jira instance.",
            example="https://acme.atlassian.net",
            validator=validate_jira_url,
        )
        auth_mode = args.auth_mode or prompt_choice(
            "Choose authentication method",
            [
                {
                    "key": "basic_env",
                    "label": "Email + API token",
                    "description": "Uses username_env + token_env variables.",
                },
                {
                    "key": "bearer_env",
                    "label": "Bearer token",
                    "description": "Uses only token_env variable.",
                },
            ],
            default_key="basic_env",
            help_text="This only stores environment-variable names, never secret values.",
        )

    if auth_mode not in {"basic_env", "bearer_env"}:
        raise RuntimeError("Auth mode must be basic_env or bearer_env.")
    if args.non_interactive:
        username_env = choose_value(
            args.username_env,
            "Username env var",
            default="JIRA_API_EMAIL",
            required=auth_mode == "basic_env",
            non_interactive=True,
        )
    elif auth_mode == "basic_env":
        username_env = args.username_env or prompt_text(
            "Environment variable for Jira username/email",
            default="JIRA_API_EMAIL",
            required=True,
            help_text="Do not enter the email itself here; enter only the variable name.",
            validator=validate_env_var_name,
        )
    else:
        username_env = args.username_env or ""

    token_default = "JIRA_API_TOKEN" if auth_mode == "basic_env" else "JIRA_API_BEARER_TOKEN"
    if args.non_interactive:
        token_env = choose_value(
            args.token_env,
            "Token env var",
            default=token_default,
            required=True,
            non_interactive=True,
        )
        enable_api = choose_bool(args.enable_api, args.disable_api, "Enable Jira API mode?", True, True)
        enable_dashboard = choose_bool(
            args.enable_dashboard,
            args.disable_dashboard,
            "Build dashboard workbook after ingest?",
            True,
            True,
        )
        enable_insight = choose_bool(
            args.enable_insight,
            args.disable_insight,
            "Run insight workbench after ingest?",
            False,
            True,
        )
        insight_mode = choose_value(
            args.insight_mode,
            "Insight mode",
            default="export",
            required=True,
            non_interactive=True,
        ).strip().lower()
        selection_mode = choose_value(
            args.selection_mode,
            "Insight selection mode",
            default="smart",
            required=True,
            non_interactive=True,
        ).strip().lower()
        enabled_routes_text = choose_value(
            args.routes,
            "Enabled routes (comma-separated)",
            default=",".join(config.get("issue_type_routes", {}).keys()),
            required=True,
            non_interactive=True,
        )
        enabled_routes = [safe_token(value) for value in enabled_routes_text.split(",") if value.strip()]
    else:
        token_env = args.token_env or prompt_text(
            "Environment variable for Jira token",
            default=token_default,
            required=True,
            help_text="Do not enter the token itself here; enter only the variable name.",
            validator=validate_env_var_name,
        )
        enable_api = choose_bool(
            args.enable_api,
            args.disable_api,
            "Enable Jira API pulls now? (Choose 'no' if you will start with manual CSV files)",
            True,
            False,
        )
        enable_dashboard = choose_bool(
            args.enable_dashboard,
            args.disable_dashboard,
            "Build Excel dashboard after ingest?",
            True,
            False,
        )
        enable_insight = choose_bool(
            args.enable_insight,
            args.disable_insight,
            "Run insight package generation after ingest?",
            False,
            False,
        )
        insight_mode = (args.insight_mode or prompt_choice(
            "Insight mode",
            [
                {"key": "export", "label": "Standard Export", "description": "General insight package export"},
                {"key": "cr-review-export", "label": "CR Review Export", "description": "Change-request review package"},
                {"key": "key-review-export", "label": "Key Review Export", "description": "Top-item review bundle"},
            ],
            default_key="export",
            help_text="Only used when insight generation is enabled.",
        )).strip().lower()
        selection_mode = (args.selection_mode or prompt_choice(
            "Insight selection strategy",
            [
                {"key": "smart", "label": "Smart", "description": "Skip unchanged items to reduce review load"},
                {"key": "full", "label": "Full", "description": "Include all eligible items"},
            ],
            default_key="smart",
        )).strip().lower()
        enabled_routes = prompt_route_selection(list(config.get("issue_type_routes", {}).keys()))

    valid, message = validate_simple_mode(insight_mode, {"export", "cr-review-export", "key-review-export"})
    if not valid:
        raise RuntimeError(message)
    valid, message = validate_simple_mode(selection_mode, {"smart", "full"})
    if not valid:
        raise RuntimeError(message)

    workspace_root = os.path.abspath(args.workspace_root or os.path.join(root, "engagements"))
    sample_export = args.sample_export
    if not sample_export and not args.non_interactive:
        entered_path = prompt_text(
            "Optional sample export CSV path",
            default="",
            required=False,
            help_text="If provided, the wizard will auto-analyze issue types, statuses, and field matches.",
            example="C:\\extracts\\sample_export.csv",
        )
        sample_export = entered_path or None

    answers = {
        "client": client,
        "account": account,
        "project_key": project_key,
        "project_name": project_name,
        "jira_base_url": jira_base_url,
        "auth_mode": auth_mode,
        "username_env": username_env,
        "token_env": token_env,
        "enable_api": enable_api,
        "enable_dashboard": enable_dashboard,
        "enable_insight": enable_insight,
        "insight_mode": insight_mode,
        "selection_mode": selection_mode,
        "enabled_routes": enabled_routes,
        "workspace_root": workspace_root,
    }
    if not args.non_interactive:
        print("")
        print("Setup summary:")
        print(f"  Preset: {preset}")
        print(f"  Client/Account: {client} / {account}")
        print(f"  Project key/name: {project_key} / {project_name}")
        print(f"  Jira URL: {jira_base_url}")
        print(f"  Auth mode: {auth_mode}")
        print(f"  Routes: {', '.join(enabled_routes)}")
        print(f"  API enabled: {enable_api}")
        print(f"  Dashboard enabled: {enable_dashboard}")
        print(f"  Insight enabled: {enable_insight} ({insight_mode}, {selection_mode})")
        if not prompt_bool("Proceed and generate config/workspace?", True):
            raise RuntimeError("Setup cancelled by user.")

    config, slug = apply_init_answers(config, answers)
    sample_export_analysis = None
    if sample_export:
        sample_export_analysis = analyze_sample_export(sample_export, config)
    validation = validate_pipeline_config(config)
    if validation["errors"]:
        raise RuntimeError("\n".join(format_validation_messages(validation)))

    default_config_path = os.path.join(root, "config", "profiles", f"jira_pipeline_config_{slug}.json")
    config_output = os.path.abspath(args.config_output or default_config_path)
    ensure_directory(os.path.dirname(config_output))
    write_json(config_output, config)
    workspace_manifest = scaffold_workspace(
        root=root,
        workspace_dir=os.path.join(workspace_root, slug),
        config_path=config_output,
        config=config,
        sample_export_analysis=sample_export_analysis,
    )
    output = {
        "status": "ok",
        "preset": preset,
        "preset_path": preset_path,
        "config_path": config_output,
        "workspace": workspace_manifest,
        "warnings": validation["warnings"],
        "next_steps": [
            f"python scripts\\jira_harness.py validate --root . --config {os.path.relpath(config_output, root)}",
            f"powershell .\\engagements\\{slug}\\run_engagement.ps1 -Mode api-pull-ingest -RunType incremental",
        ],
    }
    print(json.dumps(output, indent=2))


def handle_validate(args):
    config_path = os.path.abspath(args.config)
    config = load_json_config(config_path)
    validation = validate_pipeline_config(config)
    output = {
        "config_path": config_path,
        "error_count": len(validation["errors"]),
        "warning_count": len(validation["warnings"]),
        "errors": validation["errors"],
        "warnings": validation["warnings"],
    }
    sample_export = args.sample_export
    if sample_export:
        output["sample_export_analysis"] = analyze_sample_export(sample_export, config)
    if args.check_connectivity:
        api_cfg = config.get("jira_api", {})
        if not api_cfg.get("enabled", False):
            output["connectivity"] = {"status": "skipped", "reason": "jira_api.enabled is false"}
        else:
            auth_header = make_auth_header(api_cfg)
            identity = verify_auth_identity(api_cfg, auth_header)
            fields = fetch_jira_fields(api_cfg, auth_header)
            connectivity = {
                "status": "ok",
                "identity": identity,
                "field_count": len(fields),
                "field_samples": [field.get("name", "") for field in fields[:10]],
            }
            if args.check_reports:
                report_results = []
                for report in api_cfg.get("reports", []):
                    if report.get("enabled", True) is False:
                        continue
                    probe_cfg = dict(report)
                    probe_cfg["_run_type"] = args.run_type
                    probe_cfg["max_issues"] = 1
                    issues, total, _url, _names_map, resolved_jql, include_all_fields = jira_search(
                        api_cfg=api_cfg,
                        report_cfg=probe_cfg,
                        auth_header=auth_header,
                    )
                    report_results.append(
                        {
                            "name": report.get("name", ""),
                            "resolved_jql": resolved_jql,
                            "issue_count_preview": len(issues),
                            "reported_total": total,
                            "include_all_fields": include_all_fields,
                        }
                    )
                connectivity["reports"] = report_results
            output["connectivity"] = connectivity
    print(json.dumps(output, indent=2))
    if validation["errors"]:
        raise RuntimeError("Config validation failed.")


def run_python_script(root, script_name, arguments):
    script_path = os.path.join(root, "scripts", script_name)
    command = [sys.executable, script_path] + arguments
    result = subprocess.run(command, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"{script_name} failed with exit code {result.returncode}.")


def handle_run(args):
    root = os.path.abspath(args.root)
    config_path = os.path.abspath(args.config)
    config = load_json_config(config_path)
    validation = validate_pipeline_config(config)
    if validation["errors"]:
        raise RuntimeError("\n".join(format_validation_messages(validation)))

    client, account = resolve_client_account(
        config,
        args.client or "",
        args.account or "",
        context="jira_harness.py",
    )
    pipeline_mode = "ingest" if args.mode == "api-pull-ingest" else args.mode

    if args.mode in {"api-pull", "api-pull-ingest"}:
        api_args = ["--root", root, "--config", config_path, "--client", client, "--account", account, "--run-type", args.run_type]
        if args.fail_on_error:
            api_args.append("--fail-on-error")
        if args.api_run_label:
            api_args.extend(["--run-label", args.api_run_label])
        run_python_script(root, "jira_api_extract.py", api_args)
        if args.mode == "api-pull":
            return

    pipeline_args = ["--root", root, "--config", config_path, "--mode", pipeline_mode, "--client", client, "--account", account]
    if args.input:
        pipeline_args.extend(["--input", args.input])
    if args.fail_on_error:
        pipeline_args.append("--fail-on-error")
    if args.allow_duplicate_hash:
        pipeline_args.append("--allow-duplicate-hash")
    run_python_script(root, "jira_pipeline.py", pipeline_args)

    outputs = config.get("outputs", {})
    dashboard_cfg = outputs.get("dashboard_excel", {})
    should_build_dashboard = bool(dashboard_cfg.get("enabled", True)) and not args.skip_dashboard
    if pipeline_mode in {"ingest", "reprocess"} and should_build_dashboard:
        dashboard_args = [
            "--root",
            root,
            "--client-label",
            client,
            "--account-label",
            account,
            "--client",
            client,
            "--account",
            account,
        ]
        run_python_script(root, "build_team_dashboard_excel.py", dashboard_args)

    insight_cfg = outputs.get("insight_workbench", {})
    should_run_insight = bool(insight_cfg.get("enabled", False)) or args.run_insight
    if pipeline_mode in {"ingest", "reprocess"} and should_run_insight:
        insight_args = [
            "--root",
            root,
            "--client",
            client,
            "--account",
            account,
            "--mode",
            args.insight_mode or insight_cfg.get("mode", "export"),
            "--selection-mode",
            args.selection_mode or insight_cfg.get("selection_mode", "smart"),
        ]
        run_python_script(root, "insight_workbench.py", insight_args)

    recommendation_cfg = outputs.get("recommendation_workbooks", {})
    should_run_recommendations = bool(recommendation_cfg.get("enabled", False)) or args.run_recommendations
    if pipeline_mode in {"ingest", "reprocess"} and should_run_recommendations and not args.skip_recommendations:
        configured_routes = recommendation_cfg.get("routes", ["raid", "change"])
        route_values = configured_routes if isinstance(configured_routes, list) and configured_routes else ["raid", "change"]
        seen_routes = set()
        for route_name in route_values:
            route_norm = str(route_name).strip().lower()
            if not route_norm or route_norm in seen_routes:
                continue
            seen_routes.add(route_norm)
            recommendation_args = [
                "--root",
                root,
                "--config",
                config_path,
                "--client",
                client,
                "--account",
                account,
                "--route",
                route_norm,
            ]
            run_python_script(root, "build_raid_action_recommendations.py", recommendation_args)


def build_parser():
    parser = argparse.ArgumentParser(description="Reusable harness for configuring and running the JIRA delivery-intelligence pipeline.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="Interactively or non-interactively generate an engagement config and workspace scaffold.")
    init_parser.add_argument("--root", default=".", help="Root JIRA folder path.")
    init_parser.add_argument("--preset", default=None, help="Preset name under config\\presets.")
    init_parser.add_argument("--config-output", default=None, help="Path to write the generated config JSON.")
    init_parser.add_argument("--workspace-root", default=None, help="Root folder for engagement workspace scaffolding.")
    init_parser.add_argument("--client", default=None)
    init_parser.add_argument("--account", default=None)
    init_parser.add_argument("--project-key", default=None)
    init_parser.add_argument("--project-name", default=None)
    init_parser.add_argument("--jira-base-url", default=None)
    init_parser.add_argument("--auth-mode", default=None)
    init_parser.add_argument("--username-env", default=None)
    init_parser.add_argument("--token-env", default=None)
    init_parser.add_argument("--sample-export", default=None, help="Optional CSV extract to profile for field/status suggestions.")
    init_parser.add_argument("--routes", default=None, help="Comma-separated route list (change,raid,defect,agile).")
    init_parser.add_argument("--enable-api", action="store_true")
    init_parser.add_argument("--disable-api", action="store_true")
    init_parser.add_argument("--enable-dashboard", action="store_true")
    init_parser.add_argument("--disable-dashboard", action="store_true")
    init_parser.add_argument("--enable-insight", action="store_true")
    init_parser.add_argument("--disable-insight", action="store_true")
    init_parser.add_argument("--insight-mode", default=None)
    init_parser.add_argument("--selection-mode", default=None)
    init_parser.add_argument("--non-interactive", action="store_true")
    init_parser.set_defaults(func=handle_init)

    validate_parser = subparsers.add_parser("validate", help="Validate config structure and optionally Jira connectivity.")
    validate_parser.add_argument("--root", default=".", help="Root JIRA folder path.")
    validate_parser.add_argument("--config", required=True, help="Config JSON path.")
    validate_parser.add_argument("--sample-export", default=None, help="Optional CSV extract to profile during validation.")
    validate_parser.add_argument("--check-connectivity", action="store_true")
    validate_parser.add_argument("--check-reports", action="store_true")
    validate_parser.add_argument("--run-type", choices=["baseline", "incremental"], default="incremental")
    validate_parser.set_defaults(func=handle_validate)

    run_parser = subparsers.add_parser("run", help="Run the configured pipeline orchestration.")
    run_parser.add_argument("--root", default=".", help="Root JIRA folder path.")
    run_parser.add_argument("--config", required=True, help="Config JSON path.")
    run_parser.add_argument("--mode", choices=["dry-run", "ingest", "reprocess", "api-pull", "api-pull-ingest", "validate-config"], default="dry-run")
    run_parser.add_argument("--run-type", choices=["baseline", "incremental"], default="incremental")
    run_parser.add_argument("--input", default=None)
    run_parser.add_argument("--client", default=None)
    run_parser.add_argument("--account", default=None)
    run_parser.add_argument("--api-run-label", default=None)
    run_parser.add_argument("--fail-on-error", action="store_true")
    run_parser.add_argument("--allow-duplicate-hash", action="store_true")
    run_parser.add_argument("--skip-dashboard", action="store_true")
    run_parser.add_argument("--run-insight", action="store_true")
    run_parser.add_argument("--insight-mode", default=None)
    run_parser.add_argument("--selection-mode", default=None)
    run_parser.add_argument("--run-recommendations", action="store_true")
    run_parser.add_argument("--skip-recommendations", action="store_true")
    run_parser.set_defaults(func=handle_run)

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
