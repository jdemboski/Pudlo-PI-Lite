"""Tests for POST /api/releases/intelligence and GET /api/data/release-narratives."""
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

# Ensure Reporting/ is on sys.path so platform_server imports work
_REPORTING = Path(__file__).resolve().parent.parent.parent
if str(_REPORTING) not in sys.path:
    sys.path.insert(0, str(_REPORTING))

from fastapi.testclient import TestClient  # noqa: E402

import platform_server as ps  # noqa: E402

HUB_CACHE = {
    "nov_2026_key": {
        "release": "November 2026",
        "health_code": "R",
        "health_label": "At Risk",
        "update": {
            "at_risk": ["Training milestone stalled — no sub-task movement"],
            "accomplished": ["Lot Yield foundation delivered"],
            "actions": ["Escalate BDEV-64715 to PMO"],
            "key_ask": "Escalate BDEV-64715 to PMO",
        },
        "raid_esc": 2,
    }
}

MOCK_AI_RESPONSE = json.dumps({
    "action_items": [
        {
            "severity": "critical",
            "text": "PMO decision on BDEV-64715 required before UAT opens",
            "owner": "PMO",
            "deadline": "this week"
        }
    ],
    "notable_changes": [
        {
            "text": "November training milestone shows no visible sub-task movement",
            "impact": "high"
        }
    ]
})


def _make_root() -> Path:
    return Path(tempfile.mkdtemp())


def _setup_root(root: Path) -> None:
    """Create minimum file structure platform_server expects."""
    pages_dir = root / "exec_report" / "outputs" / "release_pages"
    pages_dir.mkdir(parents=True)
    (pages_dir / ".hub_cache.json").write_text(json.dumps(HUB_CACHE), encoding="utf-8")
    # _INTELLIGENCE_REL = "exec_report/outputs/payloads/intelligence_latest.json"
    intel_dir = root / "exec_report" / "outputs" / "payloads"
    intel_dir.mkdir(parents=True, exist_ok=True)
    intel = {
        "release_narratives": {
            "November 2026": {
                "headline": "Test headline",
                "at_risk_bullets": [],
                "key_ask": None,
            }
        }
    }
    (intel_dir / "intelligence_latest.json").write_text(json.dumps(intel), encoding="utf-8")


def _get_client(root: Path) -> TestClient:
    """Create a TestClient via create_app so root is properly closed over."""
    return TestClient(ps.create_app(root), raise_server_exceptions=False)


def test_intelligence_endpoint_returns_action_items():
    root = _make_root()
    try:
        _setup_root(root)
        ps._intel_cache.clear()

        mock_result = MagicMock()
        mock_result.ok = True
        mock_result.content = MOCK_AI_RESPONSE

        with patch("platform_server.ai_call", return_value=mock_result):
            client = _get_client(root)
            resp = client.post(
                "/api/releases/intelligence",
                json={"focus": [], "signals": [], "question": None}
            )

        assert resp.status_code == 200
        body = resp.json()
        assert "action_items" in body
        assert "notable_changes" in body
        assert "as_of" in body
        assert isinstance(body["action_items"], list)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_intelligence_endpoint_parses_fenced_json():
    root = _make_root()
    try:
        _setup_root(root)
        ps._intel_cache.clear()

        mock_result = MagicMock()
        mock_result.ok = True
        mock_result.content = f"```json\n{MOCK_AI_RESPONSE}\n```"

        with patch("platform_server.ai_call", return_value=mock_result):
            client = _get_client(root)
            resp = client.post(
                "/api/releases/intelligence",
                json={"focus": [], "signals": [], "question": None}
            )

        assert resp.status_code == 200
        body = resp.json()
        assert len(body["action_items"]) == 1
        assert body["action_items"][0]["text"] == "PMO decision on BDEV-64715 required before UAT opens"
        assert body["action_items"][0]["owner"] == "PMO"
        assert len(body["notable_changes"]) == 1
        assert body["notable_changes"][0]["text"] == "November training milestone shows no visible sub-task movement"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_parse_ai_json_content_salvages_action_sections_when_visualizations_truncate():
    raw = """```json
{
  "action_items": [
    {"severity": "critical", "text": "Do the thing", "owner": "PMO", "deadline": "2026-08-29"}
  ],
  "notable_changes": [
    {"text": "Something changed", "impact": "high"}
  ],
  "visualizations": {
    "November 2026": {
      "type": "dependency_flow",
      "caption": "cut off
```"""

    parsed = ps._parse_ai_json_content(raw)

    assert len(parsed["action_items"]) == 1
    assert parsed["action_items"][0]["owner"] == "PMO"
    assert len(parsed["notable_changes"]) == 1
    assert parsed["visualizations"] == {}
