"""test_raid_hygiene_orchestration.py — Orchestration wiring tests for the
RAID Hygiene Console (RAID-1).

Focused, additive coverage for the two new orchestrator steps introduced
alongside JIRA/scripts/raid_hygiene.py and raid_hygiene_pov.py:

    raid_hygiene      — deterministic, enabled by default, runs immediately
                         after the ``jira`` canonical-ingestion step.
    raid_hygiene_pov  — optional AI point-of-view, disabled by default,
                         depends on raid_hygiene.

This file validates the *current* Reporting/orchestrator/config/
orchestrator_config.json directly (no synthetic fixture substitutes for the
real config) against:

  * step existence
  * order and depends_on wiring (raid_hygiene runs right after jira;
    raid_hygiene_pov runs right after raid_hygiene)
  * enabled flags (raid_hygiene on, raid_hygiene_pov off) by default
  * command paths (script files + the referenced JIRA config profile all
    resolve to real files on disk once {{JIRA_ROOT}} is substituted)
  * signal exit codes (exit code 2 from raid_hygiene is classified SIGNAL,
    not FAILED, by orchestrator.run_step -- mirrors ss_hygiene/signal_drift)
  * no weekly cutoff/scheduler fields -- the step always runs on a normal
    daily orchestrator execution
  * config_sentinel raises no findings against the two new steps

No subprocesses are actually launched -- run_step's classification test
mocks subprocess.run so it stays fast and independent of live DB state.
"""

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_TESTS_DIR       = Path(__file__).resolve().parent
_REPORTING_ROOT  = _TESTS_DIR.parent
_CONFIG_PATH     = _REPORTING_ROOT / "orchestrator" / "config" / "orchestrator_config.json"
_JIRA_ROOT       = _REPORTING_ROOT / "JIRA"


def _load_module(name: str, rel_path: str):
    """Load a script module directly from disk, mirroring the pattern used by
    test_orchestrator.py / test_config_sentinel.py to avoid package/import
    collisions with the orchestrator/ __init__.py package.
    """
    target = _REPORTING_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, str(target))
    mod = importlib.util.module_from_spec(spec)
    sentinel_dir = str(target.parent)
    if sentinel_dir not in sys.path:
        sys.path.insert(0, sentinel_dir)
    spec.loader.exec_module(mod)
    return mod


orch = _load_module("_orch_for_raid_hygiene_test", "orchestrator/scripts/orchestrator.py")
_cs  = _load_module("_config_sentinel_for_raid_hygiene_test", "orchestrator/scripts/config_sentinel.py")


@pytest.fixture(scope="module")
def config() -> dict:
    assert _CONFIG_PATH.is_file(), f"orchestrator_config.json not found at {_CONFIG_PATH}"
    return orch.load_config(str(_REPORTING_ROOT))


@pytest.fixture(scope="module")
def steps(config) -> list:
    return config["steps"]


@pytest.fixture(scope="module")
def by_id(steps) -> dict:
    return {s["id"]: s for s in steps}


@pytest.fixture(scope="module")
def jira_step(by_id) -> dict:
    assert "jira" in by_id, "expected pre-existing 'jira' canonical ingestion step in config"
    return by_id["jira"]


@pytest.fixture(scope="module")
def raid_hygiene_step(by_id) -> dict:
    assert "raid_hygiene" in by_id, "raid_hygiene step missing from orchestrator_config.json"
    return by_id["raid_hygiene"]


@pytest.fixture(scope="module")
def raid_hygiene_pov_step(by_id) -> dict:
    assert "raid_hygiene_pov" in by_id, "raid_hygiene_pov step missing from orchestrator_config.json"
    return by_id["raid_hygiene_pov"]


# ── Step existence ────────────────────────────────────────────────────────────

class TestStepExistence:
    def test_raid_hygiene_step_exists(self, raid_hygiene_step):
        assert raid_hygiene_step["id"] == "raid_hygiene"

    def test_raid_hygiene_pov_step_exists(self, raid_hygiene_pov_step):
        assert raid_hygiene_pov_step["id"] == "raid_hygiene_pov"

    def test_no_duplicate_ids_introduced(self, steps):
        ids = [s["id"] for s in steps]
        assert ids.count("raid_hygiene") == 1
        assert ids.count("raid_hygiene_pov") == 1


# ── Order / dependency wiring ─────────────────────────────────────────────────

