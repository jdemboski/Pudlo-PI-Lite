"""tests/test_hr_section_mapper.py — Unit tests for hr_section_mapper.py.

Coverage
--------
TestSafeId              — _safe_id slug conversion (5 tests)
TestDiscoverSections    — discover_sections core logic (10 tests)
TestMissingTable        — graceful handling when ss_ipp_row_current absent (1 test)
TestMissingReleaseMap   — sections generated without JIRA fix_versions (1 test)
TestBuildConfig         — build_config skeleton merge (3 tests)
TestMain                — CLI main() integration (4 tests)
                                                Total = 24
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

# ---------------------------------------------------------------------------
# Bootstrap: add shared/scripts + health_report/scripts onto sys.path
# ---------------------------------------------------------------------------

_TESTS_DIR = Path(__file__).parent
_REPORTING_ROOT = _TESTS_DIR.parent

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
sys.path.insert(0, str(_REPORTING_ROOT / "health_report" / "scripts"))

from hr_section_mapper import (  # noqa: E402
    _safe_id,
    build_config,
    discover_sections,
    main,
)

# ---------------------------------------------------------------------------
# Helpers: in-memory DB factories
# ---------------------------------------------------------------------------

_REQUIRED_FIELDS = {
    "id",
    "label",
    "enabled",
    "section_type",
    "leader",
    "ipp_release_filter",
    "ipp_team_filter",
    "jira_fix_versions",
    "jira_components",
    "nl_scope_description",
    "nl_scope_resolved",
}


def _make_db() -> sqlite3.Connection:
    """Return an in-memory connection with no tables."""
    return sqlite3.connect(":memory:")


def _make_full_db(
    releases: list[tuple],
    mappings: list[tuple] | None = None,
) -> sqlite3.Connection:
    """Create an in-memory DB with ss_ipp_row_current (and optionally release_mapping).

    Args:
        releases: list of (release, team_responsible, archive) tuples
        mappings: list of (ipp_release, jira_fix_version, match_type) tuples
    """
    conn = _make_db()
    conn.execute(
        """
        CREATE TABLE ss_ipp_row_current (
            id              TEXT PRIMARY KEY,
            release         TEXT,
            team_responsible TEXT,
            depth_level     INTEGER,
            status          TEXT,
            archive         TEXT
        )
        """
    )
    for i, (release, team, archive) in enumerate(releases):
        conn.execute(
            "INSERT INTO ss_ipp_row_current (id, release, team_responsible, archive) VALUES (?, ?, ?, ?)",
            (f"row-{i}", release, team, archive),
        )

    if mappings is not None:
        conn.execute(
            """
            CREATE TABLE release_mapping (
                ipp_release      TEXT,
                jira_fix_version TEXT,
                match_type       TEXT
            )
            """
        )
        for ipp_release, jira_fix_version, match_type in mappings:
            conn.execute(
                "INSERT INTO release_mapping VALUES (?, ?, ?)",
                (ipp_release, jira_fix_version, match_type),
            )

    conn.commit()
    return conn


# ===========================================================================
# TestSafeId
# ===========================================================================

class TestSafeId:

    def test_spaces_become_underscores(self):
        assert _safe_id("My Release 2026") == "my_release_2026"

    def test_hyphens_become_underscores(self):
        assert _safe_id("2026-NOAMCoil") == "2026_noamcoil"

    def test_special_chars_stripped(self):
        assert _safe_id("Release (v1.0)") == "release_v10"

    def test_already_clean(self):
        assert _safe_id("bios_core") == "bios_core"

    def test_mixed(self):
        assert _safe_id("BIOS – Core Team") == "bios__core_team"


# ===========================================================================
# TestDiscoverSections — core logic
# ===========================================================================

class TestDiscoverSections:

    def _standard_db(self) -> sqlite3.Connection:
        """Two releases, two teams; Team-B spans both releases."""
        return _make_full_db(
            releases=[
                ("Release 2026.Oct", "Team-A", None),
                ("Release 2026.Oct", "Team-B", None),
                ("Release 2026.Dec", "Team-B", None),
                ("Release 2026.Dec", "Team-C", None),
                ("Archived Release", "Team-A", "Yes"),   # archived → excluded
            ],
            mappings=[
                ("Release 2026.Oct", "2026.Oct", "exact"),
                ("Release 2026.Dec", "2026.Dec", "exact"),
            ],
        )

    def test_returns_list(self):
        conn = self._standard_db()
        sections = discover_sections(conn)
        assert isinstance(sections, list)

    def test_correct_number_of_sections(self):
        """Expect 2 release sections + 1 workstream (Team-B spans 2 releases)."""
        conn = self._standard_db()
        sections = discover_sections(conn)
        release_secs = [s for s in sections if s["section_type"] == "release"]
        ws_secs = [s for s in sections if s["section_type"] == "workstream"]
        assert len(release_secs) == 2
        assert len(ws_secs) == 1

    def test_no_duplicate_ids(self):
        conn = self._standard_db()
        sections = discover_sections(conn)
        ids = [s["id"] for s in sections]
        assert len(ids) == len(set(ids))

    def test_release_section_jira_fix_versions(self):
        conn = self._standard_db()
        sections = discover_sections(conn)
        release_map = {s["ipp_release_filter"][0]: s for s in sections if s["section_type"] == "release"}
        assert release_map["Release 2026.Oct"]["jira_fix_versions"] == ["2026.Oct"]
        assert release_map["Release 2026.Dec"]["jira_fix_versions"] == ["2026.Dec"]

    def test_all_required_fields_present(self):
        conn = self._standard_db()
        sections = discover_sections(conn)
        for section in sections:
            missing = _REQUIRED_FIELDS - set(section.keys())
            assert not missing, f"Section {section.get('id')} missing fields: {missing}"

    def test_workstream_section_ipp_team_filter(self):
        conn = self._standard_db()
        sections = discover_sections(conn)
        ws = [s for s in sections if s["section_type"] == "workstream"]
        assert len(ws) == 1
        assert ws[0]["ipp_team_filter"] == ["Team-B"]
        assert ws[0]["ipp_release_filter"] == []
        assert ws[0]["jira_fix_versions"] == []

    def test_single_release_team_not_in_workstreams(self):
        """Team-A and Team-C each appear in only one release → no workstream section."""
        conn = self._standard_db()
        sections = discover_sections(conn)
        ws_teams = [s["ipp_team_filter"][0] for s in sections if s["section_type"] == "workstream"]
        assert "Team-A" not in ws_teams
        assert "Team-C" not in ws_teams

    def test_archived_releases_excluded(self):
        conn = self._standard_db()
        sections = discover_sections(conn)
        release_labels = [s["label"] for s in sections if s["section_type"] == "release"]
        assert "Archived Release" not in release_labels

    def test_pending_archive_excluded(self):
        conn = _make_full_db(
            releases=[
                ("Active Release", "Team-X", None),
                ("Pending Release", "Team-X", "Pending"),
            ],
        )
        sections = discover_sections(conn)
        labels = [s["label"] for s in sections]
        assert "Pending Release" not in labels

    def test_section_enabled_by_default(self):
        conn = self._standard_db()
        sections = discover_sections(conn)
        assert all(s["enabled"] is True for s in sections)


# ===========================================================================
# TestMissingTable — graceful handling
# ===========================================================================

class TestMissingTable:

    def test_returns_empty_list_when_ipp_table_absent(self):
        """discover_sections returns [] when ss_ipp_row_current doesn't exist."""
        conn = _make_db()
        result = discover_sections(conn)
        assert result == []


