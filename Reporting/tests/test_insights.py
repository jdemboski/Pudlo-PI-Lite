"""tests/test_insights.py — tests for insights/scripts/insights.py

Coverage targets
----------------
TestLoadQuestions         — load_questions (4 tests)
TestFmt                   — _fmt helper (4 tests)
TestTrunc                 — _trunc helper (3 tests)
TestCompactQualification  — _compact_qualification (3 tests)
TestCompactReadiness      — _compact_readiness (3 tests)
TestCompactAtRiskSummary  — _compact_at_risk_summary (4 tests)
TestCompactJiraHygiene    — _compact_jira_hygiene (3 tests)
TestLoadDataForSources    — load_data_for_sources (4 tests)
TestBuildPrompt           — build_prompt (2 tests)
TestParseBullets          — parse_bullets (7 tests)
TestFingerprint           — fingerprint (3 tests)
TestCheckCache            — check_cache (4 tests)
TestSaveResult            — save_result (3 tests)
TestResolveModel          — resolve_model (3 tests)
TestRunInsight            — run_insight (5 tests)
TestMain                  — main() CLI (6 tests)
                                                    Total ≈ 61
"""
from __future__ import annotations

import csv
import importlib.util
import json
import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Module loading — same pattern as other test files in this project
# ---------------------------------------------------------------------------

def _load_insights():
    root_dir = Path(__file__).parent.parent
    script   = root_dir / "insights" / "scripts" / "insights.py"
    spec     = importlib.util.spec_from_file_location("insights", script)
    mod      = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ins = _load_insights()


# ---------------------------------------------------------------------------
# CSV helper — writes a CSV file to a path under tmp_path
# ---------------------------------------------------------------------------

def _csv(tmp_path: Path, rel: str, headers: list, rows: list[dict]) -> Path:
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=headers)
        w.writeheader()
        w.writerows(rows)
    return p


# ===========================================================================
# TestLoadQuestions
# ===========================================================================

class TestLoadQuestions:

    def test_load_from_valid_file(self, tmp_path):
        qfile = tmp_path / "questions.json"
        qfile.write_text(json.dumps({
            "questions": [
                {"id": "q1", "label": "First", "question": "What?", "sources": ["qualification"]},
                {"id": "q2", "label": "Second", "question": "Why?", "sources": ["readiness"]},
            ]
        }), encoding="utf-8")
        result = _ins.load_questions(str(qfile))
        assert set(result.keys()) == {"q1", "q2"}
        assert result["q1"]["label"] == "First"
        assert result["q2"]["sources"] == ["readiness"]

    def test_missing_file_returns_empty(self, tmp_path):
        result = _ins.load_questions(str(tmp_path / "nonexistent.json"))
        assert result == {}

    def test_bad_json_returns_empty(self, tmp_path):
        qfile = tmp_path / "bad.json"
        qfile.write_text("{invalid json", encoding="utf-8")
        result = _ins.load_questions(str(qfile))
        assert result == {}

    def test_missing_questions_key_returns_empty(self, tmp_path):
        qfile = tmp_path / "no_q.json"
        qfile.write_text(json.dumps({"other": []}), encoding="utf-8")
        result = _ins.load_questions(str(qfile))
        assert result == {}


# ===========================================================================
# TestFmt
# ===========================================================================

class TestFmt:

    def test_integer_value(self):
        assert _ins._fmt(42) == "42.0"

    def test_float_value(self):
        assert _ins._fmt("73.456", 1) == "73.5"

    def test_empty_string_returns_dash(self):
        assert _ins._fmt("") == "—"

    def test_none_returns_dash(self):
        assert _ins._fmt(None) == "—"


# ===========================================================================
# TestTrunc
# ===========================================================================

class TestTrunc:

    def test_short_string_unchanged(self):
        assert _ins._trunc("hello", 10) == "hello"

    def test_long_string_truncated_with_ellipsis(self):
        result = _ins._trunc("abcdefghij", 5)
        assert result == "abcde…"
        assert len(result) == 6

    def test_none_treated_as_empty(self):
        assert _ins._trunc(None, 5) == ""


# ===========================================================================
# TestCompactQualification
# ===========================================================================

