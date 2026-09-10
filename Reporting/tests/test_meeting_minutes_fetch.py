"""tests/test_meeting_minutes_fetch.py — Unit tests for meeting_minutes_fetch.py"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

_TESTS_DIR = Path(__file__).parent
_REPORTING_ROOT = _TESTS_DIR.parent

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
sys.path.insert(0, str(_REPORTING_ROOT / "meeting_minutes" / "scripts"))

from meeting_minutes_fetch import (  # noqa: E402
    _derive_filename,
    _parse_onenote_dt,
    _resolve_watermark,
    _save_watermark,
)


class TestParseOnenoteDt:
    def test_parses_z_suffix(self):
        dt = _parse_onenote_dt("2026-09-10T14:30:00.000Z")
        assert dt == datetime(2026, 9, 10, 14, 30, 0, tzinfo=timezone.utc)

    def test_parses_no_milliseconds(self):
        dt = _parse_onenote_dt("2026-08-20T09:00:00Z")
        assert dt == datetime(2026, 8, 20, 9, 0, 0, tzinfo=timezone.utc)

    def test_result_is_utc(self):
        dt = _parse_onenote_dt("2026-09-01T00:00:00.000Z")
        assert dt.tzinfo == timezone.utc


class TestResolveWatermark:
    def test_reads_watermark_file_when_present(self, tmp_path):
        wf = tmp_path / "fetch_watermark.json"
        wf.write_text(json.dumps({"watermark_date": "2026-09-01T00:00:00Z"}), encoding="utf-8")
        inputs_dir = tmp_path / "inputs"
        inputs_dir.mkdir()
        result = _resolve_watermark(inputs_dir, wf)
        assert result == datetime(2026, 9, 1, tzinfo=timezone.utc)

    def test_uses_newest_mtime_on_first_run(self, tmp_path):
        inputs_dir = tmp_path / "inputs"
        inputs_dir.mkdir()
        old = inputs_dir / "8-1 Old Meeting.html"
        new = inputs_dir / "9-1 New Meeting.html"
        old.write_text("<html/>", encoding="utf-8")
        new.write_text("<html/>", encoding="utf-8")
        import os
        os.utime(old, (1_000_000, 1_000_000))
        os.utime(new, (2_000_000, 2_000_000))
        wf = tmp_path / "fetch_watermark.json"
        result = _resolve_watermark(inputs_dir, wf)
        assert result == datetime.fromtimestamp(2_000_000, tz=timezone.utc)

    def test_returns_epoch_when_no_files_and_no_watermark(self, tmp_path):
        inputs_dir = tmp_path / "inputs"
        inputs_dir.mkdir()
        wf = tmp_path / "fetch_watermark.json"
        result = _resolve_watermark(inputs_dir, wf)
        assert result == datetime(1970, 1, 1, tzinfo=timezone.utc)


class TestSaveWatermark:
    def test_writes_json_with_expected_keys(self, tmp_path):
        wf = tmp_path / "fetch_watermark.json"
        dt = datetime(2026, 9, 10, 14, 30, 0, tzinfo=timezone.utc)
        _save_watermark(wf, dt, fetched_count=3)
        data = json.loads(wf.read_text(encoding="utf-8"))
        assert data["watermark_date"] == "2026-09-10T14:30:00Z"
        assert data["pages_fetched_last_run"] == 3
        assert "last_fetch_at" in data


class TestDeriveFilename:
    def test_basic_case(self):
        assert _derive_filename("BIOS Program Ops Update", "2026-09-10T14:30:00.000Z") == \
               "9-10 BIOS Program Ops Update.html"

    def test_no_zero_padding_on_month(self):
        result = _derive_filename("Meeting", "2026-08-05T09:00:00.000Z")
        assert result.startswith("8-5 ")

    def test_strips_illegal_chars(self):
        result = _derive_filename('Test: A/B "Review" *?<>|\\', "2026-09-10T00:00:00.000Z")
        for ch in ['/', ':', '"', '*', '?', '<', '>', '|', '\\']:
            assert ch not in result

    def test_collapses_whitespace(self):
        result = _derive_filename("Too   Many   Spaces", "2026-09-10T00:00:00.000Z")
        assert "  " not in result
