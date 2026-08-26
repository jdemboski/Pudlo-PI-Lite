"""ss_hygiene_pov.py — AI point-of-view generation for IPP hygiene findings (OPS-1).

Runs after ss_hygiene.py.  For each open finding in ipp_hygiene_finding that
lacks a fingerprint-matching POV, drafts one short, non-assertive sentence
suggesting what the gap might be and asking the row owner to validate it —
speeding up the cleanup ask without asserting anything as fact on the
owner's behalf. The PMO reviews and approves before anything is considered
ready to route (see platform_server.py's /api/hygiene/decision endpoint);
this script only ever writes a draft.

Caching
-------
Each finding's POV is keyed by a fingerprint of (check_type, description,
row_id) — the same fields that would change if the underlying data changed.
Regeneration only happens when the fingerprint no longer matches, or when
--force is passed. This mirrors insights.py's data-fingerprint cache.

Usage
-----
    python ss_hygiene_pov.py --root <Reporting/Smartsheet>
    python ss_hygiene_pov.py --root <Reporting/Smartsheet> --max 25 --dry-run
    python ss_hygiene_pov.py --root <Reporting/Smartsheet> --force
"""

import argparse
import hashlib
import os
import sys
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Path setup — mirror ss_hygiene.py exactly
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "shared", "scripts"))
sys.path.insert(0, _HERE)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from shared_lib import get_model, get_reporting_root, open_db_with_migrations  # noqa: E402
from ss_shared import get_db_path, load_ss_config  # noqa: E402

try:
    from ai_client import AIUnavailableError
    from ai_client import call as _ai_call
except ImportError:
    _ai_call = None  # type: ignore[assignment]
    class AIUnavailableError(Exception):
        pass  # type: ignore[no-redef]

DEFAULT_MAX_PER_RUN = 50
_TASK_NAME = "ipp_hygiene_pov"
_DEFAULT_MODEL = "claude-haiku-4-5-20251001"


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------

def fingerprint(check_type: str, description: str, row_id: str) -> str:
    h = hashlib.sha256(f"{check_type}\n{description}\n{row_id}".encode("utf-8"))
    return h.hexdigest()[:16]


# ---------------------------------------------------------------------------
# DB access
# ---------------------------------------------------------------------------

def load_findings_needing_pov(conn, client, account, force: bool) -> list:
    rows = conn.execute(
        """
        SELECT row_id, check_type, theme, severity, release, project_milestone,
               activity, activity_owner, team_responsible, description,
               pov_text, pov_fingerprint
        FROM ipp_hygiene_finding
        WHERE client = ? AND account = ?
        ORDER BY CASE severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' THEN 1 ELSE 2 END,
                 first_detected_date ASC
        """,
        (client, account),
    ).fetchall()
    cols = [
        "row_id", "check_type", "theme", "severity", "release", "project_milestone",
        "activity", "activity_owner", "team_responsible", "description",
        "pov_text", "pov_fingerprint",
    ]
    all_findings = [dict(zip(cols, r)) for r in rows]

    pending = []
    for f in all_findings:
        fp = fingerprint(f["check_type"], f["description"], f["row_id"])
        f["_fp"] = fp
        if force or f["pov_fingerprint"] != fp or not f["pov_text"]:
            pending.append(f)
    return pending


