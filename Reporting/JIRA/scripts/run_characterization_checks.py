import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from build_team_dashboard_excel import find_file
from jira_shared import (
    format_validation_messages,
    load_json_config,
    load_latest_artifact_manifest,
    validate_pipeline_config,
    write_artifact_manifest,
)


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


def check_default_config(root):
    config_path = os.path.join(root, "config", "jira_pipeline_config.json")
    config = load_json_config(config_path)
    validation = validate_pipeline_config(config)
    messages = "\n".join(format_validation_messages(validation))
    assert_true(not validation["errors"], f"default config should validate cleanly:\n{messages}")
    return {
        "name": "default-config-validation",
        "warnings": len(validation["warnings"]),
    }


def check_bootstrap_profile(root):
    source_config = os.path.join(root, "config", "jira_pipeline_config.json")
    bootstrap_script = os.path.join(root, "scripts", "bootstrap_client_config.ps1")
    with tempfile.TemporaryDirectory() as temp_root:
        temp_config_dir = os.path.join(temp_root, "config")
        os.makedirs(temp_config_dir, exist_ok=True)
        shutil.copy2(source_config, os.path.join(temp_config_dir, "jira_pipeline_config.json"))
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                bootstrap_script,
                "-Client",
                "Sample Client",
                "-Account",
                "Sample Account",
                "-Root",
                temp_root,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        output_path = os.path.join(
            temp_root,
            "config",
            "profiles",
            "jira_pipeline_config_sample_client_sample_account.json",
        )
        config = load_json_config(output_path)
        validation = validate_pipeline_config(config)
        messages = "\n".join(format_validation_messages(validation))
        assert_true(not validation["errors"], f"bootstrap profile should validate cleanly:\n{messages}")
        assert_true(config.get("client") == "Sample Client", "bootstrap profile should stamp client name")
        assert_true(config.get("account") == "Sample Account", "bootstrap profile should stamp account name")
        return {
            "name": "bootstrap-profile-validation",
            "warnings": len(validation["warnings"]),
        }


def check_manifest_and_resolution():
    with tempfile.TemporaryDirectory() as temp_root:
        consumer_dir = os.path.join(temp_root, "outputs", "consumer")
        os.makedirs(consumer_dir, exist_ok=True)
        cheat_sheet_path = os.path.join(consumer_dir, "file_opening_cheat_sheet_by_role_demo.csv")
        Path(cheat_sheet_path).write_text("role,artifact\nPM,summary\n", encoding="utf-8")
        manifest_path, latest_path, _manifest = write_artifact_manifest(
            root=temp_root,
            run_ts="20250101T000000Z",
            client="demo_client",
            account="demo_account",
            config_path=os.path.join(temp_root, "config.json"),
            batch_ids=[101],
            artifacts={
                "file_opening_cheat_sheet_by_role": cheat_sheet_path,
            },
        )
        loaded = load_latest_artifact_manifest(temp_root, "demo_client", "demo_account")
        assert_true(loaded is not None, "latest artifact manifest should load")
        assert_true(os.path.exists(manifest_path), "artifact manifest should be written")
        assert_true(os.path.exists(latest_path), "latest artifact manifest pointer should be written")
        resolved = find_file(
            consumer_dir,
            "file_opening_cheat_sheet_by_role",
            manifest_artifacts=loaded.get("artifacts", {}),
        )
        assert_true(resolved == cheat_sheet_path, "manifest-aware resolution should prefer the recorded artifact path")
        return {
            "name": "artifact-manifest-resolution",
            "resolved": resolved,
        }


def check_harness_init_and_validate(root):
    harness_script = os.path.join(root, "scripts", "jira_harness.py")
    with tempfile.TemporaryDirectory() as temp_root:
        config_output = os.path.join(temp_root, "generated_config.json")
        workspace_root = os.path.join(temp_root, "engagements")
        sample_export = os.path.join(temp_root, "sample_extract.csv")
        Path(sample_export).write_text(
            "Issue key,Issue type,Status,Project key,Summary,Updated\n"
            "SAMPLE-1,Change Request,Ready for CCB,SAMPLE,First change,2026-01-01\n"
            "SAMPLE-2,Bug,In Progress,SAMPLE,Important defect,2026-01-02\n",
            encoding="utf-8",
        )
        init_result = subprocess.run(
            [
                "python",
                harness_script,
                "init",
                "--root",
                root,
                "--preset",
                "agile_change_control",
                "--client",
                "Sample Client",
                "--account",
                "Sample Account",
                "--project-key",
                "SAMPLE",
                "--project-name",
                "Sample Program",
                "--jira-base-url",
                "https://your-domain.atlassian.net",
                "--disable-api",
                "--enable-dashboard",
                "--non-interactive",
                "--config-output",
                config_output,
                "--workspace-root",
                workspace_root,
                "--sample-export",
                sample_export,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        init_payload = json.loads(init_result.stdout)
        generated = load_json_config(config_output)
        validation = validate_pipeline_config(generated)
        messages = "\n".join(format_validation_messages(validation))
        assert_true(not validation["errors"], f"harness-generated config should validate cleanly:\n{messages}")
        validate_result = subprocess.run(
            [
                "python",
                harness_script,
                "validate",
                "--root",
                root,
                "--config",
                config_output,
                "--sample-export",
                sample_export,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        validate_payload = json.loads(validate_result.stdout)
        workspace_dir = init_payload["workspace"]["workspace_dir"]
        assert_true(os.path.exists(os.path.join(workspace_dir, "run_engagement.ps1")), "harness should scaffold a run script")
        assert_true(os.path.exists(os.path.join(workspace_dir, "validate_engagement.ps1")), "harness should scaffold a validate script")
        assert_true(os.path.exists(os.path.join(workspace_dir, ".env.example")), "harness should scaffold an env example")
        assert_true(validate_payload["error_count"] == 0, "harness validate should report zero errors")
        return {
            "name": "harness-init-validate",
            "config_path": init_payload["config_path"],
            "workspace_dir": workspace_dir,
        }


def main():
    parser = argparse.ArgumentParser(description="Run lightweight characterization checks for the JIRA pipeline.")
    parser.add_argument("--root", default=".", help="Repository root containing config/ and scripts/.")
    args = parser.parse_args()
    root = os.path.abspath(args.root)
    reporting_root = os.path.abspath(os.path.join(root))

    results = [
        check_default_config(reporting_root),
        check_bootstrap_profile(reporting_root),
        check_manifest_and_resolution(),
        check_harness_init_and_validate(reporting_root),
    ]
    print(json.dumps({"status": "ok", "checks": results}, indent=2))


if __name__ == "__main__":
    main()
