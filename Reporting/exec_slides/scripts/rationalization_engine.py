"""
Cross-source rationalization engine for exec slides.

Resolves contradictions between meeting intelligence, JIRA, and IPP data
before they reach Opus. Produces RationalizedSignal objects that Opus reads
as pre-verified facts, replacing raw contradictory signals in context.
"""
from __future__ import annotations
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

# Ensure shared/scripts is importable regardless of how this module is loaded.
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_EXEC_SLIDES_DIR = os.path.dirname(_SCRIPTS_DIR)
_ROOT_DIR = os.path.dirname(_EXEC_SLIDES_DIR)
_SHARED_SCRIPTS = os.path.join(_ROOT_DIR, "shared", "scripts")
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from release_normalizer import normalize_ipp_release


_KEY_PATTERN = re.compile(r'\b(BDEV-\d{4,6})\b', re.IGNORECASE)
_RESOLVED_MARKER = "[RESOLVED]"
_STILL_OPEN_MARKER = "[STILL OPEN]"
_CORROBORATION_WINDOW_DAYS = 14
# Threshold: if release has more than this many active JIRA features,
# an IPP "Complete" milestone is flagged as partial completion.
_ACTIVE_FEATURE_THRESHOLD = 10


@dataclass
class RationalizedSignal:
    signal_type: str           # RESOLVED_SINCE_MEETING | STILL_OPEN | PARTIAL_COMPLETION | RAID_CORROBORATED
    jira_key: Optional[str]
    release: Optional[str]
    meeting_date: Optional[str]
    meeting_title: Optional[str]
    description: str           # human-readable fact ready to paste into Opus context
    recommendation: str        # "progress" | "watch" | "progress_with_qualifier"
    sources: list[str] = field(default_factory=list)


def _parse_annotation_keys(annotations: str) -> dict[str, str]:
    """Return {jira_key: "RESOLVED"|"STILL OPEN"} from jira_annotations text."""
    result: dict[str, str] = {}
    if not annotations:
        return result
    for line in annotations.splitlines():
        m = _KEY_PATTERN.search(line)
        if not m:
            continue
        key = m.group(1).upper()
        if _RESOLVED_MARKER in line:
            result[key] = "RESOLVED"
        elif _STILL_OPEN_MARKER in line:
            result[key] = "STILL_OPEN"
    return result


def _count_active_jira_features(db: sqlite3.Connection, jira_fix_version: str) -> int:
    """Count active (not Done) Feature issues for a specific JIRA fix version.

    Joins issue_current against issue_fix_version so the count is scoped to
    a single release rather than the global BIOS feature backlog.
    Falls back to 0 on error (e.g. table missing in test DB).
    """
    try:
        row = db.execute(
            """
            SELECT COUNT(*) as n FROM issue_current ic
            JOIN issue_fix_version ifv ON ic.issue_key = ifv.issue_key
            WHERE ic.issue_type = 'Feature'
              AND ic.active_flag = 1
              AND ic.status NOT IN ('Done', 'Done / Change Implemented', 'Abandoned', 'Resolved', 'Closed')
              AND ifv.fix_version_name = ?
              AND ic.client = 'SW' AND ic.account = 'BIOS'
            """,
            (jira_fix_version,),
        ).fetchone()
        return row["n"] if row else 0
    except sqlite3.OperationalError:
        return 0


def _r1_r2_signals(meetings: list[dict]) -> list[RationalizedSignal]:
    """R1/R2: meeting-referenced JIRA keys cross-referenced against annotation status."""
    signals: list[RationalizedSignal] = []
    seen_keys: set[str] = set()

    for m in meetings:
        annotations = m.get("jira_annotations", "") or ""
        if not annotations:
            continue
        key_status = _parse_annotation_keys(annotations)
        session_date = m.get("session_date", "")
        session_title = (m.get("session_title") or "").encode("ascii", "replace").decode()
        source = f"Meeting: {session_date} {session_title}"

        for key, status in key_status.items():
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if status == "RESOLVED":
                signals.append(RationalizedSignal(
                    signal_type="RESOLVED_SINCE_MEETING",
                    jira_key=key,
                    release=None,
                    meeting_date=session_date,
                    meeting_title=session_title,
                    description=(
                        f"{key} was flagged in the {session_date} {session_title} "
                        f"and is now Done/Approved in JIRA — confirmed resolved since that meeting."
                    ),
                    recommendation="progress",
                    sources=[source, f"JIRA: {key} [RESOLVED]"],
                ))
            elif status == "STILL_OPEN":
                signals.append(RationalizedSignal(
                    signal_type="STILL_OPEN",
                    jira_key=key,
                    release=None,
                    meeting_date=session_date,
                    meeting_title=session_title,
                    description=(
                        f"{key} was flagged in the {session_date} {session_title} "
                        f"and remains open in JIRA as of today — not resolved since that meeting."
                    ),
                    recommendation="watch",
                    sources=[source, f"JIRA: {key} [STILL OPEN]"],
                ))
    return signals


