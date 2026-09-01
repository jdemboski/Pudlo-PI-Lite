"""test_config_sentinel.py — Unit tests for orchestrator/scripts/config_sentinel.py.

Tests every check function in isolation, the top-level validator, the report
printer, and the standalone CLI entry point.  No network, no real pipeline
execution.

All tests use tmp_path (pytest built-in) for file-system fixtures.
"""

import importlib.util
import json
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Module loader — mirrors the pattern used in test_orchestrator.py
# ---------------------------------------------------------------------------

def _load_sentinel():
    """Load config_sentinel from its on-disk path, avoiding import collisions."""
    here   = Path(__file__).resolve().parent
    target = here.parent / "orchestrator" / "scripts" / "config_sentinel.py"
    spec   = importlib.util.spec_from_file_location("config_sentinel", str(target))
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_cs = _load_sentinel()

Finding                    = _cs.Finding
validate_orchestrator_config = _cs.validate_orchestrator_config
print_sentinel_report       = _cs.print_sentinel_report

_check_duplicate_ids       = _cs._check_duplicate_ids
_check_empty_scripts       = _cs._check_empty_scripts
_check_missing_scripts     = _cs._check_missing_scripts
_check_broken_depends_on   = _cs._check_broken_depends_on
_check_circular_deps       = _cs._check_circular_dependencies
_check_duplicate_orders    = _cs._check_duplicate_orders
_check_missing_env_files   = _cs._check_missing_env_files
_check_disabled_deps       = _cs._check_disabled_dependencies
_check_ai_models_config    = _cs._check_ai_models_config
_check_chat_config         = _cs._check_chat_config


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _severities(findings):
    return [f.severity for f in findings]


def _checks(findings):
    return [f.check for f in findings]


def _step(
    sid="step_a",
    enabled=True,
    script="some/script.py",
    depends_on=None,
    env_file="",
    order=1,
):
    return {
        "id":         sid,
        "label":      sid.upper(),
        "enabled":    enabled,
        "order":      order,
        "script":     script,
        "depends_on": depends_on or [],
        "env_file":   env_file,
    }


# ===========================================================================
# _check_duplicate_ids
# ===========================================================================

class TestCheckDuplicateIds:
    def test_no_duplicates_is_clean(self):
        steps = [_step("a"), _step("b"), _step("c")]
        assert _check_duplicate_ids(steps) == []

    def test_single_duplicate_flagged(self):
        steps = [_step("a"), _step("b"), _step("a")]
        findings = _check_duplicate_ids(steps)
        assert len(findings) == 1
        assert findings[0].severity == "ERROR"
        assert findings[0].check == "duplicate_step_id"
        assert findings[0].step_id == "a"

    def test_multiple_duplicates_all_flagged(self):
        steps = [_step("a"), _step("a"), _step("b"), _step("b")]
        findings = _check_duplicate_ids(steps)
        assert len(findings) == 2
        sids = {f.step_id for f in findings}
        assert sids == {"a", "b"}

    def test_empty_steps_is_clean(self):
        assert _check_duplicate_ids([]) == []

    def test_single_step_is_clean(self):
        assert _check_duplicate_ids([_step("x")]) == []


# ===========================================================================
# _check_empty_scripts
# ===========================================================================

class TestCheckEmptyScripts:
    def test_script_present_is_clean(self):
        steps = [_step(script="foo/bar.py")]
        assert _check_empty_scripts(steps) == []

    def test_empty_string_script_flagged(self):
        steps = [_step(script="")]
        findings = _check_empty_scripts(steps)
        assert len(findings) == 1
        assert findings[0].severity == "WARN"
        assert findings[0].check == "empty_script"

    def test_whitespace_only_script_flagged(self):
        steps = [_step(script="   ")]
        findings = _check_empty_scripts(steps)
        assert len(findings) == 1
        assert findings[0].severity == "WARN"

    def test_disabled_step_not_flagged(self):
        steps = [_step(enabled=False, script="")]
        assert _check_empty_scripts(steps) == []

    def test_enabled_without_script_key(self):
        step = {"id": "s", "enabled": True}
        findings = _check_empty_scripts([step])
        assert len(findings) == 1


