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


from unittest.mock import MagicMock  # noqa: E402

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
  <one:Page name="BIOS Program Ops Update" ID="PAGE-001"
            dateTime="2026-09-10T14:30:00.000Z"/>
  <one:Page name="BIOS Leadership Meeting" ID="PAGE-002"
            dateTime="2026-09-08T09:00:00.000Z"/>
  <one:Page name="Old Meeting" ID="PAGE-003"
            dateTime="2026-08-20T10:00:00.000Z"/>
</one:Section>"""


def _make_onenote_mock():
    mock = MagicMock()
    mock.GetHierarchy.side_effect = lambda node_id, scope, _: (
        _NB_XML if node_id == "" else _PAGE_XML
    )
    mock.GetPageContent.return_value = _MINIMAL_PAGE_XML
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


from meeting_minutes_fetch import _export_page, main  # noqa: E402


_MINIMAL_PAGE_XML = """<?xml version="1.0"?>
<one:Page xmlns:one="http://schemas.microsoft.com/office/onenote/2013/onenote"
          name="Test Meeting" ID="PAGE-001">
  <one:QuickStyleDef index="0" name="PageTitle" fontSize="20.0"/>
  <one:Outline>
    <one:OEChildren>
      <one:OE quickStyleIndex="0"><one:T>Test Meeting</one:T></one:OE>
      <one:OE><one:T>Some content</one:T></one:OE>
    </one:OEChildren>
  </one:Outline>
</one:Page>"""


class TestExportPage:
    def test_returns_true_on_success(self):
        with tempfile.TemporaryDirectory() as td:
            onenote = MagicMock()
            onenote.GetPageContent.return_value = _MINIMAL_PAGE_XML
            output_path = Path(td) / "9-10 Meeting.html"
            result = _export_page(onenote, "PAGE-001", output_path)
            assert result is True
            assert output_path.exists()
            onenote.GetPageContent.assert_called_once()

    def test_returns_false_on_com_error(self):
        with tempfile.TemporaryDirectory() as td:
            onenote = MagicMock()
            onenote.GetPageContent.side_effect = Exception("COM error")
            result = _export_page(onenote, "PAGE-001", Path(td) / "out.html")
            assert result is False


class TestMain:
    def _patch_connect(self, monkeypatch, root: Path):
        onenote = _make_onenote_mock()
        monkeypatch.setattr("meeting_minutes_fetch._connect_onenote", lambda: onenote)
        # Ensure config and dirs exist
        cfg_dir = root / "meeting_minutes" / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (root / "meeting_minutes" / "inputs").mkdir(parents=True, exist_ok=True)
        (root / "meeting_minutes" / "outputs").mkdir(parents=True, exist_ok=True)
        config = {
            "inputs": {"folder": "inputs", "file_pattern": "*.htm*"},
            "com_api": {
                "enabled": True,
                "notebook_name": "Sherwin Williams BIOS BTO",
                "section_names": ["Client Meetings"],
            },
        }
        (cfg_dir / "meeting_minutes_config.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        return onenote

    def test_dry_run_lists_pages_without_writing(self, monkeypatch, capsys):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._patch_connect(monkeypatch, root)
            # Set watermark before all pages so everything is "new"
            wf = root / "meeting_minutes" / "outputs" / "fetch_watermark.json"
            wf.write_text(
                json.dumps({"watermark_date": "2026-01-01T00:00:00Z"}), encoding="utf-8"
            )
            monkeypatch.setattr(sys, "argv", ["fetch", "--root", str(root), "--dry-run"])
            rc = main()
            assert rc == 0
            out = capsys.readouterr().out
            assert "DRY-RUN" in out
            # No HTML files written
            assert list((root / "meeting_minutes" / "inputs").glob("*.html")) == []

    def test_skips_existing_files(self, monkeypatch, capsys):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            onenote = self._patch_connect(monkeypatch, root)
            wf = root / "meeting_minutes" / "outputs" / "fetch_watermark.json"
            wf.write_text(
                json.dumps({"watermark_date": "2026-01-01T00:00:00Z"}), encoding="utf-8"
            )
            # Pre-create the file that would be derived from the most-recent page
            existing = root / "meeting_minutes" / "inputs" / "9-10 BIOS Program Ops Update.html"
            existing.write_text("<html/>", encoding="utf-8")
            monkeypatch.setattr(sys, "argv", ["fetch", "--root", str(root)])
            rc = main()
            out = capsys.readouterr().out
            assert rc == 0
            assert "Skipping" in out
            # GetPageContent was never called for the already-existing file
            for call in onenote.GetPageContent.call_args_list:
                assert "PAGE-001" not in str(call)
            # 2 non-skipped pages (PAGE-002 and PAGE-003) fetched via GetPageContent
            assert onenote.GetPageContent.call_count == 2

    def test_watermark_advances_even_when_all_pages_skipped(self, monkeypatch, capsys):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            onenote = self._patch_connect(monkeypatch, root)
            inputs_dir = root / "meeting_minutes" / "inputs"
            # Pre-create all three pages so every fetch is skipped
            for fname in [
                "9-10 BIOS Program Ops Update.html",
                "9-8 BIOS Leadership Meeting.html",
                "8-20 Old Meeting.html",
            ]:
                (inputs_dir / fname).write_text("<html/>", encoding="utf-8")
            wf = root / "meeting_minutes" / "outputs" / "fetch_watermark.json"
            wf.write_text(
                json.dumps({"watermark_date": "2026-01-01T00:00:00Z"}), encoding="utf-8"
            )
            monkeypatch.setattr(sys, "argv", ["fetch", "--root", str(root)])
            rc = main()
            assert rc == 0
            # Watermark must have advanced to the newest page's dateTime
            data = json.loads(wf.read_text(encoding="utf-8"))
            assert data["watermark_date"] == "2026-09-10T14:30:00Z"
