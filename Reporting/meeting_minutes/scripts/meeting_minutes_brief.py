"""meeting_minutes_brief.py — Stage 3: brief generation, pattern detection, delivery linking.

Does three things in one run:
  1. Per-session brief (Sonnet): generate a 3-5 sentence executive brief for each
     session missing brief_text, or all sessions if --force.
  2. Cross-session pattern detection (thresholds from config): detect recurring
     action items, theme frequency, and owner accumulation across the last 90 days.
  3. Delivery data linking: find JIRA issue keys in raw_text, find Smartsheet
     owner name overlaps.

Graceful degradation
--------------------
If ANTHROPIC_API_KEY is not set or the anthropic package is not installed,
briefs are skipped (WARNING printed) but patterns and links still run.

Usage
-----
    python meeting_minutes_brief.py [--root <Reporting/>] [--dry-run] [--force]
                                    [--skip-patterns] [--skip-links]
"""

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# sys.path bootstrap — same pattern as meeting_minutes_ingest.py
# ---------------------------------------------------------------------------

_SCRIPTS_DIR = Path(__file__).parent
_MM_ROOT = _SCRIPTS_DIR.parent          # Reporting/meeting_minutes/
_REPORTING_ROOT = _MM_ROOT.parent       # Reporting/

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
import shared_lib  # noqa: E402

SCRIPT_NAME = "meeting_minutes_brief"

# ---------------------------------------------------------------------------
# JIRA key regex
# ---------------------------------------------------------------------------

_JIRA_KEY_RE = re.compile(r'\b([A-Z]{2,10}-\d+)\b')

# ---------------------------------------------------------------------------
# Brief prompt template
# ---------------------------------------------------------------------------

BRIEF_PROMPT = """\
You are an executive communications specialist. Write a concise 3-5 sentence brief
for a PI delivery meeting. Be direct and factual. Use past tense.

Session: {session_title}
Date: {session_date}
Meeting type: {meeting_type}
Attendees: {attendees}
Key takeaways: {takeaways}
Decisions: {decisions}
Risks: {risks}
AI themes: {ai_themes}
Open action items: {action_count} items

Write 3-5 sentences covering: (1) what was decided or accomplished,
(2) what remains open or at-risk, (3) overall delivery posture.
Return only the brief text — no labels, no markdown, no preamble.
"""


# ---------------------------------------------------------------------------
# AI availability check
# ---------------------------------------------------------------------------

def _check_ai_available() -> bool:
    """Return True if anthropic is installed and ANTHROPIC_API_KEY is set."""
    try:
        import anthropic  # noqa: F401
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        return bool(key)
    except ImportError:
        return False


def _get_max_tokens(reporting_root: Path) -> int:
    """Read max_tokens from ai_models.json task config; default 512."""
    try:
        cfg = shared_lib.load_json_config(
            str(reporting_root / "shared" / "config" / "ai_models.json")
        )
        return cfg.get("tasks", {}).get("meeting_minutes_brief", {}).get("max_tokens", 512)
    except Exception:
        return 512


def _normalize_minutes_theme(theme: str) -> str:
    normalized = " ".join(str(theme or "").strip().lower().split())
    if not normalized:
        return ""
    theme_map = [
        (("testing", "uat", "sit", "validation", "sign-off"), "Testing and business readiness"),
        (("deployment", "cutover", "hypercare", "go-live"), "Deployment and cutover readiness"),
        (("timeline", "schedule", "deadline", "timing", "date shift"), "Timeline and milestone pressure"),
        (("resource", "capacity", "staffing", "hiring"), "Staffing and capacity constraints"),
        (("dependency", "blocker"), "Cross-team dependencies and blockers"),
        (("scope", "feature", "backlog", "prioritization", "change request"), "Scope changes and prioritization"),
        (("cross-team", "cross team", "cross-functional", "coordination", "alignment"), "Cross-team coordination and alignment"),
        (("meeting", "communication", "operating rhythm", "cadence"), "Operating rhythm and communication"),
        (("cost", "budget", "funding"), "Cost and funding pressure"),
    ]
    for needles, label in theme_map:
        if any(needle in normalized for needle in needles):
            return label
    return normalized


# ---------------------------------------------------------------------------
# Part 1: Per-session brief
# ---------------------------------------------------------------------------

