"""meeting_minutes_ingest.py — Stage 1: ingest OneNote HTML exports into SQLite."""
import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf-8", buffering=1)

# Bootstrap: add Reporting/shared/scripts/ to path so we can import shared_lib
_SCRIPTS_DIR = Path(__file__).parent
_MM_ROOT = _SCRIPTS_DIR.parent          # Reporting/meeting_minutes/
_REPORTING_ROOT = _MM_ROOT.parent       # Reporting/

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
import shared_lib  # noqa: E402

SCRIPT_NAME = "meeting_minutes_ingest"

from _onenote_adapter import SessionRaw, fetch_sessions  # noqa: E402


def _has_new_htm_files(inputs_dir: str, manifest_path: str) -> bool:
    """Return True if any .htm/.html in inputs_dir is newer than the last manifest run.

    Returns True (run the ingest) when:
    - No manifest exists (first run)
    - Any .htm mtime > manifest generated_at
    Returns False (skip) when all .htm files predate the last successful ingest.
    """
    if not os.path.exists(manifest_path):
        return True
    try:
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        generated_at_str = manifest.get("generated_at", "")
        last_run = datetime.fromisoformat(generated_at_str.replace("Z", "+00:00"))
    except Exception:
        return True

    htm_files = [
        f for f in Path(inputs_dir).iterdir()
        if f.suffix.lower() in (".htm", ".html")
    ]
    if not htm_files:
        return False

    newest_mtime = max(f.stat().st_mtime for f in htm_files)
    newest_dt = datetime.fromtimestamp(newest_mtime, tz=timezone.utc)
    return newest_dt > last_run

# ---------------------------------------------------------------------------
# Date regex helpers
# ---------------------------------------------------------------------------

_DATE_RE = re.compile(
    r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\s+\d{1,2},?\s+\d{4}\b"
    r"|\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b"
    r"|\b\d{4}-\d{2}-\d{2}\b",
    re.IGNORECASE,
)

_SHORT_TITLE_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?![/-]\d)\b")


def _extract_date_from_title(title: str) -> "str | None":
    """Extract an ISO date string from a title or heading. Returns None if not found."""
    m = _DATE_RE.search(title or "")
    if m:
        return shared_lib.parse_date_str(m.group(0))
    short = _SHORT_TITLE_DATE_RE.search(title or "")
    if short:
        month, day = short.group(1), short.group(2)
        candidate = f"{month}/{day}/{datetime.now(timezone.utc).year}"
        return shared_lib.parse_date_str(candidate)
    return None


# Filename date patterns: 8-18-26, 8_18_26, 08-18-2026, 20260818
_FILENAME_DATE_RE = re.compile(
    r"(\d{1,2})[-_](\d{1,2})[-_](\d{2,4})",
)


def _extract_date_from_filename(source_ref: str) -> "str | None":
    """Try to parse a date from the filename stem (e.g. Meeting_8-18-26.html → 2026-08-18)."""
    stem = Path(source_ref).stem
    m = _FILENAME_DATE_RE.search(stem)
    if m:
        month, day, year = m.group(1), m.group(2), m.group(3)
        if len(year) == 2:
            year = "20" + year
        candidate = f"{month}/{day}/{year}"
        return shared_lib.parse_date_str(candidate)
    return None


def _action_item_identity_key(owner: str | None, description: str) -> str:
    owner_norm = " ".join((owner or "").strip().lower().split())
    desc_norm = " ".join((description or "").strip().lower().split())
    return f"{owner_norm}|{desc_norm}"


# ---------------------------------------------------------------------------
# Meeting type / cadence inference
# ---------------------------------------------------------------------------

_MEETING_TYPE_KEYWORDS = {
    "program operations update": "Program Operations",
    "program operations": "Program Operations",
    "program ops": "Program Operations",
    "prog ops": "Program Operations",
    "pi planning": "PI Planning",
    "pi plan": "PI Planning",
    "sprint review": "Sprint Review",
    "iteration review": "Sprint Review",
    "sprint retrospective": "Sprint Review",
    "stakeholder sync": "Stakeholder Sync",
    "stakeholder": "Stakeholder Sync",
    "delivery sync": "Delivery Sync",
    "delivery review": "Delivery Sync",
    "status update": "Delivery Sync",
}


