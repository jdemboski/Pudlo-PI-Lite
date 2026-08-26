"""
meeting_notes_intake.py
-----------------------
Reads meeting-note PDFs from exec_report/inputs/meeting_notes/, extracts text
via pdfplumber, splits into individual meetings, runs Claude CLI extraction on
each, and writes:

  inputs/meeting_notes/extracted/all_meetings_YYYYMMDD.json   — full run
  inputs/meeting_notes/extracted/rolling_14days.json          — last 14 days

Usage
-----
  python meeting_notes_intake.py                         # scan default folder
  python meeting_notes_intake.py --pdf PATH_TO_PDF       # explicit file

Requirements
------------
  pip install pdfplumber
  Claude Code CLI available as `claude` in PATH
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pdfplumber

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_SCRIPT_DIR  = Path(__file__).resolve().parent
_INPUTS_DIR  = _SCRIPT_DIR.parent / "inputs" / "meeting_notes"
_EXTRACT_DIR = _INPUTS_DIR / "extracted"
_CACHE_FILE  = _EXTRACT_DIR / "extraction_cache.json"

# Shared platform library for AI model registry
_SHARED_SCRIPTS = str(Path(__file__).resolve().parent.parent.parent / "shared" / "scripts")
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)
try:
    from shared_lib import get_model as _get_model
except ImportError:
    def _get_model(task, fallback="claude-haiku-4-5-20251001"): return fallback  # type: ignore[misc]

# ---------------------------------------------------------------------------
# Claude CLI
# ---------------------------------------------------------------------------
_MODEL = _get_model("extraction")


def _call_claude_cli(prompt: str, timeout: int = 180) -> str:
    result = subprocess.run(
        ["claude", "-p", prompt, "--model", _MODEL],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(f"claude CLI error: {result.stderr[:500]}")
    return result.stdout.strip()


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------

def _load_cache() -> dict:
    try:
        return json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(cache: dict) -> None:
    _EXTRACT_DIR.mkdir(parents=True, exist_ok=True)
    _CACHE_FILE.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# PDF text extraction
# ---------------------------------------------------------------------------

def _extract_pages(pdf_path: Path) -> list[dict]:
    """Return list of {page_num, text} dicts (1-indexed)."""
    pages = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            text = (page.extract_text() or "").strip()
            pages.append({"page_num": i, "text": text})
    return pages


# ---------------------------------------------------------------------------
# Meeting boundary detection
# ---------------------------------------------------------------------------

# Matches a line like "7/1 BIOS Program Management Sync - Working Group"
_BOUNDARY_RE = re.compile(r"^\d{1,2}/\d{1,2}\s+\S.*", re.MULTILINE)

# Matches a full date/time line following the header, e.g. "Wednesday, July 1, 2026 11:54 AM"
_DATE_LINE_RE = re.compile(
    r"^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+\w+\s+\d{1,2},\s+(\d{4})\s+\d{1,2}:\d{2}\s+(AM|PM)",
    re.IGNORECASE,
)

# Lines that indicate recording-only pages
_RECORDING_RE = re.compile(r"\.mp4\b", re.IGNORECASE)


def _is_recording_only(text: str) -> bool:
    """True if the page has an .mp4 filename but no substantive meeting content."""
    if not _RECORDING_RE.search(text):
        return False
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    # Recording pages typically have very few non-URL, non-filename lines
    substantive = [
        line for line in lines
        if not re.match(r"^(https?://|From |MeetingExtract_|Page |\d+$|\.mp4)", line, re.IGNORECASE)
    ]
    return len(substantive) < 3


def _clean_page_text(text: str) -> str:
    """Remove footer artifacts from a page."""
    lines = text.splitlines()
    cleaned = []
    for line in lines:
        s = line.strip()
        # Drop navigation/footer lines
        if re.match(r"^From https?://", s):
            continue
        if re.match(r"^MeetingExtract_.*Page\s+\d+", s, re.IGNORECASE):
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()


def _split_into_meetings(pages: list[dict]) -> list[dict]:
    """
    Group pages into individual meetings.
    A new meeting starts when a page's first substantive line matches _BOUNDARY_RE
    (short date prefix + meeting name) AND the following line matches _DATE_LINE_RE.

    Returns list of:
      {
        "header_line": str,
        "date_str": str,          # raw date line from PDF
        "pages": [int, ...],      # 1-indexed page numbers
        "text": str,              # concatenated cleaned text
      }
    """
    meetings: list[dict] = []
    current: dict | None = None

    for page in pages:
        raw_text = page["text"]
        page_num = page["page_num"]

        if not raw_text or _is_recording_only(raw_text):
            continue

        cleaned = _clean_page_text(raw_text)
        lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
        if not lines:
            continue

        # Check if this page starts a new meeting
        is_new_meeting = False
        header_line = ""
        date_line = ""

        if _BOUNDARY_RE.match(lines[0]):
            # Look for a date line within the next 3 lines
            for j in range(1, min(4, len(lines))):
                if _DATE_LINE_RE.match(lines[j]):
                    is_new_meeting = True
                    header_line = lines[0]
                    date_line = lines[j]
                    break

        if is_new_meeting:
            if current is not None:
                meetings.append(current)
            current = {
                "header_line": header_line,
                "date_str": date_line,
                "pages": [page_num],
                "text": cleaned,
            }
        else:
            # Continuation page — append to current meeting
            if current is None:
                # Orphan page before first meeting boundary; create a placeholder
                current = {
                    "header_line": "Unknown",
                    "date_str": "",
                    "pages": [page_num],
                    "text": cleaned,
                }
            else:
                current["pages"].append(page_num)
                current["text"] += "\n\n--- (continued) ---\n\n" + cleaned

    if current is not None:
        meetings.append(current)

    return meetings


# ---------------------------------------------------------------------------
# ISO date parsing
# ---------------------------------------------------------------------------

_MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}


def _parse_iso_date(date_str: str) -> str:
    """Parse 'Wednesday, July 1, 2026 11:54 AM' → '2026-07-01'. Returns '' on failure."""
    m = re.search(r"(\w+)\s+(\d{1,2}),\s+(\d{4})", date_str)
    if not m:
        return ""
    month_name, day, year = m.group(1).lower(), int(m.group(2)), int(m.group(3))
    month = _MONTH_MAP.get(month_name)
    if not month:
        return ""
    return f"{year:04d}-{month:02d}-{day:02d}"


def _infer_meeting_type(header_line: str) -> str:
    h = header_line.lower()
    if "program management" in h or "program sync" in h:
        return "program_sync"
    if "deployment" in h:
        return "deployment_leads"
    if "solution" in h:
        return "solution_leads"
    if "raid" in h or "escalat" in h:
        return "escalated_raid"
    if "business readiness" in h or "readiness" in h:
        return "business_readiness"
    if "operations" in h or "ops" in h:
        return "operations"
    return "other"


# ---------------------------------------------------------------------------
# Claude extraction
# ---------------------------------------------------------------------------

_EXTRACTION_PROMPT_TEMPLATE = """You are a program management analyst for the BIOS ERP implementation at Sherwin-Williams. Extract ONLY what is NOT already tracked in JIRA.

