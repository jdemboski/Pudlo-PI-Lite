"""test_release_dashboard.py — Unit tests for release_dashboard/scripts/release_dashboard.py."""

import importlib.util
import json
import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Module loader
# ---------------------------------------------------------------------------

def _load_module():
    here   = Path(__file__).resolve().parent
    target = here.parent / "release_dashboard" / "scripts" / "release_dashboard.py"
    spec   = importlib.util.spec_from_file_location("release_dashboard", str(target))
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_rd = _load_module()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_qual_csv(tmp_path: Path) -> Path:
    p = tmp_path / "cross_source" / "outputs" / "consumer" / "cross_source_qualification_test.csv"
    p.parent.mkdir(parents=True)
    p.write_text(
        "ipp_release,jira_fix_version,match_type,signal,direction,delta_pct,"
        "ipp_total_milestones,ipp_terminal_milestones,ipp_completion_pct,"
        "ipp_in_progress,ipp_at_risk,ipp_not_started,ipp_archive_pending,"
        "ipp_total_subtasks,ipp_terminal_subtasks,ipp_subtask_completion_pct,"
        "jira_total_issues,jira_done_issues,jira_done_pct,"
        "jira_in_progress_issues,jira_backlog_issues,notes\n"
        "October 2026,2026.Oct,auto,significant_gap,ipp_ahead,72.1,"
        "111,80,72.1,7,3,24,0,1248,900,72.1,249,0,0.0,219,30,"
        "\"Delta +72.1% exceeds threshold.\"\n"
        "November 2026,2026.Nov,auto,no_jira_data,,,116,86,74.1,7,0,23,0,"
        "1264,974,77.1,0,0,,0,0,No JIRA data.\n"
        "Q1 Feb 2027,2027.Q1.Feb,auto,aligned,aligned,0.0,52,0,0.0,0,0,52,0,"
        "372,0,0.0,418,0,0.0,108,310,Aligned.\n"
        "August Retro,,label_only,no_match,,,42,37,88.1,2,0,3,0,"
        "42,36,85.7,0,0,,0,0,Label only.\n",
        encoding="utf-8",
    )
    return p


def _write_trend_csv(tmp_path: Path) -> Path:
    p = tmp_path / "cross_source" / "outputs" / "consumer" / "qualification_trend_test.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "ipp_release,signal_latest,2026-08-10,2026-08-17,change_pts\n"
        "October 2026,significant_gap,65.0,72.1,+7.1\n"
        "November 2026,no_jira_data,74.0,74.1,+0.1\n"
        "Q1 Feb 2027,aligned,,0.0,\n",
        encoding="utf-8",
    )
    return p


def _write_drift_csv(tmp_path: Path) -> Path:
    p = tmp_path / "cross_source" / "outputs" / "consumer" / "signal_drift_test.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "run_date,prior_date,ipp_release,prior_signal,current_signal,"
        "prior_ipp_pct,current_ipp_pct,pct_change,drift_type,severity,"
        "prior_at_risk,current_at_risk\n"
        "2026-08-17,2026-08-10,October 2026,aligned,significant_gap,"
        "65.0,72.1,+7.1,signal_worsened,CRITICAL,0,3\n"
        "2026-08-17,2026-08-10,November 2026,aligned,marginal,"
        "74.0,74.1,+0.1,signal_worsened,WARNING,0,0\n",
        encoding="utf-8",
    )
    return p


def _write_at_risk_csv(tmp_path: Path) -> Path:
    p = tmp_path / "Smartsheet" / "outputs" / "consumer" / "ss_ipp_at_risk_overdue_test.csv"
    p.parent.mkdir(parents=True)
    p.write_text(
        "row_id,release,project_milestone,team_responsible,activity_owner,"
        "activity,depth,depth_level,status,start_date,end_date,flags,archive,jira_issue_keys_json\n"
        "100,October 2026,Cutover,Deployment,,Confirm Readiness,4,4: Sub-task,In Progress,,,>4 weeks late,Pending,[]\n"
        "101,October 2026,Cutover,Deployment,,Setup Monitoring,4,4: Sub-task,In Progress,,,>2 weeks late,Pending,[]\n"
        "200,,,,, July 2026 - BIOS Features,1,1: Release,At Risk,,,<3 weeks late,,[]\n"
        "201,,,,,QA,2,2: Milestone,At Risk,,,<2 weeks late,,[]\n",
        encoding="utf-8",
    )
    return p


# ===========================================================================
# find_csv
# ===========================================================================

