"""test_narrative_auditor.py — Unit tests for exec_report/scripts/narrative_auditor.py.

Tests every layer of the adversarial fact-checker:
  - Payload discovery
  - Narrative extraction
  - Ground truth summary building
  - Audit prompt construction
  - Claude response parsing (clean JSON, fenced, malformed)
  - Summary computation
  - Full run_audit() pipeline with injectable Claude stub
  - CLI entry point

All tests use tmp_path and injectable _call_fn so no real Claude calls are made.
"""

import importlib.util
import json
import os
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Module loader
# ---------------------------------------------------------------------------

def _load_auditor():
    here   = Path(__file__).resolve().parent
    target = here.parent / "exec_report" / "scripts" / "narrative_auditor.py"
    spec   = importlib.util.spec_from_file_location("narrative_auditor", str(target))
    mod    = importlib.util.module_from_spec(spec)
    # Ensure shared_lib is importable
    shared_scripts = str(target.parent.parent.parent / "shared" / "scripts")
    import sys
    if shared_scripts not in sys.path:
        sys.path.insert(0, shared_scripts)
    spec.loader.exec_module(mod)
    return mod


_na = _load_auditor()

find_latest_payload      = _na.find_latest_payload
extract_narrative_sections = _na.extract_narrative_sections
build_ground_truth_summary = _na.build_ground_truth_summary
build_audit_prompt       = _na.build_audit_prompt
parse_audit_response     = _na.parse_audit_response
compute_summary          = _na.compute_summary
run_audit                = _na.run_audit
print_audit_report       = _na.print_audit_report


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _minimal_payload(**overrides) -> dict:
    """Build a minimal but structurally complete exec_report payload."""
    base = {
        "_meta": {"program_name": "BIOS ERP", "as_of": "2026-08-17"},
        "executive_summary": {
            "narrative_paragraphs": [
                "October 2026 is 72% complete with improving velocity.",
                "Six RAID items are escalated to CCB for board review.",
                "The SLA breach rate stands at 23%, requiring urgent attention.",
            ],
            "narrative_source": "deterministic",
            "verdict": "ON TRACK",
        },
        "next_period_focus": {
            "bullets": [
                "October 2026 execution: 72% complete, improving velocity. 3 overdue milestones.",
                "CCB RAID escalations (6 items): highest severity item BIOS-1234.",
            ],
        },
        "release_health": {
            "releases": [
                {
                    "release": "October 2026",
                    "completion_pct": 72.0,
                    "overdue_count": 3,
                    "trend_label": "Improving",
                    "jira_open_pressure": 12,
                },
                {
                    "release": "January 2027",
                    "completion_pct": 45.0,
                    "overdue_count": 1,
                    "trend_label": "Flat",
                    "jira_open_pressure": 8,
                },
            ]
        },
        "escalation_radar": {
            "escalate_count": 6,
            "ccb_awareness_count": 4,
            "monitor_count": 2,
            "total_active": 12,
            "escalate_to_ccb": [{"issue_key": "BIOS-1234", "summary": "Go-live risk"}],
        },
        "data_integrity": {
            "releases_with_gaps": [
                {"release": "October 2026", "signal": "significant_gap", "delta_pct": -4.2}
            ]
        },
        "operational_pulse": {
            "sla": {"breach_pct": 23.0, "breach_count": 18, "total_issues": 78},
            "workload": {"p1_count": 5, "p2_count": 10, "stuck_count": 3},
        },
        "decisions_needed": {"open_decisions_count": 5},
        "implicit_risk": {"high_count": 2, "medium_count": 4, "total_count": 6},
    }
    base.update(overrides)
    return base


def _write_payload(tmp_path: Path, payload: dict, name: str = "exec_report_payload_SW_BIOS_20260817T140000Z.json") -> Path:
    payloads_dir = tmp_path / "exec_report" / "outputs" / "payloads"
    payloads_dir.mkdir(parents=True, exist_ok=True)
    p = payloads_dir / name
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


