"""ss_shared.py — Smartsheet module shared utilities and canonical data model.

Mirrors the role of jira_shared.py in the JIRA module.  All Smartsheet scripts
import from here; this module in turn imports generic utilities from shared_lib.

Import pattern
--------------
Smartsheet scripts live at  Reporting/Smartsheet/scripts/.
This file inserts  Reporting/shared/scripts/  onto sys.path so that shared_lib
is importable without any further path manipulation in sibling scripts.
"""

import json
import os
import re
import sys
from dataclasses import dataclass
from typing import Optional

# ---------------------------------------------------------------------------
# Shared platform library path injection
# ---------------------------------------------------------------------------
_SS_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS_DIR = os.path.normpath(
    os.path.join(_SS_SCRIPTS_DIR, "..", "..", "shared", "scripts")
)
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)

from shared_lib import (  # noqa: E402
    DATA_SOURCE_SMARTSHEET,
    get_db_path,
    load_json_config,
    open_db,
    parse_date_str,
    parse_datetime_str,
    register_data_source,
    safe_token,
    sha256_str,
    utc_now,
    utc_stamp,
    write_json,
)

__all__ = [
    # Re-exported from shared_lib for convenience of sibling scripts
    "DATA_SOURCE_SMARTSHEET",
    "get_db_path",
    "load_json_config",
    "open_db",
    "parse_date_str",
    "parse_datetime_str",
    "register_data_source",
    "safe_token",
    "sha256_str",
    "utc_now",
    "utc_stamp",
    "write_json",
    # ss-specific exports
    "CanonicalIPPRow",
    "build_canonical_row",
    "load_ss_config",
    "DEPTH_RELEASE",
    "DEPTH_MILESTONE",
    "DEPTH_CLUSTER",
    "DEPTH_SUBTASK",
    "DEPTH_NON_BIOS",
    "DEPTH_LABELS",
    "ACTIVE_STATUSES",
    "TERMINAL_STATUSES",
    "ARCHIVE_LIVE",
    "ARCHIVE_PENDING",
    "ARCHIVE_EXCLUDED",
]

# ---------------------------------------------------------------------------
# IPP depth constants
# ---------------------------------------------------------------------------
DEPTH_RELEASE   = 1
DEPTH_MILESTONE = 2
DEPTH_CLUSTER   = 3
DEPTH_SUBTASK   = 4
DEPTH_NON_BIOS  = 5

DEPTH_LABELS = {
    1: "Release",
    2: "Milestone",
    3: "Cluster",
    4: "Sub-task",
    5: "Non-BIOS",
}

# ---------------------------------------------------------------------------
# Status constants
# ---------------------------------------------------------------------------
STATUS_COMPLETE        = "Complete"
STATUS_IN_PROGRESS     = "In Progress"
STATUS_NOT_STARTED     = "Not Started"
STATUS_AT_RISK         = "At Risk"
STATUS_NOT_APPLICABLE  = "Not Applicable"

ACTIVE_STATUSES   = {STATUS_IN_PROGRESS, STATUS_NOT_STARTED, STATUS_AT_RISK}
TERMINAL_STATUSES = {STATUS_COMPLETE, STATUS_NOT_APPLICABLE}

# ---------------------------------------------------------------------------
# Archive state constants
# ---------------------------------------------------------------------------
ARCHIVE_LIVE     = None      # blank cell — active row
ARCHIVE_PENDING  = "Pending" # flagged for archival, still live in reports
ARCHIVE_EXCLUDED = "Y"       # fully archived — excluded at ingest


# ---------------------------------------------------------------------------
# Canonical data model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CanonicalIPPRow:
    """Canonical representation of a single IPP row from Smartsheet.

    Mirrors the pattern of CanonicalIssueRecord in the JIRA module.
    All absent / blank fields are represented as empty strings or None
    rather than omitted, so downstream code can rely on field presence.

    Immutable (frozen=True) to prevent accidental mutation during pipeline
    processing — the same contract as CanonicalIssueRecord.
    """

    # ---- Identity ----------------------------------------------------------
    row_id: str              # Smartsheet row ID (string representation)
    parent_id: Optional[str] # Smartsheet parent row ID; None for root rows

    # ---- Core planning fields ----------------------------------------------
    activity: str
    release: str
    team_responsible: str
    activity_owner: str
    depth: str               # Raw depth string: "2: Milestone" etc.
    depth_level: int         # Extracted integer: 1–5
    status: str
    start_date: Optional[str]       # ISO date "YYYY-MM-DD" or None
    end_date: Optional[str]         # ISO date "YYYY-MM-DD" or None
    project_milestone: str
    percent_complete: Optional[float]  # 0.0–100.0 (as-reported scale) or None
    duration: Optional[str]         # "64d" etc.

    # ---- Workstreams (normalized from multi-value cell) --------------------
    workstreams: tuple              # Tuple of individual workstream strings

    # ---- Signals -----------------------------------------------------------
    flags: Optional[str]            # ">4 weeks late" etc.
    archive: Optional[str]          # None = live, "Pending" = flagged, "Y" never stored
    tracking_a: bool                # "x" marker in Tracking A column

    # ---- Cross-reference ---------------------------------------------------
    predecessor_raw: Optional[str]  # Raw Predecessor cell (row refs or free text)
    links_raw: Optional[str]        # Raw Links cell
    jira_issue_keys: tuple          # Extracted BDEV-XXXXX keys from links_raw

    # ---- Ownership / audit -------------------------------------------------
    update_owner: Optional[str]
    last_updated_by: Optional[str]
    last_updated_date: Optional[str]  # ISO datetime string or None

    # ---- Pipeline internals ------------------------------------------------
    row_hash: str           # SHA-256 of stable key fields
    extras_json: str        # JSON blob of unmapped columns