class TestOrderAndDependencies:
    def test_raid_hygiene_depends_on_jira(self, raid_hygiene_step):
        assert raid_hygiene_step.get("depends_on") == ["jira"]

    def test_raid_hygiene_pov_depends_on_raid_hygiene(self, raid_hygiene_pov_step):
        assert raid_hygiene_pov_step.get("depends_on") == ["raid_hygiene"]

    def test_raid_hygiene_runs_after_jira(self, jira_step, raid_hygiene_step):
        assert raid_hygiene_step["order"] > jira_step["order"]

    def test_raid_hygiene_pov_runs_after_raid_hygiene(self, raid_hygiene_step, raid_hygiene_pov_step):
        assert raid_hygiene_pov_step["order"] > raid_hygiene_step["order"]

    def test_raid_hygiene_is_immediately_after_jira_in_execution_order(self, steps):
        """No other *enabled* step should sort between jira and raid_hygiene --
        i.e. raid_hygiene is the very next step to execute after JIRA canonical
        ingestion populates issue_current/issue_change/issue_history.
        """
        enabled_sorted = sorted(
            (s for s in steps if s.get("enabled", True)),
            key=lambda s: s.get("order", 999),
        )
        ids_in_order = [s["id"] for s in enabled_sorted]
        jira_idx = ids_in_order.index("jira")
        assert ids_in_order[jira_idx + 1] == "raid_hygiene"

    def test_select_steps_reflects_same_ordering(self, steps):
        selected = orch.select_steps(steps, None, None)
        ids_in_order = [s["id"] for s in selected]
        jira_idx = ids_in_order.index("jira")
        assert ids_in_order[jira_idx + 1] == "raid_hygiene"

    def test_no_duplicate_order_conflicts_with_existing_steps(self, steps, raid_hygiene_step, raid_hygiene_pov_step):
        enabled = [s for s in steps if s.get("enabled", True)]
        orders = [s["order"] for s in enabled]
        assert orders.count(raid_hygiene_step["order"]) == 1
        # raid_hygiene_pov is disabled by default so it does not need to be
        # collision-free against *enabled* steps, but it must still be unique
        # among all declared step orders.
        all_orders = [s["order"] for s in steps]
        assert all_orders.count(raid_hygiene_pov_step["order"]) == 1


# ── Enabled flags ──────────────────────────────────────────────────────────────

class TestEnabledFlags:
    def test_raid_hygiene_enabled_by_default(self, raid_hygiene_step):
        assert raid_hygiene_step.get("enabled") is True

    def test_raid_hygiene_pov_disabled_by_default(self, raid_hygiene_pov_step):
        assert raid_hygiene_pov_step.get("enabled") is False


# ── Command paths ──────────────────────────────────────────────────────────────

class TestCommandPaths:
    def test_raid_hygiene_script_resolves_to_real_file(self, raid_hygiene_step):
        script_abs = _REPORTING_ROOT / raid_hygiene_step["script"]
        assert script_abs.is_file(), f"script not found: {script_abs}"
        assert script_abs.name == "raid_hygiene.py"

    def test_raid_hygiene_pov_script_resolves_to_real_file(self, raid_hygiene_pov_step):
        script_abs = _REPORTING_ROOT / raid_hygiene_pov_step["script"]
        assert script_abs.is_file(), f"script not found: {script_abs}"
        assert script_abs.name == "raid_hygiene_pov.py"

    def test_raid_hygiene_args_root_resolves_to_jira_root(self, raid_hygiene_step):
        tvars = orch._make_template_vars(str(_REPORTING_ROOT))
        resolved = orch.resolve_args(raid_hygiene_step["args"], tvars)
        assert "--root" in resolved
        root_arg = resolved[resolved.index("--root") + 1]
        assert Path(root_arg) == _JIRA_ROOT

    def test_raid_hygiene_pov_args_root_resolves_to_jira_root(self, raid_hygiene_pov_step):
        tvars = orch._make_template_vars(str(_REPORTING_ROOT))
        resolved = orch.resolve_args(raid_hygiene_pov_step["args"], tvars)
        assert "--root" in resolved
        root_arg = resolved[resolved.index("--root") + 1]
        assert Path(root_arg) == _JIRA_ROOT

    def test_raid_hygiene_config_arg_resolves_to_real_profile_file(self, raid_hygiene_step):
        tvars = orch._make_template_vars(str(_REPORTING_ROOT))
        resolved = orch.resolve_args(raid_hygiene_step["args"], tvars)
        assert "--config" in resolved
        config_arg = Path(resolved[resolved.index("--config") + 1])
        assert config_arg.is_file(), f"config profile not found: {config_arg}"
        assert config_arg.name == "raid_hygiene_config_sw_bios.json"

    def test_raid_hygiene_pov_config_arg_resolves_to_real_profile_file(self, raid_hygiene_pov_step):
        tvars = orch._make_template_vars(str(_REPORTING_ROOT))
        resolved = orch.resolve_args(raid_hygiene_pov_step["args"], tvars)
        assert "--config" in resolved
        config_arg = Path(resolved[resolved.index("--config") + 1])
        assert config_arg.is_file(), f"config profile not found: {config_arg}"

    def test_raid_hygiene_config_arg_matches_module_default(self, raid_hygiene_step):
        """The explicit --config passed by the orchestrator step must match
        what JIRA/scripts/raid_hygiene.py itself would default to for
        --root {{JIRA_ROOT}} -- keeps the orchestrator wiring and the
        script's own default in lockstep (same convention as the 'jira' step
        explicitly pinning jira_pipeline_config_sw_bios.json).
        """
        raid_hygiene_mod = _load_module(
            "_raid_hygiene_mod_for_test", "JIRA/scripts/raid_hygiene.py"
        )
        expected = Path(raid_hygiene_mod.default_config_path(str(_JIRA_ROOT)))

        tvars = orch._make_template_vars(str(_REPORTING_ROOT))
        resolved = orch.resolve_args(raid_hygiene_step["args"], tvars)
        config_arg = Path(resolved[resolved.index("--config") + 1])
        assert config_arg == expected

    def test_raid_hygiene_env_file_empty_deterministic_step(self, raid_hygiene_step):
        assert raid_hygiene_step.get("env_file", "") == ""

    def test_raid_hygiene_pov_env_file_uses_optional_ai_dot_env_pattern(self, raid_hygiene_pov_step):
        # Matches ss_hygiene_pov / exec_report / insights -- shared Reporting/.env
        # ANTHROPIC_API_KEY, optional (missing file degrades gracefully, it is
        # not required for the deterministic daily raid_hygiene step).
        assert raid_hygiene_pov_step.get("env_file") == ".env"