# ===========================================================================
# _check_missing_scripts
# ===========================================================================

class TestCheckMissingScripts:
    def test_existing_script_is_clean(self, tmp_path):
        script_rel = "JIRA/scripts/jira_pipeline.py"
        (tmp_path / "JIRA" / "scripts").mkdir(parents=True)
        (tmp_path / "JIRA" / "scripts" / "jira_pipeline.py").write_text("# ok")
        steps = [_step(script=script_rel)]
        findings = _check_missing_scripts(steps, str(tmp_path))
        assert findings == []

    def test_missing_script_flagged_error(self, tmp_path):
        steps = [_step(script="nonexistent/script.py")]
        findings = _check_missing_scripts(steps, str(tmp_path))
        assert len(findings) == 1
        assert findings[0].severity == "ERROR"
        assert findings[0].check == "missing_script"

    def test_disabled_step_not_checked(self, tmp_path):
        steps = [_step(enabled=False, script="nonexistent/script.py")]
        findings = _check_missing_scripts(steps, str(tmp_path))
        assert findings == []

    def test_empty_script_not_re_checked(self, tmp_path):
        """empty_script handles empty-string case; missing_script should skip it."""
        steps = [_step(script="")]
        findings = _check_missing_scripts(steps, str(tmp_path))
        assert findings == []

    def test_multiple_missing_scripts_all_flagged(self, tmp_path):
        steps = [_step("a", script="missing_a.py"), _step("b", script="missing_b.py")]
        findings = _check_missing_scripts(steps, str(tmp_path))
        assert len(findings) == 2
        assert all(f.severity == "ERROR" for f in findings)


class TestCheckMissingEnvFiles:
    def test_missing_local_env_not_flagged_when_canonical_reporting_env_exists(self, tmp_path):
        canonical_root = tmp_path / "repo"
        reporting_root = tmp_path / "repo.worktrees" / "feature" / "Reporting"
        (canonical_root / "Reporting").mkdir(parents=True)
        reporting_root.mkdir(parents=True)
        (canonical_root / "Reporting" / ".env").write_text("SMARTSHEET_API_TOKEN=example\n", encoding="utf-8")

        findings = _check_missing_env_files([_step(env_file=".env")], str(reporting_root))

        assert findings == []

    def test_missing_env_still_warns_when_no_candidate_exists(self, tmp_path):
        findings = _check_missing_env_files([_step(env_file=".env")], str(tmp_path))
        assert len(findings) == 1
        assert findings[0].check == "missing_env_file"


# ===========================================================================
# _check_broken_depends_on
# ===========================================================================

class TestCheckBrokenDependsOn:
    def test_valid_dep_is_clean(self):
        steps = [_step("a"), _step("b", depends_on=["a"])]
        assert _check_broken_depends_on(steps) == []

    def test_unknown_dep_flagged(self):
        steps = [_step("a", depends_on=["nonexistent"])]
        findings = _check_broken_depends_on(steps)
        assert len(findings) == 1
        assert findings[0].severity == "ERROR"
        assert findings[0].check == "broken_depends_on"
        assert "nonexistent" in findings[0].message

    def test_disabled_step_dep_valid(self):
        """deps on disabled steps are valid — just flagged by disabled_deps check."""
        steps = [_step("disabled", enabled=False), _step("b", depends_on=["disabled"])]
        assert _check_broken_depends_on(steps) == []

    def test_multiple_broken_deps_flagged(self):
        steps = [_step("a", depends_on=["x", "y", "z"])]
        findings = _check_broken_depends_on(steps)
        assert len(findings) == 3

    def test_no_deps_is_clean(self):
        steps = [_step("a"), _step("b")]
        assert _check_broken_depends_on(steps) == []