def test_intelligence_endpoint_empty_when_no_data():
    root = _make_root()
    try:
        _setup_root(root)
        ps._intel_cache.clear()

        mock_result = MagicMock()
        mock_result.ok = True
        mock_result.content = json.dumps({"action_items": [], "notable_changes": []})

        with patch("platform_server.ai_call", return_value=mock_result):
            client = _get_client(root)
            resp = client.post(
                "/api/releases/intelligence",
                json={"focus": [], "signals": [], "question": None}
            )

        assert resp.status_code == 200
        assert resp.json()["action_items"] == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_intelligence_endpoint_cached_on_second_call():
    root = _make_root()
    try:
        _setup_root(root)
        ps._intel_cache.clear()

        mock_result = MagicMock()
        mock_result.ok = True
        mock_result.content = MOCK_AI_RESPONSE

        with patch("platform_server.ai_call", return_value=mock_result) as mock_ai:
            client = _get_client(root)
            client.post(
                "/api/releases/intelligence",
                json={"focus": [], "signals": [], "question": None}
            )
            resp2 = client.post(
                "/api/releases/intelligence",
                json={"focus": [], "signals": [], "question": None}
            )

        # Second call should be cached — ai_call called only once
        assert mock_ai.call_count == 1
        assert resp2.json().get("cached") is True
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_build_intel_context_flat_cache(tmp_path):
    """_build_intel_context must find at_risk when cache uses flat structure (no 'update' nesting)."""
    import json

    cache = {
        "nov_key": {
            "release": "November 2026",
            "health_code": "R",
            "health_label": "At Risk",
            "at_risk": ["Training milestone stalled for 14 days"],
            "accomplished": ["Lot Yield foundation delivered"],
            "key_ask": "Escalate BDEV-64715 to PMO",
            "raid_esc": 1,
        }
    }
    pages_dir = tmp_path / "exec_report" / "outputs" / "release_pages"
    pages_dir.mkdir(parents=True)
    (pages_dir / ".hub_cache.json").write_text(json.dumps(cache), encoding="utf-8")

    import platform_server as ps
    ctx = ps._build_intel_context(tmp_path, focus=[], signals=[])

    assert "Training milestone" in ctx, f"at_risk text missing from context: {ctx}"
    assert "November 2026" in ctx


def test_release_narratives_endpoint():
    root = _make_root()
    try:
        _setup_root(root)
        ps._intel_cache.clear()

        # The endpoint serves from _load_release_narratives which reads
        # release_narratives_*_latest.json from release_pages dir.
        pages_dir = root / "exec_report" / "outputs" / "release_pages"
        narratives = {
            "November 2026": {
                "headline": "Test headline",
                "at_risk_bullets": [],
                "key_ask": None,
            }
        }
        (pages_dir / "release_narratives_sw_bios_bios_ipp_latest.json").write_text(
            json.dumps(narratives), encoding="utf-8"
        )

        client = _get_client(root)
        resp = client.get("/api/data/release-narratives")

        assert resp.status_code == 200
        body = resp.json()
        assert "November 2026" in body
        assert body["November 2026"]["headline"] == "Test headline"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_load_intelligence_sanitizes_headline_and_visibility_ktk(tmp_path):
    intel_dir = tmp_path / "exec_report" / "outputs" / "payloads"
    intel_dir.mkdir(parents=True)
    payload = {
        "headline": "November 2026 is the critical path: 64 overdue milestones, a 38.9-point IPP/JIRA gap, and unresolved executive escalations require board action this week.",
        "verdict_scope": "November 2026",
        "kpi_context": {"integrity_gaps": "Releases with planning/delivery discrepancy — see Delivery Overview"},
        "key_things_to_know": [
            {"severity": "warning", "text": "All releases lack plan-vs-delivery visibility (signals unknown), preventing early detection of schedule slippage."},
            {"severity": "critical", "text": "November 2026 release is severely bottlenecked in UAT with 94% of features stuck in testing."},
        ],
    }
    (intel_dir / "intelligence_latest.json").write_text(json.dumps(payload), encoding="utf-8")

    pages_dir = tmp_path / "exec_report" / "outputs" / "release_pages"
    pages_dir.mkdir(parents=True)
    narratives = {
        "November 2026": {
            "headline": "Unresolved P1 defects and formulation non-compliance risk cascading UAT delays that could jeopardize the November go-live trajectory."
        }
    }
    (pages_dir / "release_narratives_sw_bios_bios_ipp_latest.json").write_text(
        json.dumps(narratives), encoding="utf-8"
    )

    intel = ps._load_intelligence(tmp_path)

    assert intel["headline"] == narratives["November 2026"]["headline"]
    assert intel["kpi_context"]["integrity_gaps"].startswith("Delivery Overview highlights releases")
    assert len(intel["key_things_to_know"]) == 1
    assert "visibility" not in intel["key_things_to_know"][0]["text"].lower()


