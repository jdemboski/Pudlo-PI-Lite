"""raid_hygiene_pov.py — AI point-of-view generation for RAID hygiene findings.

Modeled directly on Smartsheet/scripts/ss_hygiene_pov.py (same shape: select
findings needing a POV -> fingerprint deterministic evidence -> call Claude
-> cache), but reads raid_hygiene_finding (shared/migrations/0014_raid_hygiene.sql,
written by raid_hygiene.py) instead of ipp_hygiene_finding, and is scoped to
*actionable* findings only: Action Queue findings (owner_action_item /
decision_required_item / pmo_remediation_item) whose PMO routing decision is
still 'pending' or 'acknowledged' — i.e. not yet 'exception_reserved',
'routed', or 'resolved' (raid_hygiene_routing_decision, same table platform_server.py's
/api/raid-hygiene/decision writes to). Data Hygiene findings (duplicates,
unparseable dates, ...) are cross-cutting data-quality flags, not judgment
calls an owner needs a tentative POV to act on, so they are out of scope here.

Each drafted note is short, tentative, and evidence-grounded: "why this
matters" / "next action" / "caveat" — never asserted as fact, always framed as
a POV for the PMO/owner to validate before anything is routed. This script
NEVER touches Jira, NEVER sends/routes anything, and NEVER writes to
raid_hygiene_routing_decision — it only ever caches a draft onto
raid_hygiene_finding.pov_text (see platform_server.py's
/api/raid-hygiene/decision endpoint for the human routing decision layer).

Caching
-------
Each finding's POV is keyed by a fingerprint of the deterministic evidence it
was drafted from (issue_key, check_type, queue, cohort, action_priority,
status, overdue_flag, staleness/age business days, response_due_date,
description — see fingerprint()). Regeneration only happens when the
fingerprint no longer matches, or when --force is passed. This mirrors
ss_hygiene_pov.py's / insights.py's data-fingerprint cache pattern.

Usage
-----
    python raid_hygiene_pov.py --root <Reporting/JIRA>
    python raid_hygiene_pov.py --root <Reporting/JIRA> --max 25 --dry-run
    python raid_hygiene_pov.py --root <Reporting/JIRA> --force
"""

import argparse
import hashlib
import os
import sys
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Path setup — mirror raid_hygiene.py / ss_hygiene_pov.py's pattern exactly
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "shared", "scripts"))
sys.path.insert(0, _HERE)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from shared_lib import get_model, get_reporting_root, open_db_with_migrations  # noqa: E402

import raid_hygiene as _rh  # noqa: E402

try:
    from ai_client import AIUnavailableError
    from ai_client import call as _ai_call
except ImportError:
    _ai_call = None  # type: ignore[assignment]
    class AIUnavailableError(Exception):
        pass  # type: ignore[no-redef]

DEFAULT_MAX_PER_RUN = 50
_TASK_NAME = "raid_hygiene_pov"
_DEFAULT_MODEL = "claude-haiku-4-5-20251001"

# Routing statuses that mean "no longer actionable" for POV purposes — a
# finding already exception_reserved/routed/resolved doesn't need a fresh
# tentative insight (see raid_hygiene_routing_decision, migration 0014).
_INACTIONABLE_ROUTING_STATUSES = frozenset({"exception_reserved", "routed", "resolved"})


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------

def fingerprint(f: dict) -> str:
    """Hash the deterministic evidence a POV would be drafted from.

    Any change to these fields — status, queue/cohort/action-priority
    reclassification, age/staleness moving, overdue flipping, or the
    detection description itself changing — invalidates the cached POV so a
    stale insight is never silently left in place."""
    parts = [
        f.get("issue_key") or "",
        f.get("check_type") or "",
        f.get("queue") or "",
        f.get("cohort") or "",
        f.get("action_priority") or "",
        f.get("status") or "",
        str(f.get("overdue_flag") or 0),
        str(f.get("overdue_business_days")),
        str(f.get("staleness_business_days")),
        str(f.get("age_business_days")),
        f.get("response_due_date") or "",
        f.get("description") or "",
    ]
    h = hashlib.sha256("\n".join(parts).encode("utf-8"))
    return h.hexdigest()[:16]


# ---------------------------------------------------------------------------
# DB access
# ---------------------------------------------------------------------------

_LOAD_COLS = [
    "f.issue_key", "f.check_type", "f.theme", "f.queue", "f.cohort",
    "f.action_priority", "f.issue_type", "f.status", "f.priority", "f.assignee",
    "f.summary", "f.age_business_days", "f.staleness_business_days",
    "f.overdue_flag", "f.overdue_business_days", "f.response_sla_business_days",
    "f.response_due_date", "f.description", "f.pov_text", "f.pov_fingerprint",
]
_LOAD_ALIASES = [c.split(".", 1)[1] for c in _LOAD_COLS] + ["routing_status"]


