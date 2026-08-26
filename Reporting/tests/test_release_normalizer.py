"""tests/test_release_normalizer.py — tests for shared/scripts/release_normalizer.py

Coverage targets
----------------
TestNormalizeIppRelease    — normalize_ipp_release (6 tests)
TestSyncReleaseMapping     — sync_release_mapping (4 tests)
TestSyncAllFromJson        — sync_all_from_json (7 tests)   ← NEW (SN-01)
                                                  Total ≈ 17
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

# ---------------------------------------------------------------------------
# Module loading
# ---------------------------------------------------------------------------

def _load_normalizer():
    root   = Path(__file__).parent.parent
    script = root / "shared" / "scripts" / "release_normalizer.py"
    spec   = importlib.util.spec_from_file_location("release_normalizer", script)
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_norm = _load_normalizer()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(tmp_path / "reporting.db"))
    _norm.init_release_mapping_db(conn)
    return conn


def _make_root(tmp_path: Path, mappings: list[dict]) -> Path:
    """Minimal Reporting/ root with a release_mapping.json."""
    root    = tmp_path / "Reporting"
    cfg_dir = root / "shared" / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "release_mapping.json").write_text(
        json.dumps({
            "_comment": "test",
            "version":  "1.0.0",
            "mappings": mappings,
        }),
        encoding="utf-8",
    )
    return root


_CFG_EXAMPLE = {
    "version": "1.0.0",
    "mappings": [
        {"ipp_release": "October 2026",  "jira_fix_version": "2026.Oct",    "match_type": "auto",     "notes": ""},
        {"ipp_release": "November 2026", "jira_fix_version": "2026.Q4.Nov", "match_type": "auto",     "notes": ""},
        {"ipp_release": "Q3 Aug 2026",   "jira_fix_version": "2026.Q3.Aug", "match_type": "auto",     "notes": ""},
        {"ipp_release": "BIOS TBD",      "jira_fix_version": None,          "match_type": "no_match", "notes": ""},
    ],
}


# ---------------------------------------------------------------------------
# TestNormalizeIppRelease
# ---------------------------------------------------------------------------

class TestNormalizeIppRelease:
    def test_static_lookup(self):
        result = _norm.normalize_ipp_release("October 2026", _CFG_EXAMPLE)
        assert result["jira_fix_version"] == "2026.Oct"
        assert result["match_type"] == "auto"

    def test_static_no_match(self):
        result = _norm.normalize_ipp_release("BIOS TBD", _CFG_EXAMPLE)
        assert result["jira_fix_version"] is None
        assert result["match_type"] == "no_match"

    def test_quarterly_rule(self):
        # Not in static map, but matches quarterly pattern
        result = _norm.normalize_ipp_release("Q1 Feb 2027", _CFG_EXAMPLE)
        assert result["jira_fix_version"] == "2027.Q1.Feb"
        assert result["rule_applied"] == "quarterly"

    def test_monthly_rule(self):
        result = _norm.normalize_ipp_release("August 2026", _CFG_EXAMPLE)
        # "August 2026" not in static map → monthly rule
        assert result["jira_fix_version"] == "2026.Aug"
        assert result["rule_applied"] == "monthly"

    def test_unrecognized(self):
        result = _norm.normalize_ipp_release("XYZZY Initiative", _CFG_EXAMPLE)
        assert result["match_type"] == "unrecognized"

    def test_whitespace_stripped(self):
        result = _norm.normalize_ipp_release("  October 2026  ", _CFG_EXAMPLE)
        assert result["jira_fix_version"] == "2026.Oct"


# ---------------------------------------------------------------------------
# TestSyncReleaseMapping
# ---------------------------------------------------------------------------

class TestSyncReleaseMapping:
    def test_basic_upsert(self, tmp_path):
        conn = _make_db(tmp_path)
        summary = _norm.sync_release_mapping(conn, ["October 2026"], _CFG_EXAMPLE)
        assert summary["auto"] >= 1
        row = conn.execute(
            "SELECT jira_fix_version FROM release_mapping WHERE ipp_release='October 2026'"
        ).fetchone()
        assert row is not None
        assert row[0] == "2026.Oct"
        conn.close()

    def test_idempotent(self, tmp_path):
        conn = _make_db(tmp_path)
        _norm.sync_release_mapping(conn, ["October 2026"], _CFG_EXAMPLE)
        _norm.sync_release_mapping(conn, ["October 2026"], _CFG_EXAMPLE)
        count = conn.execute(
            "SELECT COUNT(*) FROM release_mapping WHERE ipp_release='October 2026'"
        ).fetchone()[0]
        assert count == 1
        conn.close()

    def test_unrecognized_raises_hygiene(self, tmp_path):
        conn = _make_db(tmp_path)
        summary = _norm.sync_release_mapping(conn, ["XYZZY Unknown"], _CFG_EXAMPLE)
        assert "XYZZY Unknown" in summary["new_hygiene_findings"]
        conn.close()

    def test_only_processes_given_releases(self, tmp_path):
        """sync_release_mapping only upserts the releases it's given — NOT all JSON entries."""
        conn = _make_db(tmp_path)
        _norm.sync_release_mapping(conn, ["October 2026"], _CFG_EXAMPLE)
        # November 2026 is in the JSON but was NOT passed — should NOT be in DB
        row = conn.execute(
            "SELECT ipp_release FROM release_mapping WHERE ipp_release='November 2026'"
        ).fetchone()
        assert row is None    # confirms the batch-scope limitation
        conn.close()