def test_load_intelligence_uses_embedded_release_narratives_for_headline(tmp_path):
    intel_dir = tmp_path / "exec_report" / "outputs" / "payloads"
    intel_dir.mkdir(parents=True)
    payload = {
        "headline": "November 2026 is the critical path: 64 overdue milestones, a 38.9-point IPP/JIRA gap, and unresolved executive escalations require board action this week.",
        "verdict_scope": "November 2026",
        "release_narratives": {
            "November 2026": {
                "headline": "Unresolved P1 defects and formulation non-compliance risk cascading UAT delays that could jeopardize the November go-live trajectory."
            }
        },
    }
    (intel_dir / "intelligence_latest.json").write_text(json.dumps(payload), encoding="utf-8")

    intel = ps._load_intelligence(tmp_path)

    assert intel["headline"] == payload["release_narratives"]["November 2026"]["headline"]


def test_intelligence_endpoint_returns_visualizations(tmp_path):
    """Intelligence endpoint must return visualizations dict keyed by release name."""
    import json
    from unittest.mock import MagicMock, patch

    pages_dir = tmp_path / "exec_report" / "outputs" / "release_pages"
    pages_dir.mkdir(parents=True)
    cache = {
        "nov": {
            "release": "November 2026",
            "health_code": "R",
            "health_label": "At Risk",
            "at_risk": ["Training stalled"],
            "accomplished": [],
            "key_ask": None,
            "raid_esc": 0,
        }
    }
    (pages_dir / ".hub_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    intel_dir = tmp_path / "exec_report" / "outputs"
    intel_dir.mkdir(parents=True, exist_ok=True)
    (intel_dir / "intelligence_latest.json").write_text("{}", encoding="utf-8")

    MOCK_RESPONSE = json.dumps({
        "action_items": [],
        "notable_changes": [],
        "visualizations": {
            "November 2026": {
                "type": "milestone_strip",
                "caption": "3 milestones remain before go-live",
                "data": {
                    "days_to_go": 68,
                    "milestones": [
                        {"label": "UAT", "days_remaining": 10, "status": "red"}
                    ]
                }
            }
        }
    })

    from fastapi.testclient import TestClient

    import platform_server as ps
    ps._intel_cache.clear()
    app = ps.create_app(tmp_path)
    client = TestClient(app)

    mock_result = MagicMock()
    mock_result.ok = True
    mock_result.content = MOCK_RESPONSE

    with patch("platform_server.ai_call", return_value=mock_result):
        resp = client.post("/api/releases/intelligence",
                           json={"focus": [], "signals": [], "question": None})

    assert resp.status_code == 200
    body = resp.json()
    assert "visualizations" in body
    assert "November 2026" in body["visualizations"]
    viz = body["visualizations"]["November 2026"]
    assert viz["type"] == "milestone_strip"
    assert "caption" in viz
    assert "data" in viz


def test_read_velocity_history_returns_floats(tmp_path):
    """_read_velocity_history must return list of floats from CSV, empty if no file."""
    import csv

    import platform_server as ps

    result = ps._read_velocity_history(tmp_path, "November 2026")
    assert result == []

    consumer_dir = tmp_path / "cross_source" / "outputs" / "consumer"
    consumer_dir.mkdir(parents=True)
    csv_path = consumer_dir / "qualification_history_20260825.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["run_date", "ipp_release", "signal", "ipp_completion_pct",
                    "jira_done_pct", "delta_pct", "ipp_at_risk"])
        for i, pct in enumerate([60.0, 63.0, 67.0, 71.0, 74.0]):
            w.writerow([f"2026-08-{20+i}", "November 2026", "significant_gap", pct, "", "", 0])

    result = ps._read_velocity_history(tmp_path, "November 2026", n=5)
    assert result == [60.0, 63.0, 67.0, 71.0, 74.0]