# ===========================================================================
# _check_circular_dependencies
# ===========================================================================

class TestCheckCircularDependencies:
    def test_linear_chain_is_clean(self):
        steps = [
            _step("a"),
            _step("b", depends_on=["a"]),
            _step("c", depends_on=["b"]),
        ]
        assert _check_circular_deps(steps) == []

    def test_direct_self_loop(self):
        steps = [_step("a", depends_on=["a"])]
        findings = _check_circular_deps(steps)
        assert len(findings) == 1
        assert findings[0].severity == "ERROR"
        assert findings[0].check == "circular_dependency"

    def test_two_step_cycle(self):
        steps = [
            _step("a", depends_on=["b"]),
            _step("b", depends_on=["a"]),
        ]
        findings = _check_circular_deps(steps)
        assert len(findings) >= 1
        assert all(f.severity == "ERROR" for f in findings)

    def test_three_step_cycle(self):
        steps = [
            _step("a", depends_on=["c"]),
            _step("b", depends_on=["a"]),
            _step("c", depends_on=["b"]),
        ]
        findings = _check_circular_deps(steps)
        assert len(findings) >= 1
        assert all(f.check == "circular_dependency" for f in findings)

    def test_no_cycle_dag(self):
        steps = [
            _step("a"),
            _step("b", depends_on=["a"]),
            _step("c", depends_on=["a"]),
            _step("d", depends_on=["b", "c"]),
        ]
        assert _check_circular_deps(steps) == []

    def test_external_dep_not_cycle(self):
        """A dep on an ID not in the steps list should not trigger a cycle."""
        steps = [_step("a", depends_on=["external_step"])]
        assert _check_circular_deps(steps) == []


# ===========================================================================
# _check_duplicate_orders
# ===========================================================================

class TestCheckDuplicateOrders:
    def test_unique_orders_is_clean(self):
        steps = [_step("a", order=1), _step("b", order=2), _step("c", order=3)]
        assert _check_duplicate_orders(steps) == []

    def test_duplicate_order_flagged(self):
        steps = [_step("a", order=5), _step("b", order=5)]
        findings = _check_duplicate_orders(steps)
        assert len(findings) == 1
        assert findings[0].severity == "WARN"
        assert findings[0].check == "duplicate_order"

    def test_disabled_step_excluded(self):
        steps = [_step("a", order=5), _step("b", enabled=False, order=5)]
        findings = _check_duplicate_orders(steps)
        assert findings == []

    def test_no_order_field_skipped(self):
        step_no_order = {"id": "x", "enabled": True}
        steps = [_step("a", order=1), step_no_order]
        assert _check_duplicate_orders(steps) == []


# ===========================================================================
# _check_missing_env_files
# ===========================================================================

class TestCheckMissingEnvFiles:
    def test_existing_env_file_is_clean(self, tmp_path):
        env_rel = "Smartsheet/engagements/sw_bios/.env"
        env_dir = tmp_path / "Smartsheet" / "engagements" / "sw_bios"
        env_dir.mkdir(parents=True)
        (env_dir / ".env").write_text("KEY=value")
        steps = [_step(env_file=env_rel)]
        findings = _check_missing_env_files(steps, str(tmp_path))
        assert findings == []

    def test_missing_env_file_flagged(self, tmp_path):
        steps = [_step(env_file="nonexistent/.env")]
        findings = _check_missing_env_files(steps, str(tmp_path))
        assert len(findings) == 1
        assert findings[0].severity == "WARN"
        assert findings[0].check == "missing_env_file"

    def test_empty_env_file_not_checked(self, tmp_path):
        steps = [_step(env_file="")]
        assert _check_missing_env_files(steps, str(tmp_path)) == []

    def test_same_env_file_deduped(self, tmp_path):
        """Same env_file path on two steps should only generate one warning."""
        steps = [
            _step("a", env_file="missing/.env"),
            _step("b", env_file="missing/.env"),
        ]
        findings = _check_missing_env_files(steps, str(tmp_path))
        assert len(findings) == 1

    def test_multiple_distinct_missing_env_files(self, tmp_path):
        steps = [
            _step("a", env_file="missing_a/.env"),
            _step("b", env_file="missing_b/.env"),
        ]
        findings = _check_missing_env_files(steps, str(tmp_path))
        assert len(findings) == 2


