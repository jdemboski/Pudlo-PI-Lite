"""test_scheduler_setup.py — Unit tests for scheduled_task/scheduler_setup.py.

Tests all pure-Python helpers without requiring admin privileges or a real
Windows Task Scheduler instance.  The registration call (Register-ScheduledTask)
is not tested here — only the logic that feeds it.

Covers:
  - find_python_exe()
  - validate_reporting_root()
  - load_scheduler_config()
  - parse_schedule_time()
  - build_start_boundary()
  - build_task_xml()
  - write_task_xml()
  - get_log_dir() / get_log_path()
  - rotate_logs()
  - print_setup_summary() (smoke)
  - CLI main()
"""

import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Module loader
# ---------------------------------------------------------------------------

def _load_module():
    here   = Path(__file__).resolve().parent
    target = here.parent / "scheduled_task" / "scheduler_setup.py"
    spec   = importlib.util.spec_from_file_location("scheduler_setup", str(target))
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ss = _load_module()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_valid_root(tmp_path: Path) -> Path:
    """Create a minimal valid Reporting/ directory structure."""
    orch_scripts = tmp_path / "orchestrator" / "scripts"
    orch_scripts.mkdir(parents=True)
    (orch_scripts / "orchestrator.py").write_text("# orchestrator")

    orch_cfg = tmp_path / "orchestrator" / "config"
    orch_cfg.mkdir(parents=True)
    (orch_cfg / "orchestrator_config.json").write_text('{"steps": []}')

    return tmp_path


def _write_config(task_dir: Path, overrides: dict = None) -> Path:
    task_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "task_name":                   "Test Pipeline",
        "task_description":            "Test description.",
        "schedule_time":               "07:30",
        "python_exe":                  "",
        "orchestrator_flags":          ["--no-gate"],
        "log_retention_days":          14,
        "run_only_if_network_available": True,
        "wake_to_run":                 False,
        "stop_if_on_battery":          False,
    }
    if overrides:
        cfg.update(overrides)
    p = task_dir / "config.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return p


# ===========================================================================
# find_python_exe
# ===========================================================================

class TestFindPythonExe:
    def test_returns_sys_executable_as_fallback(self):
        result = _ss.find_python_exe("")
        assert result  # non-empty
        assert os.path.isfile(result)

    def test_preferred_path_used_when_exists(self, tmp_path):
        fake_python = tmp_path / "python.exe"
        fake_python.write_text("# fake")
        result = _ss.find_python_exe(str(fake_python))
        assert result == str(fake_python)

    def test_preferred_path_ignored_when_missing(self):
        result = _ss.find_python_exe("/nonexistent/python.exe")
        # Falls back to sys.executable or PATH
        assert result  # some Python must be found

    def test_returns_string(self):
        assert isinstance(_ss.find_python_exe(""), str)


# ===========================================================================
# validate_reporting_root
# ===========================================================================

class TestValidateReportingRoot:
    def test_valid_root_returns_no_errors(self, tmp_path):
        root = _make_valid_root(tmp_path)
        errors = _ss.validate_reporting_root(str(root))
        assert errors == []

    def test_missing_directory_returns_error(self, tmp_path):
        errors = _ss.validate_reporting_root(str(tmp_path / "nonexistent"))
        assert len(errors) == 1
        assert "not found" in errors[0].lower()

    def test_missing_orchestrator_script_returns_error(self, tmp_path):
        tmp_path.mkdir(parents=True, exist_ok=True)
        # Only create the config, not the script
        cfg_dir = tmp_path / "orchestrator" / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "orchestrator_config.json").write_text("{}")
        errors = _ss.validate_reporting_root(str(tmp_path))
        assert any("orchestrator.py" in e for e in errors)

    def test_missing_config_returns_error(self, tmp_path):
        root = tmp_path
        scripts = root / "orchestrator" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "orchestrator.py").write_text("# ok")
        # Config dir missing
        errors = _ss.validate_reporting_root(str(root))
        assert any("orchestrator_config.json" in e for e in errors)

    def test_both_missing_returns_two_errors(self, tmp_path):
        tmp_path.mkdir(parents=True, exist_ok=True)
        errors = _ss.validate_reporting_root(str(tmp_path))
        assert len(errors) == 2


# ===========================================================================
# load_scheduler_config
# ===========================================================================