def test_read_velocity_history_aggregates_across_files(tmp_path):
    """_read_velocity_history must aggregate across multiple daily history files."""
    import csv

    import platform_server as ps

    consumer_dir = tmp_path / "cross_source" / "outputs" / "consumer"
    consumer_dir.mkdir(parents=True)

    # File 1: 3 entries
    csv1 = consumer_dir / "qualification_history_20260820.csv"
    with open(csv1, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["run_date", "ipp_release", "signal", "ipp_completion_pct",
                    "jira_done_pct", "delta_pct", "ipp_at_risk"])
        for i, pct in enumerate([60.0, 62.0, 64.0]):
            w.writerow([f"2026-08-{20+i}", "November 2026", "significant_gap", pct, "", "", 0])

    # File 2: 2 more entries (different dates)
    csv2 = consumer_dir / "qualification_history_20260823.csv"
    with open(csv2, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["run_date", "ipp_release", "signal", "ipp_completion_pct",
                    "jira_done_pct", "delta_pct", "ipp_at_risk"])
        for i, pct in enumerate([66.0, 68.0]):
            w.writerow([f"2026-08-{23+i}", "November 2026", "significant_gap", pct, "", "", 0])

    result = ps._read_velocity_history(tmp_path, "November 2026", n=5)
    assert result == [60.0, 62.0, 64.0, 66.0, 68.0], f"Expected aggregated points, got {result}"


