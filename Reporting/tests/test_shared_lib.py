"""test_shared_lib.py — Unit tests for Reporting/shared/scripts/shared_lib.py.

Covers all public utilities: path helpers, text/token utilities, date/datetime
parsers, hashing, and JSON I/O.  No network, no SQLite file required.
"""

import json
import os
import sqlite3
from datetime import datetime, timezone

import pytest
import shared_lib

# ── safe_token ──────────────────────────────────────────────────────────────

class TestSafeToken:
    def test_lowercase_and_slugify(self):
        assert shared_lib.safe_token("Hello World") == "hello_world"

    def test_special_chars_become_underscores(self):
        assert shared_lib.safe_token("foo/bar-baz.qux") == "foo_bar_baz_qux"

    def test_consecutive_separators_collapsed(self):
        assert shared_lib.safe_token("foo  --  bar") == "foo_bar"

    def test_leading_trailing_separators_stripped(self):
        assert shared_lib.safe_token("  _foo_ ") == "foo"

    def test_empty_string_returns_unknown(self):
        assert shared_lib.safe_token("") == "unknown"

    def test_none_returns_unknown(self):
        assert shared_lib.safe_token(None) == "unknown"

    def test_numbers_preserved(self):
        assert shared_lib.safe_token("release-2026-10") == "release_2026_10"

    def test_already_clean(self):
        assert shared_lib.safe_token("sw_bios") == "sw_bios"


# ── sha256_str ───────────────────────────────────────────────────────────────

class TestSha256Str:
    def test_returns_hex_string(self):
        result = shared_lib.sha256_str("hello")
        assert isinstance(result, str)
        assert len(result) == 64
        assert all(c in "0123456789abcdef" for c in result)

    def test_deterministic(self):
        assert shared_lib.sha256_str("test") == shared_lib.sha256_str("test")

    def test_different_inputs_differ(self):
        assert shared_lib.sha256_str("a") != shared_lib.sha256_str("b")

    def test_empty_string(self):
        # SHA-256 of empty string is well-known
        assert shared_lib.sha256_str("") == (
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        )


# ── parse_date_str ───────────────────────────────────────────────────────────

class TestParseDateStr:
    @pytest.mark.parametrize("raw, expected", [
        ("05/20/24",              "2024-05-20"),
        ("05/20/2024",            "2024-05-20"),
        ("2024-05-20",            "2024-05-20"),
        ("20/05/2024",            "2024-05-20"),
        ("May 20, 2024",          "2024-05-20"),
        ("2024-05-20T08:00:00",   "2024-05-20"),  # Smartsheet Start/End Date export
                                                   # style (unsuffixed ISO datetime) —
                                                   # regression test for the bug found
                                                   # 2026-08-18 (OPS-1 hygiene review):
                                                   # this shape silently returned None
                                                   # for ~98% of live IPP rows.
    ])
    def test_valid_formats(self, raw, expected):
        assert shared_lib.parse_date_str(raw) == expected

    def test_empty_returns_none(self):
        assert shared_lib.parse_date_str("") is None

    def test_none_returns_none(self):
        assert shared_lib.parse_date_str(None) is None

    def test_unparseable_returns_none(self):
        assert shared_lib.parse_date_str("not-a-date") is None

    def test_whitespace_stripped(self):
        assert shared_lib.parse_date_str("  2024-05-20  ") == "2024-05-20"


# ── parse_datetime_str ───────────────────────────────────────────────────────

class TestParseDatetimeStr:
    @pytest.mark.parametrize("raw, expected", [
        ("08/04/26 3:43 PM",       "2026-08-04T15:43:00Z"),
        ("08/04/2026 3:43 PM",     "2026-08-04T15:43:00Z"),
        ("2026-08-04T15:43:00Z",   "2026-08-04T15:43:00Z"),
        ("2026-08-04T15:43:00",    "2026-08-04T15:43:00Z"),
        ("2026-08-04 15:43:00",    "2026-08-04T15:43:00Z"),
    ])
    def test_valid_formats(self, raw, expected):
        assert shared_lib.parse_datetime_str(raw) == expected

    def test_date_only_gets_midnight(self):
        result = shared_lib.parse_datetime_str("2026-08-04")
        assert result == "2026-08-04T00:00:00Z"

    def test_empty_returns_none(self):
        assert shared_lib.parse_datetime_str("") is None

    def test_none_returns_none(self):
        assert shared_lib.parse_datetime_str(None) is None

    def test_unparseable_returns_none(self):
        assert shared_lib.parse_datetime_str("garbage") is None