# ===========================================================================
# TestMissingReleaseMap — sections without JIRA fix_versions
# ===========================================================================

class TestMissingReleaseMap:

    def test_sections_generated_without_jira_versions(self):
        """When release_mapping table is absent, jira_fix_versions is []."""
        conn = _make_full_db(
            releases=[
                ("Release Alpha", "Team-X", None),
            ],
            mappings=None,  # no release_mapping table
        )
        sections = discover_sections(conn)
        release_secs = [s for s in sections if s["section_type"] == "release"]
        assert len(release_secs) == 1
        assert release_secs[0]["jira_fix_versions"] == []


# ===========================================================================
# TestBuildConfig
# ===========================================================================

class TestBuildConfig:

    def test_sections_embedded(self):
        sections = [{"id": "test", "label": "Test"}]
        config = build_config(sections)
        assert config["sections"] == sections

    def test_skeleton_fields_present(self):
        config = build_config([])
        assert "program" in config
        assert "cadence" in config
        assert "raid_filter" in config
        assert "generation" in config
        assert "_comment" in config

    def test_skeleton_not_mutated_across_calls(self):
        """build_config should not mutate the module-level skeleton."""
        build_config([{"id": "s1"}])
        build_config([{"id": "s2"}])
        config1 = build_config([{"id": "s1"}])
        config2 = build_config([{"id": "s2"}])
        assert config1["sections"] != config2["sections"]