def _make_root_with_feature_db() -> Path:
    root = Path(tempfile.mkdtemp())
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT PRIMARY KEY,
            summary TEXT,
            priority TEXT,
            active_flag INTEGER DEFAULT 1,
            extras_json TEXT DEFAULT '{}'
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, issue_type TEXT, status TEXT,
            status_class TEXT, fix_version_name TEXT,
            client TEXT, account TEXT
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT,
            client TEXT, account TEXT
        );
        INSERT INTO issue_current VALUES
            ('BIOS-100','Lot Yield Foundation','P1',1,'{"Custom field (Product Line)":"Manufacturing"}'),
            ('BIOS-101','AP Invoice Automation','P2',1,'{}');
        INSERT INTO issue_fix_version VALUES
            ('BIOS-100','Feature','Done','done','Nov2026','SW','BIOS'),
            ('BIOS-101','Feature','In Progress','in_progress','Nov2026','SW','BIOS');
        INSERT INTO release_mapping VALUES
            ('November 2026','Nov2026','SW','BIOS');
    """)
    conn.close()
    # Minimal hub_cache so create_app doesn't error
    pages = root / "exec_report" / "outputs" / "release_pages"
    pages.mkdir(parents=True)
    (pages / ".hub_cache.json").write_text("{}", encoding="utf-8")
    intel_dir = root / "exec_report" / "outputs" / "payloads"
    intel_dir.mkdir(parents=True)
    (intel_dir / "intelligence_latest.json").write_text("{}", encoding="utf-8")
    return root


def test_release_features_returns_features_for_release():
    root = _make_root_with_feature_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/release-features?release=November+2026")
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body, list)
        assert len(body) == 2
        keys = {r["issue_key"] for r in body}
        assert keys == {"BIOS-100", "BIOS-101"}
        bios100 = next(r for r in body if r["issue_key"] == "BIOS-100")
        assert bios100["product_line"] == "Manufacturing"
        assert body[0]["issue_key"] == "BIOS-100"   # done sorts first
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_release_features_empty_for_unknown_release():
    root = _make_root_with_feature_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/release-features?release=Fake+Release")
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_release_features_empty_when_no_db():
    root = Path(tempfile.mkdtemp())
    try:
        pages = root / "exec_report" / "outputs" / "release_pages"
        pages.mkdir(parents=True)
        (pages / ".hub_cache.json").write_text("{}", encoding="utf-8")
        intel = root / "exec_report" / "outputs" / "payloads"
        intel.mkdir(parents=True)
        (intel / "intelligence_latest.json").write_text("{}", encoding="utf-8")
        client = _get_client(root)
        resp = client.get("/api/data/release-features?release=November+2026")
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _make_root_with_milestone_db() -> Path:
    root = Path(tempfile.mkdtemp())
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript("""
        CREATE TABLE ss_ipp_row_current (
            row_id TEXT, client TEXT, account TEXT,
            activity TEXT, release TEXT, team_responsible TEXT,
            activity_owner TEXT, depth_level INTEGER, status TEXT,
            start_date TEXT, end_date TEXT, project_milestone TEXT,
            percent_complete REAL, flags TEXT, archive TEXT,
            jira_issue_keys_json TEXT
        );
        INSERT INTO ss_ipp_row_current VALUES
            ('R1','sw_bios','bios_ipp','SIT 2','November 2026','Dev Team',
             'Alice',2,'At Risk','2026-10-01','2026-10-15','SIT 2',
             40.0,'late',NULL,'[]'),
            ('R2','sw_bios','bios_ipp','UAT','November 2026','QA Team',
             'Bob',2,'Not Started','2026-10-16','2026-11-01','UAT',
             0.0,NULL,NULL,'["BIOS-100"]'),
            ('R3','sw_bios','bios_ipp','Task','November 2026','Dev Team',
             'Alice',3,'In Progress','2026-10-01','2026-10-10','SIT 2',
             50.0,NULL,NULL,'[]');
    """)
    conn.close()
    pages = root / "exec_report" / "outputs" / "release_pages"
    pages.mkdir(parents=True)
    (pages / ".hub_cache.json").write_text("{}", encoding="utf-8")
    intel = root / "exec_report" / "outputs" / "payloads"
    intel.mkdir(parents=True)
    (intel / "intelligence_latest.json").write_text("{}", encoding="utf-8")
    return root


def test_milestones_returns_depth2_only():
    root = _make_root_with_milestone_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/milestones?release=November+2026")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 2                        # depth_level=3 row excluded
        assert all(r["depth_level"] == 2 for r in body)
        assert body[0]["row_id"] == "R1"             # sorted by end_date ascending
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_milestones_empty_for_unknown_release():
    root = _make_root_with_milestone_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/milestones?release=Fake")
        assert resp.status_code == 200
        assert resp.json() == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _make_root_with_raid_db() -> Path:
    root = Path(tempfile.mkdtemp())
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    conn.executescript("""
        CREATE TABLE issue_current (
            issue_key TEXT PRIMARY KEY, issue_type TEXT, summary TEXT,
            status TEXT, priority TEXT, route_bucket TEXT,
            active_flag INTEGER DEFAULT 1, resolved_at TEXT
        );
        CREATE TABLE issue_fix_version (
            issue_key TEXT, issue_type TEXT, fix_version_name TEXT,
            client TEXT, account TEXT
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT,
            client TEXT, account TEXT
        );
        CREATE TABLE raid_hygiene_finding (
            issue_key TEXT, client TEXT, account TEXT,
            pov_text TEXT
        );
        INSERT INTO issue_current VALUES
            ('BIOS-200','RAID - Risk','Training scope unclear','Open','P1','raid',1,NULL),
            ('BIOS-201','RAID - Action','Escalate vendor contract','Closed','P2','raid',0,
             date('now','-5 days')),
            ('BIOS-202','Change Request','Add new payroll module','Open','P2','change',1,NULL),
            ('BIOS-203','RAID - Risk','Old closed issue','Closed','P3','raid',0,
             date('now','-60 days'));
        INSERT INTO issue_fix_version VALUES
            ('BIOS-200','RAID - Risk','Nov2026','SW','BIOS'),
            ('BIOS-201','RAID - Action','Nov2026','SW','BIOS'),
            ('BIOS-202','Change Request','Nov2026','SW','BIOS'),
            ('BIOS-203','RAID - Risk','Nov2026','SW','BIOS');
        INSERT INTO release_mapping VALUES
            ('November 2026','Nov2026','SW','BIOS');
        INSERT INTO raid_hygiene_finding VALUES
            ('BIOS-200','SW','BIOS','Training scope gap creates delivery risk for Q4.');
    """)
    conn.close()
    pages = root / "exec_report" / "outputs" / "release_pages"
    pages.mkdir(parents=True)
    (pages / ".hub_cache.json").write_text("{}", encoding="utf-8")
    intel = root / "exec_report" / "outputs" / "payloads"
    intel.mkdir(parents=True)
    (intel / "intelligence_latest.json").write_text("{}", encoding="utf-8")
    return root


def test_release_raid_returns_active_and_recent_closed():
    root = _make_root_with_raid_db()
    try:
        client = _get_client(root)
        resp = client.get("/api/data/release-raid?release=November+2026")
        assert resp.status_code == 200
        body = resp.json()
        assert "raid" in body and "crs" in body
        raid_keys = {r["issue_key"] for r in body["raid"]}
        assert "BIOS-200" in raid_keys       # active
        assert "BIOS-201" in raid_keys       # closed within 30 days
        assert "BIOS-203" not in raid_keys   # too old (60 days)
        bios200 = next(r for r in body["raid"] if r["issue_key"] == "BIOS-200")
        assert bios200["pov_text"] == "Training scope gap creates delivery risk for Q4."
        assert len(body["crs"]) == 1
        assert body["crs"][0]["issue_key"] == "BIOS-202"
    finally:
        shutil.rmtree(root, ignore_errors=True)