class TestFindCsv:
    def test_finds_existing_file(self, tmp_path):
        _write_qual_csv(tmp_path)
        result = _rd.find_csv(str(tmp_path), "cross_source/outputs/consumer/cross_source_qualification_*.csv")
        assert result is not None

    def test_returns_none_when_no_match(self, tmp_path):
        result = _rd.find_csv(str(tmp_path), "cross_source/outputs/consumer/*.csv")
        assert result is None


# ===========================================================================
# load_qualification_data
# ===========================================================================

class TestLoadQualificationData:
    def test_returns_rows(self, tmp_path):
        _write_qual_csv(tmp_path)
        rows = _rd.load_qualification_data(str(tmp_path))
        assert len(rows) == 4

    def test_numeric_columns_typed(self, tmp_path):
        _write_qual_csv(tmp_path)
        rows = _rd.load_qualification_data(str(tmp_path))
        oct_row = next(r for r in rows if r["ipp_release"] == "October 2026")
        assert isinstance(oct_row["ipp_completion_pct"], float)
        assert isinstance(oct_row["ipp_total_milestones"], int)
        assert isinstance(oct_row["delta_pct"], float)

    def test_missing_numeric_becomes_none(self, tmp_path):
        _write_qual_csv(tmp_path)
        rows = _rd.load_qualification_data(str(tmp_path))
        nov = next(r for r in rows if r["ipp_release"] == "November 2026")
        assert nov["delta_pct"] is None

    def test_significant_gap_sorted_first(self, tmp_path):
        _write_qual_csv(tmp_path)
        rows = _rd.load_qualification_data(str(tmp_path))
        assert rows[0]["signal"] == "significant_gap"

    def test_returns_empty_when_no_csv(self, tmp_path):
        rows = _rd.load_qualification_data(str(tmp_path))
        assert rows == []

    def test_all_expected_keys_present(self, tmp_path):
        _write_qual_csv(tmp_path)
        rows = _rd.load_qualification_data(str(tmp_path))
        for key in ("ipp_release", "signal", "delta_pct", "ipp_completion_pct",
                    "jira_done_pct", "ipp_at_risk", "notes"):
            assert key in rows[0], f"Missing key: {key}"


# ===========================================================================
# load_at_risk_by_release
# ===========================================================================

class TestLoadAtRiskByRelease:
    def test_returns_dict(self, tmp_path):
        _write_at_risk_csv(tmp_path)
        result = _rd.load_at_risk_by_release(str(tmp_path))
        assert isinstance(result, dict)

    def test_groups_by_release_column(self, tmp_path):
        _write_at_risk_csv(tmp_path)
        result = _rd.load_at_risk_by_release(str(tmp_path))
        assert "October 2026" in result
        assert len(result["October 2026"]) == 2

    def test_depth1_row_excluded_from_milestones(self, tmp_path):
        _write_at_risk_csv(tmp_path)
        result = _rd.load_at_risk_by_release(str(tmp_path))
        # The depth=1 "July 2026 - BIOS Features" row should be the key, not a milestone
        bios_milestones = result.get("July 2026 - BIOS Features", [])
        # Only depth=2 milestones should be in the list
        assert all(m["depth_level"] != "1: Release" for m in bios_milestones)

    def test_milestone_fields_present(self, tmp_path):
        _write_at_risk_csv(tmp_path)
        result = _rd.load_at_risk_by_release(str(tmp_path))
        m = result["October 2026"][0]
        for key in ("activity", "depth_level", "status", "flags"):
            assert key in m

    def test_returns_empty_when_no_csv(self, tmp_path):
        result = _rd.load_at_risk_by_release(str(tmp_path))
        assert result == {}


# ===========================================================================
# compute_kpis
# ===========================================================================

class TestComputeKpis:
    def _rows(self):
        return [
            {"signal": "significant_gap",  "ipp_at_risk": 3},
            {"signal": "significant_gap",  "ipp_at_risk": 1},
            {"signal": "qualified",        "ipp_at_risk": 0},
            {"signal": "aligned",          "ipp_at_risk": 0},
            {"signal": "no_match",         "ipp_at_risk": 0},
            {"signal": "no_jira_data",     "ipp_at_risk": 0},
        ]

    def test_total_releases(self):
        kpis = _rd.compute_kpis(self._rows(), {})
        assert kpis["total_releases"] == 6

    def test_significant_gaps_count(self):
        kpis = _rd.compute_kpis(self._rows(), {})
        assert kpis["significant_gaps"] == 2

    def test_qualified_count(self):
        kpis = _rd.compute_kpis(self._rows(), {})
        assert kpis["qualified"] == 2   # qualified + aligned

    def test_no_match_count(self):
        kpis = _rd.compute_kpis(self._rows(), {})
        assert kpis["no_match"] == 2   # no_match + no_jira_data

    def test_at_risk_milestones_from_at_risk_dict(self):
        at_risk = {
            "Release A": [{"activity": "m1"}, {"activity": "m2"}],
            "Release B": [{"activity": "m3"}],
        }
        kpis = _rd.compute_kpis(self._rows(), at_risk)
        assert kpis["at_risk_milestones"] == 3

    def test_empty_inputs(self):
        kpis = _rd.compute_kpis([], {})
        assert kpis["total_releases"] == 0