class TestCompactQualification:

    def test_returns_table_with_header(self, tmp_path):
        _csv(tmp_path,
             "cross_source/outputs/consumer/cross_source_qualification_20260817.csv",
             ["ipp_release", "signal", "ipp_completion_pct", "jira_done_pct",
              "delta_pct", "ipp_at_risk"],
             [{"ipp_release": "Oct 2026", "signal": "significant_gap",
               "ipp_completion_pct": "60", "jira_done_pct": "30",
               "delta_pct": "-30", "ipp_at_risk": "5"}])
        out = _ins._compact_qualification(str(tmp_path))
        assert "Release" in out
        assert "Oct 2026" in out
        assert "significant_gap" in out

    def test_missing_csv_returns_not_available(self, tmp_path):
        out = _ins._compact_qualification(str(tmp_path))
        assert "not available" in out

    def test_multiple_rows_all_present(self, tmp_path):
        rows = [
            {"ipp_release": f"Release {i}", "signal": "qualified",
             "ipp_completion_pct": str(i * 10), "jira_done_pct": str(i * 10),
             "delta_pct": "0", "ipp_at_risk": "0"}
            for i in range(1, 4)
        ]
        _csv(tmp_path,
             "cross_source/outputs/consumer/cross_source_qualification_20260817.csv",
             list(rows[0].keys()), rows)
        out = _ins._compact_qualification(str(tmp_path))
        assert "Release 1" in out
        assert "Release 3" in out


# ===========================================================================
# TestCompactReadiness
# ===========================================================================

class TestCompactReadiness:

    def test_returns_header_and_rows(self, tmp_path):
        _csv(tmp_path,
             "Smartsheet/outputs/consumer/ss_ipp_release_readiness_20260817.csv",
             ["release", "milestone_completion_pct", "milestone_total",
              "milestone_at_risk", "overdue_flag_count"],
             [{"release": "Nov 2026", "milestone_completion_pct": "55",
               "milestone_total": "20", "milestone_at_risk": "3",
               "overdue_flag_count": "1"}])
        out = _ins._compact_readiness(str(tmp_path))
        assert "Nov 2026" in out
        assert "Done%" in out

    def test_missing_csv_returns_not_available(self, tmp_path):
        out = _ins._compact_readiness(str(tmp_path))
        assert "not available" in out

    def test_unnamed_release_shows_placeholder(self, tmp_path):
        _csv(tmp_path,
             "Smartsheet/outputs/consumer/ss_ipp_release_readiness_20260817.csv",
             ["release", "milestone_completion_pct", "milestone_total",
              "milestone_at_risk", "overdue_flag_count"],
             [{"release": "", "milestone_completion_pct": "10",
               "milestone_total": "5", "milestone_at_risk": "0",
               "overdue_flag_count": "0"}])
        out = _ins._compact_readiness(str(tmp_path))
        assert "(unnamed)" in out


# ===========================================================================
# TestCompactAtRiskSummary
# ===========================================================================

class TestCompactAtRiskSummary:

    def test_missing_csv_returns_not_available(self, tmp_path):
        out = _ins._compact_at_risk_summary(str(tmp_path))
        assert "not available" in out

    def test_groups_by_depth1_activity(self, tmp_path):
        rows = [
            {"depth": "1", "activity": "Oct 2026", "release": "", "flags": ""},
            {"depth": "2", "activity": "Milestone A", "release": "", "flags": "overdue"},
            {"depth": "2", "activity": "Milestone B", "release": "", "flags": "at_risk"},
        ]
        _csv(tmp_path,
             "Smartsheet/outputs/consumer/ss_ipp_at_risk_overdue_20260817.csv",
             ["depth", "activity", "release", "flags"], rows)
        out = _ins._compact_at_risk_summary(str(tmp_path))
        assert "Oct 2026" in out
        assert "2" in out  # 2 items

    def test_uses_explicit_release_when_set(self, tmp_path):
        rows = [
            {"depth": "1", "activity": "Group A",     "release": "",        "flags": ""},
            {"depth": "2", "activity": "Milestone X",  "release": "Dec 2026", "flags": "at_risk"},
        ]
        _csv(tmp_path,
             "Smartsheet/outputs/consumer/ss_ipp_at_risk_overdue_20260817.csv",
             ["depth", "activity", "release", "flags"], rows)
        out = _ins._compact_at_risk_summary(str(tmp_path))
        assert "Dec 2026" in out

    def test_no_milestones_returns_none_found(self, tmp_path):
        # Only depth=1 rows (no milestones below)
        rows = [
            {"depth": "1", "activity": "Oct 2026", "release": "", "flags": ""},
        ]
        _csv(tmp_path,
             "Smartsheet/outputs/consumer/ss_ipp_at_risk_overdue_20260817.csv",
             ["depth", "activity", "release", "flags"], rows)
        out = _ins._compact_at_risk_summary(str(tmp_path))
        assert "no at-risk milestones found" in out


