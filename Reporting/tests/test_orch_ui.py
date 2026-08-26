"""test_orch_ui.py — Unit tests for orch_ui/scripts/orch_ui.py."""

import importlib.util
import json
import os
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Module loader
# ---------------------------------------------------------------------------

def _load_module():
    here   = Path(__file__).resolve().parent
    target = here.parent / "orch_ui" / "scripts" / "orch_ui.py"
    spec   = importlib.util.spec_from_file_location("orch_ui", str(target))
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ui = _load_module()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_log(tmp_path: Path, filename: str, steps: list[dict], dry_run=False) -> Path:
    log_dir = tmp_path / "orchestrator" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    p = log_dir / filename
    data = {
        "run_ts":         "2026-08-17 06:00:00 UTC",
        "dry_run":        dry_run,
        "reporting_root": str(tmp_path),
        "steps":          steps,
    }
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def _steps(statuses: list[str]) -> list[dict]:
    return [{"id": f"s{i}", "label": f"Step {i}", "status": s,
             "exit_code": 0 if s == "OK" else 1,
             "duration_s": 2.0, "command": "python s.py", "message": ""}
            for i, s in enumerate(statuses)]


# ===========================================================================
# find_run_logs
# ===========================================================================

class TestFindRunLogs:
    def test_returns_empty_when_no_logs(self, tmp_path):
        assert _ui.find_run_logs(str(tmp_path)) == []

    def test_reads_run_json(self, tmp_path):
        _make_log(tmp_path, "run_2026-08-17T06-00-00.json", _steps(["OK"]))
        runs = _ui.find_run_logs(str(tmp_path))
        assert len(runs) == 1
        assert runs[0]["run_ts"] == "2026-08-17 06:00:00 UTC"

    def test_reads_dryrun_json(self, tmp_path):
        _make_log(tmp_path, "dryrun_2026-08-16T06-00-00.json", _steps(["DRY-RUN"]), dry_run=True)
        runs = _ui.find_run_logs(str(tmp_path))
        assert len(runs) == 1
        assert runs[0]["dry_run"] is True

    def test_returns_newest_first(self, tmp_path):
        import time
        _make_log(tmp_path, "run_2026-08-15T06-00-00.json", _steps(["OK"]))
        time.sleep(0.05)
        _make_log(tmp_path, "run_2026-08-17T06-00-00.json", _steps(["OK"]))
        runs = _ui.find_run_logs(str(tmp_path))
        assert "2026-08-17" in runs[0]["run_ts"]

    def test_respects_limit(self, tmp_path):
        import time
        for i in range(5):
            _make_log(tmp_path, f"run_2026-08-1{i}T06-00-00.json", _steps(["OK"]))
            time.sleep(0.02)
        runs = _ui.find_run_logs(str(tmp_path), limit=3)
        assert len(runs) == 3

    def test_skips_malformed_json(self, tmp_path):
        log_dir = tmp_path / "orchestrator" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        bad = log_dir / "run_bad.json"
        bad.write_text("{not valid json", encoding="utf-8")
        _make_log(tmp_path, "run_2026-08-17T06-00-00.json", _steps(["OK"]))
        runs = _ui.find_run_logs(str(tmp_path))
        assert len(runs) == 1


# ===========================================================================
# summarise_run
# ===========================================================================

class TestSummariseRun:
    def _run(self, statuses, dry_run=False):
        return {
            "run_ts": "2026-08-17 06:00:00 UTC",
            "dry_run": dry_run,
            "steps": _steps(statuses),
        }

    def test_ok_count(self):
        run = _ui.summarise_run(self._run(["OK", "OK", "FAILED"]))
        assert run["ok_count"] == 2

    def test_failed_count(self):
        run = _ui.summarise_run(self._run(["OK", "FAILED", "FAILED"]))
        assert run["failed_count"] == 2

    def test_skipped_count(self):
        run = _ui.summarise_run(self._run(["OK", "SKIPPED", "SKIPPED"]))
        assert run["skipped_count"] == 2

    def test_step_count(self):
        run = _ui.summarise_run(self._run(["OK", "OK", "OK"]))
        assert run["step_count"] == 3

    def test_total_duration(self):
        run = _ui.summarise_run(self._run(["OK", "OK"]))  # each step 2.0s
        assert run["total_duration_s"] == pytest.approx(4.0)

    def test_overall_status_ok(self):
        run = _ui.summarise_run(self._run(["OK", "OK"]))
        assert run["overall_status"] == "OK"

    def test_overall_status_failed(self):
        run = _ui.summarise_run(self._run(["OK", "FAILED"]))
        assert run["overall_status"] == "FAILED"

    def test_overall_status_dryrun(self):
        run = _ui.summarise_run(self._run(["DRY-RUN", "DRY-RUN"], dry_run=True))
        assert run["overall_status"] == "DRY-RUN"

    def test_empty_steps(self):
        run = _ui.summarise_run({"run_ts": "x", "dry_run": False, "steps": []})
        assert run["ok_count"] == 0
        assert run["step_count"] == 0