class TestLoadSchedulerConfig:
    def test_loads_existing_config(self, tmp_path):
        task_dir = tmp_path / "scheduled_task"
        _write_config(task_dir, {"schedule_time": "08:00"})
        cfg = _ss.load_scheduler_config(str(task_dir))
        assert cfg["schedule_time"] == "08:00"

    def test_returns_defaults_when_no_config_file(self, tmp_path):
        cfg = _ss.load_scheduler_config(str(tmp_path / "no_such_dir"))
        assert "task_name" in cfg
        assert "schedule_time" in cfg
        assert "log_retention_days" in cfg

    def test_user_values_override_defaults(self, tmp_path):
        task_dir = tmp_path / "scheduled_task"
        _write_config(task_dir, {"log_retention_days": 7})
        cfg = _ss.load_scheduler_config(str(task_dir))
        assert cfg["log_retention_days"] == 7

    def test_comment_keys_excluded(self, tmp_path):
        task_dir = tmp_path / "scheduled_task"
        task_dir.mkdir(parents=True)
        (task_dir / "config.json").write_text(json.dumps({
            "_comment": "this is a comment",
            "task_name": "Real Name",
        }))
        cfg = _ss.load_scheduler_config(str(task_dir))
        assert "_comment" not in cfg
        assert cfg["task_name"] == "Real Name"

    def test_all_expected_keys_present(self, tmp_path):
        cfg = _ss.load_scheduler_config(str(tmp_path / "missing"))
        for key in ("task_name", "task_description", "schedule_time",
                    "orchestrator_flags", "log_retention_days",
                    "run_only_if_network_available", "wake_to_run"):
            assert key in cfg, f"Missing key: {key}"


# ===========================================================================
# parse_schedule_time
# ===========================================================================

class TestParseScheduleTime:
    @pytest.mark.parametrize("time_str, expected", [
        ("06:00", (6, 0)),
        ("23:59", (23, 59)),
        ("00:00", (0, 0)),
        ("07:30", (7, 30)),
    ])
    def test_valid_times(self, time_str, expected):
        assert _ss.parse_schedule_time(time_str) == expected

    def test_invalid_format_raises(self):
        with pytest.raises(ValueError):
            _ss.parse_schedule_time("0600")

    def test_hour_out_of_range_raises(self):
        with pytest.raises(ValueError):
            _ss.parse_schedule_time("25:00")

    def test_minute_out_of_range_raises(self):
        with pytest.raises(ValueError):
            _ss.parse_schedule_time("06:60")

    def test_whitespace_stripped(self):
        assert _ss.parse_schedule_time("  06:00  ") == (6, 0)


# ===========================================================================
# build_start_boundary
# ===========================================================================

class TestBuildStartBoundary:
    def test_returns_tomorrow_at_schedule_time(self):
        ref = datetime(2026, 8, 17, 12, 0, 0, tzinfo=timezone.utc)
        result = _ss.build_start_boundary("06:00", reference_date=ref)
        assert result == "2026-08-18T06:00:00"

    def test_midnight_schedule(self):
        ref = datetime(2026, 12, 31, 0, 0, 0, tzinfo=timezone.utc)
        result = _ss.build_start_boundary("00:00", reference_date=ref)
        assert result == "2027-01-01T00:00:00"

    def test_boundary_format(self):
        ref = datetime(2026, 1, 1, tzinfo=timezone.utc)
        result = _ss.build_start_boundary("07:30", reference_date=ref)
        assert result == "2026-01-02T07:30:00"

    def test_no_reference_date_uses_now(self):
        result = _ss.build_start_boundary("06:00")
        # Should look like YYYY-MM-DDT06:00:00
        assert "T06:00:00" in result
        assert len(result) == len("2026-08-18T06:00:00")


# ===========================================================================
# build_task_xml
# ===========================================================================

