# OneNote COM Fetch — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a Stage 0 `meeting_minutes_fetch.py` script that pulls new meeting minutes pages from OneNote via Windows COM into `meeting_minutes/inputs/`, using a persisted date watermark so only pages newer than the existing baseline are fetched.

**Architecture:** A standalone fetch script connects to the running OneNote application via `pywin32` COM, walks the notebook hierarchy to the configured section, filters pages by a watermark date, and exports each new page as HTML using `onenote.Publish()`. The watermark is persisted as JSON so subsequent runs only pull new pages. The existing ingest → extract → brief pipeline is unchanged.

**Tech Stack:** Python 3.12+, `pywin32` (Windows COM), `xml.etree.ElementTree` (stdlib), `unittest.mock` (tests), `pytest`

**Spec:** `docs/superpowers/specs/2026-09-10-onenote-com-fetch-design.md`

## Global Constraints

- All scripts: `main() -> int` with `--root <Reporting/>` and `--dry-run` flags
- Logging prefix: `[meeting_minutes_fetch]`
- Exit codes: 0 = success (including "no new pages"), 1 = fatal error
- Upsert / idempotent: skip export if filename already exists in `inputs/`
- Never import `win32com` at module level — lazy import inside `_connect_onenote()` only
- Date prefix format: `{month}-{day}` no zero-padding (e.g. `9-10`, not `09-10`)
- Tests mock `_connect_onenote` directly — do not require `pywin32` installed in test env
- Test runner: `pytest tests/test_meeting_minutes_fetch.py -v` from `Reporting/`

---

## File Map

| Action | Path | Responsibility |
| --- | --- | --- |
| Create | `meeting_minutes/scripts/meeting_minutes_fetch.py` | Stage 0 fetch: watermark, COM nav, export loop, CLI |
| Create | `tests/test_meeting_minutes_fetch.py` | Unit tests — all COM calls mocked |
| Modify | `meeting_minutes/config/meeting_minutes_config.json` | Add `com_api` block |
| Modify | `requirements.txt` | Add `pywin32` |
| Modify | `orchestrator/config/orchestrator_config.json` | Add `meeting_minutes_fetch` step at order 0 |

---

### Task 1: Script scaffold + watermark + filename derivation

**Files:**
- Create: `meeting_minutes/scripts/meeting_minutes_fetch.py`
- Create: `tests/test_meeting_minutes_fetch.py`

**Interfaces:**
- Produces:
  - `_parse_onenote_dt(dt_str: str) -> datetime` — parses OneNote ISO 8601 string to UTC datetime
  - `_resolve_watermark(inputs_dir: Path, watermark_path: Path) -> datetime` — returns UTC datetime for page filter cutoff
  - `_save_watermark(watermark_path: Path, watermark_dt: datetime, fetched_count: int) -> None`
  - `_derive_filename(page_title: str, page_dt_str: str) -> str` — returns `"9-10 Title.html"`

- [ ] **Step 1: Write failing tests for watermark and filename helpers**

Create `Reporting/tests/test_meeting_minutes_fetch.py`:

```python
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
        import os, time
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
        result = _derive_filename('Test: A/B "Review"', "2026-09-10T00:00:00.000Z")
        assert "/" not in result
        assert ":" not in result
        assert '"' not in result

    def test_collapses_whitespace(self):
        result = _derive_filename("Too   Many   Spaces", "2026-09-10T00:00:00.000Z")
        assert "  " not in result
```

- [ ] **Step 2: Run tests to confirm they fail**

```
cd Reporting
pytest tests/test_meeting_minutes_fetch.py -v
```

Expected: `ModuleNotFoundError: No module named 'meeting_minutes_fetch'`

- [ ] **Step 3: Create `meeting_minutes/scripts/meeting_minutes_fetch.py` with the pure helpers**