def save_pov(conn, client, account, row_id, check_type, pov_text, fp) -> None:
    conn.execute(
        """
        UPDATE ipp_hygiene_finding
        SET pov_text = ?, pov_fingerprint = ?, pov_generated_at = ?
        WHERE client = ? AND account = ? AND row_id = ? AND check_type = ?
        """,
        (pov_text, fp, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
         client, account, row_id, check_type),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Prompting
# ---------------------------------------------------------------------------

def build_prompt(f: dict) -> str:
    owner = f["activity_owner"] or "(unassigned)"
    return f"""You are drafting a short note that will be shown to the owner of a
project-plan line item, asking them to clean up a data-hygiene gap. Draft ONE
or TWO short sentences (max ~40 words total) that:
  1. Suggest, tentatively, what the likely cause of the gap is (never assert it
     as fact — this is a point of view for the owner to validate, not a claim).
  2. End with a clear, polite ask to confirm or correct the item.

Do not use hedging filler like "it seems" more than once. Do not restate the
raw data verbatim - write it as a message a PMO would actually send.

Use only plain ASCII punctuation: a hyphen "-" instead of an em/en-dash, and
straight quotes ' " instead of curly quotes. Some downstream terminals cannot
render em-dashes or smart quotes reliably.

Finding details:
  Check type:     {f['check_type']}
  Theme:          {f['theme']}
  Release:        {f['release'] or '(none)'}
  Milestone/Item: {f['project_milestone'] or f['activity'] or '(unnamed)'}
  Owner:          {owner}
  Team:           {f['team_responsible'] or '(none)'}
  Detected issue: {f['description']}

Respond with ONLY the note text, no preamble, no quotes."""


def _decode_subprocess_output(raw: bytes) -> str:
    """Decode CLI stdout that may come back as UTF-8 OR the Windows console
    codepage (observed: the claude CLI writes cp1252 bytes for non-ASCII
    characters like em-dashes when stdout is piped, not a TTY). Try UTF-8
    first since that's correct on every other platform; fall back to
    cp1252 so real content survives instead of turning into U+FFFD."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _make_call_fn(model: str):
    """Return a call function that delegates to ai_client.call()."""
    def _call(prompt: str) -> str:
        try:
            result = _ai_call(
                task="ipp_hygiene_pov",
                messages=[{"role": "user", "content": prompt}],
            )
            return result.content
        except AIUnavailableError:
            return None  # pov stays "draft_pending"
        except Exception as exc:
            raise RuntimeError(
                f"Claude call failed: {exc}"
            ) from exc
    return _call


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(args) -> dict:
    root    = os.path.abspath(args.root)
    cfg     = load_ss_config(root)
    client  = cfg.get("client",  "unknown_client")
    account = cfg.get("account", "unknown_account")

    reporting_root = get_reporting_root(root)
    db_path = get_db_path(root)
    conn    = open_db_with_migrations(db_path, reporting_root)

    model = get_model(_TASK_NAME, fallback=_DEFAULT_MODEL)
    print(f"[ss_hygiene_pov] root={root}  model={model}  force={args.force}")

    pending = load_findings_needing_pov(conn, client, account, args.force)
    pending = pending[: args.max]
    print(f"[ss_hygiene_pov] {len(pending)} finding(s) need a POV this run (max={args.max})")

    if args.dry_run:
        for f in pending[:3]:
            print("---- sample prompt ----")
            print(build_prompt(f))
        conn.close()
        return {"pending": len(pending), "generated": 0, "status": "dry-run"}

    if not pending:
        conn.close()
        return {"pending": 0, "generated": 0, "status": "success"}

    call_fn = args._call_fn or _make_call_fn(model)
    generated = 0
    failed = 0
    for f in pending:
        prompt = build_prompt(f)
        try:
            pov_text = call_fn(prompt)
        except Exception as exc:
            print(f"[ss_hygiene_pov] FAILED for row {f['row_id']}/{f['check_type']}: {exc}")
            failed += 1
            continue
        save_pov(conn, client, account, f["row_id"], f["check_type"], pov_text, f["_fp"])
        generated += 1

    print(f"[ss_hygiene_pov] Generated {generated} POV(s), {failed} failure(s).")
    conn.close()
    return {"pending": len(pending), "generated": generated, "failed": failed, "status": "success"}


def build_arg_parser():
    p = argparse.ArgumentParser(
        description="Generate cached AI point-of-view text for open IPP hygiene findings.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        help="Root directory of the Smartsheet module.",
    )
    p.add_argument("--max", type=int, default=DEFAULT_MAX_PER_RUN,
                    help=f"Max findings to generate a POV for in one run (default {DEFAULT_MAX_PER_RUN}).")
    p.add_argument("--force", action="store_true", help="Regenerate even if the fingerprint matches.")
    p.add_argument("--dry-run", action="store_true", help="Print sample prompts without calling Claude.")
    return p


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    args._call_fn = None  # injectable for tests
    try:
        result = run(args)
        print(f"\n[ss_hygiene_pov] Done.  Status: {result['status']}")
        return 0
    except Exception as exc:
        print(f"\n[ss_hygiene_pov] FAILED: {exc}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