class TestBuildTaskXml:
    def _xml(self, **kwargs) -> str:
        defaults = dict(
            task_name        = "Test Task",
            task_description = "Test description.",
            schedule_time    = "06:00",
            run_script_path  = r"C:\Reporting\scheduled_task\run_scheduled.ps1",
            working_dir      = r"C:\Reporting",
            reference_date   = datetime(2026, 8, 17, tzinfo=timezone.utc),
        )
        defaults.update(kwargs)
        return _ss.build_task_xml(**defaults)

    def test_returns_xml_string(self):
        xml = self._xml()
        assert isinstance(xml, str)
        assert xml.strip().startswith("<?xml")

    def test_contains_task_name_in_description(self):
        xml = _ss.build_task_xml(
            task_name="My Pipeline",
            task_description="My description.",
            schedule_time="06:00",
            run_script_path=r"C:\run.ps1",
            working_dir=r"C:\Root",
            reference_date=datetime(2026, 8, 17, tzinfo=timezone.utc),
        )
        assert "My description." in xml

    def test_contains_correct_start_boundary(self):
        xml = self._xml(
            schedule_time="06:00",
            reference_date=datetime(2026, 8, 17, tzinfo=timezone.utc),
        )
        assert "2026-08-18T06:00:00" in xml

    def test_contains_run_script_path(self):
        xml = self._xml(run_script_path=r"C:\Reporting\scheduled_task\run_scheduled.ps1")
        assert "run_scheduled.ps1" in xml

    def test_daily_interval_set(self):
        xml = self._xml()
        assert "<DaysInterval>1</DaysInterval>" in xml

    def test_wake_to_run_false_by_default(self):
        xml = self._xml(wake_to_run=False)
        assert "<WakeToRun>false</WakeToRun>" in xml

    def test_wake_to_run_true_when_set(self):
        xml = self._xml(wake_to_run=True)
        assert "<WakeToRun>true</WakeToRun>" in xml

    def test_network_required_true_by_default(self):
        xml = self._xml(run_only_if_network=True)
        assert "<RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>" in xml

    def test_execution_limit_included(self):
        xml = self._xml(execution_limit="PT3H")
        assert "<ExecutionTimeLimit>PT3H</ExecutionTimeLimit>" in xml

    def test_xml_has_utf16_declaration(self):
        xml = self._xml()
        assert 'encoding="UTF-16"' in xml

    def test_multiple_instances_policy_ignore_new(self):
        xml = self._xml()
        assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in xml

    def test_description_special_chars_escaped(self):
        xml = _ss.build_task_xml(
            task_name="Task",
            task_description="A <test> & 'description'.",
            schedule_time="06:00",
            run_script_path=r"C:\run.ps1",
            working_dir=r"C:\Root",
            reference_date=datetime(2026, 8, 17, tzinfo=timezone.utc),
        )
        assert "&lt;test&gt;" in xml
        assert "&amp;" in xml


# ===========================================================================
# write_task_xml
# ===========================================================================

class TestWriteTaskXml:
    def test_writes_file(self, tmp_path):
        xml_path = str(tmp_path / "out" / "task.xml")
        _ss.write_task_xml(xml_path, "<Task>test</Task>")
        assert os.path.isfile(xml_path)

    def test_creates_parent_directory(self, tmp_path):
        xml_path = str(tmp_path / "subdir" / "task.xml")
        _ss.write_task_xml(xml_path, "<Task/>")
        assert os.path.isdir(str(tmp_path / "subdir"))

    def test_file_readable_as_utf16(self, tmp_path):
        xml_path = str(tmp_path / "task.xml")
        content = "<?xml version='1.0' encoding='UTF-16'?><Task/>"
        _ss.write_task_xml(xml_path, content)
        with open(xml_path, encoding="utf-16") as fh:
            read_back = fh.read()
        assert "<Task/>" in read_back


# ===========================================================================
# get_log_dir / get_log_path
# ===========================================================================

class TestLogHelpers:
    def test_get_log_dir_under_reporting_root(self, tmp_path):
        result = _ss.get_log_dir(str(tmp_path))
        assert result.startswith(str(tmp_path))
        assert "scheduled" in result

    def test_get_log_path_contains_stamp(self, tmp_path):
        log_dir = str(tmp_path / "logs")
        path = _ss.get_log_path(log_dir, stamp="20260817_060000")
        assert "scheduled_20260817_060000.log" in path

    def test_get_log_path_auto_stamp(self, tmp_path):
        log_dir = str(tmp_path / "logs")
        path = _ss.get_log_path(log_dir)
        assert path.endswith(".log")
        assert "scheduled_" in path


# ===========================================================================
# rotate_logs
# ===========================================================================