# ===========================================================================
# TestCompactJiraHygiene
# ===========================================================================

class TestCompactJiraHygiene:

    def test_missing_csv_returns_not_available(self, tmp_path):
        out = _ins._compact_jira_hygiene(str(tmp_path))
        assert "not available" in out

    def test_aggregates_by_type_and_severity(self, tmp_path):
        rows = [
            {"finding_type": "missing_fixver", "severity": "HIGH",
             "open_age_days": "10", "overdue_days": "3"},
            {"finding_type": "missing_fixver", "severity": "HIGH",
             "open_age_days": "20", "overdue_days": "5"},
            {"finding_type": "status_drift",   "severity": "MEDIUM",
             "open_age_days": "8",  "overdue_days": "0"},
        ]
        _csv(tmp_path,
             "JIRA/outputs/consumer/executive_hygiene_dashboard_20260817.csv",
             ["finding_type", "severity", "open_age_days", "overdue_days"], rows)
        out = _ins._compact_jira_hygiene(str(tmp_path))
        assert "missing_fixver" in out
        assert "status_drift" in out
        # Count column: missing_fixver has count 2
        assert "2" in out

    def test_header_present(self, tmp_path):
        _csv(tmp_path,
             "JIRA/outputs/consumer/executive_hygiene_dashboard_20260817.csv",
             ["finding_type", "severity", "open_age_days", "overdue_days"],
             [{"finding_type": "x", "severity": "LOW", "open_age_days": "1", "overdue_days": "0"}])
        out = _ins._compact_jira_hygiene(str(tmp_path))
        assert "Finding type" in out
        assert "Severity" in out


# ===========================================================================
# TestLoadDataForSources
# ===========================================================================

class TestLoadDataForSources:

    def test_unknown_source_key_says_unknown(self, tmp_path):
        out = _ins.load_data_for_sources(["bogus_source"], str(tmp_path))
        assert "unknown source key" in out

    def test_multi_source_includes_section_labels(self, tmp_path):
        out = _ins.load_data_for_sources(["qualification", "readiness"], str(tmp_path))
        assert "[qualification]" in out
        assert "[readiness]" in out

    def test_truncation_at_max_table_chars(self, tmp_path):
        """Simulate a large qualification table that hits the char cap."""
        # Write many rows so the table exceeds _MAX_TABLE_CHARS
        rows = [
            {"ipp_release": f"Very Long Release Name Number {i}",
             "signal": "significant_gap", "ipp_completion_pct": "50",
             "jira_done_pct": "10", "delta_pct": "-40", "ipp_at_risk": str(i)}
            for i in range(200)
        ]
        _csv(tmp_path,
             "cross_source/outputs/consumer/cross_source_qualification_20260817.csv",
             list(rows[0].keys()), rows)
        out = _ins.load_data_for_sources(["qualification"], str(tmp_path))
        assert len(out) <= _ins._MAX_TABLE_CHARS + 100  # allow section label overhead

    def test_empty_sources_returns_empty_string(self, tmp_path):
        out = _ins.load_data_for_sources([], str(tmp_path))
        assert out == ""


# ===========================================================================
# TestBuildPrompt
# ===========================================================================

class TestBuildPrompt:

    def test_contains_question(self):
        p = _ins.build_prompt("What is at risk?", "some data")
        assert "What is at risk?" in p

    def test_contains_data_table(self):
        p = _ins.build_prompt("Q?", "Release|Signal\nOct|gap")
        assert "Release|Signal" in p