# ── Signal exit codes ──────────────────────────────────────────────────────────

class TestSignalExitCodes:
    def test_raid_hygiene_signals_on_exit_code_2(self, raid_hygiene_step):
        assert raid_hygiene_step.get("signal_exit_codes") == [2]

    def test_raid_hygiene_pov_has_no_signal_exit_codes(self, raid_hygiene_pov_step):
        # Optional AI POV drafting should never gate/signal the pipeline.
        assert raid_hygiene_pov_step.get("signal_exit_codes", []) == []

    def _run_with_mocked_exit(self, raid_hygiene_step, returncode):
        tvars = orch._make_template_vars(str(_REPORTING_ROOT))
        fake_proc = type("FakeProc", (), {"returncode": returncode})()
        with patch("subprocess.run", return_value=fake_proc):
            return orch.run_step(
                raid_hygiene_step,
                str(_REPORTING_ROOT),
                tvars,
                load_env=False,
                dry_run=False,
            )

    def test_exit_code_2_is_signal_not_failed(self, raid_hygiene_step):
        result = self._run_with_mocked_exit(raid_hygiene_step, 2)
        assert result["exit_code"] == 2
        assert result["status"] == orch._SIGNAL
        assert result["status"] != orch._FAILED

    def test_exit_code_0_is_ok(self, raid_hygiene_step):
        result = self._run_with_mocked_exit(raid_hygiene_step, 0)
        assert result["status"] == orch._OK

    def test_exit_code_1_is_failed_not_signal(self, raid_hygiene_step):
        """Sanity control: only the configured signal_exit_codes (2) are
        treated as a SIGNAL -- any other non-zero exit code (e.g. an
        unhandled exception in raid_hygiene.py, which returns 1) is still a
        real FAILED step.
        """
        result = self._run_with_mocked_exit(raid_hygiene_step, 1)
        assert result["status"] == orch._FAILED


# ── No weekly cutoff / scheduler ───────────────────────────────────────────────

class TestNoWeeklyScheduler:
    _SCHEDULE_LIKE_KEYS = ("schedule", "cadence", "cutoff", "weekly", "cron", "run_days")

    def test_raid_hygiene_has_no_schedule_fields(self, raid_hygiene_step):
        for key in self._SCHEDULE_LIKE_KEYS:
            assert key not in raid_hygiene_step, (
                f"raid_hygiene step must run on every daily orchestrator "
                f"execution -- unexpected scheduling key '{key}' found"
            )

    def test_raid_hygiene_pov_has_no_schedule_fields(self, raid_hygiene_pov_step):
        for key in self._SCHEDULE_LIKE_KEYS:
            assert key not in raid_hygiene_pov_step

    def test_raid_hygiene_args_carry_no_cutoff_or_weekly_flags(self, raid_hygiene_step):
        args_blob = " ".join(str(a) for a in raid_hygiene_step.get("args", []))
        for term in ("--weekly", "--cutoff", "--cadence", "--schedule"):
            assert term not in args_blob


# ── config_sentinel compatibility ──────────────────────────────────────────────

class TestConfigSentinelCompatibility:
    def test_no_sentinel_findings_reference_raid_hygiene_steps(self, config):
        findings = _cs.validate_orchestrator_config(config, str(_REPORTING_ROOT))
        offending = [f for f in findings if f.step_id in ("raid_hygiene", "raid_hygiene_pov")]
        assert offending == [], f"unexpected config_sentinel findings: {offending}"

    def test_full_real_config_is_clean(self, config):
        """The full, current orchestrator_config.json (including the new
        raid_hygiene / raid_hygiene_pov steps) should pass config_sentinel
        cleanly, same as it did before this feature was added.
        """
        findings = _cs.validate_orchestrator_config(config, str(_REPORTING_ROOT))
        errors = [f for f in findings if f.severity == "ERROR"]
        assert errors == [], f"unexpected ERROR findings: {errors}"


# ── Version / changelog note ───────────────────────────────────────────────────

class TestChangelogNote:
    def test_version_bumped(self, config):
        assert "version" in config
        assert config["version"] != "2.8.3"

    def test_changelog_entry_for_current_version_mentions_raid_hygiene(self, config):
        changelog = config.get("_changelog", {})
        version = config["version"]
        assert version in changelog, "no _changelog entry for the current version"
        assert "raid_hygiene" in changelog[version]