```python
"""meeting_minutes_fetch.py — Stage 0: pull new OneNote pages into inputs/ via Windows COM."""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf-8", buffering=1)

_SCRIPTS_DIR = Path(__file__).parent
_MM_ROOT = _SCRIPTS_DIR.parent
_REPORTING_ROOT = _MM_ROOT.parent

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
import shared_lib  # noqa: E402

SCRIPT_NAME = "meeting_minutes_fetch"

_ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|]')


def _parse_onenote_dt(dt_str: str) -> datetime:
    """Parse OneNote dateTime attribute (ISO 8601, Z suffix) to UTC datetime."""
    s = dt_str.rstrip("Z").split(".")[0]
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def _resolve_watermark(inputs_dir: Path, watermark_path: Path) -> datetime:
    """Return UTC datetime cutoff for page filtering.

    Reads watermark_path if present; otherwise takes max mtime of existing
    .html/.htm files in inputs_dir.  Returns epoch when no files exist.
    """
    if watermark_path.exists():
        data = json.loads(watermark_path.read_text(encoding="utf-8"))
        return _parse_onenote_dt(data["watermark_date"])
    htm_files = list(inputs_dir.glob("*.html")) + list(inputs_dir.glob("*.htm"))
    if not htm_files:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    newest_mtime = max(f.stat().st_mtime for f in htm_files)
    return datetime.fromtimestamp(newest_mtime, tz=timezone.utc)


def _save_watermark(watermark_path: Path, watermark_dt: datetime, fetched_count: int) -> None:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = {
        "watermark_date": watermark_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_fetch_at": now_iso,
        "pages_fetched_last_run": fetched_count,
    }
    watermark_path.parent.mkdir(parents=True, exist_ok=True)
    watermark_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _derive_filename(page_title: str, page_dt_str: str) -> str:
    """Return filesystem-safe filename: '{M-D} {title}.html'."""
    dt = _parse_onenote_dt(page_dt_str)
    date_prefix = f"{dt.month}-{dt.day}"
    safe_title = _ILLEGAL_CHARS.sub("", page_title)
    safe_title = " ".join(safe_title.split())
    return f"{date_prefix} {safe_title}.html"
```

- [ ] **Step 4: Run tests — confirm they pass**

```
pytest tests/test_meeting_minutes_fetch.py -v
```

Expected: all 12 tests PASS.

- [ ] **Step 5: Commit**

```
git add meeting_minutes/scripts/meeting_minutes_fetch.py tests/test_meeting_minutes_fetch.py
git commit -m "feat(meeting-minutes): fetch script scaffold — watermark + filename helpers"
```

---

### Task 2: COM hierarchy navigation + page filtering

**Files:**
- Modify: `meeting_minutes/scripts/meeting_minutes_fetch.py`
- Modify: `tests/test_meeting_minutes_fetch.py`

**Interfaces:**
- Consumes: `_parse_onenote_dt` (Task 1)
- Produces:
  - `_connect_onenote() -> object` — returns live COM object or calls `sys.exit(1)`
  - `_find_section(onenote, notebook_name: str, section_names: list[str]) -> tuple[str, str]` — returns `(notebook_id, section_id)`
  - `_get_new_pages(onenote, section_id: str, watermark_dt: datetime) -> list[dict]` — each dict: `{id, name, dateTime, dt}`

- [ ] **Step 1: Write failing tests for COM navigation**

Append to `tests/test_meeting_minutes_fetch.py`:

```python
from unittest.mock import MagicMock, patch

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
```

- [ ] **Step 2: Run tests to confirm new tests fail**

```
pytest tests/test_meeting_minutes_fetch.py::TestFindSection tests/test_meeting_minutes_fetch.py::TestGetNewPages -v
```

Expected: `ImportError` on `_find_section`, `_get_new_pages`

- [ ] **Step 3: Add COM constants, `_connect_onenote`, `_find_section`, `_get_new_pages` to the script**

First, add `import xml.etree.ElementTree as ET` to the imports block at the top of `meeting_minutes/scripts/meeting_minutes_fetch.py` (alongside the other stdlib imports). Then append the following functions after the existing function definitions:

