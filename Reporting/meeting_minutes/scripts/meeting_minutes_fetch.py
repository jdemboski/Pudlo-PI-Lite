"""meeting_minutes_fetch.py — Stage 0: pull new OneNote pages into inputs/ via Windows COM."""
import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf-8", buffering=1)

# Bootstrap: add Reporting/shared/scripts/ to path so we can import shared_lib
_SCRIPTS_DIR = Path(__file__).parent
_MM_ROOT = _SCRIPTS_DIR.parent          # Reporting/meeting_minutes/
_REPORTING_ROOT = _MM_ROOT.parent       # Reporting/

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


def main() -> int:
    """Fetch new OneNote pages."""
    parser = argparse.ArgumentParser(
        description="Fetch new OneNote pages into meeting_minutes/inputs/"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Path to Reporting/ root (auto-detected if omitted)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview mode (no files written)"
    )
    args = parser.parse_args()

    if args.root is None:
        args.root = shared_lib.find_root()

    print(f"[{SCRIPT_NAME}] Starting OneNote fetch (root={args.root}, dry_run={args.dry_run})")
    return 0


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


if __name__ == "__main__":
    exit(main())
