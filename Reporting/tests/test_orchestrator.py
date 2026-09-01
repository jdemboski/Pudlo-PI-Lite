"""test_orchestrator.py — Unit tests for orchestrator pipeline functions.

Covers template variable resolution, step selection, dependency checking,
manifest writing/reading, and PYTHONPATH construction.  No subprocesses
are launched — all tests run against in-memory or tmp_path state.
"""

import importlib.util
import json
import os

# Load the orchestrator script directly to avoid collision with the
# Reporting/orchestrator/ package created by the __init__.py files.
_SCRIPT = (
    __file__
    and str(
        __import__("pathlib").Path(__file__).resolve().parent.parent
        / "orchestrator"
        / "scripts"
        / "orchestrator.py"
    )
)
_spec = importlib.util.spec_from_file_location("_orchestrator_script", _SCRIPT)
orch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(orch)


# ── _make_template_vars ───────────────────────────────────────────────────────

class TestMakeTemplateVars:
    def test_all_keys_present(self):
        tvars = orch._make_template_vars("/some/Reporting")
        assert "{{REPORTING_ROOT}}" in tvars
        assert "{{JIRA_ROOT}}" in tvars
        assert "{{SS_ROOT}}" in tvars
        assert "{{CS_ROOT}}" in tvars
        assert "{{EXEC_REPORT_ROOT}}" in tvars

    def test_jira_root_is_subdir(self):
        tvars = orch._make_template_vars("/Reporting")
        assert tvars["{{JIRA_ROOT}}"] == os.path.join("/Reporting", "JIRA")

    def test_exec_report_root_is_subdir(self):
        tvars = orch._make_template_vars("/Reporting")
        assert tvars["{{EXEC_REPORT_ROOT}}"] == os.path.join("/Reporting", "exec_report")


# ── resolve_args ─────────────────────────────────────────────────────────────

class TestResolveArgs:
    def test_single_substitution(self):
        tvars = {"{{ROOT}}": "/data"}
        assert orch.resolve_args(["--root", "{{ROOT}}"], tvars) == ["--root", "/data"]

    def test_multiple_tokens_in_one_arg(self):
        tvars = {"{{A}}": "foo", "{{B}}": "bar"}
        assert orch.resolve_args(["{{A}}/{{B}}"], tvars) == ["foo/bar"]

    def test_no_tokens_unchanged(self):
        assert orch.resolve_args(["--dry-run"], {}) == ["--dry-run"]

    def test_empty_args(self):
        assert orch.resolve_args([], {"{{X}}": "y"}) == []

    def test_unknown_token_left_unchanged(self):
        result = orch.resolve_args(["{{UNKNOWN}}"], {"{{X}}": "y"})
        assert result == ["{{UNKNOWN}}"]


# ── select_steps ─────────────────────────────────────────────────────────────

_SAMPLE_STEPS = [
    {"id": "jira",    "enabled": True,  "order": 1},
    {"id": "ss",      "enabled": True,  "order": 2},
    {"id": "qualify", "enabled": True,  "order": 3},
    {"id": "report",  "enabled": False, "order": 4},
]


class TestSelectSteps:
    def test_disabled_steps_excluded(self):
        selected = orch.select_steps(_SAMPLE_STEPS, None, None)
        ids = [s["id"] for s in selected]
        assert "report" not in ids

    def test_steps_sorted_by_order(self):
        shuffled = list(reversed(_SAMPLE_STEPS))
        selected = orch.select_steps(shuffled, None, None)
        orders = [s["order"] for s in selected]
        assert orders == sorted(orders)

    def test_run_whitelist(self):
        selected = orch.select_steps(_SAMPLE_STEPS, ["jira", "qualify"], None)
        ids = [s["id"] for s in selected]
        assert ids == ["jira", "qualify"]

    def test_skip_blacklist(self):
        selected = orch.select_steps(_SAMPLE_STEPS, None, ["ss"])
        ids = [s["id"] for s in selected]
        assert "ss" not in ids
        assert "jira" in ids
        assert "qualify" in ids

    def test_empty_config_returns_empty(self):
        assert orch.select_steps([], None, None) == []

    def test_run_with_unknown_id_returns_empty(self):
        selected = orch.select_steps(_SAMPLE_STEPS, ["nonexistent"], None)
        assert selected == []