# ===========================================================================
# TestParseBullets
# ===========================================================================

class TestParseBullets:

    def test_bullet_prefix(self):
        result = _ins.parse_bullets("• First point\n• Second point")
        assert result == ["First point", "Second point"]

    def test_dash_prefix(self):
        result = _ins.parse_bullets("- Alpha\n- Beta")
        assert result == ["Alpha", "Beta"]

    def test_asterisk_prefix(self):
        result = _ins.parse_bullets("* One\n* Two")
        assert result == ["One", "Two"]

    def test_numbered_list(self):
        result = _ins.parse_bullets("1. First\n2. Second\n3. Third")
        assert result == ["First", "Second", "Third"]

    def test_continuation_line_appended(self):
        raw = "• First point\n  continues here with more context"
        result = _ins.parse_bullets(raw)
        assert len(result) == 1
        assert "continues here" in result[0]

    def test_hard_cap_at_seven(self):
        raw = "\n".join(f"• Bullet {i}" for i in range(10))
        result = _ins.parse_bullets(raw)
        assert len(result) == 7

    def test_fallback_split_on_double_newline(self):
        raw = "Paragraph one content here\n\nParagraph two content here"
        result = _ins.parse_bullets(raw)
        assert len(result) == 2
        assert "Paragraph one" in result[0]


# ===========================================================================
# TestFingerprint
# ===========================================================================

class TestFingerprint:

    def test_deterministic(self):
        fp1 = _ins.fingerprint("q1", "data")
        fp2 = _ins.fingerprint("q1", "data")
        assert fp1 == fp2

    def test_different_question_id_gives_different_fp(self):
        fp1 = _ins.fingerprint("q1", "data")
        fp2 = _ins.fingerprint("q2", "data")
        assert fp1 != fp2

    def test_different_data_gives_different_fp(self):
        fp1 = _ins.fingerprint("q1", "data_a")
        fp2 = _ins.fingerprint("q1", "data_b")
        assert fp1 != fp2

    def test_length_is_16(self):
        fp = _ins.fingerprint("anything", "whatever")
        assert len(fp) == 16


# ===========================================================================
# TestCheckCache
# ===========================================================================

class TestCheckCache:

    def test_cache_hit_returns_dict(self, tmp_path):
        output_dir = str(tmp_path)
        fp = _ins.fingerprint("q1", "somedata")
        cached = {
            "question_id": "q1", "question": "Q?", "run_ts": "2026-08-17 10:00 UTC",
            "data_fingerprint": fp, "bullets": ["Bullet 1"], "model": "haiku", "cached": False,
        }
        cache_file = tmp_path / "insight_q1_20260817_100000.json"
        cache_file.write_text(json.dumps(cached), encoding="utf-8")
        result = _ins.check_cache(output_dir, "q1", fp)
        assert result is not None
        assert result["question_id"] == "q1"

    def test_cache_miss_returns_none(self, tmp_path):
        result = _ins.check_cache(str(tmp_path), "q1", "deadbeef01234567")
        assert result is None

    def test_fingerprint_mismatch_returns_none(self, tmp_path):
        fp = _ins.fingerprint("q1", "data")
        stale = {
            "question_id": "q1", "data_fingerprint": "stale_fingerprint_xx",
            "bullets": [], "model": "haiku", "cached": False,
        }
        (tmp_path / "insight_q1_20260817_090000.json").write_text(
            json.dumps(stale), encoding="utf-8"
        )
        result = _ins.check_cache(str(tmp_path), "q1", fp)
        assert result is None

    def test_corrupt_json_file_skipped(self, tmp_path):
        (tmp_path / "insight_q1_20260817_080000.json").write_text(
            "{invalid", encoding="utf-8"
        )
        result = _ins.check_cache(str(tmp_path), "q1", "someprint")
        assert result is None


# ===========================================================================
# TestSaveResult
# ===========================================================================

