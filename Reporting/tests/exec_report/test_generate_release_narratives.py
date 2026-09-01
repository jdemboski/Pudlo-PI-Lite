"""Tests for generate_release_narratives() in generate_structural_findings.py."""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

# Matches the ACTUAL hub cache structure (update dict nested inside entry)
HUB_CACHE = {
    "aug_2026_key": {
        "release": "August 2026",
        "health_code": "G",
        "health_label": "On Track",
        "update": {
            "at_risk": [],
            "accomplished": ["Phase 2 testing closed"],
            "actions": ["Complete UAT sign-off by Aug 28"],
            "key_ask": "Complete UAT sign-off by Aug 28",
        },
    },
    "nov_2026_key": {
        "release": "November 2026",
        "health_code": "R",
        "health_label": "At Risk",
        "update": {
            "at_risk": [
                "Training milestone stalled — no sub-task movement in 14 days",
                "SCADA dependency unresolved; cascades into Coil readiness",
            ],
            "accomplished": ["Partial Lot Yield foundation delivered"],
            "actions": ["Confirm BDEV-64715 resolution date before UAT opens"],
            "key_ask": "Confirm BDEV-64715 resolution date before UAT opens",
        },
    },
}

MOCK_HEADLINE = "Scope absorbed without velocity loss — Nov window now load-bearing for Q1 2027"


def _make_root(tmp_path: Path, cache: dict) -> Path:
    output_dir = tmp_path / "exec_report" / "outputs" / "release_pages"
    output_dir.mkdir(parents=True)
    (output_dir / ".hub_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    return tmp_path


def test_generate_release_narratives_writes_headlines(tmp_path):
    from exec_report.scripts.generate_structural_findings import generate_release_narratives

    root = _make_root(tmp_path, HUB_CACHE)

    mock_result = MagicMock()
    mock_result.ok = True
    mock_result.content = MOCK_HEADLINE

    with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
        narratives = generate_release_narratives(root, run_id="test-run")

    assert "August 2026" in narratives
    assert "November 2026" in narratives
    assert narratives["November 2026"]["headline"] == MOCK_HEADLINE
    assert narratives["November 2026"]["at_risk_bullets"] == HUB_CACHE["nov_2026_key"]["update"]["at_risk"]
    assert narratives["November 2026"]["key_ask"] == HUB_CACHE["nov_2026_key"]["update"]["key_ask"]


def test_generate_release_narratives_headline_null_on_ai_failure(tmp_path):
    from exec_report.scripts.generate_structural_findings import generate_release_narratives

    root = _make_root(tmp_path, HUB_CACHE)

    mock_result = MagicMock()
    mock_result.ok = False
    mock_result.content = ""

    with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
        narratives = generate_release_narratives(root, run_id="test-run")

    assert narratives["November 2026"]["headline"] is None


def test_generate_release_narratives_returns_empty_when_no_cache(tmp_path):
    from exec_report.scripts.generate_structural_findings import generate_release_narratives
    # No hub cache file — should return {}
    narratives = generate_release_narratives(tmp_path, run_id="test-run")
    assert narratives == {}


import json as _json
import sqlite3 as _sqlite3
import tempfile as _tempfile
import shutil as _shutil


def _make_root_with_features(releases: list) -> Path:
    root = Path(_tempfile.mkdtemp())
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True)
    conn = _sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT PRIMARY KEY, summary TEXT,
            active_flag INTEGER DEFAULT 1, extras_json TEXT DEFAULT '{}'
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, issue_type TEXT, fix_version_name TEXT,
            client TEXT, account TEXT, status_class TEXT
        );
        CREATE TABLE release_mapping (ipp_release TEXT, jira_fix_version TEXT,
            client TEXT, account TEXT);
        CREATE TABLE cs_jira_release_pressure (
            ipp_release TEXT, client TEXT, account TEXT,
            features_total INTEGER, features_done INTEGER, features_done_pct REAL,
            features_late_stage INTEGER, bugs_critical_open INTEGER,
            cr_open INTEGER, raid_escalated INTEGER, run_ts TEXT
        );
        CREATE TABLE cross_source_qualification_latest (
            ipp_release TEXT, client TEXT, account TEXT, signal TEXT,
            ipp_completion_pct REAL, jira_done_pct REAL, delta_pct REAL, ipp_at_risk INTEGER
        );
    """)
    for rel in releases:
        slug = rel.replace(" ", "_")
        conn.execute(
            "INSERT INTO issue_current VALUES (?,?,1,?)",
            [f"BIOS-{slug}-1", f"ERP Core Functionality for {rel}", _json.dumps({"Custom field (Product Line)": "Finance"})]
        )
        conn.execute(
            "INSERT INTO issue_fix_version VALUES (?,?,?,?,?,?)",
            [f"BIOS-{slug}-1", "Feature", f"{slug}_FV", "SW", "BIOS", "done"]
        )
        conn.execute("INSERT INTO release_mapping VALUES (?,?,?,?)", [rel, f"{slug}_FV", "SW", "BIOS"])
    conn.commit()
    conn.close()
    cache = {rel: {"release": rel, "health_label": "On Track", "update": {"at_risk": [], "accomplished": [], "actions": []}} for rel in releases}
    pages = root / "exec_report" / "outputs" / "release_pages"
    pages.mkdir(parents=True)
    (pages / ".hub_cache.json").write_text(_json.dumps(cache), encoding="utf-8")
    return root


def test_generate_release_narratives_adds_bvb_key():
    root = _make_root_with_features(["November 2026"])
    try:
        mock_result = MagicMock()
        mock_result.ok = True
        mock_result.content = '["Streamlines AP invoice processing", "Enables real-time lot yield tracking"]'
        with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
            from exec_report.scripts.generate_structural_findings import generate_release_narratives
            result = generate_release_narratives(root)
        narr = result.get("November 2026", {})
        assert "business_value_bullets" in narr
        assert isinstance(narr["business_value_bullets"], list)
    finally:
        _shutil.rmtree(root, ignore_errors=True)


def test_generate_release_narratives_bvb_empty_on_ai_failure():
    root = _make_root_with_features(["November 2026"])
    try:
        mock_result = MagicMock()
        mock_result.ok = False
        mock_result.content = ""
        with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
            from exec_report.scripts.generate_structural_findings import generate_release_narratives
            result = generate_release_narratives(root)
        narr = result.get("November 2026", {})
        assert narr.get("business_value_bullets") == []
        assert narr.get("release_summary_bullets") == []
        assert narr.get("feature_product_map") == {}
    finally:
        _shutil.rmtree(root, ignore_errors=True)


def test_generate_release_narratives_headline_null_when_too_long(tmp_path):
    from exec_report.scripts.generate_structural_findings import generate_release_narratives

    root = _make_root(tmp_path, HUB_CACHE)

    mock_result = MagicMock()
    mock_result.ok = True
    # 21 words — exceeds the 20-word limit enforced by the generation prompt
    mock_result.content = (
        "one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty twentyone"
    )

    with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
        narratives = generate_release_narratives(root, run_id="test-run")

    # Headline over 20 words must be suppressed to None
    assert narratives["November 2026"]["headline"] is None