# ── check_dependencies ───────────────────────────────────────────────────────

class TestCheckDependencies:
    def _step(self, dep_ids):
        return {"id": "test", "depends_on": dep_ids}

    def test_no_deps_always_runnable(self):
        can_run, reason = orch.check_dependencies(self._step([]), {}, False)
        assert can_run is True
        assert reason == ""

    def test_dep_ok_allows_run(self):
        can_run, _ = orch.check_dependencies(
            self._step(["jira"]), {"jira": "OK"}, False
        )
        assert can_run is True

    def test_dep_failed_blocks(self):
        can_run, reason = orch.check_dependencies(
            self._step(["jira"]), {"jira": "FAILED"}, False
        )
        assert can_run is False
        assert "jira" in reason

    def test_dep_skipped_blocks(self):
        can_run, _ = orch.check_dependencies(
            self._step(["jira"]), {"jira": "SKIPPED"}, False
        )
        assert can_run is False

    def test_dep_not_in_run_does_not_block(self):
        # Dep not in outcomes = not scheduled in this run; assume data on disk
        can_run, _ = orch.check_dependencies(
            self._step(["jira"]), {}, False
        )
        assert can_run is True


# ── write_step_manifest / check_dependency_manifests ─────────────────────────

class TestStepManifests:
    _RUN_TS = "2026-08-17 12:00:00 UTC"

    def _write(self, tmp_path, step_id="ss_pipeline", status="OK", run_ts=None):
        return orch.write_step_manifest(
            step_id=step_id,
            label="Test Step",
            run_ts=run_ts or self._RUN_TS,
            status=status,
            duration_s=5.0,
            reporting_root=str(tmp_path),
        )

    def test_manifest_file_created(self, tmp_path):
        path = self._write(tmp_path)
        assert os.path.isfile(path)

    def test_manifest_content(self, tmp_path):
        path = self._write(tmp_path, step_id="qualify", status="OK")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        assert data["step_id"] == "qualify"
        assert data["status"] == "OK"
        assert data["run_ts"] == self._RUN_TS

    def test_no_warnings_when_deps_in_current_run(self, tmp_path):
        step = {"id": "qualify", "depends_on": ["ss_pipeline"]}
        outcomes = {"ss_pipeline": "OK"}  # ran this session
        warnings = orch.check_dependency_manifests(step, outcomes, str(tmp_path), self._RUN_TS)
        assert warnings == []

    def test_warning_when_manifest_missing(self, tmp_path):
        step = {"id": "qualify", "depends_on": ["ss_pipeline"]}
        warnings = orch.check_dependency_manifests(step, {}, str(tmp_path), self._RUN_TS)
        assert len(warnings) == 1
        assert "ss_pipeline" in warnings[0]
        assert "no manifest" in warnings[0]

    def test_warning_when_last_status_failed(self, tmp_path):
        self._write(tmp_path, step_id="ss_pipeline", status="FAILED")
        step = {"id": "qualify", "depends_on": ["ss_pipeline"]}
        warnings = orch.check_dependency_manifests(step, {}, str(tmp_path), self._RUN_TS)
        assert any("FAILED" in w for w in warnings)

    def test_warning_when_manifest_stale(self, tmp_path):
        # Write manifest with a timestamp 72 hours in the past
        old_ts = "2026-08-14 12:00:00 UTC"  # 3 days before RUN_TS
        self._write(tmp_path, step_id="ss_pipeline", status="OK", run_ts=old_ts)
        step = {"id": "qualify", "depends_on": ["ss_pipeline"]}
        warnings = orch.check_dependency_manifests(step, {}, str(tmp_path), self._RUN_TS)
        assert any("stale" in w for w in warnings)

    def test_no_warning_when_manifest_fresh(self, tmp_path):
        # Write manifest with same run_ts (0h old)
        self._write(tmp_path, step_id="ss_pipeline", status="OK", run_ts=self._RUN_TS)
        step = {"id": "qualify", "depends_on": ["ss_pipeline"]}
        warnings = orch.check_dependency_manifests(step, {}, str(tmp_path), self._RUN_TS)
        # Should only get warnings for non-OK status or staleness — not fresh OK
        stale_warnings = [w for w in warnings if "stale" in w]
        assert stale_warnings == []


