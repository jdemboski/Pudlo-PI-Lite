from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))
import platform_server as ps


def _make_root() -> Path:
    return Path(tempfile.mkdtemp())


def _make_client(root: Path) -> TestClient:
    return TestClient(ps.create_app(root), raise_server_exceptions=True)


def _write_chat_config(
    root: Path,
    enabled: bool = True,
    allowed_data_domains: list[str] | None = None,
    max_context_rows: int = 25,
) -> None:
    cfg_dir = root / "platform_server" / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "enabled": enabled,
        "allowed_data_domains": allowed_data_domains or ["issues", "escalations", "decisions", "releases"],
        "response_style": "concise",
        "max_context_rows": max_context_rows,
        "max_turns": 4,
        "system_prompt_template": "You are a PI Enablement Lite assistant.",
        "freshness": {
            "enforce": True,
            "max_age_hours": 24,
            "block_on_parse_failure": True,
        },
    }
    (cfg_dir / "chat_config.json").write_text(json.dumps(cfg), encoding="utf-8")


def _seed_minimal_issue_db(root: Path, updated_at: str | None = None) -> None:
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "reporting.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE issue_current (
            issue_key TEXT,
            issue_type TEXT,
            status TEXT,
            priority TEXT,
            summary TEXT,
            assignee TEXT,
            updated_at TEXT,
            route_bucket TEXT,
            client TEXT,
            account TEXT,
            active_flag INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE issue_fix_version (
            issue_key TEXT,
            fix_version_name TEXT,
            client TEXT,
            account TEXT
        )"""
    )
    conn.execute(
        """INSERT INTO issue_current
           VALUES ('SW-1','Bug','In Progress','High','Login issue','Alex',?,'agile','SW','BIOS',1)""",
        (updated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"),),
    )
    conn.execute(
        "INSERT INTO issue_fix_version VALUES ('SW-1','R1','SW','BIOS')"
    )
    conn.commit()
    conn.close()


def _seed_many_issues(root: Path, n: int, updated_at: str | None = None) -> None:
    db_dir = root / "shared" / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "reporting.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE issue_current (
            issue_key TEXT,
            issue_type TEXT,
            status TEXT,
            priority TEXT,
            summary TEXT,
            assignee TEXT,
            updated_at TEXT,
            route_bucket TEXT,
            client TEXT,
            account TEXT,
            active_flag INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE issue_fix_version (
            issue_key TEXT,
            fix_version_name TEXT,
            client TEXT,
            account TEXT
        )"""
    )
    for i in range(1, n + 1):
        issue_key = f"SW-{i}"
        conn.execute(
            """INSERT INTO issue_current
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                issue_key,
                "Bug",
                "In Progress",
                "High",
                f"Issue {i}",
                "Alex",
                updated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                "agile",
                "SW",
                "BIOS",
                1,
            ),
        )
    conn.commit()
    conn.close()


def _seed_payload(root: Path) -> None:
    payload_dir = root / "exec_report" / "outputs" / "payloads"
    payload_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "escalation_radar": {"escalate_to_ccb": [{"issue_key": "SW-1"}], "ccb_awareness": []},
        "decisions_needed": {"open_decisions": [{"issue_key": "SW-2"}]},
        "release_health": {"releases": [{"release": "R1", "health": "amber", "completion_pct": 42}]},
    }
    (payload_dir / "exec_report_payload_20260825.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


class TestChatQueryRoute:
    def test_returns_disabled_payload_when_chat_is_off(self):
        root = _make_root()
        try:
            _write_chat_config(root, enabled=False)
            client = _make_client(root)
            resp = client.post("/api/chat/query", json={"prompt": "What changed?"})
            assert resp.status_code == 200
            data = resp.json()
            assert data.get("error") == "chat_disabled"
            assert data.get("available") is False
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_happy_path_returns_response_and_provenance(self, monkeypatch):
        root = _make_root()
        try:
            _write_chat_config(root, enabled=True)
            _seed_minimal_issue_db(root)
            _seed_payload(root)

            def _fake_ai_call(task, messages, system=None, **_kwargs):
                assert task == "platform_chat"
                assert messages and messages[-1].get("content")
                assert system
                return SimpleNamespace(content="Here is a grounded summary.")

            monkeypatch.setattr(ps, "_ai_call", _fake_ai_call)
            client = _make_client(root)
            resp = client.post(
                "/api/chat/query",
                json={"prompt": "Summarize R1", "domains": ["issues", "escalations"], "release_filters": ["R1"]},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data.get("available") is True
            assert data.get("response") == "Here is a grounded summary."
            prov = data.get("provenance", {})
            assert set(prov.get("domains_consulted", [])) == {"issues", "escalations"}
            assert prov.get("source_counts", {}).get("issues", 0) >= 1
            assert prov.get("source_counts", {}).get("escalations", 0) >= 1
            assert "source_timestamps" in prov
            assert "escalations" in prov.get("source_timestamps", {})
            assert data.get("session_id")
            assert data.get("turn_count") == 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_balanced_budget_keeps_multi_domain_coverage(self, monkeypatch):
        root = _make_root()
        try:
            _write_chat_config(
                root,
                enabled=True,
                allowed_data_domains=["issues", "escalations", "decisions"],
                max_context_rows=3,
            )
            _seed_many_issues(root, n=20)
            _seed_payload(root)

            def _fake_ai_call(task, messages, system=None, **_kwargs):
                assert task == "platform_chat"
                return SimpleNamespace(content="ok")

            monkeypatch.setattr(ps, "_ai_call", _fake_ai_call)
            client = _make_client(root)
            resp = client.post("/api/chat/query", json={"prompt": "Issue", "release_filters": []})
            assert resp.status_code == 200
            data = resp.json()
            prov = data.get("provenance", {})
            # Ensures issues don't consume entire budget when other domains are selected.
            assert prov.get("source_counts", {}).get("issues", 0) <= 1
            assert prov.get("source_counts", {}).get("escalations", 0) >= 1
            assert prov.get("source_counts", {}).get("decisions", 0) >= 1
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_multi_turn_session_reuses_context(self, monkeypatch):
        root = _make_root()
        try:
            _write_chat_config(root, enabled=True, allowed_data_domains=["escalations", "decisions"], max_context_rows=6)
            _seed_payload(root)
            captured = []

            def _fake_ai_call(task, messages, system=None, **_kwargs):
                captured.append(messages)
                return SimpleNamespace(content="ok")

            monkeypatch.setattr(ps, "_ai_call", _fake_ai_call)
            client = _make_client(root)
            r1 = client.post("/api/chat/query", json={"prompt": "First question"})
            assert r1.status_code == 200
            sid = r1.json().get("session_id")
            assert sid
            r2 = client.post("/api/chat/query", json={"prompt": "Follow-up question", "session_id": sid})
            assert r2.status_code == 200
            assert r2.json().get("turn_count") == 2
            # Second request should include prior user+assistant messages plus the new user message.
            assert len(captured) >= 2
            assert len(captured[-1]) >= 3
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_stale_data_blocks_query(self, monkeypatch):
        root = _make_root()
        try:
            _write_chat_config(root, enabled=True, allowed_data_domains=["issues"], max_context_rows=5)
            old_ts = "2020-01-01T00:00:00+00:00"
            _seed_many_issues(root, n=5, updated_at=old_ts)

            def _fake_ai_call(*_args, **_kwargs):
                return SimpleNamespace(content="should not run")

            monkeypatch.setattr(ps, "_ai_call", _fake_ai_call)
            client = _make_client(root)
            resp = client.post("/api/chat/query", json={"prompt": "Issue"})
            assert resp.status_code == 200
            data = resp.json()
            assert data.get("error") == "stale_data"
            assert data.get("available") is False
            assert "freshness" in data
            assert not data["freshness"]["ok"]
            assert "issues" in data["freshness"].get("stale_domains", [])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_ai_unavailable_returns_deterministic_fallback(self, monkeypatch):
        root = _make_root()
        try:
            _write_chat_config(root, enabled=True)

            def _unavailable(*_args, **_kwargs):
                raise ps.AIUnavailableError("offline")

            monkeypatch.setattr(ps, "_ai_call", _unavailable)
            client = _make_client(root)
            resp = client.post("/api/chat/query", json={"prompt": "Status?"})
            assert resp.status_code == 200
            data = resp.json()
            assert data.get("available") is False
            assert "temporarily unavailable" in data.get("response", "").lower()
        finally:
            shutil.rmtree(root, ignore_errors=True)
