"""hr_section_mapper.py — Auto-discover workstream sections from the live DB.

Queries the shared SQLite database and infers the best section configuration
for the Program Health Report.  Outputs a ready-to-use health_report_config.json
based on the actual data in the IPP (Smartsheet) and JIRA pipelines.

CLI
---
    python hr_section_mapper.py --root <Reporting/>
    python hr_section_mapper.py --root <Reporting/> --output <path>
    python hr_section_mapper.py --root <Reporting/> --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Shared-lib bootstrap
# ---------------------------------------------------------------------------

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shared" / "scripts"))
import shared_lib  # noqa: E402  (path must be inserted first)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SCRIPT_NAME = "hr_section_mapper"

_CONFIG_SKELETON: dict = {
    "_comment": (
        "Program Health Report — generation config. "
        "Auto-discovered by hr_section_mapper. Edit to refine coverage."
    ),
    "program": {"name": "BIOS", "client": "sw", "account": "bios"},
    "cadence": {
        "frequency": "biweekly",
        "anchor_weekday": 1,
        "window_days": 14,
        "last_cycle_date": None,
    },
    "areas_requiring_update": [],
    "resolution": {
        "confidence_threshold": 0.75,
        "cache_dir": "./manifests",
        "reresolve": "deltas_only",
    },
    "windows": {
        "report_date": "auto",
        "lookback": {"unit": "business_days", "value": 10},
        "lookahead": {"unit": "business_days", "value": 10},
        "milestone_horizon": {"unit": "business_days", "value": 30},
    },
    "field_map": {
        "ipp": {"release": "release", "team": "team_responsible"},
        "jira": {
            "fix_version": "fix_version_name",
            "issue_type": "issue_type",
            "status": "status",
            "priority": "priority",
            "updated_at": "updated_at",
            "due_date": "due_date",
            "resolved_at": "resolved_at",
            "business_unit": "Custom field (Business Unit)",
        },
        "raid": {
            "scope_fields": ["fix_version_name", "business_unit"],
            "type": "issue_type",
            "status": "status",
            "priority": "priority",
            "freshness": "updated_at",
            "due_date": "due_date",
        },
    },
    "sections": [],
    "raid_filter": {
        "include_types": ["Risk", "Issue", "Dependency"],
        "priority_in": ["High", "Critical"],
        "status_in": ["Open", "In Progress", "Escalated"],
        "exclude_status": ["Closed", "Resolved", "Rejected", "Done", "Cancelled", "Implemented"],
        "freshness": {"field": "updated_at", "within": {"unit": "business_days", "value": 30}},
        "sort": {"by": ["priority_rank", "due_date"]},
        "max_items": 5,
        "minimum_priority": "High",
        "max_per_section": 5,
    },
    "delivery_filter": {
        "issue_types": {"features": ["Story", "Feature", "Epic"], "bugs": ["Bug", "Defect"]},
        "delivered_status_in": ["Done", "Closed", "Resolved", "Fixed", "Implemented"],
        "delivered_date_field": "resolved_at",
        "window": "lookback",
        "scope": {"source": "manifest"},
        "group_by": ["workstream", "issue_class"],
        "metrics": ["count_delivered", "count_open_carryover"],
    },
    "generation": {
        "models": {
            "section_draft": "health_report_section",
            "exec_summary": "health_report_exec_summary",
        },
        "human_gates": {"red_rag_change": True, "exec_summary": True},
    },
}

# Placeholder sections used when the IPP table is missing (graceful fallback)
_PLACEHOLDER_SECTIONS = [
    {
        "id": "example_release",
        "label": "Example Release Section",
        "enabled": False,
        "section_type": "release",
        "leader": "",
        "ipp_release_filter": [],
        "ipp_team_filter": [],
        "jira_fix_versions": [],
        "jira_components": [],
        "nl_scope_description": "",
        "nl_scope_resolved": {},
    },
    {
        "id": "example_workstream",
        "label": "Example Workstream Section",
        "enabled": False,
        "section_type": "workstream",
        "leader": "",
        "ipp_release_filter": [],
        "ipp_team_filter": [],
        "jira_fix_versions": [],
        "jira_components": [],
        "nl_scope_description": "",
        "nl_scope_resolved": {},
    },
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _log(message: str) -> None:
    print(f"[{_SCRIPT_NAME}] {message}", flush=True)


def _safe_id(label: str) -> str:
    """Convert a label to a safe section ID: lowercase, spaces→underscore, strip non-alphanumeric-underscore."""
    return re.sub(r"[^a-z0-9_]", "", label.lower().replace(" ", "_").replace("-", "_"))


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    """Return True if *table_name* exists in the SQLite database."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _build_section(
    *,
    section_id: str,
    label: str,
    section_type: str,
    ipp_release_filter: list,
    ipp_team_filter: list,
    jira_fix_versions: list,
) -> dict:
    """Return a fully-populated section dict with all required fields."""
    return {
        "id": section_id,
        "label": label,
        "enabled": True,
        "section_type": section_type,
        "leader": "",
        "ipp_release_filter": ipp_release_filter,
        "ipp_team_filter": ipp_team_filter,
        "jira_fix_versions": jira_fix_versions,
        "jira_components": [],
        "nl_scope_description": "",
        "nl_scope_resolved": {},
    }


