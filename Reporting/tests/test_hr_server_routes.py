"""tests/test_hr_server_routes.py — FastAPI TestClient tests for /api/health-report/* routes.

Coverage
--------
1. GET  /api/health-report/config         → 200, {} when no config file
2. PUT  /api/health-report/config         → 200, updated config when file exists
3. GET  /api/health-report/cycles         → 200, list (empty when no DB)
4. GET  /api/health-report/latest         → 200, {} when no output file
5. GET  /api/health-report/cycle/{id}     → 200, {} when payload not found
6. POST /api/health-report/cycle/.../review → 200, graceful when no DB
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

# Ensure Reporting/ is importable
sys.path.insert(0, str(Path(__file__).parent.parent))
from platform_server import create_app

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_root() -> Path:
    """Create a fresh temp directory as a Reporting/ root. Caller must clean up."""
    return Path(tempfile.mkdtemp())


def _make_client(root: Path) -> TestClient:
    app = create_app(root)
    return TestClient(app, raise_server_exceptions=True)


def _make_config_file(root: Path, content: dict | None = None) -> Path:
    cfg_dir = root / "health_report" / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "health_report_config.json"
    data = content or {
        "cadence": {"frequency": "weekly"},
        "sections": [],
        "raid_filter": {},
        "generation": {},
    }
    cfg_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return cfg_path


# ---------------------------------------------------------------------------
# 1. GET /api/health-report/config — returns {} when config is missing
# ---------------------------------------------------------------------------

class TestGetConfig:
    def test_returns_200_and_empty_dict_when_no_file(self):
        root = _make_root()
        try:
            client = _make_client(root)
            resp = client.get("/api/health-report/config")
            assert resp.status_code == 200
            assert resp.json() == {}
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_returns_config_content_when_file_exists(self):
        root = _make_root()
        try:
            _make_config_file(root, {"cadence": {"frequency": "daily"}})
            client = _make_client(root)
            resp = client.get("/api/health-report/config")
            assert resp.status_code == 200
            data = resp.json()
            assert data.get("cadence", {}).get("frequency") == "daily"
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# 2. PUT /api/health-report/config — merges allowed keys
# ---------------------------------------------------------------------------

class TestPutConfig:
    def test_returns_error_when_no_config_file(self):
        root = _make_root()
        try:
            client = _make_client(root)
            resp = client.put("/api/health-report/config", json={"cadence": {"frequency": "weekly"}})
            assert resp.status_code == 200
            assert "error" in resp.json()
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_updates_allowed_key_cadence(self):
        root = _make_root()
        try:
            _make_config_file(root, {
                "cadence": {"frequency": "monthly"},
                "sections": [],
                "raid_filter": {},
                "generation": {},
            })
            client = _make_client(root)
            resp = client.put("/api/health-report/config", json={"cadence": {"frequency": "weekly"}})
            assert resp.status_code == 200
            data = resp.json()
            assert "error" not in data
            assert data.get("cadence", {}).get("frequency") == "weekly"
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_ignores_unknown_keys(self):
        root = _make_root()
        try:
            _make_config_file(root, {"cadence": {}, "sections": [], "raid_filter": {}, "generation": {}})
            client = _make_client(root)
            resp = client.put("/api/health-report/config", json={"unknown_key": "should_be_ignored"})
            assert resp.status_code == 200
            data = resp.json()
            assert "unknown_key" not in data
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# 3. GET /api/health-report/cycles — returns list (empty when no DB)
# ---------------------------------------------------------------------------

class TestGetCycles:
    def test_returns_200_and_list(self):
        root = _make_root()
        try:
            client = _make_client(root)
            resp = client.get("/api/health-report/cycles")
            assert resp.status_code == 200
            assert isinstance(resp.json(), list)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_empty_list_when_no_db(self):
        root = _make_root()
        try:
            client = _make_client(root)
            resp = client.get("/api/health-report/cycles")
            assert resp.json() == []
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# 4. GET /api/health-report/latest — returns {} when no output file
# ---------------------------------------------------------------------------

class TestGetLatest:
    def test_returns_200_and_empty_dict_when_missing(self):
        root = _make_root()
        try:
            client = _make_client(root)
            resp = client.get("/api/health-report/latest")
            assert resp.status_code == 200
            assert resp.json() == {}
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_returns_content_when_file_exists(self):
        root = _make_root()
        try:
            out_dir = root / "health_report" / "outputs" / "latest"
            out_dir.mkdir(parents=True)
            payload = {"cycle_id": "c001", "sections": []}
            (out_dir / "health_report_latest.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )
            client = _make_client(root)
            resp = client.get("/api/health-report/latest")
            assert resp.status_code == 200
            assert resp.json().get("cycle_id") == "c001"
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# 5. GET /api/health-report/cycle/{cycle_id} — {} when payload missing
# ---------------------------------------------------------------------------

class TestGetCycleById:
    def test_returns_empty_dict_for_nonexistent_cycle(self):
        root = _make_root()
        try:
            client = _make_client(root)
            resp = client.get("/api/health-report/cycle/nonexistent")
            assert resp.status_code == 200
            assert resp.json() == {}
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_returns_payload_when_file_exists(self):
        root = _make_root()
        try:
            cycle_id = "c001"
            cycle_dir = root / "health_report" / "outputs" / "cycles" / cycle_id
            cycle_dir.mkdir(parents=True)
            payload = {"cycle_id": cycle_id, "score": 95}
            (cycle_dir / f"health_report_{cycle_id}_payload.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )
            client = _make_client(root)
            resp = client.get(f"/api/health-report/cycle/{cycle_id}")
            assert resp.status_code == 200
            assert resp.json().get("score") == 95
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# 6. POST /api/health-report/cycle/{id}/section/{id}/review — graceful without DB
# ---------------------------------------------------------------------------

class TestPostReview:
    def test_graceful_when_no_db(self):
        root = _make_root()
        try:
            client = _make_client(root)
            resp = client.post(
                "/api/health-report/cycle/c1/section/s1/review",
                json={"approved": True, "notes": "ok"},
            )
            assert resp.status_code == 200
            data = resp.json()
            # Without a DB, expect an error response (not a server crash)
            assert "error" in data
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_returns_status_when_db_has_table(self):
        root = _make_root()
        try:
            db_dir = root / "shared" / "db"
            db_dir.mkdir(parents=True)
            db_path = db_dir / "reporting.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE health_report_section (
                    cycle_id TEXT, section_id TEXT,
                    review_status TEXT, review_notes TEXT
                )"""
            )
            conn.execute(
                "INSERT INTO health_report_section VALUES ('c1','s1',NULL,NULL)"
            )
            conn.commit()
            conn.close()

            client = _make_client(root)
            resp = client.post(
                "/api/health-report/cycle/c1/section/s1/review",
                json={"approved": True, "notes": "looks good"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data.get("status") == "approved"
            assert data.get("cycle_id") == "c1"
            assert data.get("section_id") == "s1"
        finally:
            shutil.rmtree(root, ignore_errors=True)