```python

_NS = "http://schemas.microsoft.com/office/onenote/2013/onenote"
_HS_SECTIONS = 3   # HierarchyScope.hsSections — notebooks + sections, no pages
_HS_PAGES = 4      # HierarchyScope.hsPages — pages within a node
_PF_HTML = 7       # PublishFormat.pfHTML


def _connect_onenote():
    """Return a live OneNote COM object. Prints actionable error and exits on failure."""
    try:
        import win32com.client  # noqa: import-error
    except ImportError:
        print(
            f"[{SCRIPT_NAME}] ERROR: pywin32 not installed. Run: pip install pywin32",
            flush=True,
        )
        sys.exit(1)
    try:
        return win32com.client.Dispatch("OneNote.Application")
    except Exception as exc:
        print(
            f"[{SCRIPT_NAME}] ERROR: Cannot connect to OneNote: {exc}\n"
            f"  Open OneNote and ensure the notebook is synced, then retry.",
            flush=True,
        )
        sys.exit(1)


def _find_section(onenote, notebook_name: str, section_names: list[str]) -> tuple[str, str]:
    """Walk COM hierarchy to find (notebook_id, section_id). Exits 1 if not found."""
    xml_str = onenote.GetHierarchy("", _HS_SECTIONS, "")
    root = ET.fromstring(xml_str)
    notebooks = root.findall(f"{{{_NS}}}Notebook")
    nb = next((n for n in notebooks if n.get("name") == notebook_name), None)
    if nb is None:
        available = [n.get("name", "") for n in notebooks]
        print(
            f"[{SCRIPT_NAME}] ERROR: Notebook '{notebook_name}' not found.\n"
            f"  Available: {available}",
            flush=True,
        )
        sys.exit(1)
    nb_id = nb.get("ID", "")
    sections = nb.findall(f"{{{_NS}}}Section")
    for sec_name in section_names:
        sec = next((s for s in sections if s.get("name") == sec_name), None)
        if sec is not None:
            return nb_id, sec.get("ID", "")
    available_secs = [s.get("name", "") for s in sections]
    print(
        f"[{SCRIPT_NAME}] ERROR: None of {section_names} found in '{notebook_name}'.\n"
        f"  Available sections: {available_secs}",
        flush=True,
    )
    sys.exit(1)


def _get_new_pages(onenote, section_id: str, watermark_dt: datetime) -> list[dict]:
    """Return pages in section with dateTime strictly after watermark_dt."""
    xml_str = onenote.GetHierarchy(section_id, _HS_PAGES, "")
    root = ET.fromstring(xml_str)
    pages = []
    for page in root.findall(f"{{{_NS}}}Page"):
        dt_str = page.get("dateTime", "")
        if not dt_str:
            continue
        page_dt = _parse_onenote_dt(dt_str)
        if page_dt > watermark_dt:
            pages.append({
                "id": page.get("ID", ""),
                "name": page.get("name", "Untitled"),
                "dateTime": dt_str,
                "dt": page_dt,
            })
    return pages
```

- [ ] **Step 4: Run all tests — confirm they pass**

```
pytest tests/test_meeting_minutes_fetch.py -v
```

Expected: all 19 tests PASS.

- [ ] **Step 5: Commit**

```
git add meeting_minutes/scripts/meeting_minutes_fetch.py tests/test_meeting_minutes_fetch.py
git commit -m "feat(meeting-minutes): fetch — COM navigation and page filtering"
```

---

### Task 3: Export loop + main() entry point

**Files:**
- Modify: `meeting_minutes/scripts/meeting_minutes_fetch.py`
- Modify: `tests/test_meeting_minutes_fetch.py`

**Interfaces:**
- Consumes: all functions from Tasks 1–2
- Produces:
  - `_export_page(onenote, page_id: str, output_path: Path) -> bool`
  - `main() -> int`

- [ ] **Step 1: Write failing tests for export + main**

Append to `tests/test_meeting_minutes_fetch.py`:

```python
from meeting_minutes_fetch import _export_page, main  # noqa: E402


class TestExportPage:
    def test_returns_true_on_success(self, tmp_path):
        onenote = MagicMock()
        output_path = tmp_path / "9-10 Meeting.html"
        result = _export_page(onenote, "PAGE-001", output_path)
        assert result is True
        onenote.Publish.assert_called_once_with("PAGE-001", str(output_path.resolve()), 7, "")

    def test_returns_false_on_com_error(self, tmp_path):
        onenote = MagicMock()
        onenote.Publish.side_effect = Exception("COM error")
        result = _export_page(onenote, "PAGE-001", tmp_path / "out.html")
        assert result is False


class TestMain:
    def _patch_connect(self, monkeypatch):
        onenote = _make_onenote_mock()
        monkeypatch.setattr("meeting_minutes_fetch._connect_onenote", lambda: onenote)
        return onenote

    def _make_config(self, tmp_path):
        config = {
            "inputs": {"folder": "inputs", "file_pattern": "*.htm*"},
            "com_api": {
                "enabled": True,
                "notebook_name": "Sherwin Williams BIOS BTO",
                "section_names": ["Client Meetings"],
            },
        }
        cfg_dir = tmp_path / "meeting_minutes" / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "meeting_minutes_config.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        (tmp_path / "meeting_minutes" / "inputs").mkdir(parents=True)
        (tmp_path / "meeting_minutes" / "outputs").mkdir(parents=True)
        (tmp_path / "shared" / "scripts").mkdir(parents=True)
        return tmp_path

    def test_dry_run_lists_pages_without_writing(self, tmp_path, monkeypatch, capsys):
        root = self._make_config(tmp_path)
        onenote = self._patch_connect(monkeypatch)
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

    def test_skips_existing_files(self, tmp_path, monkeypatch, capsys):
        root = self._make_config(tmp_path)
        onenote = self._patch_connect(monkeypatch)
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
        # Publish was never called for the already-existing file
        for call in onenote.Publish.call_args_list:
            assert "9-10 BIOS Program Ops Update" not in str(call)
```