# ---------------------------------------------------------------------------
# Core discovery
# ---------------------------------------------------------------------------

def discover_sections(
    conn: sqlite3.Connection,
    client: str = "sw",   # reserved for future multi-engagement parameterisation
    account: str = "bios",  # reserved for future multi-engagement parameterisation
) -> list[dict]:
    """Query the live DB and return a list of section dicts.

    Args:
        conn:    Open SQLite connection (may be in-memory for tests).
        client:  Client identifier (used for future parameterisation).
        account: Account identifier (used for future parameterisation).

    Returns:
        List of section configuration dicts.  Empty list if ``ss_ipp_row_current``
        table does not exist (callers should detect this and use placeholders).
    """
    if not _table_exists(conn, "ss_ipp_row_current"):
        return []  # signal: table missing

    # ------------------------------------------------------------------
    # Release-level sections: use release_mapping as the primary source.
    # release_mapping is the curated IPP→JIRA truth table the whole platform
    # relies on (sentinel, qualify, dashboard).  ss_ipp_row_current is checked
    # only to flag whether live IPP milestone data is present for a release.
    # ------------------------------------------------------------------
    ipp_releases_with_data: set[str] = set()
    for (rel,) in conn.execute(
        "SELECT DISTINCT release FROM ss_ipp_row_current "
        "WHERE release IS NOT NULL AND release != '' "
        "AND (archive IS NULL OR archive NOT IN ('Yes', 'Pending'))"
    ).fetchall():
        ipp_releases_with_data.add(rel)

    release_sections: list[dict] = []
    if _table_exists(conn, "release_mapping"):
        mapping_rows = conn.execute(
            "SELECT ipp_release, jira_fix_version FROM release_mapping "
            "ORDER BY ipp_release"
        ).fetchall()
        for ipp_release, jira_fix_version in mapping_rows:
            if not ipp_release:
                continue
            # Skip releases with no JIRA mapping AND no IPP data — nothing to show
            has_jira = jira_fix_version is not None
            has_ipp = ipp_release in ipp_releases_with_data
            if not has_jira and not has_ipp:
                continue
            fix_versions = [jira_fix_version] if has_jira else []
            release_sections.append(
                _build_section(
                    section_id=_safe_id(ipp_release),
                    label=ipp_release,
                    section_type="release",
                    ipp_release_filter=[ipp_release],
                    ipp_team_filter=[],
                    jira_fix_versions=fix_versions,
                )
            )
            if not has_ipp:
                _log(f"NOTE: '{ipp_release}' has JIRA mapping but no current IPP data — included, IPP fields will be empty")
    else:
        # Fallback: use ss_ipp_row_current if release_mapping unavailable
        for (release,) in conn.execute(
            "SELECT DISTINCT release FROM ss_ipp_row_current "
            "WHERE release IS NOT NULL AND release != '' "
            "AND (archive IS NULL OR archive NOT IN ('Yes', 'Pending')) ORDER BY release"
        ).fetchall():
            release_sections.append(
                _build_section(
                    section_id=_safe_id(release),
                    label=release,
                    section_type="release",
                    ipp_release_filter=[release],
                    ipp_team_filter=[],
                    jira_fix_versions=[],
                )
            )

    # ------------------------------------------------------------------
    # Per-team release-count: how many distinct releases does each team span?
    # ------------------------------------------------------------------
    team_release_counts: dict[str, int] = {}
    tc_rows = conn.execute(
        """
        SELECT team_responsible, COUNT(DISTINCT release) AS release_count
        FROM ss_ipp_row_current
        WHERE team_responsible IS NOT NULL
          AND team_responsible != ''
          AND (archive IS NULL OR archive NOT IN ('Yes', 'Pending'))
        GROUP BY team_responsible
        """
    ).fetchall()
    for team, count in tc_rows:
        team_release_counts[team] = count

    # ------------------------------------------------------------------
    # Workstream-level sections (multi-release teams only)
    # ------------------------------------------------------------------
    team_rows = conn.execute(
        """
        SELECT DISTINCT team_responsible
        FROM ss_ipp_row_current
        WHERE team_responsible IS NOT NULL
          AND team_responsible != ''
          AND (archive IS NULL OR archive NOT IN ('Yes', 'Pending'))
        ORDER BY team_responsible
        """
    ).fetchall()

    workstream_sections: list[dict] = []
    for (team,) in team_rows:
        if not team:
            continue
        # Only include a workstream section when the team spans multiple releases
        if team_release_counts.get(team, 0) <= 1:
            continue
        workstream_sections.append(
            _build_section(
                section_id=_safe_id(f"ws_{team}"),
                label=f"Solution Workstream – {team}",
                section_type="workstream",
                ipp_release_filter=[],
                ipp_team_filter=[team],
                jira_fix_versions=[],
            )
        )

    return release_sections + workstream_sections