# ===========================================================================
# load_config_version
# ===========================================================================

class TestLoadConfigVersion:
    def test_returns_version_string(self, tmp_path):
        cfg_dir = tmp_path / "orchestrator" / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "orchestrator_config.json").write_text(
            json.dumps({"version": "1.7.0", "steps": []}), encoding="utf-8"
        )
        assert _ui.load_config_version(str(tmp_path)) == "1.7.0"

    def test_returns_empty_when_missing(self, tmp_path):
        assert _ui.load_config_version(str(tmp_path)) == ""


# ===========================================================================
# generate_html
# ===========================================================================

class TestGenerateHtml:
    def _runs(self):
        return [{
            "run_ts": "2026-08-17 06:00:00 UTC",
            "dry_run": False,
            "reporting_root": "C:\\Reporting",
            "steps": _steps(["OK", "OK", "FAILED", "SKIPPED"]),
        }]

    def test_returns_string(self):
        html = _ui.generate_html(self._runs(), "C:\\Reporting")
        assert isinstance(html, str)

    def test_contains_doctype(self):
        html = _ui.generate_html(self._runs(), "C:\\Reporting")
        assert "<!DOCTYPE html>" in html

    def test_runs_data_embedded(self):
        html = _ui.generate_html(self._runs(), "C:\\Reporting")
        assert "2026-08-17 06:00:00 UTC" in html

    def test_meta_embedded(self):
        html = _ui.generate_html(self._runs(), "C:\\Reporting", config_version="1.7.0")
        assert "1.7.0" in html

    def test_demo_mode_uses_demo_data(self):
        html = _ui.generate_html([], "C:\\Reporting", use_demo=True)
        # Demo data has step labels
        assert "JIRA Pipeline" in html

    def test_no_real_runs_falls_back_to_demo(self):
        html = _ui.generate_html([], "C:\\Reporting")
        assert '"is_demo": true' in html

    def test_real_runs_not_demo(self):
        html = _ui.generate_html(self._runs(), "C:\\Reporting")
        assert '"is_demo": false' in html

    def test_no_external_resources(self):
        import re
        html = _ui.generate_html(self._runs(), "C:\\Reporting")
        external = re.findall(r'src="https?://[^"]+"|href="https?://[^"]+"', html)
        assert external == []

    def test_json_parseable(self):
        html = _ui.generate_html(self._runs(), "C:\\Reporting")
        import re
        m = re.search(r'const RUNS = (\[.*?\]);', html, re.DOTALL)
        assert m, "RUNS data not found in HTML"
        parsed = json.loads(m.group(1))
        assert len(parsed) == 1
        assert parsed[0]["ok_count"] == 2


# ===========================================================================
# default_output_path
# ===========================================================================

class TestDefaultOutputPath:
    def test_returns_html(self, tmp_path):
        path = _ui.default_output_path(str(tmp_path))
        assert path.endswith(".html")

    def test_under_orch_ui_outputs(self, tmp_path):
        path = _ui.default_output_path(str(tmp_path))
        assert "orch_ui" in path
        assert "outputs" in path

    def test_filename_is_orch_ui(self, tmp_path):
        path = _ui.default_output_path(str(tmp_path))
        assert os.path.basename(path) == "orch_ui.html"


# ===========================================================================
# CLI main()
# ===========================================================================

class TestOrchUiMain:
    def test_missing_root_returns_1(self, tmp_path, capsys):
        rc = _ui.main(["--root", str(tmp_path / "no_such")])
        assert rc == 1

    def test_dry_run_returns_0(self, tmp_path):
        rc = _ui.main(["--root", str(tmp_path), "--dry-run"])
        assert rc == 0

    def test_dry_run_no_file_written(self, tmp_path):
        _ui.main(["--root", str(tmp_path), "--dry-run"])
        assert not (tmp_path / "orch_ui" / "outputs" / "orch_ui.html").exists()

    def test_writes_html(self, tmp_path):
        _make_log(tmp_path, "run_2026-08-17T06-00-00.json", _steps(["OK"]))
        rc = _ui.main(["--root", str(tmp_path)])
        assert rc == 0
        out = tmp_path / "orch_ui" / "outputs" / "orch_ui.html"
        assert out.exists()

    def test_demo_flag_embeds_demo_data(self, tmp_path):
        rc = _ui.main(["--root", str(tmp_path), "--demo",
                        "--output", str(tmp_path / "out.html")])
        assert rc == 0
        content = (tmp_path / "out.html").read_text(encoding="utf-8")
        assert "JIRA Pipeline" in content

    def test_output_is_valid_html(self, tmp_path):
        _ui.main(["--root", str(tmp_path), "--output", str(tmp_path / "out.html")])
        content = (tmp_path / "out.html").read_text(encoding="utf-8")
        assert "<!DOCTYPE html>" in content
        assert "Orchestrator Dashboard" in content