def _derive_series_key(title: str) -> str:
    """Strip episode/week/date suffixes to get recurring series name.

    Examples:
      'Weekly Delivery Sync - Week 12'  → 'Weekly Delivery Sync'
      'PI Planning Day 3'               → 'PI Planning'
      'Sprint Review 2026-08-20'        → 'Sprint Review'
      'Ad Hoc Discussion'               → 'Ad Hoc Discussion'
    """
    cleaned = (title or "").replace("|", " ").replace("\u200b", " ").strip()
    # Remove leading date patterns like 8/18, 8-18-26, 2026-08-18
    cleaned = re.sub(r'^\s*(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?)\s*[-–|]?\s*', '', cleaned)
    lower = " ".join(cleaned.lower().split())
    canonical_series = [
        ("program management sync - working group", "BIOS Program Management Sync - Working Group"),
        ("weekly bios pjm standup", "Weekly BIOS PjM Standup Meeting"),
        ("program management sync", "BIOS Program Management Sync"),
        ("program ops", "BIOS Program Operations"),
        ("program operations", "BIOS Program Operations"),
        ("solution leads", "BIOS Solution Leads Meeting"),
        ("daily bios support team leadership sync", "Daily BIOS Support Team Leadership Sync"),
        ("business readiness connect", "BIOS Business Readiness Connect"),
        ("burndown report review", "BIOS Burndown Report Review"),
        ("escalated raid input alignment", "Escalated RAID Input Alignment"),
        ("escalated raid", "BIOS Escalated RAID"),
        ("roadmap workshop", "BIOS Roadmap Workshop"),
        ("monthly release schedule", "Monthly Release Schedule"),
        ("leadership meeting", "BIOS Leadership Meeting"),
    ]
    for needle, canonical in canonical_series:
        if needle in lower:
            return canonical
    # Remove trailing date patterns: YYYY-MM-DD (with or without leading dash)
    cleaned = re.sub(r'\s*(?:[-–]\s*)?\d{4}-\d{2}-\d{2}$', '', cleaned)
    # Remove trailing MM/DD or MM/DD/YYYY (with or without leading dash)
    cleaned = re.sub(r'\s*(?:[-–]\s*)?\d{1,2}/\d{1,2}(/\d{2,4})?$', '', cleaned)
    # Remove trailing month-name day: Aug 20 etc.
    cleaned = re.sub(r'\s*(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}$', '', cleaned, flags=re.I)
    # Remove trailing week/day/session numbers (with or without leading dash)
    cleaned = re.sub(r'\s*(?:[-–]\s*)?(Week|Day|Session|Sprint|Episode|#)\s*\d+$', '', cleaned, flags=re.I)
    # Remove trailing bare integers
    cleaned = re.sub(r'\s*\d+$', '', cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned.strip() or title.strip()


def _infer_meeting_type(title: str) -> str:
    lower = (title or "").lower()
    for kw, label in _MEETING_TYPE_KEYWORDS.items():
        if kw in lower:
            return label
    return "Ad Hoc"


_CADENCE_KEYWORDS = {
    "weekly": "weekly",
    "bi-weekly": "bi-weekly",
    "biweekly": "bi-weekly",
    "every two weeks": "bi-weekly",
    "monthly": "monthly",
}


def _infer_cadence(title: str) -> str:
    lower = (title or "").lower()
    for kw, label in _CADENCE_KEYWORDS.items():
        if kw in lower:
            return label
    return "ad-hoc"


# ---------------------------------------------------------------------------
# Action item bullet-line parser
# ---------------------------------------------------------------------------

_ACTION_ITEM_RE = re.compile(
    r"^(?P<owner>[^:]+):\s*(?P<desc>.+?)(?:\s*[\(\[]\s*(?:due|by|target)?:?\s*(?P<due>[^\)\]]+)[\)\]])?$",
    re.IGNORECASE,
)

# First-segment keywords that indicate non-action content (Q&A, headers, roles).
_NON_ACTION_PREFIXES: frozenset[str] = frozenset({
    "question", "q", "answer", "answered by", "answered",
    "decision", "risk", "note", "discussion", "topic",
    "agenda", "attendee", "presenter", "facilitator",
})

_BULLET_PREFIX_RE = re.compile(r"^(?:[\u2022\u25cf\u25e6\u00b7\-\*\u2013\u2014]+|\(?\d+[.)])\s*")
_FONT_SIZE_RE = re.compile(r"font-size\s*:\s*([0-9]+(?:\.[0-9]+)?)pt", re.IGNORECASE)

# Owner validation — reject role names, slash-separated entries, and empty/placeholder values
_BLOCKED_OWNERS = frozenset({
    'presenter', 'facilitator', 'unknown', 'team', 'tbd', 'tbc', 'all', 'n/a',
    'na', 'none', 'everyone', 'group', 'attendees', 'participants',
    'asap', 'immediately', 'urgent', 'ongoing', 'eod', 'eow', 'today', 'tomorrow',
})

# Matches date-range owners like "Aug 14-15", "September 2", "Oct 1"
_DATE_OWNER_RE = re.compile(
    r'^(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|'
    r'jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)'
    r'\s+\d',
    re.IGNORECASE,
)


def _is_valid_owner(name: str) -> bool:
    """Return True if name looks like a real person (not a role or placeholder)."""
    if not name or len(name.strip()) < 2:
        return False
    n = name.strip().lower()
    # Block role names and placeholders
    if n in _BLOCKED_OWNERS:
        return False
    # Block slash-separated entries (multiple people or role/name combos)
    if '/' in name:
        return False
    # Block entries that are purely role-like (no space in a short string)
    if len(name.split()) == 1 and len(name) > 12:
        return False  # Long single-word entries are likely roles/emails
    # Block date-range entries like "Aug 14-15" or "September 2"
    if _DATE_OWNER_RE.match(name.strip()):
        return False
    return True


def _parse_action_item_line(line: str) -> "dict | None":
    """Parse 'Owner: description (due Date)' bullet line. Returns None if no description."""
    stripped = line.strip()
    if not stripped:
        return None
    # Reject Q&A format: "Question | ..." or "Answer | ..." — pipe/colon-delimited non-action rows.
    first_segment = re.split(r"[|]", stripped)[0].strip().lower()
    if first_segment in _NON_ACTION_PREFIXES:
        return None
    # Reject "No action items identified..." — allow optional qualifiers like "formal", "additional".
    if re.match(r'^no\s+(?:\w+\s+)*action\s+items?\b', stripped, re.IGNORECASE) or \
       re.match(r'^none\s+identified\b', stripped, re.IGNORECASE) or \
       re.match(r'^no\s+(?:\w+\s+)*actions?\s*[.—\-:]', stripped, re.IGNORECASE) or \
       re.match(r'^no\s+formal\b', stripped, re.IGNORECASE):
        return None
    # Reject Q&A prose — any line containing a question mark is a question/answer exchange.
    if '?' in stripped:
        return None
    # Handle pipe-delimited format: "Description | Owner | Due date"
    if '|' in stripped:
        parts = [p.strip() for p in stripped.split('|')]
        desc = parts[0].strip()
        if desc and len(desc) > 5:
            owner_candidate = parts[1].strip() if len(parts) > 1 else None
            due_candidate = parts[2].strip() if len(parts) > 2 else None
            owner = owner_candidate if (owner_candidate and _is_valid_owner(owner_candidate)) else None
            due = shared_lib.parse_date_str(due_candidate) if due_candidate else None
            return {"owner": owner, "description": desc, "due_date": due}
    m = _ACTION_ITEM_RE.match(stripped)
    if m and m.group("desc"):
        due = shared_lib.parse_date_str(m.group("due")) if m.group("due") else None
        owner = m.group("owner").strip() if m.group("owner") else None
        if owner and not _is_valid_owner(owner):
            owner = None
        return {
            "owner": owner,
            "description": m.group("desc").strip(),
            "due_date": due,
        }
    # Fallback: treat whole line as description, no owner/due
    if stripped:
        return {"owner": None, "description": stripped, "due_date": None}
    return None


def _normalize_heading_text(text: str) -> str:
    return " ".join((text or "").replace("\xa0", " ").strip().rstrip(":").lower().split())


def _split_structured_lines(text: str) -> list[str]:
    normalized = (text or "").replace("\xa0", " ").replace("\r", "")
    raw_lines = [line.strip() for line in normalized.split("\n") if line.strip()]
    if not raw_lines and normalized.strip():
        raw_lines = [normalized.strip()]
    items: list[str] = []
    for line in raw_lines:
        cleaned = _BULLET_PREFIX_RE.sub("", line).strip()
        if cleaned:
            items.append(" ".join(cleaned.split()))
    return items


# ---------------------------------------------------------------------------
# OneNote HTML parser
# ---------------------------------------------------------------------------

class _OneNoteParser(HTMLParser):
    """Extract structured fields from a OneNote HTML export."""

    # Section heading names (case-insensitive) that we parse by heading
    _SECTION_MAP = {
        "key takeaways": "takeaways",
        "takeaways": "takeaways",
        "action items": "action_items",
        "actions": "action_items",
        "immediate next steps": "action_items",
        "next steps": "action_items",
        "decisions": "decisions",
        "risks": "risks",
        "risks and issues": "risks",
        "attendees": "attendees_heading",
        "present": "attendees_heading",
    }

    def __init__(self):
        super().__init__()
        self._title_text = []
        self._in_title = False
        self._in_paragraph = False
        self._in_heading = False
        self._heading_level = 0
        self._current_heading = []
        self._current_paragraph = []
        self._current_section = None
        self._current_li = []
        self._in_li = False
        self._in_table = False
        self._in_td = False
        self._in_p = False
        self._current_row = []
        self._current_td = []
        self._current_p = []
        self._current_p_style = ""
        self._current_p_bold = False
        self._table_rows = []
        self._sections = {
            "title": [],
            "takeaways": [],
            "action_items_raw": [],   # raw bullet lines
            "action_items_table": [], # table rows
            "decisions": [],
            "risks": [],
            "attendees": [],
            "attendees_heading": [],
        }
        self._all_text = []
        self._h1_texts = []
        self._session_date_from_content = None

    def _font_size(self, style: str) -> float:
        match = _FONT_SIZE_RE.search(style or "")
        return float(match.group(1)) if match else 0.0

    def _is_title_paragraph(self, text: str, style: str) -> bool:
        if not text or _normalize_heading_text(text) in self._SECTION_MAP:
            return False
        return self._font_size(style) >= 18.0

    def _capture_section_paragraph(self, text: str) -> None:
        items = _split_structured_lines(text)
        if not items:
            return
        if self._current_section == "takeaways":
            self._sections["takeaways"].extend(items)
        elif self._current_section == "action_items":
            self._sections["action_items_raw"].extend(items)
        elif self._current_section == "decisions":
            self._sections["decisions"].extend(items)
        elif self._current_section == "risks":
            self._sections["risks"].extend(items)
        elif self._current_section == "attendees_heading":
            self._sections["attendees_heading"].extend(items)

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        if tag == "title":
            self._in_title = True
        elif tag == "p":
            self._in_paragraph = True
            self._current_paragraph = []
        elif tag in ("h1", "h2", "h3", "h4"):
            self._in_heading = True
            self._heading_level = int(tag[1])
            self._current_heading = []
        elif tag == "p":
            self._in_p = True
            self._current_p = []
            self._current_p_style = attrs_dict.get("style", "")
            self._current_p_bold = "font-weight:bold" in self._current_p_style.replace(" ", "").lower()
        elif tag == "li":
            self._in_li = True
            self._current_li = []
        elif tag == "table":
            self._in_table = True
            self._table_rows = []
        elif tag == "tr":
            self._current_row = []
        elif tag in ("td", "th"):
            self._in_td = True
            self._current_td = []
        elif tag == "span" and self._in_p:
            span_style = (attrs_dict.get("style", "") or "").replace(" ", "").lower()
            if "font-weight:bold" in span_style:
                self._current_p_bold = True
        elif tag == "br":
            if self._in_p:
                self._current_p.append("\n")
            if self._in_li:
                self._current_li.append("\n")
            if self._in_td:
                self._current_td.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
            self._sections["title"].append("".join(self._title_text).strip())
        elif tag == "p":
            paragraph_text = " ".join("".join(self._current_paragraph).split()).strip()
            section_key = self._SECTION_MAP.get(paragraph_text.lower())
            if section_key is not None:
                self._current_section = section_key
            self._in_paragraph = False
        elif tag in ("h1", "h2", "h3", "h4"):
            heading_text = "".join(self._current_heading).strip()
            if self._heading_level == 1:
                self._h1_texts.append(heading_text)
            section_key = self._SECTION_MAP.get(heading_text.lower())
            # h1/h2 always set the section (including resetting to None for unknown sections).
            # h3/h4 are sub-headings within a section — only update if they map to a known
            # section key, otherwise inherit the parent section so <li> items aren't lost.
            if self._heading_level <= 2 or section_key is not None:
                self._current_section = section_key
            self._in_heading = False
        elif tag == "p":
            paragraph_text = "".join(self._current_p).strip()
            self._in_p = False
            if paragraph_text and not self._in_td:
                normalized_heading = _normalize_heading_text(paragraph_text)
                section_key = self._SECTION_MAP.get(normalized_heading)
                if section_key is not None and (self._current_p_bold or len(paragraph_text) <= 40):
                    self._current_section = section_key
                else:
                    if not self._session_date_from_content:
                        match = _DATE_RE.search(paragraph_text)
                        if match:
                            self._session_date_from_content = shared_lib.parse_date_str(match.group(0))
                    if self._is_title_paragraph(paragraph_text, self._current_p_style):
                        self._sections["title"].append(" ".join(paragraph_text.split()))
                    elif (
                        self._current_p_bold
                        and self._current_section in {"takeaways", "action_items", "decisions", "risks", "attendees_heading"}
                        and len(" ".join(paragraph_text.split())) <= 80
                    ):
                        pass
                    else:
                        self._capture_section_paragraph(paragraph_text)
        elif tag == "li":
            li_text = "".join(self._current_li).strip()
            self._in_li = False
            if li_text:
                self._all_text.append(li_text)
                if self._current_section == "takeaways":
                    self._sections["takeaways"].append(li_text)
                elif self._current_section == "action_items":
                    self._sections["action_items_raw"].append(li_text)
                elif self._current_section == "decisions":
                    self._sections["decisions"].append(li_text)
                elif self._current_section == "risks":
                    self._sections["risks"].append(li_text)
                elif self._current_section in ("attendees_heading",):
                    self._sections["attendees_heading"].append(li_text)
        elif tag in ("td", "th"):
            self._current_row.append("".join(self._current_td).strip())
            self._in_td = False
        elif tag == "tr":
            if self._current_row:
                self._table_rows.append(self._current_row)
        elif tag == "table":
            self._in_table = False
            if self._current_section == "action_items":
                self._sections["action_items_table"].extend(self._table_rows)

    def handle_data(self, data):
        text = data
        inline_text = data.replace("\r", " ").replace("\n", " ").replace("\t", " ")
        if self._in_title:
            self._title_text.append(inline_text)
        if self._in_paragraph:
            self._current_paragraph.append(text)
        if self._in_heading:
            self._current_heading.append(inline_text)
        if self._in_li:
            self._current_li.append(inline_text)
        if self._in_td:
            self._current_td.append(inline_text)
        if self._in_p:
            self._current_p.append(inline_text)
        stripped = text.strip()
        if stripped:
            self._all_text.append(stripped)

    def result(self) -> dict:
        # Title: prefer <title> tag, fall back to first <h1>
        title_candidates = [t for t in self._sections["title"] if t]
        title = title_candidates[0] if title_candidates else (self._h1_texts[0] if self._h1_texts else "")

        # Date from title
        session_date = _extract_date_from_title(title) or self._session_date_from_content

        # Attendees: prefer heading-delimited list, fall back to "Attendees:" line in raw text
        attendees = self._sections.get("attendees_heading", [])

        # Action items: prefer table, fall back to bullet list
        action_items = []
        if self._sections["action_items_table"]:
            # Table: first row may be header; look for Owner/Action/Due columns
            rows = self._sections["action_items_table"]
            if rows:
                header = [c.lower() for c in rows[0]]
                # Try to identify column indices
                owner_idx = next((i for i, h in enumerate(header) if "owner" in h or "assigned" in h), None)
                desc_idx = next((i for i, h in enumerate(header) if "action" in h or "item" in h or "description" in h or "task" in h), None)
                due_idx = next((i for i, h in enumerate(header) if "due" in h or "date" in h or "target" in h), None)
                data_rows = rows[1:] if owner_idx is not None or desc_idx is not None else rows
                for row in data_rows:
                    if not any(row):
                        continue
                    owner = row[owner_idx].strip() if owner_idx is not None and owner_idx < len(row) else ""
                    desc = row[desc_idx].strip() if desc_idx is not None and desc_idx < len(row) else " | ".join(row)
                    due = row[due_idx].strip() if due_idx is not None and due_idx < len(row) else None
                    # Reject Q&A format and non-action prefixes in table rows
                    first_segment = re.split(r"[|]", desc)[0].strip().lower()
                    if first_segment in _NON_ACTION_PREFIXES or '?' in desc:
                        continue
                    due_parsed = shared_lib.parse_date_str(due) if due else None
                    if desc:
                        action_items.append({"owner": owner or None, "description": desc, "due_date": due_parsed})
        else:
            # Bullet list: try "Owner: Description (due Date)" pattern
            for line in self._sections["action_items_raw"]:
                item = _parse_action_item_line(line)
                if item:
                    action_items.append(item)

        return {
            "session_title": title,
            "session_date": session_date,
            "attendees": attendees,
            "takeaways": self._sections["takeaways"],
            "action_items": action_items,
            "decisions": self._sections["decisions"],
            "risks": self._sections["risks"],
            "raw_text": " ".join(self._all_text),
        }


# ---------------------------------------------------------------------------
# Session parsing
# ---------------------------------------------------------------------------

def _parse_session(sr: SessionRaw) -> dict:
    """Parse a SessionRaw into a canonical session dict."""
    parser = _OneNoteParser()
    parser.feed(sr.raw_html)
    data = parser.result()

    session_id = shared_lib.sha256_str(sr.raw_html)

    # Infer meeting_type, recurring_cadence, and series_key from title
    session_title = data.get("session_title", "")

    # Fallback to filename stem if no title was extracted from HTML
    if not session_title:
        stem = Path(sr.source_ref).stem if sr.source_ref else ""
        # Strip common timestamp suffixes like _20260824, _v2, etc.
        stem = re.sub(r'[_\s-]+\d{4,}.*$', '', stem).strip()
        session_title = stem if stem else "Unknown Meeting"
    session_date = (
        data.get("session_date")
        or _extract_date_from_title(session_title)
        or _extract_date_from_filename(sr.source_ref)
    )
    meeting_type = _infer_meeting_type(session_title)
    recurring_cadence = _infer_cadence(session_title)
    series_key = _derive_series_key(session_title) if session_title else None

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Build action item list with IDs
    action_items = []
    for ai in data.get("action_items", []):
        owner = (ai.get("owner") or "").strip()
        description = (ai.get("description") or "").strip()
        if not description:
            continue
        identity_key = _action_item_identity_key(owner, description)
        ai_id = shared_lib.sha256_str(identity_key)
        action_items.append({
            "id": ai_id,
            "identity_key": identity_key,
            "session_id": session_id,
            "owner": owner or None,
            "description": description,
            "due_date": ai.get("due_date"),
            "status": "open",
            "inferred_priority": None,
            "confidence": None,
            "recurrence_count": 1,
            "first_seen_date": session_date,
            "last_seen_date": session_date,
            "linked_jira_key": None,
            "linked_ss_row_id": None,
        })

    return {
        "id": session_id,
        "source_ref": sr.source_ref,
        "session_title": session_title,
        "session_date": session_date,
        "meeting_type": meeting_type,
        "recurring_cadence": recurring_cadence,
        "series_key": series_key,
        "attendees": json.dumps(data.get("attendees", [])),
        "attendees_normalized": None,   # Stage 2 fills this
        "takeaways": json.dumps(data.get("takeaways", [])),
        "decisions": json.dumps(data.get("decisions", [])),
        "risks": json.dumps(data.get("risks", [])),
        "ai_themes": None,              # Stage 2 fills this
        "raw_text": data.get("raw_text", ""),
        "brief_text": None,             # Stage 3 fills this
        "brief_fingerprint": None,
        "brief_generated_at": None,
        "extracted_at": None,           # Stage 2 fills this — MUST stay None here
        "ingested_at": now_iso,
        "action_items": action_items,   # local key, not a DB column
    }


# ---------------------------------------------------------------------------
# DB upsert
# ---------------------------------------------------------------------------

def _upsert_session(conn, session: dict) -> bool:
    """Upsert session and its action items. Returns True if content changed."""
    existing = conn.execute(
        "SELECT id FROM meeting_session WHERE id = ?", (session["id"],)
    ).fetchone()

    conn.execute(
        """
        INSERT INTO meeting_session
            (id, source_ref, session_title, session_date, meeting_type, recurring_cadence,
             series_key, attendees, attendees_normalized, takeaways, decisions, risks,
             ai_themes, raw_text, brief_text, brief_fingerprint, brief_generated_at,
             ingested_at, extracted_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            source_ref=excluded.source_ref,
            session_title=excluded.session_title,
            session_date=excluded.session_date,
            meeting_type=excluded.meeting_type,
            recurring_cadence=excluded.recurring_cadence,
            series_key=excluded.series_key,
            attendees=excluded.attendees,
            takeaways=excluded.takeaways,
            decisions=excluded.decisions,
            risks=excluded.risks,
            raw_text=excluded.raw_text,
            ingested_at=excluded.ingested_at
        """,
        (
            session["id"], session["source_ref"], session["session_title"],
            session["session_date"], session["meeting_type"], session["recurring_cadence"],
            session["series_key"],
            session["attendees"], session["attendees_normalized"],
            session["takeaways"], session["decisions"], session["risks"],
            session["ai_themes"], session["raw_text"],
            session["brief_text"], session["brief_fingerprint"], session["brief_generated_at"],
            session["ingested_at"], session["extracted_at"],
        ),
    )

    # Upsert action items
    for ai in session["action_items"]:
        existing_ai = conn.execute(
            "SELECT id FROM meeting_action_item WHERE identity_key = ?",
            (ai["identity_key"],),
        ).fetchone()
        if existing_ai:
            action_item_id = existing_ai[0]
            conn.execute(
                """
                UPDATE meeting_action_item
                SET owner = ?,
                    description = ?,
                    due_date = COALESCE(?, due_date)
                WHERE id = ?
                """,
                (ai["owner"], ai["description"], ai["due_date"], action_item_id),
            )
        else:
            action_item_id = ai["id"]
            conn.execute(
                """
                INSERT INTO meeting_action_item
                    (id, identity_key, owner, description, due_date, status,
                     inferred_priority, confidence, recurrence_count,
                     first_seen_date, last_seen_date, linked_jira_key, linked_ss_row_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    action_item_id, ai["identity_key"], ai["owner"], ai["description"],
                    ai["due_date"], ai["status"], ai["inferred_priority"], ai["confidence"],
                    ai["recurrence_count"], ai["first_seen_date"], ai["last_seen_date"],
                    ai["linked_jira_key"], ai["linked_ss_row_id"],
                ),
            )
        conn.execute(
            """
            INSERT OR IGNORE INTO meeting_action_item_session (action_item_id, session_id)
            VALUES (?, ?)
            """,
            (action_item_id, session["id"]),
        )
        rollup = conn.execute(
            """
            SELECT COUNT(DISTINCT ms.id), MIN(ms.session_date), MAX(ms.session_date)
            FROM meeting_action_item_session mais
            JOIN meeting_session ms ON ms.id = mais.session_id
            WHERE mais.action_item_id = ?
            """,
            (action_item_id,),
        ).fetchone()
        conn.execute(
            """
            UPDATE meeting_action_item
            SET recurrence_count = ?,
                first_seen_date = ?,
                last_seen_date = ?
            WHERE id = ?
            """,
            (
                rollup[0] or 0,
                rollup[1],
                rollup[2],
                action_item_id,
            ),
        )
    conn.commit()
    return existing is None  # True = new row


# ---------------------------------------------------------------------------
# Cadence gap detection
# ---------------------------------------------------------------------------

_CADENCE_WINDOW_WEEKS = {
    "weekly": (1, 8),       # check window size 1 week, look back 8 weeks
    "bi-weekly": (2, 8),    # check window size 2 weeks, look back 8 weeks
}


def _load_cancelled_sessions(config_dir: Path) -> list:
    """Load the operator-maintained list of known-cancelled session dates.

    File: meeting_minutes/config/cancelled_sessions.json
    Format:
        {
          "cancelled_dates": [
            {"date": "2026-08-25", "reason": "US Holiday", "series_key": null},
            {"date": "2026-09-01", "reason": "Facilitator OOO", "series_key": "Weekly BIOS PjM Standup Meeting"}
          ]
        }
    A null series_key applies the cancellation to ALL recurring series on that date.
    """
    path = config_dir / "cancelled_sessions.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("cancelled_dates", [])
    except Exception as exc:
        print(f"[{SCRIPT_NAME}] WARNING: Could not parse cancelled_sessions.json: {exc}", flush=True)
        return []


def _is_date_cancelled(date_str: str, series_key: str, cancelled: list) -> str | None:
    """Return the cancellation reason if this date+series is in the cancelled list, else None."""
    for entry in cancelled:
        entry_date = (entry.get("date") or "").strip()
        entry_series = entry.get("series_key")  # None means all series
        if entry_date == date_str:
            if entry_series is None or entry_series == series_key:
                return entry.get("reason", "cancelled")
    return None


def _check_cadence_gaps(conn, config_dir: Path, cancelled: list) -> list:
    """Check recurring series for missing sessions and return gap warnings.

    For each series with a known weekly or bi-weekly cadence, inspects the last
    8 weeks for windows that have no session and are not in cancelled_sessions.json.

    Returns a list of warning dicts: {series_key, window_start, window_end, cadence}.
    """
    today = datetime.now(timezone.utc).date()
    warnings = []

    # Query all series with a recognised recurring cadence
    rows = conn.execute(
        """
        SELECT series_key, recurring_cadence
        FROM meeting_session
        WHERE series_key IS NOT NULL
          AND recurring_cadence IN ('weekly', 'bi-weekly')
          AND session_date IS NOT NULL
        GROUP BY series_key, recurring_cadence
        """
    ).fetchall()

    for series_key, cadence in rows:
        window_weeks, lookback_weeks = _CADENCE_WINDOW_WEEKS.get(cadence, (None, None))
        if window_weeks is None:
            continue

        # Collect all session dates for this series in the lookback window
        cutoff = today - timedelta(weeks=lookback_weeks)
        session_dates = set(
            r[0]
            for r in conn.execute(
                "SELECT session_date FROM meeting_session "
                "WHERE series_key = ? AND session_date >= ? AND session_date IS NOT NULL",
                (series_key, cutoff.isoformat()),
            ).fetchall()
        )

        # Walk through each expected window from the cutoff up to today
        window_start = cutoff
        while window_start <= today - timedelta(weeks=window_weeks):
            window_end = window_start + timedelta(weeks=window_weeks) - timedelta(days=1)
            # Check if any session falls within this window
            has_session = any(
                window_start.isoformat() <= d <= window_end.isoformat()
                for d in session_dates
            )
            if not has_session:
                # Check if any day in the window is marked cancelled for this series
                cancellation_reason = None
                check_day = window_start
                while check_day <= window_end:
                    reason = _is_date_cancelled(check_day.isoformat(), series_key, cancelled)
                    if reason:
                        cancellation_reason = reason
                        break
                    check_day += timedelta(days=1)

                if not cancellation_reason:
                    warnings.append({
                        "series_key": series_key,
                        "cadence": cadence,
                        "window_start": window_start.isoformat(),
                        "window_end": window_end.isoformat(),
                    })

            window_start += timedelta(weeks=window_weeks)

    return warnings


# ---------------------------------------------------------------------------
# Consumer CSV output
# ---------------------------------------------------------------------------

def _write_consumer_csvs(sessions: list, mm_root: Path, config: dict) -> None:
    """Write consumer CSVs to outputs/consumer/."""
    consumer_dir = mm_root / config["outputs"]["consumer_dir"]
    consumer_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    sessions_file = consumer_dir / f"{config['outputs']['sessions_file']}_{stamp}.csv"
    actions_file = consumer_dir / f"{config['outputs']['action_items_file']}_{stamp}.csv"

    session_fields = [
        "id", "source_ref", "session_title", "session_date", "meeting_type",
        "recurring_cadence", "ingested_at",
    ]
    with open(sessions_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=session_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(sessions)

    action_fields = [
        "id", "session_id", "owner", "description", "due_date",
        "status", "first_seen_date", "last_seen_date", "recurrence_count",
    ]
    all_actions = [ai for s in sessions for ai in s["action_items"]]
    with open(actions_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=action_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(all_actions)

    print(f"[{SCRIPT_NAME}] Wrote {sessions_file.name} ({len(sessions)} rows)", flush=True)
    print(f"[{SCRIPT_NAME}] Wrote {actions_file.name} ({len(all_actions)} rows)", flush=True)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Ingest OneNote HTML meeting minutes into SQLite.")
    parser.add_argument("--root", help="Path to Reporting/ directory")
    parser.add_argument("--dry-run", action="store_true", help="Parse and report without writing to DB")
    parser.add_argument("--force", action="store_true", help="Skip the new-file gate and always run ingest")
    args = parser.parse_args()

    reporting_root = Path(args.root) if args.root else _REPORTING_ROOT
    mm_root = reporting_root / "meeting_minutes"
    inputs_dir = mm_root / "inputs"
    config_path = mm_root / "config" / "meeting_minutes_config.json"

    if not args.force and not args.dry_run:
        manifest_path = str(
            reporting_root / "orchestrator" / "manifests" / "meeting_minutes_ingest_manifest.json"
        )
        if not _has_new_htm_files(str(inputs_dir), manifest_path):
            print(
                f"[{SCRIPT_NAME}] No new .htm files since last ingest — skipping (use --force to override).",
                flush=True,
            )
            return 0

    config = shared_lib.load_json_config(str(config_path))

    sessions_raw = fetch_sessions(inputs_dir, config)
    if not sessions_raw:
        print(f"[{SCRIPT_NAME}] WARNING: No HTML files found in {inputs_dir}", flush=True)
        return 2

    parsed = [_parse_session(sr) for sr in sessions_raw]
    print(f"[{SCRIPT_NAME}] Parsed {len(parsed)} session(s)", flush=True)

    if args.dry_run:
        for s in parsed:
            print(
                f"[{SCRIPT_NAME}] DRY-RUN: {s['session_date']} — {s['session_title']} "
                f"({len(s['action_items'])} actions)",
                flush=True,
            )
        return 0

    db_path = str(reporting_root / "shared" / "db" / "reporting.db")
    os.makedirs(str(reporting_root / "shared" / "db"), exist_ok=True)
    conn = None
    conn = shared_lib.open_db_with_migrations(db_path, str(reporting_root))
    try:
        inserted, skipped = 0, 0
        for session in parsed:
            changed = _upsert_session(conn, session)
            if changed:
                inserted += 1
            else:
                skipped += 1
        print(f"[{SCRIPT_NAME}] Upserted {inserted} session(s), {skipped} unchanged", flush=True)

        # Cadence gap detection — warn on missing sessions not in cancelled_sessions.json
        config_dir = mm_root / "config"
        cancelled = _load_cancelled_sessions(config_dir)
        gap_warnings = _check_cadence_gaps(conn, config_dir, cancelled)
        if gap_warnings:
            print(
                f"[{SCRIPT_NAME}] WARNING: {len(gap_warnings)} cadence gap(s) detected "
                "(sessions expected but not found — add to cancelled_sessions.json if intentional):",
                flush=True,
            )
            for w in gap_warnings:
                print(
                    f"  • {w['series_key']} [{w['cadence']}]: "
                    f"no session {w['window_start']} → {w['window_end']}",
                    flush=True,
                )
        else:
            print(f"[{SCRIPT_NAME}] Cadence check: no unexpected gaps detected.", flush=True)

        _write_consumer_csvs(parsed, mm_root, config)
        return 0
    except Exception as e:
        print(f"[{SCRIPT_NAME}] ERROR: {e}", flush=True)
        return 1
    finally:
        if conn:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