def _load_sessions_for_brief(conn: sqlite3.Connection, force: bool) -> list:
    """Return sessions that need a brief.

    If force=True returns all sessions; otherwise only those where
    brief_text IS NULL.
    """
    if force:
        query = """
            SELECT id, session_title, session_date, meeting_type,
                   attendees_normalized, takeaways, decisions, risks,
                   ai_themes, raw_text
            FROM meeting_session
            ORDER BY session_date DESC
        """
    else:
        query = """
            SELECT id, session_title, session_date, meeting_type,
                   attendees_normalized, takeaways, decisions, risks,
                   ai_themes, raw_text
            FROM meeting_session
            WHERE brief_text IS NULL
            ORDER BY session_date DESC
        """

    rows = conn.execute(query).fetchall()
    cols = [
        "id", "session_title", "session_date", "meeting_type",
        "attendees_normalized", "takeaways", "decisions", "risks",
        "ai_themes", "raw_text",
    ]
    return [dict(zip(cols, r)) for r in rows]


def _generate_brief(
    session: dict,
    conn: sqlite3.Connection,
) -> str:
    """Call Sonnet with the brief prompt; return the brief text.

    Raises on API error.
    """
    from ai_client import call as _ai_call  # noqa: F401
    # Count open action items for this session
    action_count_row = conn.execute(
        """
        SELECT COUNT(*)
        FROM meeting_action_item ai
        JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
        WHERE mais.session_id = ? AND ai.status = 'open'
        """,
        (session["id"],),
    ).fetchone()
    action_count = action_count_row[0] if action_count_row else 0

    # Format JSON-stored fields
    def _fmt_json_list(val) -> str:
        if not val:
            return "(none)"
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, list):
                    return ", ".join(str(x) for x in parsed) if parsed else "(none)"
                return str(parsed)
            except (json.JSONDecodeError, ValueError):
                return val or "(none)"
        if isinstance(val, list):
            return ", ".join(str(x) for x in val) if val else "(none)"
        return str(val) or "(none)"

    prompt = BRIEF_PROMPT.format(
        session_title=session.get("session_title") or "(untitled)",
        session_date=session.get("session_date") or "(unknown)",
        meeting_type=session.get("meeting_type") or "(unknown)",
        attendees=_fmt_json_list(session.get("attendees_normalized")),
        takeaways=session.get("takeaways") or "(none)",
        decisions=session.get("decisions") or "(none)",
        risks=session.get("risks") or "(none)",
        ai_themes=_fmt_json_list(session.get("ai_themes")),
        action_count=action_count,
    )

    try:
        from shared_lib import load_ai_style_guide as _load_sg
        _style = _load_sg()
    except Exception:
        _style = ""
    result = _ai_call(
        task="meeting_minutes_brief",
        messages=[{"role": "user", "content": prompt}],
        system=_style or None,
    )

    return result.content


def _run_briefs(
    conn: sqlite3.Connection,
    reporting_root: Path,
    dry_run: bool,
    force: bool,
) -> None:
    """Generate executive briefs for pending sessions (Part 1)."""
    if not _check_ai_available():
        try:
            import anthropic  # noqa: F401
            print(
                f"[{SCRIPT_NAME}] WARNING: ANTHROPIC_API_KEY is not set. "
                "Skipping brief generation.",
                flush=True,
            )
        except ImportError:
            print(
                f"[{SCRIPT_NAME}] WARNING: anthropic package is not installed. "
                "Skipping brief generation.",
                flush=True,
            )
        return

    model = shared_lib.get_model(
        "meeting_minutes_brief",
        fallback="claude-sonnet-4-6",
    )
    max_tokens = _get_max_tokens(reporting_root)

    sessions = _load_sessions_for_brief(conn, force)
    print(
        f"[{SCRIPT_NAME}] Briefs: {len(sessions)} session(s) pending"
        f"  model={model}  max_tokens={max_tokens}  force={force}",
        flush=True,
    )

    if dry_run:
        for s in sessions:
            print(
                f"[{SCRIPT_NAME}] DRY-RUN brief: {s['session_date']} — "
                f"{s['session_title']} (id={s['id'][:12]}...)",
                flush=True,
            )
        return

    if not sessions:
        print(f"[{SCRIPT_NAME}] Briefs: nothing to do.", flush=True)
        return

    generated = 0
    failed = 0
    now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for session in sessions:
        session_id = session["id"]
        label = (
            f"{session.get('session_date')} — {session.get('session_title')}"
            f" (id={session_id[:12]}...)"
        )

        try:
            brief_text = _generate_brief(session, conn)
        except Exception as exc:
            print(
                f"[{SCRIPT_NAME}] WARNING: AI brief call failed for {label}: {exc}",
                flush=True,
            )
            failed += 1
            continue

        # Compute fingerprint and persist
        brief_fingerprint = shared_lib.sha256_str(session_id + brief_text)
        try:
            conn.execute(
                """
                UPDATE meeting_session
                SET brief_text = ?,
                    brief_fingerprint = ?,
                    brief_generated_at = ?
                WHERE id = ?
                """,
                (brief_text, brief_fingerprint, now_ts, session_id),
            )
            conn.commit()
            generated += 1
            print(f"[{SCRIPT_NAME}] Brief generated: {label}", flush=True)
        except Exception as exc:
            print(
                f"[{SCRIPT_NAME}] WARNING: DB update failed for {label}: {exc}",
                flush=True,
            )
            failed += 1

    print(
        f"[{SCRIPT_NAME}] Briefs done. Generated={generated}, "
        f"Failed={failed}, Total={len(sessions)}",
        flush=True,
    )