# ===========================================================================
# _check_disabled_dependencies
# ===========================================================================

class TestCheckDisabledDependencies:
    def test_dep_on_enabled_step_is_clean(self):
        steps = [_step("a"), _step("b", depends_on=["a"])]
        assert _check_disabled_deps(steps) == []

    def test_dep_on_disabled_step_flagged_info(self):
        steps = [
            _step("a", enabled=False),
            _step("b", depends_on=["a"]),
        ]
        findings = _check_disabled_deps(steps)
        assert len(findings) == 1
        assert findings[0].severity == "INFO"
        assert findings[0].check == "disabled_dependency"
        assert "a" in findings[0].message

    def test_disabled_step_not_flagged_for_its_own_deps(self):
        """A disabled step depending on another disabled step — no INFO needed."""
        steps = [
            _step("a", enabled=False),
            _step("b", enabled=False, depends_on=["a"]),
        ]
        assert _check_disabled_deps(steps) == []

    def test_multiple_disabled_deps_all_flagged(self):
        steps = [
            _step("x", enabled=False),
            _step("y", enabled=False),
            _step("z", depends_on=["x", "y"]),
        ]
        findings = _check_disabled_deps(steps)
        assert len(findings) == 2
        assert all(f.severity == "INFO" for f in findings)


# ===========================================================================
# _check_ai_models_config
# ===========================================================================

class TestCheckAiModelsConfig:
    def _write_ai_cfg(self, tmp_path: Path, content: dict) -> Path:
        cfg_dir = tmp_path / "shared" / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        p = cfg_dir / "ai_models.json"
        p.write_text(json.dumps(content), encoding="utf-8")
        return p

    def test_missing_file_warns(self, tmp_path):
        findings = _check_ai_models_config(str(tmp_path))
        assert len(findings) == 1
        assert findings[0].check == "missing_ai_config"
        assert findings[0].severity == "WARN"

    def test_valid_complete_config_is_clean(self, tmp_path):
        self._write_ai_cfg(tmp_path, {
            "tasks": {
                "extraction":         {"model": "claude-haiku-4-5-20251001"},
                "brief_generation":   {"model": "claude-sonnet-5"},
                "escalation_scoring": {"model": "claude-opus-5"},
                "per_release_insight":{"model": "claude-haiku-4-5-20251001"},
            }
        })
        findings = _check_ai_models_config(str(tmp_path))
        assert findings == []

    def test_missing_task_flagged_warn(self, tmp_path):
        self._write_ai_cfg(tmp_path, {
            "tasks": {
                "extraction":         {"model": "claude-haiku-4-5-20251001"},
                # brief_generation, escalation_scoring, per_release_insight missing
            }
        })
        findings = _check_ai_models_config(str(tmp_path))
        assert len(findings) == 3  # three missing tasks
        assert all(f.check == "missing_ai_task" for f in findings)
        assert all(f.severity == "WARN" for f in findings)

    def test_invalid_json_warns(self, tmp_path):
        cfg_dir = tmp_path / "shared" / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "ai_models.json").write_text("{not valid json}")
        findings = _check_ai_models_config(str(tmp_path))
        assert len(findings) == 1
        assert findings[0].check == "invalid_ai_config"
        assert findings[0].severity == "WARN"

    def test_bom_handled(self, tmp_path):
        """UTF-8 BOM should not corrupt JSON parsing."""
        cfg_dir = tmp_path / "shared" / "config"
        cfg_dir.mkdir(parents=True)
        content = json.dumps({
            "tasks": {
                "extraction":         {"model": "haiku"},
                "brief_generation":   {"model": "sonnet"},
                "escalation_scoring": {"model": "opus"},
                "per_release_insight":{"model": "haiku"},
            }
        }).encode("utf-8")
        (cfg_dir / "ai_models.json").write_bytes(b"\xef\xbb\xbf" + content)
        findings = _check_ai_models_config(str(tmp_path))
        assert findings == []