# ── utc_stamp ────────────────────────────────────────────────────────────────

class TestUtcStamp:
    def test_format(self):
        result = shared_lib.utc_stamp()
        assert len(result) == 16  # YYYYMMDDTHHMMSSZ
        assert result.endswith("Z")
        assert result[8] == "T"

    def test_accepts_explicit_datetime(self):
        dt = datetime(2026, 8, 17, 14, 30, 0, tzinfo=timezone.utc)
        assert shared_lib.utc_stamp(dt) == "20260817T143000Z"


# ── utc_now ──────────────────────────────────────────────────────────────────

class TestUtcNow:
    def test_returns_aware_datetime(self):
        result = shared_lib.utc_now()
        assert isinstance(result, datetime)
        assert result.tzinfo is not None
        assert result.tzinfo == timezone.utc


# ── path helpers ─────────────────────────────────────────────────────────────

class TestPathHelpers:
    def test_get_reporting_root_strips_one_level(self, tmp_path):
        source_root = tmp_path / "JIRA"
        source_root.mkdir()
        result = shared_lib.get_reporting_root(str(source_root))
        assert result == str(tmp_path)

    def test_get_db_path_points_to_shared_db(self, tmp_path):
        source_root = tmp_path / "JIRA"
        source_root.mkdir()
        db_path = shared_lib.get_db_path(str(source_root))
        expected = os.path.join(str(tmp_path), "shared", "db", "reporting.db")
        assert db_path == expected

    def test_ensure_shared_db_dir_creates_dirs(self, tmp_path):
        source_root = tmp_path / "JIRA"
        source_root.mkdir()
        db_path = shared_lib.ensure_shared_db_dir(str(source_root))
        assert os.path.isdir(os.path.dirname(db_path))


# ── JSON I/O ─────────────────────────────────────────────────────────────────

