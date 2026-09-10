"""tests/test_meeting_minutes_fetch.py — Unit tests for meeting_minutes_fetch.py"""
from __future__ import annotations

import json
import sys
import tempfile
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
    def test_reads_watermark_file_when_present(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            wf = tmp / "fetch_watermark.json"
            wf.write_text(json.dumps({"watermark_date": "2026-09-01T00:00:00Z"}), encoding="utf-8")
            inputs_dir = tmp / "inputs"
            inputs_dir.mkdir()
            result = _resolve_watermark(inputs_dir, wf)
            assert result == datetime(2026, 9, 1, tzinfo=timezone.utc)

    def test_uses_newest_mtime_on_first_run(self):
        import os
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            inputs_dir = tmp / "inputs"
            inputs_dir.mkdir()
            old = inputs_dir / "8-1 Old Meeting.html"
            new = inputs_dir / "9-1 New Meeting.html"
            old.write_text("<html/>", encoding="utf-8")
            new.write_text("<html/>", encoding="utf-8")
            os.utime(old, (1_000_000, 1_000_000))
            os.utime(new, (2_000_000, 2_000_000))
            wf = tmp / "fetch_watermark.json"
            result = _resolve_watermark(inputs_dir, wf)
            assert result == datetime.fromtimestamp(2_000_000, tz=timezone.utc)

    def test_returns_epoch_when_no_files_and_no_watermark(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            inputs_dir = tmp / "inputs"
            inputs_dir.mkdir()
            wf = tmp / "fetch_watermark.json"
            result = _resolve_watermark(inputs_dir, wf)
            assert result == datetime(1970, 1, 1, tzinfo=timezone.utc)


class TestSaveWatermark:
    def test_writes_json_with_expected_keys(self):
        with tempfile.TemporaryDirectory() as td:
            wf = Path(td) / "fetch_watermark.json"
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


from unittest.mock import MagicMock, patch  # noqa: E402

from meeting_minutes_fetch import (  # noqa: E402
    _find_section,
    _get_new_pages,
)

_NB_XML = """<?xml version="1.0"?>
<one:Notebooks xmlns:one="http://schemas.microsoft.com/office/onenote/2013/onenote">
  <one:Notebook name="Sherwin Williams BIOS BTO" ID="NB-001">
    <one:Section name="Client Meetings" ID="SEC-001"/>
    <one:Section name="Leadership" ID="SEC-002"/>
  </one:Notebook>
  <one:Notebook name="Other Notebook" ID="NB-002"/>
</one:Notebooks>"""

_PAGE_XML = """<?xml version="1.0"?>
<one:Section xmlns:one="http://schemas.microsoft.com/office/onenote/2013/onenote"
             name="Client Meetings" ID="SEC-001">
  <one:Page name="9-10 BIOS Program Ops Update" ID="PAGE-001"
            dateTime="2026-09-10T14:30:00.000Z"/>
  <one:Page name="9-8 BIOS Leadership Meeting" ID="PAGE-002"
            dateTime="2026-09-08T09:00:00.000Z"/>
  <one:Page name="8-20 Old Meeting" ID="PAGE-003"
            dateTime="2026-08-20T10:00:00.000Z"/>
</one:Section>"""


def _make_onenote_mock():
    mock = MagicMock()
    mock.GetHierarchy.side_effect = lambda node_id, scope, _: (
        _NB_XML if node_id == "" else _PAGE_XML
    )
    return mock


class TestFindSection:
    def test_returns_ids_for_known_section(self):
        onenote = _make_onenote_mock()
        nb_id, sec_id = _find_section(onenote, "Sherwin Williams BIOS BTO", ["Client Meetings"])
        assert nb_id == "NB-001"
        assert sec_id == "SEC-001"

    def test_exits_when_notebook_not_found(self):
        onenote = _make_onenote_mock()
        try:
            _find_section(onenote, "Nonexistent Notebook", ["Client Meetings"])
            assert False, "should have exited"
        except SystemExit as exc:
            assert exc.code == 1

    def test_exits_when_section_not_found(self):
        onenote = _make_onenote_mock()
        try:
            _find_section(onenote, "Sherwin Williams BIOS BTO", ["Missing Section"])
            assert False, "should have exited"
        except SystemExit as exc:
            assert exc.code == 1

    def test_matches_first_section_name_in_list(self):
        onenote = _make_onenote_mock()
        _, sec_id = _find_section(
            onenote, "Sherwin Williams BIOS BTO", ["Missing", "Client Meetings"]
        )
        assert sec_id == "SEC-001"


class TestGetNewPages:
    def test_filters_pages_newer_than_watermark(self):
        onenote = _make_onenote_mock()
        watermark = datetime(2026, 9, 1, tzinfo=timezone.utc)
        pages = _get_new_pages(onenote, "SEC-001", watermark)
        assert len(pages) == 2
        assert all(p["dt"] > watermark for p in pages)

    def test_returns_empty_when_all_pages_old(self):
        onenote = _make_onenote_mock()
        watermark = datetime(2026, 9, 11, tzinfo=timezone.utc)
        pages = _get_new_pages(onenote, "SEC-001", watermark)
        assert pages == []

    def test_page_dict_has_required_keys(self):
        onenote = _make_onenote_mock()
        watermark = datetime(2026, 9, 9, tzinfo=timezone.utc)
        pages = _get_new_pages(onenote, "SEC-001", watermark)
        assert len(pages) == 1
        assert {"id", "name", "dateTime", "dt"} <= pages[0].keys()