# ===========================================================================
# _check_chat_config
# ===========================================================================

class TestCheckChatConfig:
    def _write_chat_cfg(self, tmp_path: Path, content: dict) -> Path:
        cfg_dir = tmp_path / "platform_server" / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        p = cfg_dir / "chat_config.json"
        p.write_text(json.dumps(content), encoding="utf-8")
        return p

    def test_missing_file_warns(self, tmp_path):
        findings = _check_chat_config(str(tmp_path))
        assert len(findings) == 1
        assert findings[0].check == "missing_chat_config"
        assert findings[0].severity == "WARN"

    def test_invalid_json_warns(self, tmp_path):
        cfg_dir = tmp_path / "platform_server" / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "chat_config.json").write_text("{nope")
        findings = _check_chat_config(str(tmp_path))
        assert len(findings) == 1
        assert findings[0].check == "invalid_chat_config"
        assert findings[0].severity == "WARN"

    def test_invalid_schema_warns(self, tmp_path):
        self._write_chat_cfg(tmp_path, {
            "enabled": "yes",
            "allowed_data_domains": "issues",
            "response_style": "concise",
            "max_context_rows": 25,
            "max_turns": 4,
        })
        findings = _check_chat_config(str(tmp_path))
        assert len(findings) == 1
        assert findings[0].check == "invalid_chat_config"
        assert findings[0].severity == "WARN"

    def test_valid_schema_is_clean(self, tmp_path):
        self._write_chat_cfg(tmp_path, {
            "enabled": True,
            "allowed_data_domains": ["issues", "escalations"],
            "response_style": "concise",
            "max_context_rows": 25,
            "max_turns": 4,
            "system_prompt_template": "You are a PI analyst.",
        })
        findings = _check_chat_config(str(tmp_path))
        assert findings == []


# ===========================================================================
# validate_orchestrator_config — integration
# ===========================================================================