class TestJsonIO:
    def test_write_json_creates_file(self, tmp_path):
        path = str(tmp_path / "out" / "data.json")
        shared_lib.write_json(path, {"key": "value", "num": 42})
        assert os.path.isfile(path)

    def test_write_json_round_trip(self, tmp_path):
        path = str(tmp_path / "data.json")
        payload = {"a": 1, "b": [1, 2, 3], "c": None}
        shared_lib.write_json(path, payload)
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        assert loaded == payload

    def test_load_json_config_valid(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text('{"x": 10}', encoding="utf-8")
        result = shared_lib.load_json_config(str(path))
        assert result == {"x": 10}

    def test_load_json_config_bom(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_bytes(b'\xef\xbb\xbf{"bom": true}')
        result = shared_lib.load_json_config(str(path))
        assert result == {"bom": True}

    def test_load_json_config_missing_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            shared_lib.load_json_config(str(tmp_path / "nope.json"))


# ── open_db ───────────────────────────────────────────────────────────────────

class TestOpenDb:
    def test_returns_connection(self, tmp_path):
        db_path = str(tmp_path / "test.db")
        conn = shared_lib.open_db(db_path)
        assert isinstance(conn, sqlite3.Connection)
        conn.close()

    def test_wal_mode_enabled(self, tmp_path):
        db_path = str(tmp_path / "test.db")
        conn = shared_lib.open_db(db_path)
        row = conn.execute("PRAGMA journal_mode;").fetchone()
        conn.close()
        assert row[0] == "wal"


# ── register_data_source ─────────────────────────────────────────────────────

class TestRegisterDataSource:
    def test_creates_table_and_row(self, tmp_path):
        db_path = str(tmp_path / "test.db")
        conn = shared_lib.open_db(db_path)
        shared_lib.register_data_source(conn, "jira", "JIRA Pipeline")
        row = conn.execute(
            "SELECT source_id, label FROM data_source WHERE source_id='jira'"
        ).fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "jira"
        assert row[1] == "JIRA Pipeline"

    def test_upsert_updates_label(self, tmp_path):
        db_path = str(tmp_path / "test.db")
        conn = shared_lib.open_db(db_path)
        shared_lib.register_data_source(conn, "jira", "Old Label")
        shared_lib.register_data_source(conn, "jira", "New Label")
        row = conn.execute(
            "SELECT label FROM data_source WHERE source_id='jira'"
        ).fetchone()
        conn.close()
        assert row[0] == "New Label"


# ── get_model / get_model_for_raid_verdict ────────────────────────────────────

class TestGetModel:
    """Tests for AI model registry helpers.

    These tests patch the internal cache so they work whether or not
    shared/config/ai_models.json exists on the current machine.
    """

    def _inject_config(self, cfg: dict):
        """Replace the module-level cache with a controlled dict."""
        shared_lib._AI_MODELS_CACHE = cfg

    def teardown_method(self, _method):
        """Reset cache after each test so tests don't bleed into each other."""
        shared_lib._AI_MODELS_CACHE = None

    def test_get_model_known_task(self):
        self._inject_config({
            "tasks": {
                "brief_generation": {"model": "claude-sonnet-5", "description": "..."},
                "extraction":       {"model": "claude-haiku-4-5-20251001", "description": "..."},
            }
        })
        assert shared_lib.get_model("brief_generation") == "claude-sonnet-5"
        assert shared_lib.get_model("extraction")       == "claude-haiku-4-5-20251001"

    def test_get_model_unknown_task_returns_fallback(self):
        self._inject_config({"tasks": {}})
        assert shared_lib.get_model("nonexistent_task") == "claude-haiku-4-5-20251001"

    def test_get_model_custom_fallback(self):
        self._inject_config({"tasks": {}})
        assert shared_lib.get_model("nonexistent_task", fallback="my-model") == "my-model"

    def test_get_model_empty_config(self):
        self._inject_config({})
        # Should not raise; returns fallback
        result = shared_lib.get_model("brief_generation")
        assert isinstance(result, str)

    def test_get_model_for_raid_verdict_escalate(self):
        self._inject_config({
            "tasks": {
                "escalation_scoring": {"model": "claude-opus-5"},
                "brief_generation":   {"model": "claude-sonnet-5"},
            },
            "raid_verdict_routing": {
                "ESCALATE_TO_CCB": "escalation_scoring",
                "CCB_AWARENESS":   "brief_generation",
            },
        })
        assert shared_lib.get_model_for_raid_verdict("ESCALATE_TO_CCB") == "claude-opus-5"

    def test_get_model_for_raid_verdict_awareness(self):
        self._inject_config({
            "tasks": {
                "escalation_scoring": {"model": "claude-opus-5"},
                "brief_generation":   {"model": "claude-sonnet-5"},
            },
            "raid_verdict_routing": {
                "ESCALATE_TO_CCB": "escalation_scoring",
                "CCB_AWARENESS":   "brief_generation",
            },
        })
        assert shared_lib.get_model_for_raid_verdict("CCB_AWARENESS") == "claude-sonnet-5"

    def test_get_model_for_raid_verdict_unknown_falls_back_to_brief_generation(self):
        self._inject_config({
            "tasks": {
                "brief_generation": {"model": "claude-sonnet-5"},
            },
            "raid_verdict_routing": {},
        })
        assert shared_lib.get_model_for_raid_verdict("SOME_UNKNOWN_VERDICT") == "claude-sonnet-5"

    def test_get_model_for_raid_verdict_empty_string(self):
        self._inject_config({
            "tasks": {
                "brief_generation": {"model": "claude-sonnet-5"},
            },
            "raid_verdict_routing": {},
        })
        # Empty verdict → falls to brief_generation
        assert shared_lib.get_model_for_raid_verdict("") == "claude-sonnet-5"

    def test_live_config_loads_when_file_present(self):
        """If ai_models.json exists on disk, all expected task names must resolve."""
        # Force the cache to re-load from disk
        shared_lib._AI_MODELS_CACHE = None
        for task in ("extraction", "brief_generation", "escalation_scoring", "per_release_insight"):
            result = shared_lib.get_model(task)
            assert isinstance(result, str) and result, f"get_model({task!r}) returned empty/None"