MEETING TEXT:
{text}

---
Return a JSON object with EXACTLY these keys. Output ONLY valid JSON — no markdown, no preamble.

{{
  "meeting_date": "<ISO date YYYY-MM-DD, from the date line in the text>",
  "meeting_type": "<one of: program_sync, deployment_leads, solution_leads, escalated_raid, business_readiness, operations, other>",
  "decisions": [
    "<formal decision string — CCB approvals, scope changes, go-live timing, org decisions. Skip TBDs and 'discuss offline'.>"
  ],
  "risks": [
    {{"text": "<risk description>", "owner": "<name or team>", "severity": "<high|medium|low>"}}
  ],
  "non_jira_metrics": [
    {{"metric": "<metric name>", "value": "<value with unit>", "context": "<brief context>"}}
  ],
  "commitments": [
    {{"action": "<what>", "owner": "<who>", "due": "<YYYY-MM-DD or relative like 'next week' or ''>", "confirmed": <true if owner is confirmed, false if '(confirm owner)' caveat>}}
  ],
  "closed_this_week": [
    "<thing explicitly stated as resolved/closed/completed that was previously an open risk or action>"
  ]
}}

Rules:
- decisions: only formal decisions, not discussion points or next steps
- risks: only named risks with business context NOT already captured as a JIRA RAID item; focus on operational/political/resource risks
- non_jira_metrics: test pass rates, training attendance %, conversion readiness %, etc.
- commitments: named commitments with real owners; set confirmed=false if owner has "(confirm owner)" caveat
- closed_this_week: things explicitly said to be resolved, not just "will follow up"
- If a category has nothing to extract, use an empty list []
"""


def _extract_meeting(meeting: dict, cache: dict) -> dict:
    """Run Claude extraction for one meeting; use cache if text unchanged."""
    text_hash = _sha256(meeting["text"])
    if text_hash in cache:
        cached = cache[text_hash]
        cached["_cache_hit"] = True
        return cached

    prompt = _EXTRACTION_PROMPT_TEMPLATE.format(text=meeting["text"][:5000])  # token guard (~1250 tokens)

    try:
        raw = _call_claude_cli(prompt)
        # Strip markdown fences if present
        raw = re.sub(r"^```(?:json)?\s*", "", raw.strip())
        raw = re.sub(r"\s*```$", "", raw)
        extracted = json.loads(raw)
    except Exception as exc:
        print(f"    [warn] Extraction failed for '{meeting['header_line']}': {exc}", file=sys.stderr)
        extracted = {
            "meeting_date": _parse_iso_date(meeting["date_str"]),
            "meeting_type": _infer_meeting_type(meeting["header_line"]),
            "decisions": [],
            "risks": [],
            "non_jira_metrics": [],
            "commitments": [],
            "closed_this_week": [],
        }

    # Ensure meeting_date is populated even if Claude missed it
    if not extracted.get("meeting_date"):
        extracted["meeting_date"] = _parse_iso_date(meeting["date_str"])
    if not extracted.get("meeting_type"):
        extracted["meeting_type"] = _infer_meeting_type(meeting["header_line"])

    cache[text_hash] = extracted
    extracted["_cache_hit"] = False
    return extracted


# ---------------------------------------------------------------------------
# Main processing
# ---------------------------------------------------------------------------

def _now_str() -> str:
    return datetime.now().strftime("%Y%m%d")


def process_pdf(pdf_path: Path, cache: dict, cache_path: Path) -> list[dict]:
    """Extract all meetings from a single PDF. Returns list of meeting dicts.
    Saves cache after every meeting so a killed run preserves already-processed meetings."""
    print(f"  Reading {pdf_path.name}...")
    pages = _extract_pages(pdf_path)
    print(f"    {len(pages)} pages extracted")

    meetings_raw = _split_into_meetings(pages)
    print(f"    {len(meetings_raw)} meetings detected")

    results = []
    for i, m in enumerate(meetings_raw, start=1):
        hit_label = ""
        print(f"    [{i}/{len(meetings_raw)}] '{m['header_line']}' (pp {m['pages']})", end="", flush=True)
        extracted = _extract_meeting(m, cache)
        if extracted.get("_cache_hit"):
            hit_label = " [cached]"
        else:
            # Persist cache after every live Claude call so kills don't lose progress
            try:
                cache_path.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        print(hit_label)

        entry = {
            "source_pdf": pdf_path.name,
            "page_range": m["pages"],
            "header_line": m["header_line"],
            "meeting_date": extracted.get("meeting_date", ""),
            "meeting_type": extracted.get("meeting_type", "other"),
            "decisions": extracted.get("decisions", []),
            "risks": extracted.get("risks", []),
            "non_jira_metrics": extracted.get("non_jira_metrics", []),
            "commitments": extracted.get("commitments", []),
            "closed_this_week": extracted.get("closed_this_week", []),
        }
        results.append(entry)

    return results


def run(pdf_paths: list[Path]) -> None:
    _EXTRACT_DIR.mkdir(parents=True, exist_ok=True)
    cache = _load_cache()

    all_meetings: list[dict] = []
    for pdf_path in pdf_paths:
        all_meetings.extend(process_pdf(pdf_path, cache, _CACHE_FILE))

    _save_cache(cache)

    if not all_meetings:
        print("No meetings extracted.")
        return

    # Write full output
    today = _now_str()
    full_path = _EXTRACT_DIR / f"all_meetings_{today}.json"
    full_path.write_text(json.dumps(all_meetings, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nWrote {len(all_meetings)} meetings → {full_path}")

    # Write rolling 14-day filter
    cutoff = (date.today() - timedelta(days=14)).isoformat()
    recent = [m for m in all_meetings if m.get("meeting_date", "") >= cutoff]
    rolling_path = _EXTRACT_DIR / "rolling_14days.json"
    rolling_path.write_text(json.dumps(recent, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Rolling 14-day filter: {len(recent)} meetings → {rolling_path}")

    # Console summary
    dates = [m["meeting_date"] for m in all_meetings if m.get("meeting_date")]
    total_decisions   = sum(len(m["decisions"])   for m in all_meetings)
    total_risks       = sum(len(m["risks"])        for m in all_meetings)
    total_commitments = sum(len(m["commitments"])  for m in all_meetings)

    print("\n" + "=" * 60)
    print(f"  Meetings processed : {len(all_meetings)}")
    print(f"  Date range         : {min(dates) if dates else '?'} → {max(dates) if dates else '?'}")
    print(f"  Decisions          : {total_decisions}")
    print(f"  Risks              : {total_risks}")
    print(f"  Commitments        : {total_commitments}")
    print("=" * 60)

    # Preview first 3 entries
    print("\n--- First 3 meeting entries (preview) ---")
    for entry in all_meetings[:3]:
        print(json.dumps(entry, indent=2, ensure_ascii=False))
        print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Extract structured data from meeting note PDFs.")
    parser.add_argument("--pdf", type=Path, default=None,
                        help="Path to a specific PDF file. Defaults to scanning inputs/meeting_notes/.")
    args = parser.parse_args()

    if args.pdf:
        pdf_paths = [args.pdf.resolve()]
        if not pdf_paths[0].exists():
            sys.exit(f"Error: PDF not found: {pdf_paths[0]}")
    else:
        pdf_paths = sorted(_INPUTS_DIR.glob("*.pdf"))
        if not pdf_paths:
            sys.exit(f"No PDF files found in {_INPUTS_DIR}")

    print(f"Processing {len(pdf_paths)} PDF(s)...")
    run(pdf_paths)


if __name__ == "__main__":
    main()