# ===========================================================================
# generate_html
# ===========================================================================

class TestGenerateHtml:
    def _html(self, qual_rows=None, at_risk=None, kpis=None):
        qual_rows = qual_rows or [
            {"ipp_release": "Test Release", "signal": "significant_gap",
             "match_type": "auto", "jira_fix_version": "2026.Test",
             "direction": "ipp_ahead", "delta_pct": 50.0,
             "ipp_completion_pct": 70.0, "jira_done_pct": 20.0,
             "ipp_total_milestones": 100, "ipp_terminal_milestones": 70,
             "ipp_in_progress": 5, "ipp_at_risk": 2, "ipp_not_started": 25,
             "ipp_archive_pending": 0, "ipp_subtask_completion_pct": 65.0,
             "jira_total_issues": 200, "jira_done_issues": 40,
             "jira_in_progress_issues": 50, "jira_backlog_issues": 110,
             "notes": "Test note."},
        ]
        at_risk = at_risk or {"Test Release": [{"activity": "Milestone A", "depth_level": "4: Sub-task", "status": "In Progress", "flags": ">2 weeks late", "end_date": ""}]}
        kpis = kpis or {"total_releases": 1, "significant_gaps": 1, "qualified": 0, "no_match": 0, "at_risk_milestones": 1}
        return _rd.generate_html(qual_rows, at_risk, kpis, "2026-08-17 06:00 UTC")

    def test_returns_string(self):
        assert isinstance(self._html(), str)

    def test_contains_doctype(self):
        html = self._html()
        assert "<!DOCTYPE html>" in html

    def test_contains_release_name(self):
        html = self._html()
        assert "Test Release" in html

    def test_qual_data_embedded_as_json(self):
        html = self._html()
        # The QUAL_DATA constant should contain the release name
        assert '"Test Release"' in html

    def test_at_risk_data_embedded(self):
        html = self._html()
        assert '"Milestone A"' in html

    def test_meta_run_ts_embedded(self):
        html = self._html()
        assert "2026-08-17 06:00 UTC" in html

    def test_kpis_embedded(self):
        html = self._html()
        # kpis dict should be in the META JSON
        assert '"total_releases"' in html

    def test_no_external_resources(self):
        html = self._html()
        # Should not reference any external CDN or URL
        import re
        external = re.findall(r'src="https?://[^"]+"|href="https?://[^"]+"', html)
        assert external == [], f"Found external resources: {external}"

    def test_empty_qual_rows(self):
        html = _rd.generate_html([], {}, {"total_releases": 0, "significant_gaps": 0, "qualified": 0, "no_match": 0, "at_risk_milestones": 0}, "2026-08-17")
        assert "<!DOCTYPE html>" in html   # should still produce valid HTML

    def test_special_chars_dont_break_json(self):
        qual = [{"ipp_release": 'Release "Alpha" & <Beta>',
                 "signal": "no_match", "match_type": "no_match",
                 "jira_fix_version": "", "direction": "", "delta_pct": None,
                 "ipp_completion_pct": None, "jira_done_pct": None,
                 "ipp_total_milestones": 0, "ipp_terminal_milestones": 0,
                 "ipp_in_progress": 0, "ipp_at_risk": 0, "ipp_not_started": 0,
                 "ipp_archive_pending": 0, "ipp_subtask_completion_pct": None,
                 "jira_total_issues": 0, "jira_done_issues": 0,
                 "jira_in_progress_issues": 0, "jira_backlog_issues": 0,
                 "notes": ""}]
        html = _rd.generate_html(qual, {}, {"total_releases": 1, "significant_gaps": 0, "qualified": 0, "no_match": 1, "at_risk_milestones": 0}, "2026-08-17")
        # The JSON must be parseable
        import re
        m = re.search(r'const QUAL\s*=\s*(\[.*?\]);', html, re.DOTALL)
        assert m, "QUAL data not found"
        parsed = json.loads(m.group(1))
        assert len(parsed) == 1