# ---------------------------------------------------------------------------
# Part 2: Cross-session pattern detection
# ---------------------------------------------------------------------------

def _detect_recurring_actions(
    conn: sqlite3.Connection,
    lookback_days: int,
    recurrence_high: int,
    recurrence_medium: int,
) -> list:
    """Detect open action items that appear in multiple sessions (Pattern A)."""
    rows = conn.execute(
        """
        SELECT ai.id, ai.owner, ai.description, ai.recurrence_count, ai.status
        FROM meeting_action_item ai
        JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
        JOIN meeting_session ms ON mais.session_id = ms.id
        WHERE ms.session_date >= date('now', ? || ' days')
          AND ai.status = 'open'
        GROUP BY ai.id, ai.owner, ai.description, ai.recurrence_count, ai.status
        ORDER BY ai.recurrence_count DESC
        """,
        (f"-{lookback_days}",),
    ).fetchall()

    cols = ["id", "owner", "description", "recurrence_count", "status"]
    action_items = [dict(zip(cols, r)) for r in rows]

    patterns = []
    for ai in action_items:
        recurrence_count = ai["recurrence_count"] or 0
        if recurrence_count < recurrence_medium:
            continue

        severity = "HIGH" if recurrence_count >= recurrence_high else "MEDIUM"

        # Get distinct session IDs for this action item
        session_rows = conn.execute(
            """
            SELECT DISTINCT ms.id
            FROM meeting_action_item_session mais
            JOIN meeting_session ms ON mais.session_id = ms.id
            WHERE mais.action_item_id = ?
            """,
            (ai["id"],),
        ).fetchall()
        affected_sessions = [r[0] for r in session_rows]

        owner = ai["owner"]
        description = (ai["description"] or "")[:80]

        patterns.append({
            "id": shared_lib.sha256_str("recurring_action:" + ai["id"]),
            "pattern_type": "recurring_action",
            "pattern_label": f"Recurring: {owner or 'Unassigned'} — {description}",
            "occurrence_count": recurrence_count,
            "affected_sessions": json.dumps(affected_sessions),
            "affected_owners": json.dumps([owner] if owner else []),
            "severity": severity,
            "detected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "summary_text": (
                f"Action item assigned to {owner or 'Unassigned'} has appeared in "
                f"{recurrence_count} meetings without resolution."
            ),
        })

    return patterns