class TestValidateOrchestratorConfig:
    def _make_valid_cfg(self, tmp_path: Path) -> tuple:
        """Create a minimal valid config + matching script file on disk."""
        script_dir = tmp_path / "JIRA" / "scripts"
        script_dir.mkdir(parents=True)
        (script_dir / "jira_pipeline.py").write_text("# ok")

        # Also create ai_models.json so that check passes
        ai_dir = tmp_path / "shared" / "config"
        ai_dir.mkdir(parents=True)
        (ai_dir / "ai_models.json").write_text(json.dumps({
            "tasks": {
                "extraction":         {"model": "haiku"},
                "brief_generation":   {"model": "sonnet"},
                "escalation_scoring": {"model": "opus"},
                "per_release_insight":{"model": "haiku"},
            }
        }))
        chat_dir = tmp_path / "platform_server" / "config"
        chat_dir.mkdir(parents=True)
        (chat_dir / "chat_config.json").write_text(json.dumps({
            "enabled": True,
            "allowed_data_domains": ["issues", "escalations", "decisions", "releases"],
            "response_style": "concise",
            "max_context_rows": 25,
            "max_turns": 4,
        }))

        cfg = {
            "steps": [
                {
                    "id": "jira", "label": "JIRA", "enabled": True,
                    "order": 1, "script": "JIRA/scripts/jira_pipeline.py",
                    "args": [], "depends_on": [], "env_file": "",
                }
            ]
        }
        return cfg, str(tmp_path)

    def test_valid_config_returns_no_findings(self, tmp_path):
        cfg, root = self._make_valid_cfg(tmp_path)
        findings = validate_orchestrator_config(cfg, root)
        assert findings == []

    def test_results_sorted_error_first(self, tmp_path):
        """Findings must come back ERROR → WARN → INFO, regardless of check order."""
        cfg = {
            "steps": [
                {"id": "a", "enabled": True,  "order": 1,
                 "script": "missing.py", "depends_on": [], "env_file": "also_missing.env"},
                {"id": "a", "enabled": False, "order": 2,
                 "script": "", "depends_on": [], "env_file": ""},
            ]
        }
        findings = validate_orchestrator_config(cfg, str(tmp_path))
        sevs = _severities(findings)
        # Must be sorted ERROR < WARN < INFO (no INFO expected here)
        sev_order = {"ERROR": 0, "WARN": 1, "INFO": 2}
        assert sevs == sorted(sevs, key=lambda s: sev_order[s])

    def test_empty_steps_returns_ai_config_warn(self, tmp_path):
        """No steps means only the ai_models check fires."""
        cfg = {"steps": []}
        findings = validate_orchestrator_config(cfg, str(tmp_path))
        # Only ai_models warning expected (file doesn't exist in tmp_path)
        assert any(f.check == "missing_ai_config" for f in findings)

    def test_multiple_error_types_all_present(self, tmp_path):
        cfg = {
            "steps": [
                # Duplicate ID — will produce duplicate_step_id ERROR
                {"id": "dup", "enabled": True, "order": 1,
                 "script": "nonexistent.py", "depends_on": [], "env_file": ""},
                {"id": "dup", "enabled": True, "order": 2,
                 "script": "nonexistent.py", "depends_on": [], "env_file": ""},
                # Broken depends_on — broken_depends_on ERROR
                {"id": "x", "enabled": True, "order": 3,
                 "script": "nonexistent.py", "depends_on": ["unknown_step"], "env_file": ""},
            ]
        }
        findings = validate_orchestrator_config(cfg, str(tmp_path))
        checks = _checks(findings)
        assert "duplicate_step_id"  in checks
        assert "broken_depends_on"  in checks
        assert "missing_script"     in checks


# ===========================================================================
# print_sentinel_report
# ===========================================================================

class TestPrintSentinelReport:
    def test_no_findings_prints_pass_message(self, capsys):
        print_sentinel_report([])
        out = capsys.readouterr().out
        assert "✓" in out or "passed" in out.lower()

    def test_findings_printed(self, capsys):
        findings = [
            Finding("ERROR", "missing_script", "step_a", "Script not found."),
            Finding("WARN",  "missing_env_file", "step_b", "Env file missing."),
        ]
        print_sentinel_report(findings)
        out = capsys.readouterr().out
        assert "ERROR" in out
        assert "WARN"  in out
        assert "missing_script" not in out   # check slug not printed, but message is
        assert "Script not found" in out

    def test_quiet_suppresses_info(self, capsys):
        findings = [
            Finding("INFO",  "disabled_dependency", "step_a", "Depends on disabled step."),
            Finding("WARN",  "missing_env_file",    "step_b", "Env file missing."),
        ]
        print_sentinel_report(findings, quiet=True)
        out = capsys.readouterr().out
        assert "Env file missing"          in out     # WARN still printed
        assert "Depends on disabled step"  not in out # INFO suppressed


# ===========================================================================
# Standalone CLI — main()
# ===========================================================================