_GOOD_CLAIMS_JSON = json.dumps([
    {
        "claim": "72% complete",
        "verdict": "VERIFIED",
        "evidence": "RELEASE HEALTH shows October 2026 completion=72.0%",
        "confidence": "HIGH",
    },
    {
        "claim": "Six RAID items escalated to CCB",
        "verdict": "VERIFIED",
        "evidence": "RAID ESCALATION shows ESCALATE_TO_CCB=6",
        "confidence": "HIGH",
    },
    {
        "claim": "SLA breach rate stands at 23%",
        "verdict": "VERIFIED",
        "evidence": "SLA shows breach_pct=23.0%",
        "confidence": "HIGH",
    },
])

_CONTRADICTED_CLAIMS_JSON = json.dumps([
    {
        "claim": "90% complete",
        "verdict": "CONTRADICTED",
        "evidence": "RELEASE HEALTH shows October 2026 completion=72.0%, not 90%",
        "confidence": "HIGH",
    },
])

def _STUB_CALL(prompt):
    return _GOOD_CLAIMS_JSON


# ===========================================================================
# find_latest_payload
# ===========================================================================

class TestFindLatestPayload:
    def test_returns_none_when_no_payloads(self, tmp_path):
        result = find_latest_payload(str(tmp_path))
        assert result is None

    def test_returns_path_when_one_payload_exists(self, tmp_path):
        p = _write_payload(tmp_path, _minimal_payload())
        result = find_latest_payload(str(tmp_path))
        assert result == str(p)

    def test_returns_most_recent_when_multiple(self, tmp_path):
        import time
        _write_payload(tmp_path, _minimal_payload(), "exec_report_payload_SW_BIOS_0001.json")
        time.sleep(0.05)
        p2 = _write_payload(tmp_path, _minimal_payload(), "exec_report_payload_SW_BIOS_0002.json")
        result = find_latest_payload(str(tmp_path))
        assert result == str(p2)

    def test_ignores_non_matching_files(self, tmp_path):
        payloads_dir = tmp_path / "exec_report" / "outputs" / "payloads"
        payloads_dir.mkdir(parents=True)
        (payloads_dir / "some_other_file.json").write_text("{}")
        result = find_latest_payload(str(tmp_path))
        assert result is None


# ===========================================================================
# extract_narrative_sections
# ===========================================================================

class TestExtractNarrativeSections:
    def test_extracts_executive_summary(self):
        payload = _minimal_payload()
        sections = extract_narrative_sections(payload)
        assert "executive_summary" in sections
        assert "72%" in sections["executive_summary"]

    def test_extracts_next_period_focus(self):
        payload = _minimal_payload()
        sections = extract_narrative_sections(payload)
        assert "next_period_focus" in sections
        assert "CCB" in sections["next_period_focus"]

    def test_empty_narrative_paragraphs_not_included(self):
        payload = _minimal_payload()
        payload["executive_summary"]["narrative_paragraphs"] = []
        sections = extract_narrative_sections(payload)
        assert "executive_summary" not in sections

    def test_missing_sections_return_empty_dict(self):
        sections = extract_narrative_sections({})
        assert sections == {}

    def test_combined_text_is_string(self):
        payload = _minimal_payload()
        sections = extract_narrative_sections(payload)
        for text in sections.values():
            assert isinstance(text, str)
            assert len(text) > 0


# ===========================================================================
# build_ground_truth_summary
# ===========================================================================

class TestBuildGroundTruthSummary:
    def test_contains_release_health(self):
        summary = build_ground_truth_summary(_minimal_payload())
        assert "RELEASE HEALTH" in summary
        assert "October 2026" in summary
        assert "72.0%" in summary

    def test_contains_raid_counts(self):
        summary = build_ground_truth_summary(_minimal_payload())
        assert "ESCALATE_TO_CCB=6" in summary

    def test_contains_sla_data(self):
        summary = build_ground_truth_summary(_minimal_payload())
        assert "breach_pct=23.0%" in summary

    def test_contains_qualification_gaps(self):
        summary = build_ground_truth_summary(_minimal_payload())
        assert "QUALIFICATION GAPS" in summary
        assert "significant_gap" in summary

    def test_contains_decisions(self):
        summary = build_ground_truth_summary(_minimal_payload())
        assert "open_count=5" in summary

    def test_contains_implicit_risk(self):
        summary = build_ground_truth_summary(_minimal_payload())
        assert "IMPLICIT_RISK" in summary
        assert "high_sev=2" in summary

    def test_empty_payload_produces_short_summary(self):
        summary = build_ground_truth_summary({})
        assert isinstance(summary, str)
        # Should not crash; may be empty or very short

    def test_is_compact_string(self):
        summary = build_ground_truth_summary(_minimal_payload())
        assert isinstance(summary, str)
        # Must be under 2000 chars to stay within context budget
        assert len(summary) < 2000

    def test_multiple_releases_all_included(self):
        payload = _minimal_payload()
        summary = build_ground_truth_summary(payload)
        assert "January 2027" in summary
        assert "October 2026" in summary


