"""meeting_minutes_extract.py — Stage 2: AI extraction for meeting sessions.

Reads all meeting_session rows where extracted_at IS NULL (or all rows when
--force is passed), calls Claude Haiku via the Anthropic SDK to enrich each
session with normalized attendees, meeting type, recurring cadence, thematic
tags, and action item priority/confidence scores, then writes the results back
to the DB.

Caching
-------
Skip sessions where extracted_at IS NOT NULL unless --force is passed.
Commit after each session so partial progress is preserved on interruption.

Graceful degradation
--------------------
If ANTHROPIC_API_KEY is not set or the anthropic package is not installed,
the script prints a WARNING and exits 0. AI enrichment is optional enhancement.

Usage
-----
    python meeting_minutes_extract.py [--root <Reporting/>] [--dry-run] [--force]
"""

import argparse
import json
import os
import sys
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

SCRIPT_NAME = "meeting_minutes_extract"

# ---------------------------------------------------------------------------
# Prompt template
# ---------------------------------------------------------------------------

EXTRACTION_PROMPT = """\
You are extracting structured intelligence from meeting minutes. Return ONLY valid JSON, no prose.

Session title: {session_title}
Session date: {session_date}
Raw text:
{raw_text}

Return this exact JSON structure:
{{
  "attendees_normalized": ["First Last", ...],
  "meeting_type": "<one of: PI Planning | Sprint Review | Stakeholder Sync | Delivery Sync | Ad Hoc>",
  "recurring_cadence": "<one of: weekly | bi-weekly | monthly | ad-hoc>",
  "ai_themes": ["theme 1", "theme 2"],
  "action_items_enriched": [
    {{
      "description_snippet": "first 60 chars of action item",
      "inferred_priority": "<High|Medium|Low>",
      "confidence": 0.85,
      "is_valid_action": "<yes|uncertain|no>",
      "corrected_description": "cleaned task text only",
      "corrected_owner": "Full Name or null",
      "corrected_due_date": "timeframe string or null"
    }}
  ]
}}

Rules:
- attendees_normalized: normalize names to "First Last". Include only people, not roles.
- ai_themes: 1-2 short thematic tags (e.g. "dependency risk", "timeline pressure"). Add second only if clearly distinct.
- action_items_enriched — for each item:
  - description_snippet: first 60 chars verbatim (match key — do NOT alter)
  - inferred_priority: urgency/impact assessment
  - confidence: certainty 0.0-1.0
  - is_valid_action:
      "yes"       — clearly a concrete assigned task
      "uncertain" — ambiguous (vague statement, unclear ownership, embedded Q&A)
      "no"        — a notice, heading, or non-action (e.g. "No action items identified",
                    a question, a date label, a role name, pipe-delimited Q&A row)
  - corrected_description: task text only — strip all pipe-delimited metadata
    (e.g. "Execute testing | LJ and team | This week" → "Execute testing")
  - corrected_owner: infer from raw_text context if stored owner is null or starts with
    "(unattributed"; set to null if genuinely unknown. Real person names only, not roles.
  - corrected_due_date: extract any embedded date/timeframe from description
    (e.g. "| This week / early next week" → "This week / early next week"); null if absent.
- Return valid JSON only — no markdown fences, no explanation.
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
    """Read max_tokens from ai_models.json task config; default 1024."""
    try:
        cfg = shared_lib.load_json_config(
            str(reporting_root / "shared" / "config" / "ai_models.json")
        )
        return cfg.get("tasks", {}).get("meeting_minutes_extraction", {}).get("max_tokens", 1024)
    except Exception:
        return 1024


# ---------------------------------------------------------------------------
# DB access
# ---------------------------------------------------------------------------


def _load_pending_sessions(conn, force: bool) -> list:
    """Return sessions needing extraction.

    If force=True, returns all sessions.
    Otherwise, returns only sessions where extracted_at IS NULL.
    """
    if force:
        query = """
            SELECT id, raw_text, attendees, session_title, session_date
            FROM meeting_session
            ORDER BY ingested_at ASC
        """
        rows = conn.execute(query).fetchall()
    else:
        query = """
            SELECT id, raw_text, attendees, session_title, session_date
            FROM meeting_session
            WHERE extracted_at IS NULL
            ORDER BY ingested_at ASC
        """
        rows = conn.execute(query).fetchall()

    cols = ["id", "raw_text", "attendees", "session_title", "session_date"]
    return [dict(zip(cols, r)) for r in rows]


# ---------------------------------------------------------------------------
# AI extraction
# ---------------------------------------------------------------------------


def _extract_session(session: dict) -> dict:
    """Call Haiku with the extraction prompt; return parsed JSON dict.

    Raises on API error or if response is not valid JSON.
    """
    from ai_client import call as _ai_call  # noqa: F401
    prompt = EXTRACTION_PROMPT.format(
        session_title=session.get("session_title") or "(untitled)",
        session_date=session.get("session_date") or "(unknown)",
        raw_text=session.get("raw_text") or "(no text)",
    )

    result = _ai_call(
        task="meeting_minutes_extraction",
        messages=[{"role": "user", "content": prompt}],
    )

    raw_response = result.content

    # Strip markdown code fences if the model wrapped the JSON
    if raw_response.startswith("```"):
        lines = raw_response.splitlines()
        # Drop opening fence line(s) and closing fence
        inner = []
        in_fence = False
        for line in lines:
            if line.startswith("```") and not in_fence:
                in_fence = True
                continue
            if line.startswith("```") and in_fence:
                break
            if in_fence:
                inner.append(line)
        raw_response = "\n".join(inner)

    return json.loads(raw_response)


# ---------------------------------------------------------------------------
# DB update
# ---------------------------------------------------------------------------


def _update_session(conn, session_id: str, extracted: dict, force: bool = False) -> None:
    """Write AI extraction results to meeting_session and action items.

    Updates:
      - attendees_normalized (JSON list stored as text)
      - meeting_type
      - recurring_cadence
      - ai_themes (JSON list stored as text)
      - extracted_at (UTC ISO timestamp)

    Then matches action_items_enriched entries by description_snippet and
    updates inferred_priority + confidence on meeting_action_item rows.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    attendees_normalized = extracted.get("attendees_normalized")
    meeting_type = extracted.get("meeting_type")
    recurring_cadence = extracted.get("recurring_cadence")
    ai_themes = extracted.get("ai_themes")

    conn.execute(
        """
        UPDATE meeting_session
        SET attendees_normalized = ?,
            meeting_type = ?,
            recurring_cadence = ?,
            ai_themes = ?,
            extracted_at = ?
        WHERE id = ?
        """,
        (
            json.dumps(attendees_normalized) if isinstance(attendees_normalized, list) else attendees_normalized,
            meeting_type,
            recurring_cadence,
            json.dumps(ai_themes) if isinstance(ai_themes, list) else ai_themes,
            now_iso,
            session_id,
        ),
    )

    # Update action item priority/confidence/validity/corrections by snippet match
    action_items_enriched = extracted.get("action_items_enriched", []) or []
    _MISSING = object()

    # Pre-load all items for this session for whitespace-normalized matching.
    # SQL exact match fails when ingest stored descriptions with extra internal
    # whitespace (e.g. from pipe-delimited parsing) while the AI generates clean snippets.
    import re as _re
    def _norm(s: str) -> str:
        return _re.sub(r'\s+', ' ', (s or "")).strip().lower()

    session_items = conn.execute(
        """
        SELECT ai.id, ai.description, ai.validity, ai.manual_override
          FROM meeting_action_item ai
          JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
         WHERE mais.session_id = ?
        """,
        (session_id,),
    ).fetchall()
    # Build normalized-snippet → item lookup
    item_by_norm_snip: dict = {}
    for row in session_items:
        norm = _norm(row[1])[:60]
        item_by_norm_snip[norm] = row  # (id, description, validity, manual_override)

    for enriched in action_items_enriched:
        snippet = (enriched.get("description_snippet") or "")[:60]
        if not snippet:
            continue

        # Try exact-normalized match first, then prefix scan
        norm_snip = _norm(snippet)
        existing = item_by_norm_snip.get(norm_snip)
        if existing is None:
            # Try matching any stored item whose normalized description starts with norm_snip
            for norm_key, row in item_by_norm_snip.items():
                if norm_key.startswith(norm_snip) or norm_snip.startswith(norm_key):
                    existing = row
                    break
        if not existing:
            continue

        # existing is a plain tuple: (id, description, validity, manual_override)
        item_id = existing[0]
        current_validity = existing[2]
        is_manual = existing[3] == 1

        # Skip rules per spec:
        if is_manual:
            continue  # human decision — pipeline never touches this
        if current_validity == "yes" and not force:
            continue  # AI already confirmed valid; skip on normal run to prevent flip-flopping

        priority = enriched.get("inferred_priority")
        confidence = enriched.get("confidence")
        validity = enriched.get("is_valid_action")  # "yes"|"uncertain"|"no"
        corrected_desc = enriched.get("corrected_description") or None
        corrected_owner = enriched.get("corrected_owner", _MISSING)
        corrected_due = enriched.get("corrected_due_date") or None

        # Build dynamic UPDATE — only set fields that the AI returned
        sets = []
        vals = []
        if priority:
            sets.append("inferred_priority = ?")
            vals.append(priority)
        if confidence is not None:
            sets.append("confidence = ?")
            vals.append(confidence)
        if validity:
            sets.append("validity = ?")
            vals.append(validity)
        if corrected_desc:
            sets.append("description = ?")
            vals.append(corrected_desc)
        if corrected_owner is not _MISSING:
            sets.append("owner = ?")
            vals.append(corrected_owner)  # None if AI returned null (clears owner), else the name string
        if corrected_due:
            sets.append("due_date = ?")
            vals.append(corrected_due)

        if not sets:
            continue

        vals.append(item_id)
        conn.execute(
            f"UPDATE meeting_action_item SET {', '.join(sets)} WHERE id = ?",
            vals,
        )

    # Commit after each session for partial-progress safety
    conn.commit()


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Stage 2: AI extraction for meeting sessions."
    )
    parser.add_argument("--root", help="Path to Reporting/ directory")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be processed without calling AI",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-extract all sessions even if already extracted",
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Use Anthropic Batch API for >10 sessions (async, 24h results). Default: sequential.",
    )
    args = parser.parse_args()

    reporting_root = Path(args.root) if args.root else _REPORTING_ROOT

    # Graceful degradation — AI is optional enrichment
    if not _check_ai_available():
        try:
            import anthropic  # noqa: F401
            print(
                f"[{SCRIPT_NAME}] WARNING: ANTHROPIC_API_KEY is not set. "
                "Skipping AI extraction.",
                flush=True,
            )
        except ImportError:
            print(
                f"[{SCRIPT_NAME}] WARNING: anthropic package is not installed. "
                "Skipping AI extraction.",
                flush=True,
            )
        return 0

    model = shared_lib.get_model(
        "meeting_minutes_extraction",
        fallback="claude-haiku-4-5-20251001",
    )
    max_tokens = _get_max_tokens(reporting_root)

    print(
        f"[{SCRIPT_NAME}] root={reporting_root}  model={model}  "
        f"max_tokens={max_tokens}  force={args.force}  dry_run={args.dry_run}",
        flush=True,
    )

    db_path = str(reporting_root / "shared" / "db" / "reporting.db")
    conn = None
    try:
        conn = shared_lib.open_db_with_migrations(db_path, str(reporting_root))

        pending = _load_pending_sessions(conn, args.force)
        print(
            f"[{SCRIPT_NAME}] {len(pending)} session(s) pending extraction",
            flush=True,
        )

        if args.dry_run:
            for s in pending:
                print(
                    f"[{SCRIPT_NAME}] DRY-RUN: {s['session_date']} — {s['session_title']} "
                    f"(id={s['id'][:12]}...)",
                    flush=True,
                )
            return 0

        if not pending:
            print(f"[{SCRIPT_NAME}] Nothing to do.", flush=True)
            return 0

        extracted_count = 0
        failed_count = 0

        if len(pending) > 10 and args.batch:
            # ── Batch path: 50% cost reduction via Anthropic Batch API ─────────
            # Only used for scheduled/nightly runs (--batch flag). On-demand runs
            # use sequential calls so results are available immediately.
            print(f"[{SCRIPT_NAME}] batch mode: {len(pending)} sessions", flush=True)
            from ai_client import call_batch  # noqa: F401
            requests = [
                {
                    "custom_id": s["id"],
                    "messages": [
                        {
                            "role": "user",
                            "content": EXTRACTION_PROMPT.format(
                                session_title=s.get("session_title") or "(untitled)",
                                session_date=s.get("session_date") or "(unknown)",
                                raw_text=s.get("raw_text") or "(no text)",
                            ),
                        }
                    ],
                }
                for s in pending
            ]
            results = call_batch("meeting_minutes_extraction", requests)
            for session, result in zip(pending, results):
                session_id = session["id"]
                label = (
                    f"{session.get('session_date')} — {session.get('session_title')} "
                    f"(id={session_id[:12]}...)"
                )
                if not result.content:
                    print(
                        f"[{SCRIPT_NAME}] WARNING: Empty batch result for session {label}",
                        flush=True,
                    )
                    failed_count += 1
                    continue
                try:
                    # Strip markdown fences if present
                    raw_response = result.content
                    if raw_response.startswith("```"):
                        inner = []
                        in_fence = False
                        for line in raw_response.splitlines():
                            if line.startswith("```") and not in_fence:
                                in_fence = True
                                continue
                            if line.startswith("```") and in_fence:
                                break
                            if in_fence:
                                inner.append(line)
                        raw_response = "\n".join(inner)
                    extracted = json.loads(raw_response)
                except json.JSONDecodeError as exc:
                    print(
                        f"[{SCRIPT_NAME}] WARNING: Invalid JSON from batch for session {label}: {exc}",
                        flush=True,
                    )
                    failed_count += 1
                    continue
                try:
                    _update_session(conn, session_id, extracted, force=args.force)
                    extracted_count += 1
                    print(f"[{SCRIPT_NAME}] Extracted (batch): {label}", flush=True)
                except Exception as exc:
                    print(
                        f"[{SCRIPT_NAME}] WARNING: DB update failed for session {label}: {exc}",
                        flush=True,
                    )
                    failed_count += 1
                    continue
        else:
            # ── Sequential path for ≤10 sessions ──────────────────────────────
            for session in pending:
                session_id = session["id"]
                label = f"{session.get('session_date')} — {session.get('session_title')} (id={session_id[:12]}...)"

                try:
                    extracted = _extract_session(session)
                except json.JSONDecodeError as exc:
                    print(
                        f"[{SCRIPT_NAME}] WARNING: Invalid JSON from AI for session {label}: {exc}",
                        flush=True,
                    )
                    failed_count += 1
                    continue
                except Exception as exc:
                    print(
                        f"[{SCRIPT_NAME}] WARNING: AI call failed for session {label}: {exc}",
                        flush=True,
                    )
                    failed_count += 1
                    continue

                try:
                    _update_session(conn, session_id, extracted, force=args.force)
                    extracted_count += 1
                    print(f"[{SCRIPT_NAME}] Extracted: {label}", flush=True)
                except Exception as exc:
                    print(
                        f"[{SCRIPT_NAME}] WARNING: DB update failed for session {label}: {exc}",
                        flush=True,
                    )
                    failed_count += 1
                    continue

        print(
            f"[{SCRIPT_NAME}] Done. Extracted={extracted_count}, "
            f"Failed={failed_count}, Total={len(pending)}",
            flush=True,
        )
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