- [ ] **Step 2: Run tests to confirm new tests fail**

```
pytest tests/test_meeting_minutes_fetch.py::TestExportPage tests/test_meeting_minutes_fetch.py::TestMain -v
```

Expected: `ImportError` on `_export_page`, `main`

- [ ] **Step 3: Add `_export_page` and `main()` to the script**

Append to `meeting_minutes/scripts/meeting_minutes_fetch.py`:

```python
def _export_page(onenote, page_id: str, output_path: Path) -> bool:
    """Export page as HTML via COM Publish. Returns True on success, False on failure."""
    try:
        onenote.Publish(page_id, str(output_path.resolve()), _PF_HTML, "")
        return True
    except Exception as exc:
        print(f"[{SCRIPT_NAME}] WARNING: Failed to export page {output_path.name}: {exc}", flush=True)
        return False


def _find_root() -> Path:
    return _REPORTING_ROOT


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch new OneNote pages into inputs/ via COM.")
    parser.add_argument("--root", help="Path to Reporting/ directory")
    parser.add_argument("--dry-run", action="store_true", help="List pages without exporting")
    args = parser.parse_args()

    reporting_root = Path(args.root) if args.root else _find_root()
    mm_root = reporting_root / "meeting_minutes"
    inputs_dir = mm_root / "inputs"
    config_path = mm_root / "config" / "meeting_minutes_config.json"
    watermark_path = mm_root / "outputs" / "fetch_watermark.json"

    inputs_dir.mkdir(parents=True, exist_ok=True)

    config = shared_lib.load_json_config(str(config_path))
    com_cfg = config.get("com_api", {})

    if not com_cfg.get("enabled", False):
        print(f"[{SCRIPT_NAME}] com_api.enabled is false — skipping fetch.", flush=True)
        return 0

    notebook_name = com_cfg["notebook_name"]
    section_names = com_cfg["section_names"]

    watermark_dt = _resolve_watermark(inputs_dir, watermark_path)
    print(
        f"[{SCRIPT_NAME}] Watermark: {watermark_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        flush=True,
    )

    onenote = _connect_onenote()
    _, section_id = _find_section(onenote, notebook_name, section_names)
    new_pages = _get_new_pages(onenote, section_id, watermark_dt)

    if not new_pages:
        print(
            f"[{SCRIPT_NAME}] No new pages since {watermark_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}.",
            flush=True,
        )
        return 0

    print(f"[{SCRIPT_NAME}] Found {len(new_pages)} new page(s).", flush=True)

    if args.dry_run:
        for p in new_pages:
            filename = _derive_filename(p["name"], p["dateTime"])
            print(f"[{SCRIPT_NAME}] DRY-RUN: {filename}", flush=True)
        return 0

    fetched = 0
    newest_dt = watermark_dt
    for p in new_pages:
        filename = _derive_filename(p["name"], p["dateTime"])
        output_path = inputs_dir / filename
        if output_path.exists():
            print(f"[{SCRIPT_NAME}] Skipping (exists): {filename}", flush=True)
            continue
        ok = _export_page(onenote, p["id"], output_path)
        if ok:
            print(f"[{SCRIPT_NAME}] Exported: {filename}", flush=True)
            fetched += 1
            if p["dt"] > newest_dt:
                newest_dt = p["dt"]

    print(f"[{SCRIPT_NAME}] Fetched {fetched} new page(s).", flush=True)
    if fetched > 0:
        _save_watermark(watermark_path, newest_dt, fetched)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run all tests**

```
pytest tests/test_meeting_minutes_fetch.py -v
```

Expected: all tests PASS (count ≈ 27).

- [ ] **Step 5: Commit**

```
git add meeting_minutes/scripts/meeting_minutes_fetch.py tests/test_meeting_minutes_fetch.py
git commit -m "feat(meeting-minutes): fetch — export loop and CLI entry point"
```

---

### Task 4: Config, requirements, orchestrator wiring

**Files:**
- Modify: `meeting_minutes/config/meeting_minutes_config.json`
- Modify: `requirements.txt`
- Modify: `orchestrator/config/orchestrator_config.json`

**Interfaces:**
- Consumes: none (config-only task)
- Produces: runnable `python meeting_minutes/scripts/meeting_minutes_fetch.py --dry-run`

- [ ] **Step 1: Add `com_api` block to meeting_minutes_config.json**

In `meeting_minutes/config/meeting_minutes_config.json`, add after the `"graph_api"` block:

```json
"com_api": {
  "enabled": true,
  "notebook_name": "Sherwin Williams BIOS BTO",
  "section_names": ["Client Meetings"]
}
```

Full file after edit:

```json
{
  "version": "1.0.0",
  "jira_base_url": "https://shw-agile.atlassian.net",
  "source": "meeting_minutes",
  "inputs": {
    "folder": "inputs",
    "file_pattern": "*.htm*"
  },
  "outputs": {
    "consumer_dir": "outputs/consumer",
    "sessions_file": "meeting_sessions",
    "action_items_file": "meeting_action_items"
  },
  "graph_api": {
    "_comment": "Phase 2: populate these to enable live Graph API pull",
    "enabled": false,
    "tenant_env_var": "M365_TENANT",
    "client_id_env_var": "M365_CLIENT_ID",
    "notebook_id": "",
    "section_filter": ""
  },
  "com_api": {
    "enabled": true,
    "notebook_name": "Sherwin Williams BIOS BTO",
    "section_names": ["Client Meetings"]
  },
  "pattern_detection": {
    "lookback_days": 90,
    "recurrence_high_threshold": 3,
    "recurrence_medium_threshold": 2,
    "theme_frequency_min": 3,
    "owner_accumulation_min": 5
  }
}
```

- [ ] **Step 2: Add `pywin32` to requirements.txt**

In `requirements.txt`, append:

```
pywin32>=306; sys_platform == "win32"
#   pywin32  — meeting_minutes/scripts/meeting_minutes_fetch.py (OneNote COM automation)
```

- [ ] **Step 3: Add `meeting_minutes_fetch` step to orchestrator_config.json**

Insert as the first element of the `"steps"` array (before the existing `meeting_minutes_ingest` entry):

```json
{
  "id": "meeting_minutes_fetch",
  "label": "Meeting Minutes — OneNote Fetch",
  "enabled": true,
  "order": 0,
  "script": "meeting_minutes/scripts/meeting_minutes_fetch.py",
  "args": [
    "--root",
    "{{REPORTING_ROOT}}"
  ],
  "env_file": "",
  "depends_on": [],
  "_notes": "Stage 0: pull new pages from OneNote via Windows COM into meeting_minutes/inputs/. Watermark-driven — only pages newer than the last successful fetch are exported. OneNote must be open and the notebook synced before running."
}
```

Also bump the `"version"` field from `"2.9.1"` to `"3.0.0"` and add a changelog entry:

```json
"3.0.0": "MM-FETCH: meeting_minutes_fetch (order 0) added as Stage 0. Pulls new OneNote pages via Windows COM into inputs/ using a persisted watermark. No Azure AD required."
```

- [ ] **Step 4: Smoke test — dry run against live OneNote**

With OneNote open and "Sherwin Williams BIOS BTO" notebook synced, run from `Reporting/`:

```powershell
python meeting_minutes/scripts/meeting_minutes_fetch.py --dry-run
```

Expected output:

```
[meeting_minutes_fetch] Watermark: <timestamp of most recent file in inputs/>
[meeting_minutes_fetch] Found N new page(s).
[meeting_minutes_fetch] DRY-RUN: 9-10 <page title>.html
...
```

If "No new pages since …" — the watermark correctly covers existing files.

- [ ] **Step 5: Run full test suite to confirm no regressions**

```
pytest tests/ -v --tb=short -q
```

Expected: all existing tests PASS; new fetch tests PASS.

- [ ] **Step 6: Commit**

```
git add meeting_minutes/config/meeting_minutes_config.json requirements.txt orchestrator/config/orchestrator_config.json
git commit -m "feat(meeting-minutes): wire fetch step — config, requirements, orchestrator order 0"
```