# ===========================================================================
# build_audit_prompt
# ===========================================================================

class TestBuildAuditPrompt:
    def test_contains_narrative(self):
        prompt = build_audit_prompt("October 2026 is 72% complete.", "RELEASE HEALTH: 72%")
        assert "October 2026 is 72% complete." in prompt

    def test_contains_ground_truth(self):
        prompt = build_audit_prompt("Some narrative.", "RELEASE HEALTH: 72%")
        assert "RELEASE HEALTH: 72%" in prompt

    def test_contains_verdict_instruction(self):
        prompt = build_audit_prompt("x", "y")
        assert "VERIFIED" in prompt
        assert "UNVERIFIED" in prompt
        assert "CONTRADICTED" in prompt

    def test_instructs_json_output(self):
        prompt = build_audit_prompt("x", "y")
        assert "JSON" in prompt.upper() or "json" in prompt

    def test_returns_string(self):
        result = build_audit_prompt("narrative", "ground truth")
        assert isinstance(result, str)
        assert len(result) > 100


# ===========================================================================
# parse_audit_response
# ===========================================================================

class TestParseAuditResponse:
    def test_parses_clean_json_array(self):
        raw = json.dumps([
            {"claim": "72% complete", "verdict": "VERIFIED",
             "evidence": "matches data", "confidence": "HIGH"},
        ])
        claims = parse_audit_response(raw)
        assert len(claims) == 1
        assert claims[0]["verdict"] == "VERIFIED"
        assert claims[0]["confidence"] == "HIGH"

    def test_strips_markdown_fences(self):
        raw = "```json\n[{\"claim\":\"x\",\"verdict\":\"VERIFIED\",\"evidence\":\"e\",\"confidence\":\"HIGH\"}]\n```"
        claims = parse_audit_response(raw)
        assert len(claims) == 1
        assert claims[0]["claim"] == "x"

    def test_extracts_json_array_embedded_in_prose(self):
        raw = ('Here are the claims:\n'
               '[{"claim":"y","verdict":"UNVERIFIED","evidence":"no data","confidence":"LOW"}]\n'
               'End of response.')
        claims = parse_audit_response(raw)
        assert len(claims) == 1
        assert claims[0]["verdict"] == "UNVERIFIED"

    def test_malformed_json_returns_sentinel(self):
        claims = parse_audit_response("THIS IS NOT JSON")
        assert len(claims) == 1
        assert claims[0]["verdict"] == "UNVERIFIED"
        assert "parsing failed" in claims[0]["claim"]

    def test_empty_array_returns_sentinel(self):
        claims = parse_audit_response("[]")
        assert len(claims) == 1
        assert "no claims" in claims[0]["claim"]

    def test_invalid_verdict_normalised_to_unverified(self):
        raw = json.dumps([{"claim": "x", "verdict": "MAYBE", "evidence": "e", "confidence": "HIGH"}])
        claims = parse_audit_response(raw)
        assert claims[0]["verdict"] == "UNVERIFIED"

    def test_invalid_confidence_normalised_to_low(self):
        raw = json.dumps([{"claim": "x", "verdict": "VERIFIED", "evidence": "e", "confidence": "EXTREME"}])
        claims = parse_audit_response(raw)
        assert claims[0]["confidence"] == "LOW"

    def test_multiple_claims_all_returned(self):
        raw = json.dumps([
            {"claim": "a", "verdict": "VERIFIED",     "evidence": "e1", "confidence": "HIGH"},
            {"claim": "b", "verdict": "CONTRADICTED", "evidence": "e2", "confidence": "HIGH"},
            {"claim": "c", "verdict": "UNVERIFIED",   "evidence": "e3", "confidence": "LOW"},
        ])
        claims = parse_audit_response(raw)
        assert len(claims) == 3

    def test_non_dict_items_skipped(self):
        raw = json.dumps([
            {"claim": "a", "verdict": "VERIFIED", "evidence": "e", "confidence": "HIGH"},
            "not a dict",
            42,
        ])
        claims = parse_audit_response(raw)
        assert len(claims) == 1  # only the valid dict