# ---------------------------------------------------------------------------
# Internal parsing helpers
# ---------------------------------------------------------------------------

def _extract_depth_level(depth_str: str) -> int:
    """Extract the integer level from a depth string like '2: Milestone'."""
    m = re.match(r"^(\d+):", (depth_str or "").strip())
    return int(m.group(1)) if m else 0


_JIRA_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9_]+-\d+)\b")


def _extract_jira_keys(links_raw: Optional[str]) -> tuple:
    """Extract unique JIRA issue keys (e.g. BDEV-36192) from a links cell value."""
    if not links_raw:
        return ()
    keys = _JIRA_KEY_RE.findall(links_raw)
    seen: set = set()
    result = []
    for k in keys:
        if k not in seen:
            seen.add(k)
            result.append(k)
    return tuple(result)


def _normalize_workstreams(raw: str) -> tuple:
    """Split a multi-value workstream cell into a deduplicated, normalized tuple.

    Smartsheet workstream cells can contain newline- or comma-separated values
    such as "Finance\\nITC\\nOTI\\nPMI\\nSTP".
    """
    if not raw or raw.strip() in ("N/A", ""):
        return ()
    parts = re.split(r"[\n,]+", raw)
    seen: set = set()
    result = []
    for p in parts:
        p = p.strip()
        if p and p not in seen:
            seen.add(p)
            result.append(p)
    return tuple(result)


def _parse_percent(raw: str) -> Optional[float]:
    """Parse a percent-complete value to a float on the 0–100 scale, or None."""
    if not raw:
        return None
    raw = raw.strip().rstrip("%")
    try:
        val = float(raw)
        # Smartsheet sometimes stores as 0–1 decimal
        if 0.0 < val <= 1.0 and "." in raw:
            return round(val * 100, 2)
        return round(val, 2)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Factory function
# ---------------------------------------------------------------------------

def build_canonical_row(
    row_id: str,
    parent_id: Optional[str],
    cells: dict,           # {column_title: raw_cell_value_str}
    col_map: dict,         # {canonical_field_name: column_title_in_sheet}
    extras_columns: list,  # column titles not covered by col_map
) -> CanonicalIPPRow:
    """Construct a CanonicalIPPRow from mapped cell values.

    Args:
        row_id:         Smartsheet row ID.
        parent_id:      Smartsheet parent row ID, or None.
        cells:          Flat dict mapping column title → string cell value.
        col_map:        Engagement config's column_mappings section.
        extras_columns: List of column titles to carry through as extras_json.
    """

    def get(field_name: str) -> str:
        title = col_map.get(field_name, "")
        return (cells.get(title) or "").strip()

    depth_raw = get("depth")
    links_raw = get("links") or None
    tracking_raw = get("tracking_a")

    extras = {col: cells[col] for col in extras_columns if cells.get(col)}
    extras_json = json.dumps(extras, ensure_ascii=False) if extras else "{}"

    hash_payload = "|".join([
        str(row_id),
        get("activity"),
        get("release"),
        get("status"),
        get("start_date"),
        get("end_date"),
        get("depth"),
    ])

    return CanonicalIPPRow(
        row_id=str(row_id),
        parent_id=str(parent_id) if parent_id else None,
        activity=get("activity"),
        release=get("release"),
        team_responsible=get("team_responsible"),
        activity_owner=get("activity_owner"),
        depth=depth_raw,
        depth_level=_extract_depth_level(depth_raw),
        status=get("status"),
        start_date=parse_date_str(get("start_date")),
        end_date=parse_date_str(get("end_date")),
        project_milestone=get("project_milestone"),
        percent_complete=_parse_percent(get("percent_complete")),
        duration=get("duration") or None,
        workstreams=_normalize_workstreams(get("workstream")),
        flags=get("flags") or None,
        archive=get("archive") or None,
        tracking_a=bool(tracking_raw and tracking_raw.strip()),
        predecessor_raw=get("predecessor") or None,
        links_raw=links_raw,
        jira_issue_keys=_extract_jira_keys(links_raw),
        update_owner=get("update_owner") or None,
        last_updated_by=get("last_updated_by") or None,
        last_updated_date=parse_datetime_str(get("last_updated_date")),
        row_hash=sha256_str(hash_payload),
        extras_json=extras_json,
    )


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def load_ss_config(root: str) -> dict:
    """Load the Smartsheet engagement config from root/config/ss_engagement_config.json."""
    path = os.path.join(root, "config", "ss_engagement_config.json")
    if not os.path.exists(path):
        raise RuntimeError(f"Smartsheet config not found: {path}")
    return load_json_config(path)