def _detect_theme_frequency(
    conn: sqlite3.Connection,
    lookback_days: int,
    theme_min: int,
) -> list:
    """Detect themes that appear frequently across sessions (Pattern B)."""
    rows = conn.execute(
        """
        SELECT id, ai_themes FROM meeting_session
        WHERE session_date >= date('now', ? || ' days')
          AND ai_themes IS NOT NULL
        """,
        (f"-{lookback_days}",),
    ).fetchall()

    # Count theme occurrences and track which sessions each theme appears in
    theme_counts: Counter = Counter()
    theme_sessions: dict = defaultdict(list)

    for session_id, ai_themes_raw in rows:
        if not ai_themes_raw:
            continue
        try:
            themes = json.loads(ai_themes_raw)
            if not isinstance(themes, list):
                continue
        except (json.JSONDecodeError, ValueError):
            continue

        seen_for_session = set()
        for theme in themes:
            theme = _normalize_minutes_theme(theme)
            if not theme:
                continue
            if theme in seen_for_session:
                continue
            seen_for_session.add(theme)
            theme_counts[theme] += 1
            theme_sessions[theme].append(session_id)

    # Top 3 themes with count >= theme_min
    top_themes = [
        (theme, count)
        for theme, count in theme_counts.most_common(3)
        if count >= theme_min
    ]

    detected_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    patterns = []
    for theme, count in top_themes:
        severity = "MEDIUM" if count >= 5 else "INFO"
        affected_sessions = theme_sessions[theme]

        patterns.append({
            "id": shared_lib.sha256_str("theme_freq:" + theme),
            "pattern_type": "theme_frequency",
            "pattern_label": f"Recurring theme: {theme} ({count}x)",
            "occurrence_count": count,
            "affected_sessions": json.dumps(affected_sessions),
            "affected_owners": json.dumps([]),
            "severity": severity,
            "detected_at": detected_at,
            "summary_text": (
                f"Theme '{theme}' has surfaced in {count} of the last "
                f"{lookback_days} days' sessions."
            ),
        })

    return patterns


def _detect_recurring_meetings(
    conn: sqlite3.Connection,
    lookback_days: int,
) -> list:
    """Detect recurring meeting series based on normalized series_key values."""
    rows = conn.execute(
        """
        SELECT series_key, recurring_cadence, COUNT(*) AS cnt, json_group_array(id) AS session_ids
        FROM meeting_session
        WHERE series_key IS NOT NULL
          AND TRIM(series_key) != ''
          AND session_date >= date('now', ? || ' days')
        GROUP BY series_key, recurring_cadence
        HAVING COUNT(*) >= 2
        ORDER BY cnt DESC, series_key
        """,
        (f"-{lookback_days}",),
    ).fetchall()

    detected_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    patterns = []
    for series_key, cadence, count, session_ids_raw in rows:
        cadence_label = (cadence or "recurring").strip()
        patterns.append({
            "id": shared_lib.sha256_str("meeting_series:" + str(series_key)),
            "pattern_type": "recurring_meeting",
            "pattern_label": f"Recurring meeting: {series_key} ({count} sessions)",
            "occurrence_count": count,
            "affected_sessions": session_ids_raw or "[]",
            "affected_owners": json.dumps([]),
            "severity": "INFO",
            "detected_at": detected_at,
            "summary_text": f"{series_key} appears as a recurring {cadence_label} meeting series with {count} captured sessions.",
        })
    return patterns


def _detect_owner_accumulation(
    conn: sqlite3.Connection,
    lookback_days: int,
    owner_min: int,
) -> list:
    """Detect owners with >= owner_min open action items in the lookback window (Pattern C)."""
    rows = conn.execute(
        """
        SELECT ai.owner, COUNT(DISTINCT ai.id) as cnt
        FROM meeting_action_item ai
        JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
        JOIN meeting_session ms ON mais.session_id = ms.id
        WHERE ms.session_date >= date('now', ? || ' days')
          AND ai.status = 'open'
          AND ai.owner IS NOT NULL
        GROUP BY ai.owner
        HAVING COUNT(*) >= ?
        """,
        (f"-{lookback_days}", owner_min),
    ).fetchall()

    detected_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    patterns = []
    for owner, cnt in rows:
        patterns.append({
            "id": shared_lib.sha256_str("owner_accum:" + owner),
            "pattern_type": "owner_accumulation",
            "pattern_label": f"Owner load: {owner} ({cnt} open items)",
            "occurrence_count": cnt,
            "affected_sessions": json.dumps([]),
            "affected_owners": json.dumps([owner]),
            "severity": "MEDIUM",
            "detected_at": detected_at,
            "summary_text": (
                f"{owner} has {cnt} open action items across recent meetings."
            ),
        })

    return patterns