# ── _build_pythonpath ────────────────────────────────────────────────────────

class TestBuildPythonpath:
    def test_returns_string(self, tmp_path):
        result = orch._build_pythonpath(str(tmp_path))
        assert isinstance(result, str)

    def test_contains_shared_scripts_when_present(self, tmp_path):
        shared_scripts = tmp_path / "shared" / "scripts"
        shared_scripts.mkdir(parents=True)
        result = orch._build_pythonpath(str(tmp_path))
        assert str(shared_scripts) in result.split(os.pathsep)

    def test_omits_nonexistent_dirs(self, tmp_path):
        # tmp_path has no subdirs — path should be empty or contain no nonexistent dir
        result = orch._build_pythonpath(str(tmp_path))
        parts = [p for p in result.split(os.pathsep) if p]
        for p in parts:
            assert os.path.isdir(p), f"Non-existent dir in PYTHONPATH: {p}"


# ── _assign_wave_levels ───────────────────────────────────────────────────────

class TestAssignWaveLevels:
    """Wave-level assignment drives parallel grouping: same level = run together."""

    def _s(self, sid, deps=None):
        """Convenience: build a minimal step dict."""
        return {"id": sid, "depends_on": deps or []}

    def test_no_deps_all_level_zero(self):
        steps = [self._s("a"), self._s("b"), self._s("c")]
        levels = orch._assign_wave_levels(steps)
        assert levels == {"a": 0, "b": 0, "c": 0}

    def test_linear_chain(self):
        # a → b → c  means a=0, b=1, c=2
        steps = [self._s("a"), self._s("b", ["a"]), self._s("c", ["b"])]
        levels = orch._assign_wave_levels(steps)
        assert levels["a"] == 0
        assert levels["b"] == 1
        assert levels["c"] == 2

    def test_diamond_dependency(self):
        # a and b have no deps → level 0
        # c depends on both a and b → level 1
        steps = [self._s("a"), self._s("b"), self._s("c", ["a", "b"])]
        levels = orch._assign_wave_levels(steps)
        assert levels["a"] == 0
        assert levels["b"] == 0
        assert levels["c"] == 1

    def test_wide_first_wave(self):
        # Three independent steps followed by one aggregator
        steps = [self._s("x"), self._s("y"), self._s("z"), self._s("agg", ["x", "y", "z"])]
        levels = orch._assign_wave_levels(steps)
        assert levels["x"] == levels["y"] == levels["z"] == 0
        assert levels["agg"] == 1

    def test_deps_outside_set_ignored(self):
        # 'b' lists 'external' as a dep, but 'external' is not in steps — ignored
        steps = [self._s("a"), self._s("b", ["external"])]
        levels = orch._assign_wave_levels(steps)
        # 'external' not in id_set, so b should be level 0
        assert levels["b"] == 0

    def test_empty_steps(self):
        assert orch._assign_wave_levels([]) == {}

    def test_single_step(self):
        levels = orch._assign_wave_levels([self._s("solo")])
        assert levels == {"solo": 0}

    def test_realistic_pipeline_grouping(self):
        """Verify the actual pipeline steps land in sensible waves."""
        steps = [
            self._s("jira"),
            self._s("ss_extract"),
            self._s("ss_pipeline", ["ss_extract"]),
            self._s("cs_jira_enrichment", ["jira", "ss_pipeline"]),
            self._s("qualify", ["cs_jira_enrichment"]),
            self._s("exec_report", ["qualify"]),
        ]
        levels = orch._assign_wave_levels(steps)
        # jira and ss_extract both have no deps → same wave
        assert levels["jira"] == levels["ss_extract"] == 0
        # ss_pipeline depends on ss_extract → one level above ss_extract
        assert levels["ss_pipeline"] == 1
        # cs_jira_enrichment depends on both jira(0) and ss_pipeline(1) → level 2
        assert levels["cs_jira_enrichment"] == 2
        # qualify → 3, exec_report → 4
        assert levels["qualify"] == 3
        assert levels["exec_report"] == 4


# ── _preload_wave_env_files ───────────────────────────────────────────────────