# ---------------------------------------------------------------------------
# Config builder
# ---------------------------------------------------------------------------

def build_config(sections: list[dict]) -> dict:
    """Merge discovered sections into the canonical config skeleton."""
    config = json.loads(json.dumps(_CONFIG_SKELETON))  # deep copy
    config["sections"] = sections
    return config


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _resolve_output_path(root: str, output: Optional[str]) -> str:
    if output:
        return os.path.abspath(output)
    return os.path.join(root, "health_report", "config", "health_report_config.json")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Auto-discover workstream sections for the Program Health Report."
    )
    parser.add_argument(
        "--root",
        required=True,
        metavar="<Reporting/>",
        help="Path to the Reporting/ directory.",
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="<path>",
        help="Where to write the config JSON. Defaults to health_report/config/health_report_config.json.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print to stdout instead of writing file.",
    )
    args = parser.parse_args(argv)

    root = os.path.abspath(args.root)
    db_path = os.path.join(root, "shared", "db", "reporting.db")

    if not os.path.isfile(db_path):
        _log(f"ERROR: database not found at {db_path}")
        return 1

    _log(f"Opening DB at {db_path}")
    conn = shared_lib.open_db(db_path)

    try:
        if not _table_exists(conn, "ss_ipp_row_current"):
            _log(
                "WARNING: ss_ipp_row_current table not found "
                "(Smartsheet pipeline not yet run). "
                "Generating placeholder config."
            )
            sections = _PLACEHOLDER_SECTIONS
        else:
            if not _table_exists(conn, "release_mapping"):
                _log(
                    "WARNING: release_mapping table not found "
                    "(cross-source enrichment not yet run). "
                    "Generating sections without JIRA fix_versions."
                )
            sections = discover_sections(conn)
            _log(f"Discovered {len(sections)} section(s).")

        config = build_config(sections)
        output_json = json.dumps(config, indent=2, ensure_ascii=False)

        if args.dry_run:
            print(output_json)
        else:
            out_path = _resolve_output_path(root, args.output)
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(output_json + "\n")
            _log(f"Config written to {out_path}")

    finally:
        conn.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