class TestSaveResult:

    def test_creates_file_in_output_dir(self, tmp_path):
        result = {"question_id": "q1", "bullets": ["b1"], "model": "haiku"}
        path = _ins.save_result(str(tmp_path), "q1", result)
        assert os.path.isfile(path)

    def test_file_content_is_valid_json(self, tmp_path):
        result = {"question_id": "q2", "bullets": ["x"]}
        path = _ins.save_result(str(tmp_path), "q2", result)
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        assert loaded["question_id"] == "q2"

    def test_filename_contains_question_id(self, tmp_path):
        result = {"question_id": "gap_summary"}
        path = _ins.save_result(str(tmp_path), "gap_summary", result)
        assert "gap_summary" in os.path.basename(path)


# ===========================================================================
# TestResolveModel
# ===========================================================================

class TestResolveModel:

    def test_reads_correct_model(self, tmp_path):
        cfg = {"tasks": {"release_insights": {"model": "claude-haiku-4-5-20251001"}}}
        ai_path = tmp_path / "shared" / "config"
        ai_path.mkdir(parents=True)
        (ai_path / "ai_models.json").write_text(json.dumps(cfg), encoding="utf-8")
        model = _ins.resolve_model(str(tmp_path))
        assert model == "claude-haiku-4-5-20251001"

    def test_missing_file_returns_default(self, tmp_path):
        model = _ins.resolve_model(str(tmp_path))
        assert model == _ins._DEFAULT_MODEL

    def test_missing_task_returns_default(self, tmp_path):
        cfg = {"tasks": {}}
        ai_path = tmp_path / "shared" / "config"
        ai_path.mkdir(parents=True)
        (ai_path / "ai_models.json").write_text(json.dumps(cfg), encoding="utf-8")
        model = _ins.resolve_model(str(tmp_path))
        assert model == _ins._DEFAULT_MODEL


# ===========================================================================
# TestRunInsight
# ===========================================================================

class TestRunInsight:
    """Tests for run_insight — uses _call_fn injection so no real Claude call."""

    def _mock_call(self, text):
        return "• Release A is behind\n• Release B is on track\n• Action: escalate"

    def test_dry_run_returns_no_bullets_and_prompt(self, tmp_path):
        result = _ins.run_insight(
            reporting_root=str(tmp_path),
            question_id="q1",
            question_text="What is at risk?",
            sources=[],
            output_dir=str(tmp_path / "out"),
            dry_run=True,
            _call_fn=self._mock_call,
        )
        assert result["dry_run"] is True
        assert result["bullets"] == []
        assert "prompt" in result
        assert "What is at risk?" in result["prompt"]

    def test_live_call_returns_bullets(self, tmp_path):
        out_dir = str(tmp_path / "out")
        result = _ins.run_insight(
            reporting_root=str(tmp_path),
            question_id="qtest",
            question_text="Which releases need attention?",
            sources=[],
            output_dir=out_dir,
            _call_fn=self._mock_call,
        )
        assert result["cached"] is False
        assert len(result["bullets"]) == 3
        assert "Release A" in result["bullets"][0]

    def test_cache_is_used_on_second_call(self, tmp_path):
        """Second call with same data returns cached=True and no Claude call."""
        out_dir = str(tmp_path / "out")
        call_count = {"n": 0}

        def counting_call(p):
            call_count["n"] += 1
            return "• Bullet one\n• Bullet two\n• Bullet three"

        _ins.run_insight(
            reporting_root=str(tmp_path),
            question_id="qcache",
            question_text="Cache test question",
            sources=[],
            output_dir=out_dir,
            _call_fn=counting_call,
        )
        result2 = _ins.run_insight(
            reporting_root=str(tmp_path),
            question_id="qcache",
            question_text="Cache test question",
            sources=[],
            output_dir=out_dir,
            _call_fn=counting_call,
        )
        assert call_count["n"] == 1   # Claude called only once
        assert result2["cached"] is True

    def test_force_bypasses_cache(self, tmp_path):
        out_dir = str(tmp_path / "out")
        call_count = {"n": 0}

        def counting_call(p):
            call_count["n"] += 1
            return "• Forced bullet"

        _ins.run_insight(
            reporting_root=str(tmp_path),
            question_id="qforce",
            question_text="Force question",
            sources=[], output_dir=out_dir, _call_fn=counting_call,
        )
        _ins.run_insight(
            reporting_root=str(tmp_path),
            question_id="qforce",
            question_text="Force question",
            sources=[], output_dir=out_dir, force=True, _call_fn=counting_call,
        )
        assert call_count["n"] == 2

    def test_result_saved_to_output_dir(self, tmp_path):
        out_dir = tmp_path / "results"
        _ins.run_insight(
            reporting_root=str(tmp_path),
            question_id="qsave",
            question_text="Save test?",
            sources=[],
            output_dir=str(out_dir),
            _call_fn=self._mock_call,
        )
        files = list(out_dir.glob("insight_qsave_*.json"))
        assert len(files) == 1


