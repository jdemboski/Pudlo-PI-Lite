from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "health_report" / "scripts"))

from hr_resolution import load_cached_manifest, resolve_release


def _make_reporting_root() -> Path:
    root = Path(tempfile.mkdtemp()) / "Reporting"
    (root / "shared" / "config").mkdir(parents=True)
    (root / "health_report" / "manifests").mkdir(parents=True)
    mapping = {
        "mappings": [
            {
                "ipp_release": "November 2025",
                "jira_fix_version": "2025.Nov",
                "match_type": "exact",
            },
            {
                "ipp_release": "November 2026",
                "jira_fix_version": "2026.Nov",
                "match_type": "exact",
            },
            {
                "ipp_release": "December 2026",
                "jira_fix_version": "2026.Dec",
                "match_type": "exact",
            },
        ]
    }
    (root / "shared" / "config" / "release_mapping.json").write_text(
        json.dumps(mapping),
        encoding="utf-8",
    )
    return root


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE ss_ipp_row_current (
            row_id TEXT PRIMARY KEY,
            release TEXT,
            team_responsible TEXT,
            archive TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE issue_current (
            issue_key TEXT PRIMARY KEY,
            issue_type TEXT,
            status TEXT,
            priority TEXT,
            updated_at TEXT,
            due_date TEXT,
            resolved_at TEXT,
            extras_json TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE issue_fix_version (
            issue_key TEXT,
            fix_version_name TEXT
        )
        """
    )
    conn.executemany(
        "INSERT INTO ss_ipp_row_current VALUES (?, ?, ?, ?)",
        [
            ("0", "November 2025", "Payments", ""),
            ("1", "November 2026", "Payments", ""),
            ("2", "December 2026", "Core", ""),
        ],
    )
    conn.execute(
        "INSERT INTO issue_current VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BIOS-1",
            "Feature",
            "Done",
            "High",
            "2026-11-01",
            "2026-11-05",
            "2026-11-03",
            json.dumps({"Custom field (Business Unit)": "Payments"}),
        ),
    )
    conn.execute(
        "INSERT INTO issue_fix_version VALUES (?, ?)",
        ("BIOS-1", "2026.Nov"),
    )
    conn.commit()
    return conn


def _cfg() -> dict:
    return {
        "resolution": {
            "confidence_threshold": 0.75,
            "cache_dir": "./manifests",
            "reresolve": "deltas_only",
        }
    }


def test_resolve_release_exact_match_confirms_and_caches():
    root = _make_reporting_root()
    conn = _make_db()
    manifest = resolve_release("November 2026", conn, root, _cfg())

    assert manifest["status"] == "confirmed"
    assert manifest["resolved"]["ipp_milestones"]["values"] == ["November 2026"]
    assert manifest["resolved"]["delivery"]["features"]["fix_version_in"] == ["2026.Nov"]
    cached = load_cached_manifest(root, _cfg(), "November 2026")
    assert cached is not None
    assert cached["anchor"] == "November 2026"


def test_resolve_release_date_anchor_prefers_release_scope_over_team_scope():
    root = _make_reporting_root()
    conn = _make_db()
    conn.execute("INSERT INTO ss_ipp_row_current VALUES (?, ?, ?, ?)", ("3", "Other Release", "November 2026", ""))
    conn.commit()

    manifest = resolve_release("November 2026 release", conn, root, _cfg())

    assert manifest["resolved"]["ipp_milestones"]["match_on"] == ["release"]
    assert manifest["resolved"]["ipp_milestones"]["values"] == ["November 2026"]


def test_resolve_release_ambiguous_anchor_routes_to_review_queue():
    root = _make_reporting_root()
    conn = _make_db()
    manifest = resolve_release("November", conn, root, _cfg())

    assert manifest["status"] == "pending"
    assert manifest["review_queue"]
    assert any("review" in item["reason"] or "confidence" in item["reason"] for item in manifest["review_queue"])


def test_resolve_release_delta_only_reuses_cached_manifest_when_sources_unchanged():
    root = _make_reporting_root()
    conn = _make_db()
    first = resolve_release("November 2026", conn, root, _cfg())
    second = resolve_release("November 2026", conn, root, _cfg())

    assert second["source_state"] == first["source_state"]
    assert second["resolved"] == first["resolved"]