# ===========================================================================
# compute_summary
# ===========================================================================

class TestComputeSummary:
    def test_counts_each_verdict(self):
        claims = [
            {"verdict": "VERIFIED"},
            {"verdict": "VERIFIED"},
            {"verdict": "UNVERIFIED"},
            {"verdict": "CONTRADICTED"},
        ]
        s = compute_summary(claims)
        assert s["total"] == 4
        assert s["verified"] == 2
        assert s["unverified"] == 1
        assert s["contradicted"] == 1

    def test_accuracy_pct_calculation(self):
        claims = [{"verdict": "VERIFIED"}] * 3 + [{"verdict": "UNVERIFIED"}]
        s = compute_summary(claims)
        assert abs(s["accuracy_pct"] - 75.0) < 0.1

    def test_empty_claims_returns_zero_accuracy(self):
        s = compute_summary([])
        assert s["total"] == 0
        assert s["accuracy_pct"] == 0.0

    def test_all_verified_returns_100_pct(self):
        claims = [{"verdict": "VERIFIED"}] * 5
        s = compute_summary(claims)
        assert s["accuracy_pct"] == 100.0


# ===========================================================================
# run_audit — full pipeline with stub
# ===========================================================================

class TestRunAudit:
    def test_raises_when_no_payload_found(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            run_audit(str(tmp_path), _call_fn=_STUB_CALL)

    def test_returns_audit_dict(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        audit = run_audit(str(tmp_path), _call_fn=_STUB_CALL)
        assert isinstance(audit, dict)
        assert "summary" in audit
        assert "claims" in audit

    def test_audit_written_to_disk(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        audit = run_audit(str(tmp_path), _call_fn=_STUB_CALL)
        assert "_output_path" in audit
        assert os.path.isfile(audit["_output_path"])

    def test_audit_json_on_disk_is_valid(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        audit = run_audit(str(tmp_path), _call_fn=_STUB_CALL)
        with open(audit["_output_path"], encoding="utf-8") as fh:
            loaded = json.load(fh)
        assert loaded["summary"]["total"] > 0

    def test_sections_audited_recorded(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        audit = run_audit(str(tmp_path), _call_fn=_STUB_CALL)
        assert "executive_summary" in audit["sections_audited"]

    def test_word_count_is_positive(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        audit = run_audit(str(tmp_path), _call_fn=_STUB_CALL)
        assert audit["narrative_word_count"] > 0

    def test_summary_tallies_match_claims(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        audit = run_audit(str(tmp_path), _call_fn=_STUB_CALL)
        s = audit["summary"]
        assert s["verified"] + s["unverified"] + s["contradicted"] == s["total"]
        assert len(audit["claims"]) == s["total"]

    def test_dry_run_skips_claude(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        called = []
        def _spy(prompt):
            called.append(prompt)
            return _GOOD_CLAIMS_JSON
        audit = run_audit(str(tmp_path), dry_run=True, _call_fn=_spy)
        assert called == []  # Claude never called
        assert audit["dry_run"] is True

    def test_explicit_payload_path_used(self, tmp_path):
        p = _write_payload(tmp_path, _minimal_payload(), "exec_report_payload_custom.json")
        # Create a second (newer) payload that should be ignored
        _write_payload(tmp_path, _minimal_payload(), "exec_report_payload_newer.json")
        audit = run_audit(str(tmp_path), payload_path=str(p), _call_fn=_STUB_CALL)
        assert "custom" in audit["payload_path"]

    def test_contradictions_recorded_in_summary(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        audit = run_audit(
            str(tmp_path),
            _call_fn=lambda p: _CONTRADICTED_CLAIMS_JSON,
        )
        assert audit["summary"]["contradicted"] == 1

    def test_program_name_from_meta(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        audit = run_audit(str(tmp_path), _call_fn=_STUB_CALL)
        assert audit["program"] == "BIOS ERP"

    def test_stub_call_fn_receives_prompt(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        received = []
        def _capturing_stub(prompt):
            received.append(prompt)
            return _GOOD_CLAIMS_JSON
        run_audit(str(tmp_path), _call_fn=_capturing_stub)
        assert len(received) == 1
        assert "VERIFIED" in received[0]  # prompt contains verdict instructions

    def test_audits_dir_created_automatically(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        run_audit(str(tmp_path), _call_fn=_STUB_CALL)
        assert (tmp_path / "exec_report" / "outputs" / "audits").is_dir()

    def test_no_narrative_returns_gracefully(self, tmp_path):
        payload = _minimal_payload()
        payload["executive_summary"]["narrative_paragraphs"] = []
        payload["next_period_focus"]["bullets"] = []
        _write_payload(tmp_path, payload)
        result = run_audit(str(tmp_path), _call_fn=_STUB_CALL)
        assert result.get("status") == "no_narrative"


# ===========================================================================
# print_audit_report — smoke test
# ===========================================================================

class TestPrintAuditReport:
    def _make_audit(self, claims=None) -> dict:
        if claims is None:
            claims = [
                {"claim": "72% complete", "verdict": "VERIFIED",
                 "evidence": "matches data", "confidence": "HIGH"},
            ]
        return {
            "audit_ts": "2026-08-17T14:00:00+00:00",
            "narrative_source": "deterministic",
            "sections_audited": ["executive_summary"],
            "narrative_word_count": 50,
            "summary": compute_summary(claims),
            "claims": claims,
        }

    def test_no_error_on_all_verified(self, capsys):
        audit = self._make_audit()
        print_audit_report(audit)
        out = capsys.readouterr().out
        assert "72% complete" in out

    def test_contradicted_warning_printed(self, capsys):
        claims = [{"claim": "x", "verdict": "CONTRADICTED",
                   "evidence": "mismatch", "confidence": "HIGH"}]
        print_audit_report(self._make_audit(claims))
        out = capsys.readouterr().out
        assert "CONTRADICTED" in out

    def test_empty_claims_handled(self, capsys):
        audit = self._make_audit([])
        print_audit_report(audit)  # must not raise
        capsys.readouterr()


# ===========================================================================
# CLI entry point
# ===========================================================================

class TestNarrativeAuditorMain:
    def test_root_not_found_returns_1(self, tmp_path):
        rc = _na.main(["--root", str(tmp_path / "nonexistent")])
        assert rc == 1

    def test_no_payload_returns_1(self, tmp_path):
        rc = _na.main(["--root", str(tmp_path)])
        assert rc == 1

    def test_dry_run_returns_0(self, tmp_path):
        _write_payload(tmp_path, _minimal_payload())
        rc = _na.main(["--root", str(tmp_path), "--dry-run"])
        assert rc == 0

    def test_contradicted_exit_code_1(self, tmp_path, monkeypatch):
        _write_payload(tmp_path, _minimal_payload())
        # Patch _call_claude to return a contradicted claim
        monkeypatch.setattr(_na, "_call_claude",
                            lambda prompt, model, timeout=120: _CONTRADICTED_CLAIMS_JSON)
        rc = _na.main(["--root", str(tmp_path)])
        assert rc == 1

    def test_verified_only_exit_code_0(self, tmp_path, monkeypatch):
        _write_payload(tmp_path, _minimal_payload())
        monkeypatch.setattr(_na, "_call_claude",
                            lambda prompt, model, timeout=120: _GOOD_CLAIMS_JSON)
        rc = _na.main(["--root", str(tmp_path)])
        assert rc == 0
