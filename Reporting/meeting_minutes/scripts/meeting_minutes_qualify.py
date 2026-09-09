"""meeting_minutes_qualify.py — Stage 4: action item completion detection.

Two passes:
  1. JIRA signal  — join against issue_current; free, no AI cost.
  2. AI signal    — Haiku evaluates subsequent sessions for closure evidence;
                    cached by SHA256(sorted_item_ids + session_id).

Retroactive: applies to all open action items in the DB, not just new ones.
Items with manual_override=1 are skipped unconditionally in both passes.

Usage
-----
    python meeting_minutes_qualify.py [--root <Reporting/>] [--dry-run] [--force]

    --force   Clear the AI cache before running (forces full re-evaluation).
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# sys.path bootstrap — same pattern as other meeting_minutes scripts
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).parent
_MM_ROOT = _SCRIPTS_DIR.parent          # Reporting/meeting_minutes/
_REPORTING_ROOT = _MM_ROOT.parent       # Reporting/

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
import shared_lib  # noqa: E402

try:
    from ai_client import call as ai_call, AIUnavailableError  # noqa: E402
    _AI_AVAILABLE = True
except ImportError:
    _AI_AVAILABLE = False

SCRIPT_NAME = "meeting_minutes_qualify"
_DB_PATH = _REPORTING_ROOT / "shared" / "db" / "reporting.db"
_MANIFEST_PATH = _REPORTING_ROOT / "orchestrator" / "manifests" / "meeting_minutes_qualify_manifest.json"

_JIRA_CLOSED_STATUSES = {"Done", "Closed", "Resolved", "Won't Do", "Duplicate"}

# Descriptions that are section headers, negations, or meta-commentary — not real action items.
_NOISE_RE = re.compile(
    r"""
    ^\s*(
        no\s+(?:\w+\s+)*action\s+items?\b   # "no action items", "no formal action items"
      | none\s+identified\b                  # "none identified"
      | no\s+(?:\w+\s+)*actions?\s*[.:\-—]  # "no actions:"
      | no\s+formal\b                        # "no formal ..."
      | action\s+items?\s*:?\s*$             # bare "action item" / "action items:"
      | action\s+items?\s+from\b             # "action items from ..."
      | the\s+following\s+action             # "the following action items..."
      | there\s+(?:are|were)\s+no\b          # "there are no ..."
      | n\/?a\s*$                            # "n/a"
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _is_noise(description: str) -> bool:
    """Return True if the description is a header, negation, or meta-comment."""
    if not description or len(description.strip()) < 5:
        return True
    return bool(_NOISE_RE.match(description.strip()))


def _has_new_sessions_since_qualify(conn: sqlite3.Connection) -> bool:
    """Return True if any session was ingested after the last qualify run.

    Reads the qualify manifest for run_ts and compares against the most recent
    session_date in the DB. Returns True (run qualify) when:
    - No manifest exists (first run)
    - Any session_date > last qualify run_ts
    """
    if not _MANIFEST_PATH.exists():
        return True
    try:
        with open(_MANIFEST_PATH, encoding="utf-8") as fh:
            manifest = json.load(fh)
        last_run_str = manifest.get("run_ts", "")
        # run_ts format: "2026-09-09 17:29:02 UTC" — normalise to ISO
        last_run_str = last_run_str.replace(" UTC", "+00:00").replace(" ", "T", 1)
        last_run = datetime.fromisoformat(last_run_str)
        if last_run.tzinfo is None:
            last_run = last_run.replace(tzinfo=timezone.utc)
    except Exception:
        return True  # unreadable manifest — safe default

    row = conn.execute(
        "SELECT MAX(session_date) FROM meeting_session"
    ).fetchone()
    if not row or not row[0]:
        return False  # no sessions at all

    newest_session_date = row[0]  # "YYYY-MM-DD"
    last_run_date = last_run.date().isoformat()
    return newest_session_date > last_run_date

_QUALIFY_SYSTEM = (
    "You are a meeting analyst. Determine which action items were resolved based on "
    "meeting session content. Respond ONLY with valid JSON — no explanation, no markdown."
)

_QUALIFY_PROMPT = """\
Review this meeting session and determine which open action items were confirmed as \
completed, resolved, or no longer needed.

Session: {session_title} ({session_date})

Content:
{session_content}

Open action items to evaluate (evaluate ALL of them):
{items_json}

Return a JSON array with one entry per action item:
[{{"id": <integer>, "completed": true|false, "evidence": "<direct quote or empty string>"}}]

Rules:
- Mark completed=true ONLY if the session explicitly confirms the item is done, \
resolved, or no longer applicable.
- If uncertain, mark completed=false.
- Include ALL item IDs in the response, even those not completed.
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _today() -> str:
    return date.today().isoformat()


def _cache_key(session_id: int, item_ids: list) -> str:
    payload = json.dumps(
        {"session_id": session_id, "item_ids": sorted(item_ids)}, sort_keys=True
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _pass1_jira(conn: sqlite3.Connection, dry_run: bool) -> int:
    """Close action items whose linked JIRA issue is Done/Closed/Resolved."""
    placeholders = ",".join("?" * len(_JIRA_CLOSED_STATUSES))
    rows = conn.execute(
        f"""
        SELECT mai.id, mai.linked_jira_key
          FROM meeting_action_item mai
          JOIN issue_current ic ON mai.linked_jira_key = ic.issue_key
         WHERE ic.status IN ({placeholders})
           AND mai.status = 'open'
           AND mai.manual_override = 0
        """,
        list(_JIRA_CLOSED_STATUSES),
    ).fetchall()

    count = 0
    for row in rows:
        print(
            f"[{SCRIPT_NAME}] JIRA signal: item {row['id']} -> closed via {row['linked_jira_key']}",
            flush=True,
        )
        if not dry_run:
            conn.execute(
                """
                UPDATE meeting_action_item
                   SET status='closed', closed_by='jira',
                       closed_signal=?, closed_date=?
                 WHERE id=? AND manual_override=0 AND status='open'
                """,
                (row["linked_jira_key"], _today(), row["id"]),
            )
        count += 1

    if not dry_run and count:
        conn.commit()
    return count


def _pass2_ai(conn: sqlite3.Connection, dry_run: bool) -> int:
    """Close action items confirmed as resolved by subsequent session AI analysis."""
    if not _AI_AVAILABLE:
        print(f"[{SCRIPT_NAME}] AI pass: ai_client not available — skipping", flush=True)
        return 0

    open_items_raw = conn.execute(
        """
        SELECT id, description, last_seen_date
          FROM meeting_action_item
         WHERE status = 'open'
           AND manual_override = 0
           AND closed_by IS NULL
           AND (validity IS NULL OR validity NOT IN ('no', 'uncertain'))
        """
    ).fetchall()

    open_items = [r for r in open_items_raw if not _is_noise(r["description"])]
    noise_count = len(open_items_raw) - len(open_items)
    if noise_count:
        print(f"[{SCRIPT_NAME}] AI pass: filtered {noise_count} noise/header item(s) from evaluation", flush=True)

    if not open_items:
        print(f"[{SCRIPT_NAME}] AI pass: no open items to evaluate", flush=True)
        return 0

    min_date = min(
        (r["last_seen_date"] for r in open_items if r["last_seen_date"]),
        default=None,
    )
    if not min_date:
        print(f"[{SCRIPT_NAME}] AI pass: no last_seen_date on open items — skipping", flush=True)
        return 0

    subsequent_sessions = conn.execute(
        """
        SELECT id, session_title, session_date, raw_text
          FROM meeting_session
         WHERE session_date > ?
         ORDER BY session_date ASC
        """,
        (min_date,),
    ).fetchall()

    if not subsequent_sessions:
        print(f"[{SCRIPT_NAME}] AI pass: no subsequent sessions found", flush=True)
        return 0

    print(
        f"[{SCRIPT_NAME}] AI pass: {len(open_items)} open items × "
        f"{len(subsequent_sessions)} subsequent sessions",
        flush=True,
    )

    count = 0
    for session in subsequent_sessions:
        eligible = [
            r for r in open_items
            if r["last_seen_date"] and r["last_seen_date"] < session["session_date"]
        ]
        if not eligible:
            continue

        item_ids = [r["id"] for r in eligible]
        ck = _cache_key(session["id"], item_ids)

        cached = conn.execute(
            "SELECT result_json FROM mm_qualify_session_cache WHERE session_id=? AND item_ids_hash=?",
            (session["id"], ck),
        ).fetchone()

        if cached:
            print(
                f"[{SCRIPT_NAME}] AI pass: cache hit — session {session['id']} ({session['session_date']})",
                flush=True,
            )
            try:
                results = json.loads(cached["result_json"])
            except json.JSONDecodeError:
                results = []
        else:
            items_json = json.dumps(
                [{"id": r["id"], "description": r["description"]} for r in eligible],
                indent=2,
            )
            content = (session["raw_text"] or "")[:6000]
            prompt = _QUALIFY_PROMPT.format(
                session_title=session["session_title"] or "",
                session_date=session["session_date"] or "",
                session_content=content,
                items_json=items_json,
            )
            try:
                ai_result = ai_call(
                    task="meeting_minutes_qualify",
                    messages=[{"role": "user", "content": prompt}],
                    system=_QUALIFY_SYSTEM,
                )
                raw = ai_result.content.strip()
                # Strip markdown code fences the AI sometimes adds despite instructions
                if raw.startswith("```"):
                    raw = raw.split("\n", 1)[-1]  # drop opening ```json line
                    raw = raw.rsplit("```", 1)[0].strip()  # drop closing ```
                results = json.loads(raw)
            except AIUnavailableError as e:
                print(f"[{SCRIPT_NAME}] AI pass: AI unavailable for session {session['id']}: {e}", flush=True)
                continue
            except (json.JSONDecodeError, ValueError) as e:
                print(f"[{SCRIPT_NAME}] AI pass: JSON parse error for session {session['id']}: {e}", flush=True)
                continue

            if not dry_run:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO mm_qualify_session_cache
                        (session_id, item_ids_hash, result_json, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (session["id"], ck, json.dumps(results), _today()),
                )

        for entry in results:
            if not entry.get("completed"):
                continue
            item_id = entry.get("id")
            evidence = (entry.get("evidence") or session["session_title"] or "").strip()
            print(
                f"[{SCRIPT_NAME}] AI signal: item {item_id} -> closed via session {session['id']}",
                flush=True,
            )
            if not dry_run:
                conn.execute(
                    """
                    UPDATE meeting_action_item
                       SET status='closed', closed_by='ai',
                           closed_signal=?, closed_date=?
                     WHERE id=? AND manual_override=0 AND status='open'
                    """,
                    (evidence, _today(), item_id),
                )
            count += 1

        if not dry_run:
            conn.commit()

    return count


def main() -> int:
    ap = argparse.ArgumentParser(description="Qualify meeting action item completion.")
    ap.add_argument("--root", default=None, help="Path to Reporting/ root (auto-detected if omitted)")
    ap.add_argument("--dry-run", action="store_true", help="Read-only — print what would change")
    ap.add_argument("--force", action="store_true", help="Clear AI cache before running")
    args = ap.parse_args()

    conn = _connect()

    if args.force:
        conn.execute("DELETE FROM mm_qualify_session_cache")
        conn.commit()
        print(f"[{SCRIPT_NAME}] --force: AI qualify cache cleared", flush=True)
    elif not args.dry_run and not _has_new_sessions_since_qualify(conn):
        print(
            f"[{SCRIPT_NAME}] No new sessions since last qualify run — skipping "
            f"(use --force to override).",
            flush=True,
        )
        conn.close()
        return 0

    j_count = _pass1_jira(conn, args.dry_run)
    ai_count = _pass2_ai(conn, args.dry_run)

    if args.dry_run:
        print(f"[{SCRIPT_NAME}] dry-run complete — would close: JIRA={j_count}, AI={ai_count}", flush=True)
    else:
        print(f"[{SCRIPT_NAME}] done — JIRA closed: {j_count}, AI closed: {ai_count}", flush=True)

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
