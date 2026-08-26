import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "program_ops" / "scripts"))
sys.path.insert(0, str(_ROOT / "shared" / "scripts"))

import shared_lib  # noqa: E402
from program_ops_brief import main  # noqa: E402

_MIGRATIONS = _ROOT / "shared" / "migrations"


def _make_root(tmp_path: Path) -> Path:
    db_dir = tmp_path / "shared" / "db"
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / "reporting.db"))
    shared_lib.run_migrations(conn, _MIGRATIONS)
    conn.execute(
        "UPDATE program_ops_config SET scope_releases = ?, active = 1",
        (json.dumps(["October 2026"]),),
    )
    conn.commit()
    conn.close()
    (tmp_path / "program_ops" / "outputs").mkdir(parents=True)
    (tmp_path / "orchestrator" / "manifests").mkdir(parents=True)
    return tmp_path


class TestProgramOpsBriefMain:
    def test_no_api_key_writes_payload(self, tmp_path):
        root = _make_root(tmp_path)
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            rc = main(["--root", str(root)])
        assert rc in (0, 2)
        payload = root / "program_ops" / "outputs" / "program_ops_payload_latest.json"
        assert payload.exists()
        data = json.loads(payload.read_text())
        assert "releases" in data
        assert "generated_at" in data

    def test_dry_run_writes_nothing(self, tmp_path):
        root = _make_root(tmp_path)
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            rc = main(["--root", str(root), "--dry-run"])
        assert rc == 0
        assert not (root / "program_ops" / "outputs" / "program_ops_payload_latest.json").exists()
        assert not (root / "orchestrator" / "manifests" / "program_ops_brief_manifest.json").exists()

    def test_inactive_config_exits_zero_no_payload(self, tmp_path):
        root = _make_root(tmp_path)
        db = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE program_ops_config SET active = 0")
        conn.commit()
        conn.close()
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            rc = main(["--root", str(root)])
        assert rc == 0
        assert not (root / "program_ops" / "outputs" / "program_ops_payload_latest.json").exists()

    def test_manifest_written_on_success(self, tmp_path):
        root = _make_root(tmp_path)
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            main(["--root", str(root)])
        manifest = root / "orchestrator" / "manifests" / "program_ops_brief_manifest.json"
        assert manifest.exists()
        data = json.loads(manifest.read_text())
        assert data["step_id"] == "program_ops_brief"
        assert data["status"] in ("OK", "DEGRADED")