def load_findings_needing_pov(conn, client, account, force: bool) -> list:
    """Return actionable (Action Queue, pending/acknowledged) findings whose
    cached POV fingerprint no longer matches the current evidence."""
    sql = f"""
        SELECT {', '.join(_LOAD_COLS)}, COALESCE(d.status, 'pending') AS routing_status
        FROM raid_hygiene_finding f
        LEFT JOIN raid_hygiene_routing_decision d
            ON d.client = f.client AND d.account = f.account
           AND d.issue_key = f.issue_key AND d.check_type = f.check_type
        WHERE f.client = ? AND f.account = ? AND f.theme = ?
        ORDER BY CASE f.action_priority
                     WHEN 'CRITICAL' THEN 0 WHEN 'HIGH' THEN 1
                     WHEN 'MEDIUM' THEN 2 ELSE 3 END,
                 f.first_detected_date ASC
    """
    rows = conn.execute(sql, (client, account, _rh.THEME_ACTION_QUEUE)).fetchall()
    all_findings = [dict(zip(_LOAD_ALIASES, r)) for r in rows]

    pending = []
    for f in all_findings:
        if f["routing_status"] in _INACTIONABLE_ROUTING_STATUSES:
            continue
        fp = fingerprint(f)
        f["_fp"] = fp
        if force or f["pov_fingerprint"] != fp or not f["pov_text"]:
            pending.append(f)
    return pending


def save_pov(conn, client, account, issue_key, check_type, pov_text, fp) -> None:
    conn.execute(
        """
        UPDATE raid_hygiene_finding
        SET pov_text = ?, pov_fingerprint = ?, pov_generated_at_utc = ?
        WHERE client = ? AND account = ? AND issue_key = ? AND check_type = ?
        """,
        (pov_text, fp, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
         client, account, issue_key, check_type),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Prompting
# ---------------------------------------------------------------------------

def build_prompt(f: dict) -> str:
    assignee = f["assignee"] or "(unassigned)"
    return f"""You are drafting a short, tentative point-of-view note for a PMO reviewing a
RAID hygiene finding before deciding whether to route it to its owner. Write
THREE short labeled lines (max ~60 words total):
  Why this matters: one tentative sentence on the likely business impact
    (never assert it as fact — this is a POV for a human to validate, not a
    claim).
  Next action: one concrete, plausible next step for the {f['queue'] or 'assigned'} queue.
  Caveat: one short sentence noting this is a draft insight grounded only in
    the data below and must be confirmed before anything is routed or acted on.

Do not use hedging filler like "it seems" more than once. Do not restate the
raw data verbatim — write it as a note a PMO would actually send.

Use only plain ASCII punctuation: a hyphen "-" instead of an em/en-dash, and
straight quotes ' " instead of curly quotes. Some downstream terminals cannot
render em-dashes or smart quotes reliably.

Finding details:
  Issue:            {f['issue_key']} ({f['issue_type'] or 'unknown type'})
  Queue:            {f['queue'] or '(none)'}
  Cohort:           {f['cohort'] or '(none)'}
  Action Priority:  {f['action_priority'] or '(none)'}
  Status:           {f['status'] or '(none)'}
  Assignee:         {assignee}
  Age (bd):         {f['age_business_days'] if f['age_business_days'] is not None else 'unknown'}
  Staleness (bd):   {f['staleness_business_days'] if f['staleness_business_days'] is not None else 'unknown'}
  Overdue:          {bool(f['overdue_flag'])}
  Response due:     {f['response_due_date'] or '(none)'}
  Detected issue:   {f['description']}

Respond with ONLY the three labeled lines, no preamble, no quotes."""


def _make_call_fn(model: str):
    """Return a call function that delegates to ai_client.call()."""
    def _call(prompt: str) -> str:
        try:
            result = _ai_call(
                task=_TASK_NAME,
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
    root = os.path.abspath(args.root)
    config_path = os.path.abspath(args.config) if getattr(args, "config", None) else _rh.default_config_path(root)
    config = _rh.load_config(config_path)
    client = args.client or config.get("client", "unknown_client")
    account = args.account or config.get("account", "unknown_account")

    reporting_root = get_reporting_root(root)
    db_path = os.path.join(reporting_root, "shared", "db", "reporting.db")
    conn = open_db_with_migrations(db_path, reporting_root)

    model = get_model(_TASK_NAME, fallback=_DEFAULT_MODEL)
    print(f"[raid_hygiene_pov] root={root}  client={client!r}  account={account!r}  "
          f"model={model}  force={args.force}")

    pending = load_findings_needing_pov(conn, client, account, args.force)
    pending = pending[: args.max]
    print(f"[raid_hygiene_pov] {len(pending)} finding(s) need a POV this run (max={args.max})")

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
            print(f"[raid_hygiene_pov] FAILED for {f['issue_key']}/{f['check_type']}: {exc}")
            failed += 1
            continue
        save_pov(conn, client, account, f["issue_key"], f["check_type"], pov_text, f["_fp"])
        generated += 1

    print(f"[raid_hygiene_pov] Generated {generated} POV(s), {failed} failure(s).")
    conn.close()
    return {"pending": len(pending), "generated": generated, "failed": failed, "status": "success"}


def build_arg_parser():
    p = argparse.ArgumentParser(
        description="Generate cached AI point-of-view text for actionable (pending/acknowledged) "
                    "RAID Action Queue hygiene findings. Never touches Jira or routing decisions.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        help="Root directory of the JIRA module (Reporting/JIRA).",
    )
    p.add_argument(
        "--config", default=None,
        help="Path to the RAID hygiene engagement config. Defaults to "
             "<root>/config/profiles/raid_hygiene_config_sw_bios.json.",
    )
    p.add_argument("--client", default=None, help="Override client from config.")
    p.add_argument("--account", default=None, help="Override account from config.")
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
        print(f"\n[raid_hygiene_pov] Done.  Status: {result['status']}")
        return 0
    except Exception as exc:
        print(f"\n[raid_hygiene_pov] FAILED: {exc}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