# ===========================================================================
# default_output_path
# ===========================================================================

class TestDefaultOutputPath:
    def test_returns_html(self, tmp_path):
        path = _rd.default_output_path(str(tmp_path))
        assert path.endswith(".html")

    def test_contains_release_dashboard(self, tmp_path):
        path = _rd.default_output_path(str(tmp_path))
        assert "release_dashboard" in path


# ===========================================================================
# CLI main()
# ===========================================================================

class TestReleaseDashboardMain:
    def test_missing_root_returns_1(self, tmp_path, capsys):
        rc = _rd.main(["--root", str(tmp_path / "nonexistent")])
        assert rc == 1

    def test_missing_qual_csv_returns_1(self, tmp_path, capsys):
        rc = _rd.main(["--root", str(tmp_path)])
        assert rc == 1

    def test_dry_run_returns_0_with_csv(self, tmp_path):
        _write_qual_csv(tmp_path)
        rc = _rd.main(["--root", str(tmp_path), "--dry-run"])
        assert rc == 0

    def test_dry_run_no_csv_returns_1(self, tmp_path):
        rc = _rd.main(["--root", str(tmp_path), "--dry-run"])
        assert rc == 1

    def test_writes_html_file(self, tmp_path):
        _write_qual_csv(tmp_path)
        output = str(tmp_path / "out.html")
        rc = _rd.main(["--root", str(tmp_path), "--output", output])
        assert rc == 0
        assert os.path.isfile(output)

    def test_output_is_valid_html(self, tmp_path):
        _write_qual_csv(tmp_path)
        output = str(tmp_path / "out.html")
        _rd.main(["--root", str(tmp_path), "--output", output])
        content = Path(output).read_text(encoding="utf-8")
        assert "<!DOCTYPE html>" in content
        assert "Release Health Dashboard" in content

    def test_default_output_path_created(self, tmp_path):
        _write_qual_csv(tmp_path)
        rc = _rd.main(["--root", str(tmp_path)])
        assert rc == 0
        outputs_dir = tmp_path / "release_dashboard" / "outputs"
        html_files = list(outputs_dir.glob("*.html"))
        assert len(html_files) == 1


# ===========================================================================
# load_trend_data
# ===========================================================================

class TestLoadTrendData:
    def test_returns_dict_keyed_by_release(self, tmp_path):
        _write_trend_csv(tmp_path)
        result = _rd.load_trend_data(str(tmp_path))
        assert isinstance(result, dict)
        assert "October 2026" in result

    def test_change_pts_captured(self, tmp_path):
        _write_trend_csv(tmp_path)
        result = _rd.load_trend_data(str(tmp_path))
        assert result["October 2026"]["change_pts"] == "+7.1"

    def test_signal_latest_captured(self, tmp_path):
        _write_trend_csv(tmp_path)
        result = _rd.load_trend_data(str(tmp_path))
        assert result["October 2026"]["signal_latest"] == "significant_gap"

    def test_blank_change_pts_preserved(self, tmp_path):
        _write_trend_csv(tmp_path)
        result = _rd.load_trend_data(str(tmp_path))
        # Q1 Feb 2027 has an empty change_pts (only 1 non-null date)
        assert result["Q1 Feb 2027"]["change_pts"] == ""

    def test_returns_empty_when_no_csv(self, tmp_path):
        result = _rd.load_trend_data(str(tmp_path))
        assert result == {}

    def test_all_releases_loaded(self, tmp_path):
        _write_trend_csv(tmp_path)
        result = _rd.load_trend_data(str(tmp_path))
        assert len(result) == 3


# ===========================================================================
# load_drift_data
# ===========================================================================