def _r3_signals(
    db: sqlite3.Connection,
    ipp_completions: list[dict],
    releases: list[str],
    mapping_cfg: dict = None,
) -> list[RationalizedSignal]:
    """R3: IPP milestone marked Complete but JIRA shows many active features → partial completion.

    Uses release_normalizer to map the IPP release name to the corresponding JIRA
    fix version, then counts only features linked to that fix version.  Skips
    completions where the mapping is not found (no_match / unrecognized) so that
    missing config never causes spurious signals.
    """
    if mapping_cfg is None:
        mapping_cfg = {}
    signals: list[RationalizedSignal] = []
    seen_releases: set[str] = set()

    for c in ipp_completions:
        release = c.get("release", "")
        if release not in releases or release in seen_releases:
            continue
        seen_releases.add(release)
        activity = c.get("activity", "")
        milestone = c.get("milestone", "") or activity

        # Resolve the IPP release → JIRA fix version; skip if no mapping found.
        norm = normalize_ipp_release(release, mapping_cfg)
        jira_fix_version = norm.get("jira_fix_version")
        if not jira_fix_version:
            continue

        active_count = _count_active_jira_features(db, jira_fix_version)
        if active_count <= _ACTIVE_FEATURE_THRESHOLD:
            continue

        signals.append(RationalizedSignal(
            signal_type="PARTIAL_COMPLETION",
            jira_key=None,
            release=release,
            meeting_date=None,
            meeting_title=None,
            description=(
                f"{milestone} ({release}) is marked Complete in IPP plan tracking, "
                f"but {active_count} features remain active in JIRA. "
                f"The milestone closure is a formal tracking event — delivery is not yet confirmed."
            ),
            recommendation="progress_with_qualifier",
            sources=[f"IPP: {milestone} ({release}) [Complete]", f"JIRA: {active_count} features still active"],
        ))
    return signals


def _r4_signals(
    db: sqlite3.Connection,
    meetings: list[dict],
    r1_r2_keys: set[str],
) -> list[RationalizedSignal]:
    """R4: RAID item key appears in meeting text within last 14 days → corroborated risk.

    Skips keys already handled by R1/R2 to avoid duplicates.
    """
    # Load all P1 Critical RAID items from DB
    try:
        raid_rows = db.execute(
            """
            SELECT DISTINCT issue_key, summary
            FROM issue_current
            WHERE route_bucket = 'raid'
              AND active_flag = 1
              AND priority = 'P1 Critical'
              AND status NOT IN ('Done','Abandoned','Done / Change Implemented','Approved')
              AND client = 'SW' AND account = 'BIOS'
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    raid_summaries = {r["issue_key"].upper(): r["summary"] for r in raid_rows}
    if not raid_summaries:
        return []

    cutoff = (date.today() - timedelta(days=_CORROBORATION_WINDOW_DAYS)).isoformat()
    signals: list[RationalizedSignal] = []
    seen_keys: set[str] = set()

    for m in meetings:
        session_date = m.get("session_date", "")
        if session_date < cutoff:
            continue
        session_title = (m.get("session_title") or "").encode("ascii", "replace").decode()
        text_pool = " ".join([
            m.get("brief_text", ""),
            m.get("decisions", ""),
            m.get("risks", ""),
        ])
        mentioned_keys = {k.upper() for k in _KEY_PATTERN.findall(text_pool)}

        for key in mentioned_keys:
            if key in r1_r2_keys or key in seen_keys:
                continue
            if key not in raid_summaries:
                continue
            seen_keys.add(key)
            summary = raid_summaries[key]
            signals.append(RationalizedSignal(
                signal_type="RAID_CORROBORATED",
                jira_key=key,
                release=None,
                meeting_date=session_date,
                meeting_title=session_title,
                description=(
                    f"RAID {key} ({summary[:80]}) was discussed in the "
                    f"{session_date} {session_title} — corroborated as an active risk."
                ),
                recommendation="watch",
                sources=[
                    f"RAID: {key} [P1 Critical, active]",
                    f"Meeting: {session_date} {session_title}",
                ],
            ))
    return signals


def rationalize(
    db: sqlite3.Connection,
    meetings: list[dict],
    ipp_completions: list[dict],
    releases: list[str],
    mapping_cfg: dict = None,
) -> list[RationalizedSignal]:
    """Run all four rationalization scenarios and return de-duplicated signals.

    Call order: R1/R2 first (establishes which keys are already handled),
    then R3 (scoped to each release's JIRA fix version via mapping_cfg),
    then R4 (skips keys resolved by R1/R2).

    Args:
        mapping_cfg: release_mapping.json config dict (from load_release_mapping_config).
                     Required for R3 signals; if None, R3 is skipped gracefully.
    """
    r1_r2 = _r1_r2_signals(meetings)
    r1_r2_keys = {s.jira_key for s in r1_r2 if s.jira_key}
    r3 = _r3_signals(db, ipp_completions, releases, mapping_cfg=mapping_cfg)
    r4 = _r4_signals(db, meetings, r1_r2_keys)
    return r1_r2 + r3 + r4


def format_for_context(signals: list[RationalizedSignal]) -> str:
    """Format signals as a context block for the Opus prompt.

    Each signal is labeled with its recommendation so Opus knows
    which section of the slide to assign it to.
    """
    if not signals:
        return ""
    lines = [
        "RATIONALIZED CROSS-SOURCE SIGNALS (pre-verified facts — use these directly, "
        "they supersede contradictory raw signals below):",
    ]
    for s in signals:
        tag = {
            "progress": "[→ PROGRESS]",
            "watch": "[→ WATCH AREA]",
            "progress_with_qualifier": "[→ PROGRESS with qualifier]",
        }.get(s.recommendation, "[→ CONTEXT]")
        lines.append(f"  {tag} {s.description}")
    lines.append("")
    return "\n".join(lines)