class TestSentinelMain:
    def _write_config(self, tmp_path: Path, cfg: dict) -> Path:
        cfg_dir = tmp_path / "orchestrator" / "config"
        cfg_dir.mkdir(parents=True)
        p = cfg_dir / "orchestrator_config.json"
        p.write_text(json.dumps(cfg))
        return p

    def _write_ai_cfg(self, tmp_path: Path) -> None:
        d = tmp_path / "shared" / "config"
        d.mkdir(parents=True)
        (d / "ai_models.json").write_text(json.dumps({
            "tasks": {
                "extraction": {"model": "h"}, "brief_generation": {"model": "s"},
                "escalation_scoring": {"model": "o"}, "per_release_insight": {"model": "h"},
            }
        }))

    def _write_chat_cfg(self, tmp_path: Path) -> None:
        d = tmp_path / "platform_server" / "config"
        d.mkdir(parents=True)
        (d / "chat_config.json").write_text(json.dumps({
            "enabled": True,
            "allowed_data_domains": ["issues", "escalations", "decisions", "releases"],
            "response_style": "concise",
            "max_context_rows": 25,
            "max_turns": 4,
        }))

    def test_root_not_found_returns_1(self, tmp_path, capsys):
        rc = _cs.main(["--root", str(tmp_path / "nonexistent")])
        assert rc == 1

    def test_clean_config_returns_0(self, tmp_path):
        # Write a minimal valid config
        script_dir = tmp_path / "JIRA" / "scripts"
        script_dir.mkdir(parents=True)
        (script_dir / "jira_pipeline.py").write_text("# ok")
        self._write_ai_cfg(tmp_path)
        self._write_chat_cfg(tmp_path)
        self._write_config(tmp_path, {
            "steps": [{
                "id": "jira", "enabled": True, "order": 1,
                "script": "JIRA/scripts/jira_pipeline.py",
                "depends_on": [], "env_file": "",
            }]
        })
        rc = _cs.main(["--root", str(tmp_path)])
        assert rc == 0

    def test_exit_code_flag_returns_1_on_errors(self, tmp_path, capsys):
        self._write_ai_cfg(tmp_path)
        self._write_chat_cfg(tmp_path)
        self._write_config(tmp_path, {
            "steps": [{
                "id": "jira", "enabled": True, "order": 1,
                "script": "JIRA/scripts/nonexistent.py",  # missing script → ERROR
                "depends_on": [], "env_file": "",
            }]
        })
        rc = _cs.main(["--root", str(tmp_path), "--exit-code"])
        assert rc == 1

    def test_without_exit_code_errors_still_return_0(self, tmp_path, capsys):
        """Without --exit-code, ERRORs are printed but exit code is 0."""
        self._write_ai_cfg(tmp_path)
        self._write_chat_cfg(tmp_path)
        self._write_config(tmp_path, {
            "steps": [{
                "id": "jira", "enabled": True, "order": 1,
                "script": "JIRA/scripts/nonexistent.py",  # missing → ERROR
                "depends_on": [], "env_file": "",
            }]
        })
        rc = _cs.main(["--root", str(tmp_path)])
        assert rc == 0

    def test_strict_flag_returns_1_on_warn(self, tmp_path, capsys):
        """--strict causes exit 1 even for WARN-only findings."""
        # Config with no ai_models.json → missing_ai_config WARN
        self._write_config(tmp_path, {"steps": []})
        rc = _cs.main(["--root", str(tmp_path), "--strict"])
        assert rc == 1

    def test_strict_flag_returns_0_when_clean(self, tmp_path, capsys):
        script_dir = tmp_path / "JIRA" / "scripts"
        script_dir.mkdir(parents=True)
        (script_dir / "jira_pipeline.py").write_text("# ok")
        self._write_ai_cfg(tmp_path)
        self._write_chat_cfg(tmp_path)
        self._write_config(tmp_path, {
            "steps": [{
                "id": "jira", "enabled": True, "order": 1,
                "script": "JIRA/scripts/jira_pipeline.py",
                "depends_on": [], "env_file": "",
            }]
        })
        rc = _cs.main(["--root", str(tmp_path), "--strict"])
        assert rc == 0

    def test_custom_config_path(self, tmp_path):
        """--config <path> should load that file instead of the default."""
        script_dir = tmp_path / "scripts"
        script_dir.mkdir(parents=True)
        (script_dir / "run.py").write_text("# ok")
        self._write_ai_cfg(tmp_path)
        self._write_chat_cfg(tmp_path)

        custom_cfg = tmp_path / "custom_config.json"
        custom_cfg.write_text(json.dumps({
            "steps": [{
                "id": "run", "enabled": True, "order": 1,
                "script": "scripts/run.py",
                "depends_on": [], "env_file": "",
            }]
        }))
        rc = _cs.main(["--root", str(tmp_path), "--config", str(custom_cfg)])
        assert rc == 0

    def test_config_not_found_returns_1(self, tmp_path, capsys):
        rc = _cs.main(["--root", str(tmp_path)])
        # No orchestrator/config/orchestrator_config.json → returns 1
        assert rc == 1