class TestLoadDriftData:
    def test_returns_dict_keyed_by_release(self, tmp_path):
        _write_drift_csv(tmp_path)
        result = _rd.load_drift_data(str(tmp_path))
        assert isinstance(result, dict)
        assert "October 2026" in result

    def test_severity_captured(self, tmp_path):
        _write_drift_csv(tmp_path)
        result = _rd.load_drift_data(str(tmp_path))
        assert result["October 2026"]["severity"] == "CRITICAL"
        assert result["November 2026"]["severity"] == "WARNING"

    def test_drift_type_captured(self, tmp_path):
        _write_drift_csv(tmp_path)
        result = _rd.load_drift_data(str(tmp_path))
        assert result["October 2026"]["drift_type"] == "signal_worsened"

    def test_prior_and_current_signal_captured(self, tmp_path):
        _write_drift_csv(tmp_path)
        result = _rd.load_drift_data(str(tmp_path))
        assert result["October 2026"]["prior_signal"] == "aligned"
        assert result["October 2026"]["current_signal"] == "significant_gap"

    def test_release_field_in_record(self, tmp_path):
        _write_drift_csv(tmp_path)
        result = _rd.load_drift_data(str(tmp_path))
        assert result["October 2026"]["release"] == "October 2026"

    def test_returns_empty_when_no_csv(self, tmp_path):
        result = _rd.load_drift_data(str(tmp_path))
        assert result == {}

    def test_two_releases_loaded(self, tmp_path):
        _write_drift_csv(tmp_path)
        result = _rd.load_drift_data(str(tmp_path))
        assert len(result) == 2


# ===========================================================================
# compute_kpis — drift_data parameter
# ===========================================================================

class TestComputeKpisDrift:
    def _rows(self):
        return [{"signal": "aligned", "ipp_at_risk": 0}]

    def test_drift_total_counted(self, tmp_path):
        drift = {"Release A": {"severity": "CRITICAL"}, "Release B": {"severity": "WARNING"}}
        kpis = _rd.compute_kpis(self._rows(), {}, drift_data=drift)
        assert kpis["drift_total"] == 2

    def test_drift_critical_counted(self, tmp_path):
        drift = {"Release A": {"severity": "CRITICAL"}, "Release B": {"severity": "WARNING"}}
        kpis = _rd.compute_kpis(self._rows(), {}, drift_data=drift)
        assert kpis["drift_critical"] == 1
        assert kpis["drift_warning"] == 1

    def test_no_drift_data_gives_zeros(self):
        kpis = _rd.compute_kpis(self._rows(), {})
        assert kpis["drift_critical"] == 0
        assert kpis["drift_warning"] == 0
        assert kpis["drift_total"] == 0


# ===========================================================================
# generate_html — trend / drift sentinels
# ===========================================================================