# ===========================================================================
# TestMain
# ===========================================================================

class TestMain:
    """Tests for the main() CLI entry point."""

    def test_missing_root_returns_1(self, tmp_path):
        rc = _ins.main(["--root", str(tmp_path / "nonexistent")])
        assert rc == 1

    def test_list_returns_0(self, tmp_path, monkeypatch, capsys):
        # Patch load_questions to return a known catalogue
        monkeypatch.setattr(_ins, "load_questions", lambda: {
            "q1": {"id": "q1", "label": "First", "question": "What?", "sources": []},
        })
        rc = _ins.main(["--root", str(tmp_path), "--list"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "q1" in out

    def test_no_question_prints_help_and_returns_1(self, tmp_path, capsys):
        rc = _ins.main(["--root", str(tmp_path)])
        assert rc == 1

    def test_question_predefined_id(self, tmp_path, monkeypatch):
        """Running --question <id> with a predefined question uses run_insight."""
        calls = []
        monkeypatch.setattr(_ins, "load_questions", lambda: {
            "gap_summary": {
                "id": "gap_summary", "label": "Gap", "question": "Which gaps?", "sources": [],
            }
        })
        monkeypatch.setattr(_ins, "_OUTPUTS_DIR", str(tmp_path / "out"))

        def fake_run(**kw):
            calls.append(kw)
            return {"question_id": "gap_summary", "question": "Which gaps?",
                    "run_ts": "2026-08-17 10:00 UTC", "model": "haiku",
                    "bullets": ["• OK"], "cached": False}

        monkeypatch.setattr(_ins, "run_insight", fake_run)
        rc = _ins.main(["--root", str(tmp_path), "--question", "gap_summary", "--dry-run"])
        assert rc == 0
        assert calls[0]["question_id"] == "gap_summary"
        assert calls[0]["dry_run"] is True

    def test_question_free_form(self, tmp_path, monkeypatch):
        """A question text not in catalogue generates a custom_ question_id."""
        calls = []
        monkeypatch.setattr(_ins, "load_questions", lambda: {})
        monkeypatch.setattr(_ins, "_OUTPUTS_DIR", str(tmp_path / "out"))

        def fake_run(**kw):
            calls.append(kw)
            return {"question_id": kw["question_id"], "question": kw["question_text"],
                    "run_ts": "t", "model": "haiku", "bullets": [], "cached": False}

        monkeypatch.setattr(_ins, "run_insight", fake_run)
        rc = _ins.main(["--root", str(tmp_path), "--question", "My free-form question"])
        assert rc == 0
        assert calls[0]["question_id"].startswith("custom_")

    def test_all_runs_each_question(self, tmp_path, monkeypatch):
        """--all calls run_insight once per catalogue question."""
        calls = []
        monkeypatch.setattr(_ins, "load_questions", lambda: {
            "q1": {"id": "q1", "label": "L1", "question": "Q1?", "sources": []},
            "q2": {"id": "q2", "label": "L2", "question": "Q2?", "sources": []},
        })
        monkeypatch.setattr(_ins, "_OUTPUTS_DIR", str(tmp_path / "out"))

        def fake_run(**kw):
            calls.append(kw["question_id"])
            return {"question_id": kw["question_id"], "question": "Q?",
                    "run_ts": "t", "model": "haiku", "bullets": [], "cached": False}

        monkeypatch.setattr(_ins, "run_insight", fake_run)
        rc = _ins.main(["--root", str(tmp_path), "--all", "--dry-run"])
        assert rc == 0
        assert set(calls) == {"q1", "q2"}