# ===========================================================================
# _run_config_sentinel in orchestrator — integration smoke test
# ===========================================================================

class TestOrchRunConfigSentinel:
    """Smoke-test the _run_config_sentinel() wrapper in orchestrator.py."""

    def _load_orch(self):
        here   = Path(__file__).resolve().parent
        target = here.parent / "orchestrator" / "scripts" / "orchestrator.py"
        spec   = importlib.util.spec_from_file_location("orchestrator", str(target))
        mod    = importlib.util.module_from_spec(spec)
        # Ensure config_sentinel is importable when orchestrator module loads
        sentinel_dir = str(target.parent)
        if sentinel_dir not in sys.path:
            sys.path.insert(0, sentinel_dir)
        spec.loader.exec_module(mod)
        return mod

    def test_no_sentinel_always_returns_true(self, tmp_path):
        orch = self._load_orch()
        result = orch._run_config_sentinel({}, str(tmp_path), no_sentinel=True)
        assert result is True

    def test_clean_config_returns_true(self, tmp_path, capsys):
        orch = self._load_orch()
        # Create ai_models.json to suppress the only WARN that would fire
        ai_dir = tmp_path / "shared" / "config"
        ai_dir.mkdir(parents=True)
        (ai_dir / "ai_models.json").write_text(json.dumps({
            "tasks": {
                "extraction":         {"model": "h"},
                "brief_generation":   {"model": "s"},
                "escalation_scoring": {"model": "o"},
                "per_release_insight":{"model": "h"},
            }
        }))
        chat_dir = tmp_path / "platform_server" / "config"
        chat_dir.mkdir(parents=True)
        (chat_dir / "chat_config.json").write_text(json.dumps({
            "enabled": True,
            "allowed_data_domains": ["issues", "escalations", "decisions", "releases"],
            "response_style": "concise",
            "max_context_rows": 25,
            "max_turns": 4,
        }))
        cfg = {"steps": []}
        result = orch._run_config_sentinel(cfg, str(tmp_path))
        assert result is True

    def test_strict_config_halts_on_error(self, tmp_path, capsys):
        orch = self._load_orch()
        # Config with a missing script → ERROR → strict should halt
        cfg = {
            "steps": [{
                "id": "a", "enabled": True, "order": 1,
                "script": "nonexistent.py", "depends_on": [], "env_file": "",
            }]
        }
        result = orch._run_config_sentinel(cfg, str(tmp_path), strict_config=True)
        assert result is False

    def test_non_strict_error_still_proceeds(self, tmp_path, capsys):
        orch = self._load_orch()
        cfg = {
            "steps": [{
                "id": "a", "enabled": True, "order": 1,
                "script": "nonexistent.py", "depends_on": [], "env_file": "",
            }]
        }
        result = orch._run_config_sentinel(cfg, str(tmp_path), strict_config=False)
        assert result is True