# ===========================================================================
# TestMain — CLI integration
# ===========================================================================

class TestMain:

    def _make_temp_root(
        self,
        releases: list[tuple],
        mappings: list[tuple] | None = None,
    ) -> str:
        """Create a temp Reporting/ directory with a seeded reporting.db."""
        tmpdir = tempfile.mkdtemp()
        db_dir = os.path.join(tmpdir, "shared", "db")
        os.makedirs(db_dir)
        db_path = os.path.join(db_dir, "reporting.db")

        conn = _make_full_db(releases, mappings)
        # Persist in-memory DB to disk
        disk_conn = sqlite3.connect(db_path)
        for line in conn.iterdump():
            disk_conn.execute(line)
        disk_conn.commit()
        disk_conn.close()
        conn.close()
        return tmpdir

    def test_missing_db_returns_exit_1(self):
        tmpdir = tempfile.mkdtemp()
        result = main(["--root", tmpdir, "--dry-run"])
        assert result == 1

    def test_dry_run_prints_valid_json(self, capsys):
        root = self._make_temp_root(
            releases=[("Release A", "Team-X", None)],
            mappings=[("Release A", "A.fix", "exact")],
        )
        result = main(["--root", root, "--dry-run"])
        assert result == 0
        out = capsys.readouterr().out
        # Just try to parse the whole stdout minus log lines
        json_text = "\n".join(
            line for line in out.splitlines() if not line.startswith("[hr_section_mapper]")
        )
        config = json.loads(json_text)
        assert "sections" in config
        assert len(config["sections"]) >= 1

    def test_writes_file_to_default_path(self):
        root = self._make_temp_root(
            releases=[("Release B", "Team-Y", None)],
            mappings=[],
        )
        config_dir = os.path.join(root, "health_report", "config")
        os.makedirs(config_dir)
        out_path = os.path.join(config_dir, "health_report_config.json")

        result = main(["--root", root, "--output", out_path])
        assert result == 0
        assert os.path.isfile(out_path)
        with open(out_path, encoding="utf-8") as fh:
            config = json.load(fh)
        assert "sections" in config

    def test_missing_ipp_table_produces_placeholder_config(self, capsys):
        """main() exits 0 and uses placeholders when ss_ipp_row_current is absent."""
        tmpdir = tempfile.mkdtemp()
        db_dir = os.path.join(tmpdir, "shared", "db")
        os.makedirs(db_dir)
        # Create empty DB (no tables)
        conn = sqlite3.connect(os.path.join(db_dir, "reporting.db"))
        conn.close()

        result = main(["--root", tmpdir, "--dry-run"])
        assert result == 0
        out = capsys.readouterr().out
        json_text = "\n".join(
            line for line in out.splitlines() if not line.startswith("[hr_section_mapper]")
        )
        config = json.loads(json_text)
        # Placeholder sections have enabled=False
        assert any(s["id"] == "example_release" for s in config["sections"])
        assert any(s["id"] == "example_workstream" for s in config["sections"])
        assert all(s["enabled"] is False for s in config["sections"])