class TestGenerateHtmlTrendDrift:
    def _base_row(self):
        return {
            "ipp_release": "October 2026", "signal": "significant_gap",
            "match_type": "auto", "jira_fix_version": "2026.Oct",
            "direction": "ipp_ahead", "delta_pct": 72.1,
            "ipp_completion_pct": 72.1, "jira_done_pct": 0.0,
            "ipp_total_milestones": 111, "ipp_terminal_milestones": 80,
            "ipp_in_progress": 7, "ipp_at_risk": 3, "ipp_not_started": 24,
            "ipp_archive_pending": 0, "ipp_subtask_completion_pct": 72.1,
            "jira_total_issues": 249, "jira_done_issues": 0,
            "jira_in_progress_issues": 219, "jira_backlog_issues": 30,
            "notes": "Delta exceeds threshold.",
        }

    def test_trend_data_embedded_as_json(self):
        trend = {"October 2026": {"change_pts": "+7.1", "signal_latest": "significant_gap"}}
        kpis  = {"total_releases": 1, "significant_gaps": 1, "qualified": 0,
                 "no_match": 0, "at_risk_milestones": 0,
                 "drift_critical": 0, "drift_warning": 0, "drift_total": 0}
        html  = _rd.generate_html([self._base_row()], {}, kpis, "2026-08-17",
                                   trend_data=trend)
        assert '"October 2026"' in html
        assert '+7.1' in html
        # Verify TREND sentinel was replaced
        assert "__TREND_DATA__" not in html

    def test_drift_data_embedded_as_json(self):
        drift = {"October 2026": {
            "release": "October 2026", "severity": "CRITICAL",
            "drift_type": "signal_worsened", "prior_signal": "aligned",
            "current_signal": "significant_gap", "pct_change": "+7.1",
        }}
        kpis  = {"total_releases": 1, "significant_gaps": 1, "qualified": 0,
                 "no_match": 0, "at_risk_milestones": 0,
                 "drift_critical": 1, "drift_warning": 0, "drift_total": 1}
        html  = _rd.generate_html([self._base_row()], {}, kpis, "2026-08-17",
                                   drift_data=drift)
        assert "CRITICAL" in html
        assert "__DRIFT_DATA__" not in html

    def test_empty_trend_and_drift_defaults_inject_empty_objects(self):
        kpis = {"total_releases": 1, "significant_gaps": 1, "qualified": 0,
                "no_match": 0, "at_risk_milestones": 0,
                "drift_critical": 0, "drift_warning": 0, "drift_total": 0}
        html = _rd.generate_html([self._base_row()], {}, kpis, "2026-08-17")
        # Both sentinels must be gone
        assert "__TREND_DATA__" not in html
        assert "__DRIFT_DATA__" not in html
        # Both consts should be set to {} (template may use alignment spacing)
        import re as _re
        assert _re.search(r'const TREND\s*=\s*\{\};', html), "TREND sentinel not replaced with {}"
        assert _re.search(r'const DRIFT\s*=\s*\{\};', html), "DRIFT sentinel not replaced with {}"

    def test_html_contains_trend_column_header(self):
        kpis = {"total_releases": 1, "significant_gaps": 1, "qualified": 0,
                "no_match": 0, "at_risk_milestones": 0,
                "drift_critical": 0, "drift_warning": 0, "drift_total": 0}
        html = _rd.generate_html([self._base_row()], {}, kpis, "2026-08-17")
        assert "Δ Trend" in html

    def test_remediation_sentinel_replaced(self):
        """__REMEDIATION_DATA__ sentinel must never appear in the output."""
        kpis = {"total_releases": 1, "significant_gaps": 0, "qualified": 0,
                "no_match": 0, "at_risk_milestones": 0,
                "drift_critical": 0, "drift_warning": 0, "drift_total": 0}
        html = _rd.generate_html([self._base_row()], {}, kpis, "2026-08-17")
        assert "__REMEDIATION_DATA__" not in html

    def test_remediation_data_injected_into_html(self):
        """Non-empty remediation_data is serialised into the REMEDIATION const."""
        kpis = {"total_releases": 1, "significant_gaps": 0, "qualified": 0,
                "no_match": 0, "at_risk_milestones": 0,
                "drift_critical": 0, "drift_warning": 0, "drift_total": 0}
        rem = {
            "auto_remediated": [
                {"ipp_release": "November 2026", "old_fix_version": "2026.Nov",
                 "new_fix_version": "2026.Q4.Nov", "confidence": 0.84}
            ],
            "proposed_not_applied": [],
            "run_date": "2026-08-17",
        }
        html = _rd.generate_html([self._base_row()], {}, kpis, "2026-08-17",
                                  remediation_data=rem)
        assert "November 2026" in html
        assert "2026.Q4.Nov"   in html


# ---------------------------------------------------------------------------
# TestLoadRemediationData
# ---------------------------------------------------------------------------

class TestLoadRemediationData:
    def _write_json(self, tmp_path, data):
        out_dir = tmp_path / "exec_report" / "outputs" / "release_pages"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "sentinel_remediation.json").write_text(
            json.dumps(data), encoding="utf-8"
        )
        return str(tmp_path)

    def test_returns_empty_when_file_missing(self, tmp_path):
        result = _rd.load_remediation_data(str(tmp_path))
        assert result == {}

    def test_loads_auto_remediated(self, tmp_path):
        data = {
            "auto_remediated": [
                {"ipp_release": "November 2026", "old_fix_version": "2026.Nov",
                 "new_fix_version": "2026.Q4.Nov", "confidence": 0.84,
                 "notes": "test"}
            ],
            "proposed_not_applied": [],
            "run_date": "2026-08-17",
            "summary": {"auto_remediated_count": 1},
        }
        root   = self._write_json(tmp_path, data)
        result = _rd.load_remediation_data(root)
        assert len(result["auto_remediated"]) == 1
        assert result["auto_remediated"][0]["ipp_release"] == "November 2026"

    def test_loads_proposed_not_applied(self, tmp_path):
        data = {
            "auto_remediated": [],
            "proposed_not_applied": [
                {"ipp_release": "October 2026", "best_candidate": "2026.Q4.Oct",
                 "confidence": 0.72, "threshold": 0.80, "reason": "below_threshold"}
            ],
            "run_date": "2026-08-17",
            "summary": {"proposed_not_applied_count": 1},
        }
        root   = self._write_json(tmp_path, data)
        result = _rd.load_remediation_data(root)
        assert len(result["proposed_not_applied"]) == 1

    def test_returns_empty_on_malformed_json(self, tmp_path):
        out_dir = tmp_path / "exec_report" / "outputs" / "release_pages"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "sentinel_remediation.json").write_text("NOT JSON", encoding="utf-8")
        result = _rd.load_remediation_data(str(tmp_path))
        assert result == {}
