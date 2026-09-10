"""meeting_minutes_fetch.py — Stage 0: pull new OneNote pages into inputs/ via Windows COM."""
import argparse
import json
import os
import re
import subprocess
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


_NS = "http://schemas.microsoft.com/office/onenote/2013/onenote"
_HS_SECTIONS = 3   # HierarchyScope.hsSections — notebooks + sections, no pages
_HS_PAGES = 4      # HierarchyScope.hsPages — pages within a node
_PI_PAGE_SETTINGS = 3  # PageInfo.piPageSettings — includes QuickStyleDef needed for headings


class _OneNotePS:
    """Proxy that delegates OneNote COM calls to PowerShell subprocess.

    Python's win32com late-binding cannot resolve OneNote's [out] parameters
    (GetHierarchy, etc.) without a pre-generated type library. PowerShell
    handles these natively, so we shell out per call. Call volume is low
    (one GetHierarchy + one Publish per new page) so the overhead is fine.
    """

    # UTF-8 preamble injected into every PS command so subprocess can decode stdout.
    _UTF8 = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "

    def _run_ps(self, cmd: str, timeout: int = 60) -> str:
        """Run a PowerShell command, force UTF-8 output, return stdout as str."""
        r = subprocess.run(
            ["powershell", "-NonInteractive", "-Command", self._UTF8 + cmd],
            capture_output=True, timeout=timeout,
        )
        stdout = (r.stdout or b"").decode("utf-8", errors="replace")
        if r.returncode != 0 or not stdout.strip():
            stderr = (r.stderr or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(stderr or "PowerShell returned no output")
        return stdout

    def GetHierarchy(self, node_id: str, scope: int, _filter: str) -> str:
        cmd = (
            f'$on = New-Object -ComObject OneNote.Application; '
            f'$xml = ""; '
            f'$on.GetHierarchy("{node_id}", {scope}, [ref]$xml); '
            f'Write-Output $xml'
        )
        return self._run_ps(cmd)

    def GetPageContent(self, page_id: str, _out: str, page_info: int) -> str:
        cmd = (
            f'$on = New-Object -ComObject OneNote.Application; '
            f'$xml = ""; '
            f'$on.GetPageContent("{page_id}", [ref]$xml, {page_info}); '
            f'Write-Output $xml'
        )
        return self._run_ps(cmd, timeout=30)


def _connect_onenote() -> _OneNotePS:
    """Verify OneNote is reachable via PowerShell and return the PS proxy."""
    try:
        r = subprocess.run(
            ["powershell", "-NonInteractive", "-Command",
             "New-Object -ComObject OneNote.Application | Out-Null; Write-Output OK"],
            capture_output=True, text=True, timeout=15, encoding="utf-8",
        )
        if r.returncode != 0 or "OK" not in r.stdout:
            raise RuntimeError(r.stderr.strip() or "OneNote not reachable")
    except FileNotFoundError:
        print(f"[{SCRIPT_NAME}] ERROR: PowerShell not found on PATH.", flush=True)
        sys.exit(1)
    except Exception as exc:
        print(
            f"[{SCRIPT_NAME}] ERROR: Cannot connect to OneNote: {exc}\n"
            f"  Open OneNote and ensure the notebook is synced, then retry.",
            flush=True,
        )
        sys.exit(1)
    return _OneNotePS()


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


def _onenote_xml_to_html(page_xml: str, page_name: str) -> str:
    """Convert OneNote page XML to HTML compatible with _OneNoteParser.

    OneNote's Publish COM method fails on SharePoint-hosted notebooks.
    GetPageContent returns XML instead; this converts it to HTML that the
    existing ingest parser can handle.
    """
    import html as _html

    try:
        root = ET.fromstring(page_xml)
    except ET.ParseError:
        return f"<html><head><title>{_html.escape(page_name)}</title></head><body></body></html>"

    # QuickStyleDef index → {name, fontSize, bold}
    styles: dict[str, dict] = {}
    for qs in root.findall(f"{{{_NS}}}QuickStyleDef"):
        idx = qs.get("index", "")
        styles[idx] = {
            "name": (qs.get("name") or "").lower(),
            "fontSize": float(qs.get("fontSize") or "11.0"),
            "bold": (qs.get("bold") or "false").lower() == "true",
        }

    parts = [
        "<!DOCTYPE html>",
        "<html>",
        f"<head><title>{_html.escape(page_name)}</title></head>",
        "<body>",
    ]

    def oe_style(oe: ET.Element) -> dict:
        s = dict(styles.get(oe.get("quickStyleIndex", ""), {"name": "", "fontSize": 11.0, "bold": False}))
        if (oe.get("bold") or "").lower() == "true":
            s["bold"] = True
        return s

    def extract_text(el: ET.Element) -> str:
        return " ".join(
            (t.text or "").strip()
            for t in el.findall(f".//{{{_NS}}}T")
            if (t.text or "").strip()
        )

    def emit_table(tbl: ET.Element) -> str:
        rows = ["<table>"]
        for row in tbl.findall(f".//{{{_NS}}}Row"):
            rows.append("<tr>")
            for cell in row.findall(f"{{{_NS}}}Cell"):
                rows.append(f"<td>{extract_text(cell)}</td>")
            rows.append("</tr>")
        rows.append("</table>")
        return "\n".join(rows)

    def emit_oe(oe: ET.Element) -> str:
        tbl = oe.find(f"{{{_NS}}}Table")
        if tbl is not None:
            return emit_table(tbl)
        s = oe_style(oe)
        name, size, bold = s["name"], s["fontSize"], s["bold"]
        children = oe.find(f"{{{_NS}}}OEChildren")
        if children is not None:
            sub = [emit_oe(c) for c in children.findall(f"{{{_NS}}}OE")]
            text = extract_text(oe)
            result = []
            if text:
                result.append(f"<li>{text}</li>")
            result.extend(sub)
            return "\n".join(result)
        text = extract_text(oe)
        if not text:
            return ""
        if "pagetitle" in name or size >= 18.0:
            return f'<p style="font-size:{size}pt">{text}</p>'
        if "h1" in name or size >= 16.0:
            return f"<h1>{text}</h1>"
        if "h2" in name or size >= 13.0:
            return f"<h2>{text}</h2>"
        if "h3" in name:
            return f"<h3>{text}</h3>"
        if bold or "heading" in name:
            return f'<p><span style="font-weight:bold">{text}</span></p>'
        return f"<p>{text}</p>"

    for outline in root.findall(f".//{{{_NS}}}Outline"):
        for oe in outline.findall(f"{{{_NS}}}OEChildren/{{{_NS}}}OE"):
            line = emit_oe(oe)
            if line:
                parts.append(line)

    parts += ["</body>", "</html>"]
    return "\n".join(parts)


def _export_page(onenote, page_id: str, output_path: Path) -> bool:
    """Fetch page XML via GetPageContent, convert to HTML, write to disk."""
    try:
        page_xml = onenote.GetPageContent(page_id, "", _PI_PAGE_SETTINGS)
        html = _onenote_xml_to_html(page_xml, output_path.stem)
        output_path.write_text(html, encoding="utf-8")
        return True
    except Exception as exc:
        print(
            f"[{SCRIPT_NAME}] WARNING: Failed to export page {output_path.name}: {exc}",
            flush=True,
        )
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
            if p["dt"] > newest_dt:
                newest_dt = p["dt"]
            continue
        ok = _export_page(onenote, p["id"], output_path)
        if ok:
            print(f"[{SCRIPT_NAME}] Exported: {filename}", flush=True)
            fetched += 1
            if p["dt"] > newest_dt:
                newest_dt = p["dt"]

    print(f"[{SCRIPT_NAME}] Fetched {fetched} new page(s).", flush=True)
    if newest_dt > watermark_dt:
        _save_watermark(watermark_path, newest_dt, fetched)
    return 0


if __name__ == "__main__":
    sys.exit(main())