class TestRotateLogs:
    def test_empty_dir_returns_zero(self, tmp_path):
        log_dir = str(tmp_path / "logs")
        os.makedirs(log_dir)
        result = _ss.rotate_logs(log_dir, 30)
        assert result == 0

    def test_missing_dir_returns_zero(self, tmp_path):
        result = _ss.rotate_logs(str(tmp_path / "nonexistent"), 30)
        assert result == 0

    def test_old_log_deleted(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        old_log = log_dir / "scheduled_20200101_000000.log"
        old_log.write_text("old log")
        # Backdate mtime so it's "old"
        old_time = (datetime.now().timestamp()) - (60 * 86400)  # 60 days ago
        os.utime(str(old_log), (old_time, old_time))

        result = _ss.rotate_logs(str(log_dir), retention_days=30)
        assert result == 1
        assert not old_log.exists()

    def test_recent_log_not_deleted(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        recent_log = log_dir / "scheduled_20260817_000000.log"
        recent_log.write_text("recent log")
        # Leave mtime as now

        result = _ss.rotate_logs(str(log_dir), retention_days=30)
        assert result == 0
        assert recent_log.exists()

    def test_non_matching_files_not_deleted(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        other = log_dir / "run_20200101.log"  # doesn't start with "scheduled_"
        other.write_text("other log")
        old_time = datetime.now().timestamp() - (60 * 86400)
        os.utime(str(other), (old_time, old_time))

        result = _ss.rotate_logs(str(log_dir), retention_days=30)
        assert result == 0
        assert other.exists()

    def test_multiple_old_logs_all_deleted(self, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        old_time = datetime.now().timestamp() - (60 * 86400)
        for i in range(3):
            p = log_dir / f"scheduled_2020010{i}_000000.log"
            p.write_text(f"old {i}")
            os.utime(str(p), (old_time, old_time))

        result = _ss.rotate_logs(str(log_dir), retention_days=30)
        assert result == 3


# ===========================================================================
# print_setup_summary — smoke test
# ===========================================================================

class TestPrintSetupSummary:
    def _cfg(self) -> dict:
        return {
            "task_name":         "Test Task",
            "schedule_time":     "06:00",
            "orchestrator_flags":["--no-gate"],
            "log_retention_days":30,
        }

    def test_no_errors_prints_pass(self, tmp_path, capsys):
        _ss.print_setup_summary(str(tmp_path), self._cfg(), "/usr/bin/python3", "/tmp/task.xml", [])
        out = capsys.readouterr().out
        assert "passed" in out.lower() or "✓" in out

    def test_errors_printed(self, tmp_path, capsys):
        _ss.print_setup_summary(str(tmp_path), self._cfg(), "", "/tmp/task.xml",
                                ["Script not found", "Config missing"])
        out = capsys.readouterr().out
        assert "Script not found" in out
        assert "Config missing" in out


# ===========================================================================
# CLI main()
# ===========================================================================

class TestSchedulerSetupMain:
    def test_root_not_found_returns_1(self, tmp_path, capsys):
        rc = _ss.main(["--root", str(tmp_path / "nonexistent")])
        assert rc == 1

    def test_validate_only_valid_root_returns_0(self, tmp_path):
        _make_valid_root(tmp_path)
        task_dir = tmp_path / "scheduled_task"
        _write_config(task_dir)
        rc = _ss.main(["--root", str(tmp_path), "--validate-only"])
        assert rc == 0

    def test_validate_only_invalid_root_returns_1(self, tmp_path, capsys):
        # Root exists but has no orchestrator structure
        rc = _ss.main(["--root", str(tmp_path), "--validate-only"])
        assert rc == 1

    def test_json_flag_outputs_valid_json(self, tmp_path, capsys):
        _make_valid_root(tmp_path)
        _write_config(tmp_path / "scheduled_task")
        _ss.main(["--root", str(tmp_path), "--json"])
        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert "reporting_root" in parsed
        assert "python_exe" in parsed
        assert "config" in parsed
        assert "errors" in parsed

    def test_write_xml_creates_file(self, tmp_path):
        _make_valid_root(tmp_path)
        _write_config(tmp_path / "scheduled_task")
        xml_path = str(tmp_path / "output.xml")
        rc = _ss.main(["--root", str(tmp_path), "--write-xml", xml_path])
        assert rc == 0
        assert os.path.isfile(xml_path)
        with open(xml_path, encoding="utf-16") as fh:
            content = fh.read()
        assert "<Task" in content