# ---------------------------------------------------------------------------
# TestSyncAllFromJson  (SN-01 — ensures JSON edits always reach DB)
# ---------------------------------------------------------------------------

class TestSyncAllFromJson:
    def test_upserts_all_json_entries(self, tmp_path):
        mappings = [
            {"ipp_release": "October 2026",  "jira_fix_version": "2026.Oct",    "match_type": "auto",     "notes": ""},
            {"ipp_release": "November 2026", "jira_fix_version": "2026.Q4.Nov", "match_type": "auto",     "notes": ""},
            {"ipp_release": "BIOS TBD",      "jira_fix_version": None,          "match_type": "no_match", "notes": ""},
        ]
        root = _make_root(tmp_path, mappings)
        conn = _make_db(tmp_path)
        summary = _norm.sync_all_from_json(conn, str(root))

        assert summary["total"] == 3
        assert summary["upserted"] == 2     # 2 have jira_fix_version
        assert summary["skipped_null_fv"] == 1  # BIOS TBD

        # October and November both in DB
        for release in ("October 2026", "November 2026"):
            row = conn.execute(
                "SELECT jira_fix_version FROM release_mapping WHERE ipp_release=?",
                (release,),
            ).fetchone()
            assert row is not None, f"{release} should be in DB"
        conn.close()

    def test_overwrites_stale_db_entry(self, tmp_path):
        """JSON corrects a DB entry that was pointing at the wrong fix version."""
        mappings = [
            {"ipp_release": "November 2026", "jira_fix_version": "2026.Q4.Nov",
             "match_type": "auto", "notes": "corrected"},
        ]
        root = _make_root(tmp_path, mappings)
        conn = _make_db(tmp_path)

        # Pre-seed DB with the old (wrong) mapping
        conn.execute(
            "INSERT OR REPLACE INTO release_mapping "
            "(ipp_release, jira_fix_version, match_type, notes, rule_applied, "
            " first_seen_utc, last_verified_utc) "
            "VALUES ('November 2026', '2026.Nov', 'auto', 'old', NULL, datetime('now'), datetime('now'))"
        )
        conn.commit()

        _norm.sync_all_from_json(conn, str(root))

        row = conn.execute(
            "SELECT jira_fix_version, notes FROM release_mapping WHERE ipp_release='November 2026'"
        ).fetchone()
        assert row[0] == "2026.Q4.Nov"   # corrected
        assert "corrected" in row[1]
        conn.close()

    def test_returns_summary_dict(self, tmp_path):
        root    = _make_root(tmp_path, [
            {"ipp_release": "October 2026", "jira_fix_version": "2026.Oct", "match_type": "auto", "notes": ""}
        ])
        conn    = _make_db(tmp_path)
        summary = _norm.sync_all_from_json(conn, str(root))
        assert "total" in summary
        assert "upserted" in summary
        assert "skipped_null_fv" in summary
        assert "errors" in summary
        conn.close()

    def test_empty_mappings_no_error(self, tmp_path):
        root    = _make_root(tmp_path, [])
        conn    = _make_db(tmp_path)
        summary = _norm.sync_all_from_json(conn, str(root))
        assert summary["total"] == 0
        assert summary["errors"] == []
        conn.close()

    def test_no_match_entry_persisted_with_null_fv(self, tmp_path):
        """no_match entries are upserted with jira_fix_version=None (skipped_null_fv counter)."""
        mappings = [
            {"ipp_release": "BIOS TBD", "jira_fix_version": None, "match_type": "no_match", "notes": ""}
        ]
        root = _make_root(tmp_path, mappings)
        conn = _make_db(tmp_path)
        _norm.sync_all_from_json(conn, str(root))
        row = conn.execute(
            "SELECT jira_fix_version, match_type FROM release_mapping WHERE ipp_release='BIOS TBD'"
        ).fetchone()
        assert row is not None
        assert row[0] is None
        assert row[1] == "no_match"
        conn.close()

    def test_idempotent_multiple_runs(self, tmp_path):
        """Calling sync_all_from_json twice doesn't create duplicate rows."""
        mappings = [
            {"ipp_release": "October 2026", "jira_fix_version": "2026.Oct",
             "match_type": "auto", "notes": ""}
        ]
        root = _make_root(tmp_path, mappings)
        conn = _make_db(tmp_path)
        _norm.sync_all_from_json(conn, str(root))
        _norm.sync_all_from_json(conn, str(root))
        count = conn.execute(
            "SELECT COUNT(*) FROM release_mapping WHERE ipp_release='October 2026'"
        ).fetchone()[0]
        assert count == 1
        conn.close()

    def test_quarterly_rule_applied_is_set(self, tmp_path):
        """Auto entries that match the quarterly normalization rule get rule_applied='quarterly'."""
        mappings = [
            {"ipp_release": "Q3 Aug 2026", "jira_fix_version": "2026.Q3.Aug",
             "match_type": "auto", "notes": ""}
        ]
        root = _make_root(tmp_path, mappings)
        conn = _make_db(tmp_path)
        _norm.sync_all_from_json(conn, str(root))
        row = conn.execute(
            "SELECT rule_applied FROM release_mapping WHERE ipp_release='Q3 Aug 2026'"
        ).fetchone()
        assert row[0] == "quarterly"
        conn.close()