class TestPreloadWaveEnvFiles:
    def test_no_env_files_returns_zero(self, tmp_path):
        steps = [{"id": "a", "depends_on": []}, {"id": "b", "depends_on": []}]
        n = orch._preload_wave_env_files(steps, str(tmp_path))
        assert n == 0

    def test_loads_env_file_into_environ(self, tmp_path, monkeypatch):
        env_file = tmp_path / ".env"
        env_file.write_text("TEST_WAVE_VAR=hello_wave\n", encoding="utf-8")
        steps = [{"id": "a", "env_file": ".env", "depends_on": []}]
        monkeypatch.delenv("TEST_WAVE_VAR", raising=False)
        n = orch._preload_wave_env_files(steps, str(tmp_path))
        assert n == 1
        assert os.environ.get("TEST_WAVE_VAR") == "hello_wave"

    def test_same_file_loaded_only_once(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("X=1\n", encoding="utf-8")
        steps = [
            {"id": "a", "env_file": ".env", "depends_on": []},
            {"id": "b", "env_file": ".env", "depends_on": []},
        ]
        n = orch._preload_wave_env_files(steps, str(tmp_path))
        assert n == 1  # file has 1 var and was loaded once

    def test_missing_env_file_does_not_raise(self, tmp_path):
        steps = [{"id": "a", "env_file": "missing.env", "depends_on": []}]
        # Should not raise; file is missing so nothing is loaded
        n = orch._preload_wave_env_files(steps, str(tmp_path))
        assert n == 0

    def test_resolves_canonical_reporting_env_for_worktree(self, tmp_path):
        canonical_root = tmp_path / "repo"
        reporting_root = tmp_path / "repo.worktrees" / "feature" / "Reporting"
        (canonical_root / "Reporting").mkdir(parents=True)
        reporting_root.mkdir(parents=True)
        env_file = canonical_root / "Reporting" / ".env"
        env_file.write_text("TEST_CANONICAL_VAR=hello_canonical\n", encoding="utf-8")

        resolved = orch.resolve_existing_env_file(str(reporting_root), ".env")

        assert resolved == str(env_file.resolve())

    def test_preload_uses_canonical_reporting_env_when_local_missing(self, tmp_path, monkeypatch):
        canonical_root = tmp_path / "repo"
        reporting_root = tmp_path / "repo.worktrees" / "feature" / "Reporting"
        (canonical_root / "Reporting").mkdir(parents=True)
        reporting_root.mkdir(parents=True)
        (canonical_root / "Reporting" / ".env").write_text("TEST_SHARED_ENV=from_canonical\n", encoding="utf-8")
        steps = [{"id": "a", "env_file": ".env", "depends_on": []}]
        monkeypatch.delenv("TEST_SHARED_ENV", raising=False)

        n = orch._preload_wave_env_files(steps, str(reporting_root))

        assert n == 1
        assert os.environ.get("TEST_SHARED_ENV") == "from_canonical"


# ── _prompt_gate ──────────────────────────────────────────────────────────────

class TestPromptGate:
    """Gate checkpoint prompt tests — the interactive path is exercised via
    the injectable _input_fn parameter so no real terminal is needed."""

    _OUTCOMES = {"jira": "OK", "ss_extract": "OK", "ss_pipeline": "OK"}
    _UPCOMING = [{"id": "qualify", "label": "Cross-Source Qualification", "depends_on": []}]

    def _gate(self, no_gate=False, inputs=(), monkeypatch=None):
        """Helper: call _prompt_gate with a canned input sequence."""
        it = iter(inputs)
        def _fake_input(_prompt=""):
            return next(it)
        return orch._prompt_gate(
            gate_step_id="ss_pipeline",
            gate_step_label="Smartsheet Pipeline",
            outcomes=dict(self._OUTCOMES),
            upcoming_steps=list(self._UPCOMING),
            no_gate=no_gate,
            _input_fn=_fake_input,
        )

    def test_no_gate_flag_auto_proceeds(self, capsys):
        result = self._gate(no_gate=True)
        assert result == "proceed"
        out = capsys.readouterr().out
        assert "--no-gate" in out

    def test_non_tty_auto_proceeds(self, capsys, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        result = self._gate(no_gate=False)
        assert result == "proceed"
        out = capsys.readouterr().out
        assert "auto-proceeding" in out

    def test_enter_key_proceeds(self, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        result = self._gate(inputs=[""])
        assert result == "proceed"

    def test_proceed_word_proceeds(self, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        result = self._gate(inputs=["proceed"])
        assert result == "proceed"

    def test_yes_proceeds(self, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        result = self._gate(inputs=["yes"])
        assert result == "proceed"

    def test_abort_aborts(self, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        result = self._gate(inputs=["abort"])
        assert result == "abort"

    def test_a_aborts(self, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        result = self._gate(inputs=["a"])
        assert result == "abort"

    def test_invalid_then_abort(self, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        result = self._gate(inputs=["nonsense", "abort"])
        assert result == "abort"

    def test_invalid_then_proceed(self, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        result = self._gate(inputs=["??", ""])
        assert result == "proceed"

    def test_eof_aborts(self, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        def _raise(_=""):
            raise EOFError
        result = orch._prompt_gate(
            "ss_pipeline", "SS Pipeline", {}, [], no_gate=False, _input_fn=_raise
        )
        assert result == "abort"


# ── _check_wave_gate ──────────────────────────────────────────────────────────

class TestCheckWaveGate:
    """_check_wave_gate wires the gate flag on a step to _prompt_gate calls."""

    def _step(self, sid, gate_after=False):
        return {"id": sid, "label": sid.upper(), "depends_on": [], "gate_after": gate_after}

    def test_no_gate_flag_on_steps_no_prompt(self, capsys):
        wave = [self._step("jira"), self._step("ss")]
        outcomes = {"jira": "OK", "ss": "OK"}
        result = orch._check_wave_gate(wave, outcomes, wave, dry_run=False, no_gate=True)
        assert result == "proceed"

    def test_step_without_gate_after_skipped(self):
        wave = [self._step("jira", gate_after=False)]
        outcomes = {"jira": "OK"}
        result = orch._check_wave_gate(wave, outcomes, wave, dry_run=False, no_gate=True)
        assert result == "proceed"

    def test_skipped_step_does_not_fire_gate(self):
        # ss_pipeline ran but was SKIPPED — gate should not fire
        wave = [self._step("ss_pipeline", gate_after=True)]
        outcomes = {"ss_pipeline": "SKIPPED"}
        result = orch._check_wave_gate(wave, outcomes, wave, dry_run=False, no_gate=True)
        assert result == "proceed"

    def test_dry_run_prints_plan_note(self, capsys):
        wave = [self._step("ss_pipeline", gate_after=True)]
        outcomes = {"ss_pipeline": "OK"}
        result = orch._check_wave_gate(wave, outcomes, wave, dry_run=True, no_gate=False)
        assert result == "proceed"
        out = capsys.readouterr().out
        assert "DRY RUN" in out
        assert "GATE" in out

    def test_no_gate_flag_skips_gate_even_if_step_ran(self, capsys):
        wave = [self._step("ss_pipeline", gate_after=True)]
        outcomes = {"ss_pipeline": "OK"}
        result = orch._check_wave_gate(wave, outcomes, wave, dry_run=False, no_gate=True)
        assert result == "proceed"
        out = capsys.readouterr().out
        assert "--no-gate" in out


# ── run_failure_diagnostic ────────────────────────────────────────────────────

class TestRunFailureDiagnostic:
    """Failure diagnostic agent — tested with an injectable _call_diag_fn."""

    _STEP = {
        "id":      "ss_extract",
        "label":   "Smartsheet API Extract",
        "script":  "Smartsheet/scripts/ss_api_extract.py",
        "env_file": "Smartsheet/engagements/sw_bios/.env",
        "_notes":  "Requires SMARTSHEET_API_TOKEN.",
        "depends_on": [],
    }

    def _failed_result(self, step_id="ss_extract", exit_code=1, message="Exit code 1."):
        return {
            "id":         step_id,
            "label":      "Smartsheet API Extract",
            "status":     "FAILED",
            "exit_code":  exit_code,
            "duration_s": 3.2,
            "command":    f"python Smartsheet/scripts/{step_id}.py --root .",
            "message":    message,
        }

    def test_creates_report_file(self, tmp_path):
        result = self._failed_result()
        path = orch.run_failure_diagnostic(
            result, self._STEP, str(tmp_path),
            _call_diag_fn=lambda p: "## Likely Root Causes\n- Token missing",
        )
        assert path is not None
        assert os.path.isfile(path)

    def test_report_file_in_correct_directory(self, tmp_path):
        result = self._failed_result()
        path = orch.run_failure_diagnostic(
            result, self._STEP, str(tmp_path),
            _call_diag_fn=lambda p: "diagnosis text",
        )
        expected_dir = os.path.join(str(tmp_path), "orchestrator", "failure_reports")
        assert path.startswith(expected_dir)

    def test_report_filename_contains_step_id_and_failure(self, tmp_path):
        result = self._failed_result(step_id="ss_extract")
        path = orch.run_failure_diagnostic(
            result, self._STEP, str(tmp_path),
            _call_diag_fn=lambda p: "x",
        )
        basename = os.path.basename(path)
        assert "ss_extract" in basename
        assert "failure" in basename
        assert basename.endswith(".md")

    def test_report_contains_step_metadata(self, tmp_path):
        result = self._failed_result(exit_code=2)
        path = orch.run_failure_diagnostic(
            result, self._STEP, str(tmp_path),
            _call_diag_fn=lambda p: "AI analysis here",
        )
        content = open(path, encoding="utf-8").read()
        assert "ss_extract" in content
        assert "Smartsheet API Extract" in content
        assert "2" in content         # exit code
        assert "AI analysis here" in content

    def test_returns_none_for_non_failed_step(self, tmp_path):
        result = {
            "id": "jira", "label": "JIRA", "status": "OK",
            "exit_code": 0, "duration_s": 1.0, "command": "", "message": "",
        }
        path = orch.run_failure_diagnostic(
            result, {"id": "jira"}, str(tmp_path),
            _call_diag_fn=lambda p: "should not be called",
        )
        assert path is None

    def test_graceful_when_diag_fn_raises(self, tmp_path):
        result = self._failed_result()
        def _bad_diag(p):
            raise RuntimeError("network error")
        # Diagnostic exceptions must never propagate — the report is still written
        # with an error message embedded, so the operator always gets a file.
        path = orch.run_failure_diagnostic(
            result, self._STEP, str(tmp_path), _call_diag_fn=_bad_diag,
        )
        assert path is not None, "Report should be created even when diag fn raises"
        content = open(path, encoding="utf-8").read()
        assert "network error" in content or "error" in content.lower()

    def test_prompt_contains_step_config_details(self, tmp_path):
        """Verify the prompt passed to the diag function includes key step context."""
        captured_prompt = []
        def _capture(p):
            captured_prompt.append(p)
            return "diagnosis"
        result = self._failed_result(exit_code=1)
        orch.run_failure_diagnostic(result, self._STEP, str(tmp_path), _call_diag_fn=_capture)
        assert captured_prompt, "diag function was never called"
        prompt = captured_prompt[0]
        assert "ss_extract" in prompt
        assert "SMARTSHEET_API_TOKEN" in prompt      # from _notes
        assert "exit_code" in prompt.lower() or "1" in prompt
        assert "ss_api_extract.py" in prompt


# ── _call_claude_diag ─────────────────────────────────────────────────────────

class TestCallClaudeDiag:
    """_call_claude_diag degrades gracefully on all error conditions."""

    def test_file_not_found_returns_string(self, monkeypatch):
        monkeypatch.setattr(
            "subprocess.run",
            lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("claude not found")),
        )
        result = orch._call_claude_diag("test prompt", timeout=5)
        assert isinstance(result, str)
        assert "not found" in result.lower() or "cli" in result.lower()

    def test_timeout_returns_string(self, monkeypatch):
        import subprocess as _subprocess
        monkeypatch.setattr(
            "subprocess.run",
            lambda *a, **kw: (_ for _ in ()).throw(_subprocess.TimeoutExpired("claude", 5)),
        )
        result = orch._call_claude_diag("test prompt", timeout=5)
        assert isinstance(result, str)
        assert "timed out" in result.lower() or "timeout" in result.lower()