def _write_patterns(conn: sqlite3.Connection, patterns: list) -> None:
    """Upsert pattern rows into meeting_pattern (INSERT OR REPLACE) and
    into meeting_action_item_pattern using ON CONFLICT for idempotent reruns."""
    for p in patterns:
        conn.execute(
            """
            INSERT OR REPLACE INTO meeting_pattern
                (id, pattern_type, pattern_label, occurrence_count,
                 affected_sessions, affected_owners, severity,
                 detected_at, summary_text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["id"],
                p["pattern_type"],
                p["pattern_label"],
                p["occurrence_count"],
                p["affected_sessions"],
                p["affected_owners"],
                p["severity"],
                p["detected_at"],
                p["summary_text"],
            ),
        )
        # Also upsert into meeting_action_item_pattern (UNIQUE on pattern_type, description)
        description = p.get("pattern_label") or p.get("summary_text") or ""
        sessions = p.get("affected_sessions") or "[]"
        now_ts = shared_lib.utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            """
            INSERT INTO meeting_action_item_pattern
                (id, pattern_type, description, occurrences, sessions_involved, detected_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                pattern_type = excluded.pattern_type,
                description = excluded.description,
                occurrences = excluded.occurrences,
                sessions_involved = excluded.sessions_involved,
                detected_at = excluded.detected_at
            """,
            (
                p["id"],
                p["pattern_type"],
                description,
                p["occurrence_count"],
                sessions,
                p["detected_at"],
                now_ts,
            ),
        )


def _run_pattern_detection(conn: sqlite3.Connection, config: dict) -> int:
    """Detect and write all pattern types. Returns count of patterns written."""
    cfg = config.get("pattern_detection", {})
    lookback_days = cfg.get("lookback_days", 90)
    recurrence_high = cfg.get("recurrence_high_threshold", 3)
    recurrence_medium = cfg.get("recurrence_medium_threshold", 2)
    theme_min = cfg.get("theme_frequency_min", 3)
    owner_min = cfg.get("owner_accumulation_min", 5)

    print(
        f"[{SCRIPT_NAME}] Pattern detection: lookback={lookback_days}d "
        f"recurrence_high={recurrence_high} recurrence_medium={recurrence_medium} "
        f"theme_min={theme_min} owner_min={owner_min}",
        flush=True,
    )

    all_patterns: list = []

    # A: Recurring action items
    recurring = _detect_recurring_actions(conn, lookback_days, recurrence_high, recurrence_medium)
    print(f"[{SCRIPT_NAME}] Pattern A (recurring_action): {len(recurring)} found", flush=True)
    all_patterns.extend(recurring)

    # B: Theme frequency
    theme_patterns = _detect_theme_frequency(conn, lookback_days, theme_min)
    print(f"[{SCRIPT_NAME}] Pattern B (theme_frequency): {len(theme_patterns)} found", flush=True)
    all_patterns.extend(theme_patterns)

    # C: Owner accumulation
    owner_patterns = _detect_owner_accumulation(conn, lookback_days, owner_min)
    print(f"[{SCRIPT_NAME}] Pattern C (owner_accumulation): {len(owner_patterns)} found", flush=True)
    all_patterns.extend(owner_patterns)

    # D: Recurring meeting series
    recurring_meetings = _detect_recurring_meetings(conn, lookback_days)
    print(f"[{SCRIPT_NAME}] Pattern D (recurring_meeting): {len(recurring_meetings)} found", flush=True)
    all_patterns.extend(recurring_meetings)

    if all_patterns:
        _write_patterns(conn, all_patterns)
        conn.commit()

    print(
        f"[{SCRIPT_NAME}] Pattern detection done. Total patterns written: {len(all_patterns)}",
        flush=True,
    )
    return len(all_patterns)


# ---------------------------------------------------------------------------
# Part 3: Delivery data linking
# ---------------------------------------------------------------------------

def _run_delivery_links(conn: sqlite3.Connection) -> None:
    """Link action items to JIRA keys and Smartsheet row IDs (Part 3)."""
    # --- JIRA key linking ---
    jira_rows = conn.execute(
        """
        SELECT ai.id, ai.description, ms.raw_text
        FROM meeting_action_item ai
        JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
        JOIN meeting_session ms ON mais.session_id = ms.id
        WHERE ai.linked_jira_key IS NULL
        """,
    ).fetchall()

    jira_linked = 0
    for ai_id, _description, raw_text in jira_rows:
        keys = _JIRA_KEY_RE.findall(raw_text or "")
        for key in keys:
            try:
                row = conn.execute(
                    "SELECT issue_key FROM issue_current WHERE issue_key = ?",
                    (key,),
                ).fetchone()
                if row:
                    conn.execute(
                        "UPDATE meeting_action_item SET linked_jira_key = ? WHERE id = ?",
                        (key, ai_id),
                    )
                    jira_linked += 1
                    break
            except sqlite3.OperationalError:
                pass  # issue_current table doesn't exist yet — skip silently

    print(
        f"[{SCRIPT_NAME}] JIRA linking: scanned {len(jira_rows)} action items, "
        f"linked {jira_linked}",
        flush=True,
    )

    # --- Smartsheet owner linking ---
    ss_rows = conn.execute(
        """
        SELECT ai.id, ai.owner
        FROM meeting_action_item ai
        WHERE ai.linked_ss_row_id IS NULL AND ai.owner IS NOT NULL
        """,
    ).fetchall()

    ss_linked = 0
    for ai_id, ai_owner in ss_rows:
        try:
            row = conn.execute(
                "SELECT row_id FROM ss_ipp_row_current WHERE owner = ? LIMIT 1",
                (ai_owner,),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE meeting_action_item SET linked_ss_row_id = ? WHERE id = ?",
                    (str(row[0]), ai_id),
                )
                ss_linked += 1
        except sqlite3.OperationalError:
            pass  # ss_ipp_row_current doesn't exist yet — skip

    print(
        f"[{SCRIPT_NAME}] Smartsheet linking: scanned {len(ss_rows)} action items, "
        f"linked {ss_linked}",
        flush=True,
    )

    # Commit all link updates at once
    conn.commit()


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Stage 3: briefs, pattern detection, delivery linking."
    )
    parser.add_argument("--root", help="Path to Reporting/ directory")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be processed without AI calls",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-generate briefs even if already present",
    )
    parser.add_argument(
        "--skip-patterns",
        action="store_true",
        help="Skip cross-session pattern detection",
    )
    parser.add_argument(
        "--skip-links",
        action="store_true",
        help="Skip delivery data linking",
    )
    args = parser.parse_args()

    reporting_root = Path(args.root) if args.root else _REPORTING_ROOT

    # Load meeting_minutes config
    config_path = _MM_ROOT / "config" / "meeting_minutes_config.json"
    try:
        config = shared_lib.load_json_config(str(config_path))
    except Exception as exc:
        print(
            f"[{SCRIPT_NAME}] WARNING: Could not load config from {config_path}: {exc}. "
            "Using defaults.",
            flush=True,
        )
        config = {}

    print(
        f"[{SCRIPT_NAME}] root={reporting_root}  dry_run={args.dry_run}  "
        f"force={args.force}  skip_patterns={args.skip_patterns}  "
        f"skip_links={args.skip_links}",
        flush=True,
    )

    db_path = str(reporting_root / "shared" / "db" / "reporting.db")
    conn = None
    try:
        conn = shared_lib.open_db_with_migrations(db_path, str(reporting_root))

        # --- Part 1: Per-session briefs ---
        _run_briefs(conn, reporting_root, dry_run=args.dry_run, force=args.force)

        # --- Part 2: Cross-session pattern detection ---
        if not args.skip_patterns:
            if args.dry_run:
                print(
                    f"[{SCRIPT_NAME}] DRY-RUN: skipping pattern detection (would run normally).",
                    flush=True,
                )
            else:
                try:
                    _run_pattern_detection(conn, config)
                except Exception as exc:
                    print(
                        f"[{SCRIPT_NAME}] WARNING: Pattern detection failed: {exc}",
                        flush=True,
                    )
        else:
            print(f"[{SCRIPT_NAME}] Pattern detection skipped (--skip-patterns).", flush=True)

        # --- Part 3: Delivery data linking ---
        if not args.skip_links:
            if args.dry_run:
                print(
                    f"[{SCRIPT_NAME}] DRY-RUN: skipping delivery linking (would run normally).",
                    flush=True,
                )
            else:
                try:
                    _run_delivery_links(conn)
                except Exception as exc:
                    print(
                        f"[{SCRIPT_NAME}] WARNING: Delivery linking failed: {exc}",
                        flush=True,
                    )
        else:
            print(f"[{SCRIPT_NAME}] Delivery linking skipped (--skip-links).", flush=True)

        print(f"[{SCRIPT_NAME}] Stage 3 complete.", flush=True)
        return 0

    except Exception as exc:
        print(f"[{SCRIPT_NAME}] ERROR: {exc}", flush=True)
        import traceback
        traceback.print_exc()
        return 1
    finally:
        if conn:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
