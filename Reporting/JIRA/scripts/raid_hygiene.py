"""raid_hygiene.py — RAID Hygiene Console detection for PI Enablement Lite.

Modeled directly on Smartsheet/scripts/ss_hygiene.py (same shape: detect ->
upsert current findings -> prune by membership -> write CSVs -> exit 2 on the
worst severity), but reading the JIRA canonical tables the pipeline already
maintains (issue_current / issue_change / issue_history, filtered to
route_bucket = 'raid') instead of Smartsheet's IPP row tables.

What this is NOT: a second copy of the general JIRA hygiene machinery in
jira_pipeline.py / jira_shared.py. In particular this module intentionally
does not reuse jira_shared.is_terminal_status() — that helper's closed-status
vocabulary (resolved/closed/done/abandoned/rejected/...) and route-terminal
markers are tuned for the general pipeline's broader routes (change, defect,
agile). RAID hygiene has its own, narrower contract: only the two literal
statuses configured under ``closed_statuses`` (Approved, Done for this
engagement) are treated as closed, and resolution-style fields
(``resolved_at``) are never consulted to override that — a RAID item with a
populated resolved_at but a status of "Escalated" is still active for hygiene
purposes. This keeps the two hygiene surfaces (general pipeline vs. RAID
console) from silently drifting when one's status vocabulary changes.

Two distinct, deliberately non-overlapping axes
----------------------------------------------------------------------------
Cohort (status-based action lane; see classify_cohort())
    new_intake / aged_new_intake (derived: new_intake + age > threshold) /
    decision_review / execution_dependency / monitor_mitigate / unmapped.
    Mapped from ``status_cohorts`` in client config. Data Hygiene is a
    cross-cutting theme, not a cohort, and never appears here.

Queue (operating queue; see classify_queue()) — mutually exclusive, exactly
one per active issue, config-driven via ``queue_rules``:
    decision_required   The decision_review cohort always lands here — a
                         sponsor/decision-authority outcome is needed.
    pmo_remediation      A record whose only outstanding gap is a centrally
                          remediable data-quality field (assignee/due date/
                          description/product line, per
                          queue_rules.pmo_remediable_fields) with no overdue
                          condition — PMO can fix this without a stakeholder
                          chaser. Also the escalation target when an
                          owner_action item breaches its Action-Priority SLA
                          (queue_rules.escalate_to_pmo_on_sla_breach).
    owner_action          Everything else — the assigned owner needs to keep
                          working this item.
Cohort and queue are never conflated: e.g. an execution_dependency-cohort
item can land in owner_action *or* pmo_remediation depending on its gaps.

Action Priority is independent of Jira Priority (see compute_action_priority())
----------------------------------------------------------------------------
Critical / High / Medium / Routine, computed from age (business days since
the issue's canonical ``created_at`` — never a first-seen/updated_at
fallback), staleness (business days since the last *meaningful* update),
overdue condition, and decision_review-cohort membership — against
configurable thresholds (``action_priority`` in client config). The owner
response SLA (2/5/10/15 business days) is looked up solely from the computed
Action Priority (``action_priority.response_sla_business_days``); Jira's own
``priority`` field is carried through every finding/snapshot purely as
context and never drives SLA or severity math.

Data Hygiene (cross-cutting theme — can co-occur with any Action Queue finding
on the same issue; doesn't affect cohort or queue)
  duplicate_issue            Same route/issue_type/summary as another active
                              RAID issue (a business-key duplicate).
  duplicate_physical_row      More than one is_current=1 issue_history row
                              exists for the same issue_key — a data-integrity
                              failure (see load_canonical_fields()), not a
                              business duplicate. Resolved deterministically
                              (highest version_id wins) rather than
                              overwritten nondeterministically.
  unparseable_date_created_at  The canonical created_at field (loaded from
                              issue_history's current payload_json — see
                              load_canonical_fields()) is missing or
                              unparseable. Age is computed ONLY from
                              created_at; there is no first-seen/updated_at
                              fallback, by design.
  unparseable_date_due_date   due_date is present but couldn't be parsed.
  negative_age                Computed age or staleness is negative — a
                              reference timestamp somehow after the as-of
                              date.
  insufficient_history        No UPDATE-type issue_change rows exist for this
                              issue at all, so staleness can't be judged from
                              real change history.
  missing_required_fields     Required fields (core identity fields, plus any
                              queue-specific fields from custom_field_aliases)
                              are blank.

Every one of the conditions above that constitutes a genuine data-quality gap
(missing/unparseable created_at, negative age, a business duplicate, or a
duplicate physical row) makes the issue ineligible for "clean compliance"
counts (``clean_compliance_eligible = False``) — see requirement in
JIRA_REPORT_INSTRUCTIONS-style source docs: duplicate keys, unparseable
dates, and negative ages must be flagged AND excluded from clean counts.

"Meaningful update" is computed from issue_change, not issue_current.updated_at
----------------------------------------------------------------------------
For each issue, only UPDATE-type issue_change rows whose changed_fields_json
intersects the configured `meaningful_update_fields` set count toward
staleness. Both the configured field names and each change row's changed
fields are run through jira_shared.normalize_name before intersecting, so
casing/spacing/underscore drift between config and ingested field labels
doesn't silently break the match. If an issue has UPDATE rows but none touch
a meaningful field, it is treated as "never meaningfully updated since
creation" (staleness measured from created_at) — not stale-with-unknown-cause.
If an issue has *no* UPDATE rows at all, that's insufficient_history:
staleness is left unknown (None) rather than guessed at.

Snapshots cover ALL in-scope issues, including closed
----------------------------------------------------------------------------
Daily item snapshots (raid_hygiene_item_snapshot) are written for EVERY RAID
issue on every run — active and closed (Approved/Done) alike, distinguished
by ``is_closed`` — so trend queries can derive inflow, closures, reopened
items, newly overdue/stale items, and cohort movement without depending on a
findings table that only tracks currently-open findings. Action Queue /
Data Hygiene findings themselves are still scoped to active issues only
(closed items need no further action).

Findings are upserted into raid_hygiene_finding (shared/migrations/0014_raid_hygiene.sql),
keyed on (client, account, issue_key, check_type). first_detected_date is
preserved across runs; findings that no longer reproduce are pruned by
membership against the current run's result set (same rationale as
Smartsheet/scripts/ss_hygiene.py's prune_resolved()).

Run-level data freshness signal
----------------------------------------------------------------------------
compute_data_freshness() reads MAX(ingest_batch.run_ts_utc) for the
client/account — the freshest ingest-metadata signal available in the
current schema — and compares it to --as-of in business days against
``data_freshness.max_source_age_business_days`` (default 1, i.e. "no more
than one business day old"). If ingest_batch is missing, empty, or its
timestamp is unparseable, the run does NOT silently omit the signal: it
returns an explicit ``status: "unavailable"`` with a human-readable
``limitation`` string in run()'s result dict (and prints it), so a
consuming report can surface a "Data Freshness Exception" / limitation
notice rather than assume freshness.

Outputs
-------
  raid_hygiene_findings_{client}_{account}.csv
      One row per open finding (Action Queue + Data Hygiene).
  raid_hygiene_queue_summary_{client}_{account}.csv
      One row per queue: count, severity mix, oldest staleness, assignees affected.

Usage
-----
    python raid_hygiene.py --root <Reporting/JIRA>
    python raid_hygiene.py --root <Reporting/JIRA> --as-of 2026-08-31 --dry-run
"""

import argparse
import csv
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Path setup — mirror ss_hygiene.py's pattern exactly
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "shared", "scripts"))
sys.path.insert(0, _HERE)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from business_calendar import BusinessCalendar, parse_iso_date  # noqa: E402
from jira_shared import normalize_key, normalize_name  # noqa: E402
from shared_lib import (  # noqa: E402
    get_reporting_root,
    load_json_config,
    open_db_with_migrations,
    safe_token,
    utc_now,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SEV_CRITICAL = "CRITICAL"
SEV_HIGH     = "HIGH"
SEV_MEDIUM   = "MEDIUM"
SEV_ROUTINE  = "ROUTINE"
_SEV_ORDER = {SEV_CRITICAL: 0, SEV_HIGH: 1, SEV_MEDIUM: 2, SEV_ROUTINE: 3}

# Action Priority reuses the same four-level scale/names as the old
# "severity" concept above — kept as one vocabulary so a Data Hygiene
# finding's severity and an Action Queue finding's action_priority are
# directly comparable/sortable.
ACTION_PRIORITY_CRITICAL = SEV_CRITICAL
ACTION_PRIORITY_HIGH     = SEV_HIGH
ACTION_PRIORITY_MEDIUM   = SEV_MEDIUM
ACTION_PRIORITY_ROUTINE  = SEV_ROUTINE

THEME_ACTION_QUEUE = "Action Queue"
THEME_DATA_HYGIENE = "Data Hygiene"

QUEUE_OWNER_ACTION      = "owner_action"
QUEUE_DECISION_REQUIRED = "decision_required"
QUEUE_PMO_REMEDIATION   = "pmo_remediation"

# Cohort — status-based action lane, a distinct axis from queue (see module
# docstring). aged_new_intake is derived (new_intake + age over threshold),
# never configured directly under status_cohorts.
COHORT_NEW_INTAKE           = "new_intake"
COHORT_AGED_NEW_INTAKE      = "aged_new_intake"
COHORT_DECISION_REVIEW      = "decision_review"
COHORT_EXECUTION_DEPENDENCY = "execution_dependency"
COHORT_MONITOR_MITIGATE     = "monitor_mitigate"
COHORT_UNMAPPED             = "unmapped"
_COHORT_ORDER = (
    COHORT_NEW_INTAKE, COHORT_DECISION_REVIEW,
    COHORT_EXECUTION_DEPENDENCY, COHORT_MONITOR_MITIGATE,
)

_DEFAULT_ACTION_PRIORITY_CFG = {
    "critical": {"age_over_business_days": 365, "decision_review_age_over_business_days": 180},
    "high":     {"age_over_business_days": 90,  "staleness_over_business_days": 30},
    "medium":   {"staleness_over_business_days": 14,
                 "missing_fields": ["assignee", "due_date", "description", "product_line"]},
}
_DEFAULT_RESPONSE_SLA_BUSINESS_DAYS = {
    SEV_CRITICAL: 2, SEV_HIGH: 5, SEV_MEDIUM: 10, SEV_ROUTINE: 15,
}
_DEFAULT_AGED_NEW_INTAKE_AGE_DAYS = 90
_DEFAULT_DATA_FRESHNESS_MAX_BUSINESS_DAYS = 1
_DEFAULT_PMO_REMEDIABLE_FIELDS = ("assignee", "due_date", "description", "product_line")

ROUTE_RAID = "raid"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def default_config_path(root: str) -> str:
    return os.path.join(root, "config", "profiles", "raid_hygiene_config_sw_bios.json")


def load_config(config_path: str) -> dict:
    if not os.path.exists(config_path):
        raise RuntimeError(f"RAID hygiene config not found: {config_path}")
    return load_json_config(config_path)


def _blank(value) -> bool:
    return value is None or str(value).strip() == ""


def _normalize_set(values) -> frozenset:
    return frozenset(normalize_name(v) for v in (values or []))


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

_ISSUE_COLS = [
    "issue_key", "issue_type", "status", "summary", "priority", "assignee", "reporter",
    "updated_at", "due_date", "resolved_at", "route_bucket", "extras_json",
]


def load_issues(conn, client, account) -> list:
    sql = f"""
        SELECT {', '.join(_ISSUE_COLS)}
        FROM issue_current
        WHERE client = ? AND account = ? AND route_bucket = ?
    """
    rows = conn.execute(sql, (client, account, ROUTE_RAID)).fetchall()
    return [dict(zip(_ISSUE_COLS, r)) for r in rows]


def load_issue_changes(conn, client, account) -> dict:
    """Return {issue_key: [(changed_at_utc, change_type, frozenset(changed_fields)), ...]}."""
    sql = """
        SELECT issue_key, changed_at_utc, change_type, changed_fields_json
        FROM issue_change
        WHERE client = ? AND account = ?
        ORDER BY issue_key, changed_at_utc
    """
    out: dict = {}
    for issue_key, changed_at_utc, change_type, changed_fields_json in conn.execute(sql, (client, account)):
        try:
            fields = frozenset(json.loads(changed_fields_json or "[]"))
        except (ValueError, TypeError):
            fields = frozenset()
        out.setdefault(issue_key, []).append((changed_at_utc, change_type, fields))
    return out


def load_canonical_fields(conn, client, account):
    """Load the canonical ``created_at``/``description`` fields per issue.

    issue_current has NO created_at/description columns (see jira_pipeline.py's
    issue_current DDL) — those canonical fields only ever get persisted into
    issue_history.payload_json (the full canonical payload snapshotted on
    every ingested version). This reads the *current* (is_current = 1) version
    of that payload per issue_key, which is where "canonical created_at and
    description" actually live.

    A well-formed ingest maintains exactly one is_current = 1 row per
    issue_key. If more than one exists (a known data-integrity failure mode —
    see jira_pipeline.py's SQL_ISSUE_HISTORY_DUPLICATE_CURRENT_CHECK), that is
    a *duplicate physical row*, distinct from a business-key duplicate: it is
    reported back via ``duplicate_physical_keys`` so callers can flag it and
    exclude the issue from clean-compliance, and resolved deterministically
    (the highest version_id — i.e. the most recently written row — wins,
    never whatever order SQLite happens to return rows in) rather than
    silently/nondeterministically overwritten.

    Returns (canonical_by_issue: dict, duplicate_physical_keys: frozenset).
    """
    sql = """
        SELECT issue_key, version_id, payload_json
        FROM issue_history
        WHERE client = ? AND account = ? AND is_current = 1
        ORDER BY issue_key ASC, version_id ASC
    """
    by_key: dict = {}
    counts: dict = {}
    for issue_key, _version_id, payload_json in conn.execute(sql, (client, account)):
        counts[issue_key] = counts.get(issue_key, 0) + 1
        try:
            payload = json.loads(payload_json or "{}")
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        # Rows are ordered ASC by version_id, so simply overwriting on each
        # iteration deterministically keeps the highest version_id (the most
        # recently written duplicate) rather than an arbitrary one.
        by_key[issue_key] = {
            "created_at":  payload.get("created_at"),
            "description": payload.get("description"),
        }
    duplicate_physical_keys = frozenset(k for k, c in counts.items() if c > 1)
    return by_key, duplicate_physical_keys


def compute_data_freshness(conn, client, account, calendar: BusinessCalendar, as_of, max_business_days: int) -> dict:
    """Run-level source-freshness signal from ingest_batch metadata.

    Returns a dict always containing ``status`` (one of "current",
    "data_freshness_exception", or "unavailable"), ``last_ingest_at_utc``,
    ``age_business_days``, ``max_allowed_business_days``, and ``limitation``
    (a human-readable string, non-None only when status == "unavailable").
    Never raises: an unavailable/missing/unparseable signal is surfaced
    explicitly here rather than silently omitted.
    """
    base = {
        "last_ingest_at_utc": None,
        "age_business_days": None,
        "max_allowed_business_days": max_business_days,
    }
    try:
        row = conn.execute(
            "SELECT MAX(run_ts_utc) FROM ingest_batch WHERE client = ? AND account = ?",
            (client, account),
        ).fetchone()
    except sqlite3.OperationalError:
        return {
            **base, "status": "unavailable",
            "limitation": "ingest_batch table is not present in this database — run-level source "
                          "freshness cannot be computed from ingest metadata.",
        }

    last_ingest_raw = row[0] if row else None
    if _blank(last_ingest_raw):
        return {
            **base, "status": "unavailable",
            "limitation": f"No ingest_batch rows found for client={client!r} account={account!r} — "
                          "run-level source freshness cannot be computed.",
        }

    last_ingest_date = parse_iso_date(last_ingest_raw)
    if last_ingest_date is None:
        return {
            **base, "last_ingest_at_utc": last_ingest_raw, "status": "unavailable",
            "limitation": f"ingest_batch.run_ts_utc value {last_ingest_raw!r} could not be parsed as a date.",
        }

    age_bd = calendar.business_days_between(last_ingest_date, as_of)
    status = "current" if age_bd <= max_business_days else "data_freshness_exception"
    return {
        **base,
        "last_ingest_at_utc": last_ingest_raw,
        "age_business_days": age_bd,
        "status": status,
        "limitation": None,
    }


# ---------------------------------------------------------------------------
# Extras / custom-field alias lookup
# ---------------------------------------------------------------------------

def parse_extras(extras_json: str) -> dict:
    try:
        data = json.loads(extras_json or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def get_aliased_field(extras: dict, alias: str, aliases_cfg: dict) -> str:
    """Resolve a logical alias (e.g. 'mitigation_plan') to its raw Jira column
    header via custom_field_aliases, then look it up in the extras dict.
    Falls back to a normalized-key match so header casing/whitespace drift
    between engagements doesn't silently break the lookup."""
    header = (aliases_cfg or {}).get(alias, alias)
    if header in extras:
        return str(extras[header] or "").strip()
    target_norm = normalize_key(header)
    for key, value in extras.items():
        if normalize_key(key) == target_norm:
            return str(value or "").strip()
    return ""


# ---------------------------------------------------------------------------
# Meaningful-update computation
# ---------------------------------------------------------------------------

def compute_meaningful_update(changes: list, meaningful_fields_normalized: frozenset):
    """Return (insufficient_history: bool, last_meaningful_at: str|None).

    `changes` is the per-issue list from load_issue_changes(): tuples of
    (changed_at_utc, change_type, frozenset(changed_fields)).
    `meaningful_fields_normalized` must already be normalized (see
    _normalize_set / normalize_name) — each change row's own changed_fields
    are normalized here before intersecting, so config field names and
    ingested field labels are compared on the same footing regardless of
    casing/spacing/underscore differences.
    """
    update_changes = [c for c in changes if c[1] == "UPDATE"]
    if not update_changes:
        return True, None
    meaningful = [
        c for c in update_changes
        if frozenset(normalize_name(f) for f in c[2]) & meaningful_fields_normalized
    ]
    if not meaningful:
        return False, None
    last_at = max(c[0] for c in meaningful if c[0])
    return False, last_at or None


# ---------------------------------------------------------------------------
# Cohort classification (status-based action lane — distinct from queue)
# ---------------------------------------------------------------------------

def classify_cohort(status: str, config: dict) -> str:
    """Map a status to its explicit cohort via client config ``status_cohorts``.

    An unmapped status returns COHORT_UNMAPPED — itself a signal that the
    client config needs updating, not silently folded into an existing
    cohort. aged_new_intake is NOT produced here (it is derived from
    new_intake + age — see process_issues())."""
    cohorts_cfg = (config or {}).get("status_cohorts", {}) or {}
    status_norm = normalize_name(status)
    for cohort_name in _COHORT_ORDER:
        if status_norm in _normalize_set(cohorts_cfg.get(cohort_name, [])):
            return cohort_name
    return COHORT_UNMAPPED


# ---------------------------------------------------------------------------
# Action Priority (independent of Jira Priority)
# ---------------------------------------------------------------------------

def compute_action_priority(age_business_days, staleness_business_days, overdue: bool,
                             cohort: str, missing_action_fields, config: dict) -> str:
    """Action Priority, computed independently of Jira Priority.

    Trigger criteria (evaluated in this order — first match wins):
      Critical  age > critical.age_over_business_days (default 365); OR the
                decision_review cohort older than
                critical.decision_review_age_over_business_days (default
                180); OR a decision_review-cohort item that is overdue.
      High      overdue; OR age > high.age_over_business_days (default 90);
                OR staleness > high.staleness_over_business_days (default 30).
      Medium    staleness > medium.staleness_over_business_days (default 14);
                OR any of medium.missing_fields (assignee/due_date/
                description/product_line by default) is blank.
      Routine   otherwise.
    """
    ap_cfg = config or {}
    crit = ap_cfg.get("critical") or _DEFAULT_ACTION_PRIORITY_CFG["critical"]
    high = ap_cfg.get("high") or _DEFAULT_ACTION_PRIORITY_CFG["high"]
    med  = ap_cfg.get("medium") or _DEFAULT_ACTION_PRIORITY_CFG["medium"]

    is_decision_review = cohort == COHORT_DECISION_REVIEW

    if age_business_days is not None and age_business_days > int(
        crit.get("age_over_business_days", _DEFAULT_ACTION_PRIORITY_CFG["critical"]["age_over_business_days"])
    ):
        return ACTION_PRIORITY_CRITICAL
    if is_decision_review and age_business_days is not None and age_business_days > int(
        crit.get("decision_review_age_over_business_days",
                  _DEFAULT_ACTION_PRIORITY_CFG["critical"]["decision_review_age_over_business_days"])
    ):
        return ACTION_PRIORITY_CRITICAL
    if is_decision_review and overdue:
        return ACTION_PRIORITY_CRITICAL

    if overdue:
        return ACTION_PRIORITY_HIGH
    if age_business_days is not None and age_business_days > int(
        high.get("age_over_business_days", _DEFAULT_ACTION_PRIORITY_CFG["high"]["age_over_business_days"])
    ):
        return ACTION_PRIORITY_HIGH
    if staleness_business_days is not None and staleness_business_days > int(
        high.get("staleness_over_business_days", _DEFAULT_ACTION_PRIORITY_CFG["high"]["staleness_over_business_days"])
    ):
        return ACTION_PRIORITY_HIGH

    if staleness_business_days is not None and staleness_business_days > int(
        med.get("staleness_over_business_days", _DEFAULT_ACTION_PRIORITY_CFG["medium"]["staleness_over_business_days"])
    ):
        return ACTION_PRIORITY_MEDIUM
    if missing_action_fields:
        return ACTION_PRIORITY_MEDIUM

    return ACTION_PRIORITY_ROUTINE


def get_response_sla_days(action_priority: str, config: dict) -> int:
    """Owner response SLA (business days) from the computed Action Priority.

    Deliberately NEVER derived from Jira priority — see module docstring."""
    sla_cfg = (config or {}).get("response_sla_business_days", {}) or _DEFAULT_RESPONSE_SLA_BUSINESS_DAYS
    return int(sla_cfg.get(action_priority, _DEFAULT_RESPONSE_SLA_BUSINESS_DAYS.get(action_priority, 15)))


# ---------------------------------------------------------------------------
# Queue classification (operating queue — distinct from cohort)
# ---------------------------------------------------------------------------

def classify_queue(cohort: str, missing_action_fields, action_priority: str,
                    sla_breach: bool, config: dict) -> str:
    """Config-driven operating-queue assignment (queue_rules).

    - decision_review cohort always routes to the configured
      decision_review_queue (default decision_required) — a sponsor/decision
      authority outcome is needed, regardless of field gaps.
    - A record whose ONLY outstanding gap is a centrally-remediable
      data-quality field (queue_rules.pmo_remediable_fields — default
      assignee/due_date/description/product_line) routes to
      pmo_remediation_queue. This is gated on action_priority == Medium: if
      age, staleness, or overdue already pushed the item to High/Critical,
      the record needs more than a central data fix, so it stays
      owner_action even if fields also happen to be missing.
    - Everything else routes to owner_action_queue.
    - Escalation (config-driven): an owner_action item that has breached its
      Action-Priority SLA escalates to pmo_remediation_queue when
      queue_rules.escalate_to_pmo_on_sla_breach is true (default true).
    """
    rules = (config or {}).get("queue_rules", {}) or {}
    decision_queue = rules.get("decision_review_queue", QUEUE_DECISION_REQUIRED)
    owner_queue    = rules.get("owner_action_queue", QUEUE_OWNER_ACTION)
    pmo_queue      = rules.get("pmo_remediation_queue", QUEUE_PMO_REMEDIATION)
    pmo_fields     = _normalize_set(rules.get("pmo_remediable_fields") or _DEFAULT_PMO_REMEDIABLE_FIELDS)
    escalate_on_breach = bool(rules.get("escalate_to_pmo_on_sla_breach", True))

    if cohort == COHORT_DECISION_REVIEW:
        return decision_queue

    missing_norm = _normalize_set(missing_action_fields)
    if action_priority == ACTION_PRIORITY_MEDIUM and missing_norm and missing_norm <= pmo_fields:
        return pmo_queue

    queue = owner_queue
    if queue == owner_queue and sla_breach and escalate_on_breach:
        queue = pmo_queue
    return queue


def is_closed_status(status: str, config: dict) -> bool:
    """Only the configured closed_statuses (Approved/Done for this
    engagement) are treated as closed. resolved_at and other resolution
    fields are never consulted here — an item with resolved_at populated but
    a non-closed status is still active for RAID hygiene purposes."""
    closed_norm = _normalize_set((config or {}).get("closed_statuses", []))
    return normalize_name(status) in closed_norm


# ---------------------------------------------------------------------------
# Duplicate detection (business-key duplicates — distinct from duplicate
# physical rows, which are detected in load_canonical_fields())
# ---------------------------------------------------------------------------

def find_duplicates(issues: list, scope_fields: list) -> dict:
    """Return {issue_key: [sibling_issue_keys]} for active issues sharing the
    same normalized values across scope_fields. Issues with a blank summary
    are excluded from grouping (nothing meaningful to compare)."""
    groups: dict = {}
    for issue in issues:
        if _blank(issue.get("summary")):
            continue
        key = tuple(normalize_name(str(issue.get(f, "") or "")) for f in scope_fields)
        groups.setdefault(key, []).append(issue["issue_key"])

    result = {}
    for key, keys in groups.items():
        if len(keys) < 2:
            continue
        for k in keys:
            result[k] = [other for other in keys if other != k]
    return result


# ---------------------------------------------------------------------------
# Per-issue processing
# ---------------------------------------------------------------------------

def _make_finding(issue: dict, check_type: str, theme: str, severity: str, queue: str,
                   description: str, *, cohort: str = "", action_priority: str = "",
                   created_at=None, due_date=None,
                   age_business_days=None, staleness_business_days=None,
                   last_meaningful_update_date=None,
                   overdue: bool = False, overdue_business_days=None,
                   sla_breach: bool = False,
                   response_sla_business_days=None, response_due_date=None,
                   clean_compliance_eligible: bool = True,
                   product_line: str = "") -> dict:
    return {
        "issue_key":                   issue["issue_key"],
        "check_type":                  check_type,
        "theme":                       theme,
        "severity":                    severity,
        "queue":                       queue,
        "cohort":                      cohort,
        "action_priority":             action_priority,
        "issue_type":                  issue.get("issue_type") or "",
        "route_bucket":                issue.get("route_bucket") or "",
        "status":                      issue.get("status") or "",
        "priority":                    issue.get("priority") or "",
        "assignee":                    issue.get("assignee") or "",
        "reporter":                    issue.get("reporter") or "",
        "summary":                     issue.get("summary") or "",
        "created_at":                  created_at,
        "due_date":                    due_date,
        "age_business_days":           age_business_days,
        "staleness_business_days":     staleness_business_days,
        "last_meaningful_update_date": last_meaningful_update_date,
        "overdue_flag":                int(bool(overdue)),
        "overdue_business_days":       overdue_business_days,
        "sla_breach":                  int(bool(sla_breach)),
        "response_sla_business_days":  response_sla_business_days,
        "response_due_date":           response_due_date,
        "clean_compliance_eligible":   int(bool(clean_compliance_eligible)),
        "description":                 description,
        "product_line":                product_line,
    }


def process_issues(issues: list, changes_by_issue: dict, canonical_by_issue: dict,
                    duplicate_physical_keys, config: dict, calendar: BusinessCalendar, as_of):
    """Compute findings + snapshot rows for every in-scope RAID issue.

    Snapshots are written for ALL issues (active and closed — see module
    docstring on trend derivation). Action Queue / Data Hygiene findings are
    scoped to active (non-closed) issues only.

    Returns (findings: list[dict], snapshots: list[dict]).
    """
    meaningful_fields = _normalize_set(config.get("meaningful_update_fields") or [])
    aliases_cfg = config.get("custom_field_aliases", {}) or {}
    required_cfg = config.get("required_fields", {}) or {}
    scope_fields = config.get("duplicate_scope_fields") or ["route_bucket", "issue_type", "summary"]
    ap_cfg = config.get("action_priority", {}) or {}
    response_sla_cfg = ap_cfg.get("response_sla_business_days", {}) or _DEFAULT_RESPONSE_SLA_BUSINESS_DAYS
    medium_missing_fields = (ap_cfg.get("medium") or {}).get("missing_fields") \
        or list(_DEFAULT_ACTION_PRIORITY_CFG["medium"]["missing_fields"])
    aged_new_intake_days = int(config.get("aged_new_intake_age_business_days", _DEFAULT_AGED_NEW_INTAKE_AGE_DAYS))
    duplicate_physical_keys = frozenset(duplicate_physical_keys or ())

    active_issues = [i for i in issues if not is_closed_status(i.get("status"), config)]
    duplicates = find_duplicates(active_issues, scope_fields)

    findings = []
    snapshots = []

    for issue in issues:
        issue_key = issue["issue_key"]
        closed = is_closed_status(issue.get("status"), config)
        extras = parse_extras(issue.get("extras_json"))
        canon = canonical_by_issue.get(issue_key) or {}
        created_at_raw = canon.get("created_at")
        description = str(canon.get("description") or "").strip()

        unparseable_fields = []

        # -- Created-at / age (requirement: age ONLY from created_at, no fallback) --
        created_at_date = None if _blank(created_at_raw) else parse_iso_date(created_at_raw)
        missing_or_unparseable_created_at = _blank(created_at_raw) or created_at_date is None
        if missing_or_unparseable_created_at:
            unparseable_fields.append("created_at")
        age_business_days = (
            calendar.business_days_between(created_at_date, as_of) if created_at_date is not None else None
        )

        # -- Due date / overdue ------------------------------------------------
        due_date_raw = issue.get("due_date")
        due_date_date = None if _blank(due_date_raw) else parse_iso_date(due_date_raw)
        if not _blank(due_date_raw) and due_date_date is None:
            unparseable_fields.append("due_date")

        overdue_business_days = None
        overdue = False
        if due_date_date is not None:
            overdue_business_days = calendar.business_days_between(due_date_date, as_of)
            overdue = (not closed) and overdue_business_days > 0

        # -- Meaningful update / staleness -------------------------------------
        changes = changes_by_issue.get(issue_key, [])
        insufficient_history, last_meaningful_at = compute_meaningful_update(changes, meaningful_fields)

        staleness_business_days = None
        last_meaningful_date = None
        if not insufficient_history:
            last_meaningful_date = parse_iso_date(last_meaningful_at) if last_meaningful_at else created_at_date
            if last_meaningful_date is not None:
                staleness_business_days = calendar.business_days_between(last_meaningful_date, as_of)

        negative_age = (age_business_days is not None and age_business_days < 0) or (
            staleness_business_days is not None and staleness_business_days < 0
        )

        # -- Cohort (status-based action lane) ---------------------------------
        base_cohort = classify_cohort(issue.get("status"), config)
        is_aged_new = (
            base_cohort == COHORT_NEW_INTAKE
            and age_business_days is not None
            and age_business_days > aged_new_intake_days
        )
        cohort = COHORT_AGED_NEW_INTAKE if is_aged_new else base_cohort

        # -- Missing action-priority fields (assignee/due_date/description/product_line) --
        missing_action_fields = []
        for field_name in medium_missing_fields:
            field_norm = normalize_name(field_name)
            if field_norm == "description":
                value = description
            elif field_name in issue:
                value = issue.get(field_name)
            else:
                value = get_aliased_field(extras, field_name, aliases_cfg)
            if _blank(value):
                missing_action_fields.append(field_name)

        # -- Action Priority + owner response SLA (independent of Jira priority) --
        action_priority = compute_action_priority(
            age_business_days, staleness_business_days, overdue, cohort, missing_action_fields, ap_cfg,
        )
        response_sla_days = get_response_sla_days(action_priority, {"response_sla_business_days": response_sla_cfg})
        response_due_date = calendar.add_business_days(as_of, response_sla_days)
        # SLA breach compares elapsed business days against the *response*
        # SLA window itself — not simply "is this overdue" (a due_date/owner
        # concept). An item can be overdue by 1 business day (driving High
        # action priority) without yet having blown through its 5-business-day
        # response SLA; only once either the overdue duration or the
        # staleness duration exceeds the SLA window has the owner actually
        # missed their response window, warranting PMO escalation.
        sla_breach = (
            (overdue_business_days is not None and overdue_business_days > response_sla_days)
            or (staleness_business_days is not None and staleness_business_days > response_sla_days)
        )

        # -- Queue (operating queue, config-driven, distinct from cohort) -------
        queue = classify_queue(cohort, missing_action_fields, action_priority, sla_breach, config)

        # -- Duplicates / clean-compliance eligibility --------------------------
        is_duplicate = issue_key in duplicates
        is_duplicate_physical_row = issue_key in duplicate_physical_keys
        clean_compliance_eligible = not (
            missing_or_unparseable_created_at or negative_age or is_duplicate or is_duplicate_physical_row
        )

        snapshots.append({
            "issue_key":                   issue_key,
            "issue_type":                  issue.get("issue_type") or "",
            "status":                      issue.get("status") or "",
            "priority":                    issue.get("priority") or "",
            "assignee":                    issue.get("assignee") or "",
            "is_closed":                   int(bool(closed)),
            "cohort":                      cohort,
            "queue":                       queue if not closed else "",
            "action_priority":             action_priority if not closed else "",
            "severity":                    action_priority if not closed else "",
            "created_at":                  created_at_raw,
            "due_date":                    due_date_raw,
            "age_business_days":           age_business_days,
            "staleness_business_days":     staleness_business_days,
            "last_meaningful_update_date": last_meaningful_date.isoformat() if last_meaningful_date else None,
            "overdue_flag":                int(bool(overdue)),
            "overdue_business_days":       overdue_business_days,
            "sla_breach":                  int(bool(sla_breach)) if not closed else 0,
            "response_sla_business_days":  response_sla_days if not closed else None,
            "response_due_date":           response_due_date.isoformat() if (response_due_date and not closed) else None,
            "insufficient_history":        int(bool(insufficient_history)),
            "is_duplicate":                int(bool(is_duplicate)),
            "is_duplicate_physical_row":   int(bool(is_duplicate_physical_row)),
            "clean_compliance_eligible":   int(bool(clean_compliance_eligible)),
        })

        if closed:
            continue  # Findings (Action Queue + Data Hygiene) are active-issue-only.

        common_kwargs = dict(
            cohort=cohort, action_priority=action_priority,
            created_at=created_at_raw, due_date=due_date_raw,
            age_business_days=age_business_days, staleness_business_days=staleness_business_days,
            last_meaningful_update_date=last_meaningful_date.isoformat() if last_meaningful_date else None,
            overdue=overdue, overdue_business_days=overdue_business_days,
            sla_breach=sla_breach,
            response_sla_business_days=response_sla_days,
            response_due_date=response_due_date.isoformat() if response_due_date else None,
            clean_compliance_eligible=clean_compliance_eligible,
            product_line=get_aliased_field(extras, "product_line", aliases_cfg),
        )

        # -- Action Queue finding (mutually exclusive) --------------------------
        findings.append(_make_finding(
            issue, f"{queue}_item", THEME_ACTION_QUEUE, action_priority, queue,
            f"Cohort [{cohort}] / Action Priority [{action_priority}] routes this item to the "
            f"{queue} queue (age: {age_business_days if age_business_days is not None else 'unknown'} bd, "
            f"staleness: {staleness_business_days if staleness_business_days is not None else 'unknown'} bd, "
            f"overdue: {overdue}). Owner response SLA: {response_sla_days} business day(s) "
            f"(due {response_due_date.isoformat()}). "
            f"Jira priority [{issue.get('priority') or 'unset'}] is context only and does not drive this SLA.",
            **common_kwargs,
        ))

        # -- Data Hygiene: unparseable/missing created_at -----------------------
        if missing_or_unparseable_created_at:
            findings.append(_make_finding(
                issue, "unparseable_date_created_at", THEME_DATA_HYGIENE, SEV_HIGH, queue,
                "Canonical created_at is missing or unparseable — age cannot be computed (no first-seen/"
                "updated_at fallback is used) and this issue is excluded from clean-compliance counts.",
                **common_kwargs,
            ))

        # -- Data Hygiene: insufficient_history --------------------------
        if insufficient_history:
            findings.append(_make_finding(
                issue, "insufficient_history", THEME_DATA_HYGIENE, SEV_ROUTINE, queue,
                "No update-type change history recorded for this issue — staleness "
                "cannot be judged from real change history, so updated_at is not being "
                "treated as a proxy for a meaningful update.",
                **common_kwargs,
            ))

        # -- Data Hygiene: negative_age -----------------------------------------
        if negative_age:
            parts = []
            if age_business_days is not None and age_business_days < 0:
                parts.append(f"age={age_business_days}")
            if staleness_business_days is not None and staleness_business_days < 0:
                parts.append(f"staleness={staleness_business_days}")
            findings.append(_make_finding(
                issue, "negative_age", THEME_DATA_HYGIENE, SEV_HIGH, queue,
                f"Computed business-day metric(s) are negative ({', '.join(parts)}) — a "
                f"reference timestamp is somehow after the as-of date ({as_of.isoformat()}).",
                **common_kwargs,
            ))

        # -- Data Hygiene: unparseable_date_due_date -------------------------
        if "due_date" in unparseable_fields:
            findings.append(_make_finding(
                issue, "unparseable_date_due_date", THEME_DATA_HYGIENE, SEV_MEDIUM, queue,
                "Could not parse a usable date for 'due_date'.",
                **common_kwargs,
            ))

        # -- Data Hygiene: missing_required_fields --------------------------
        missing_core = [f for f in required_cfg.get("all", []) if _blank(issue.get(f))]
        missing_queue_aliases = [
            alias for alias in required_cfg.get("by_queue", {}).get(queue, [])
            if _blank(get_aliased_field(extras, alias, aliases_cfg))
        ]
        if missing_core or missing_queue_aliases:
            missing_labels = missing_core + missing_queue_aliases
            sev = SEV_HIGH if missing_core else SEV_MEDIUM
            findings.append(_make_finding(
                issue, "missing_required_fields", THEME_DATA_HYGIENE, sev, queue,
                f"Missing required field(s): {', '.join(missing_labels)}.",
                **common_kwargs,
            ))

        # -- Data Hygiene: duplicate_issue (business-key duplicate) -------------
        if is_duplicate:
            siblings = ", ".join(duplicates[issue_key])
            findings.append(_make_finding(
                issue, "duplicate_issue", THEME_DATA_HYGIENE, SEV_HIGH, queue,
                f"Same {', '.join(scope_fields)} as issue(s): {siblings}.",
                **common_kwargs,
            ))

        # -- Data Hygiene: duplicate_physical_row (data-integrity, not business dup) --
        if is_duplicate_physical_row:
            findings.append(_make_finding(
                issue, "duplicate_physical_row", THEME_DATA_HYGIENE, SEV_HIGH, queue,
                "More than one current (is_current=1) issue_history row exists for this issue_key — "
                "a data-integrity issue, not a business duplicate. Resolved deterministically using "
                "the highest version_id; excluded from clean-compliance counts.",
                **common_kwargs,
            ))

    findings.sort(key=lambda f: (_SEV_ORDER.get(f["severity"], 9), f["theme"], f["issue_key"], f["check_type"]))
    return findings, snapshots


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

_FINDING_INSERT_COLS = [
    "client", "account", "issue_key", "check_type", "theme", "severity", "queue",
    "cohort", "action_priority", "issue_type", "route_bucket", "status", "priority",
    "assignee", "reporter", "summary", "created_at", "due_date", "age_business_days",
    "staleness_business_days", "last_meaningful_update_date", "overdue_flag",
    "overdue_business_days", "sla_breach", "response_sla_business_days",
    "response_due_date", "clean_compliance_eligible", "description",
    "product_line", "first_detected_date", "last_seen_date",
]

_FINDING_UPDATE_COLS = [c for c in _FINDING_INSERT_COLS if c not in (
    "client", "account", "issue_key", "check_type", "first_detected_date",
)]


def upsert_findings(conn, client, account, findings: list, run_date: str) -> None:
    placeholders = ", ".join("?" for _ in _FINDING_INSERT_COLS)
    update_clause = ", ".join(f"{c} = excluded.{c}" for c in _FINDING_UPDATE_COLS)
    sql = f"""
        INSERT INTO raid_hygiene_finding ({', '.join(_FINDING_INSERT_COLS)})
        VALUES ({placeholders})
        ON CONFLICT(client, account, issue_key, check_type) DO UPDATE SET
            {update_clause}
    """
    for f in findings:
        row = {
            "client": client, "account": account, "first_detected_date": run_date,
            "last_seen_date": run_date,
        }
        row.update(f)
        conn.execute(sql, tuple(row.get(c) for c in _FINDING_INSERT_COLS))
    conn.commit()


def prune_resolved(conn, client, account, current_keys: set) -> int:
    """Delete findings not in current_keys (membership-based, same rationale
    as Smartsheet/scripts/ss_hygiene.py's prune_resolved())."""
    existing = conn.execute(
        "SELECT issue_key, check_type FROM raid_hygiene_finding WHERE client = ? AND account = ?",
        (client, account),
    ).fetchall()
    to_delete = [(issue_key, check_type) for issue_key, check_type in existing
                 if (issue_key, check_type) not in current_keys]
    conn.executemany(
        """
        DELETE FROM raid_hygiene_finding
        WHERE client = ? AND account = ? AND issue_key = ? AND check_type = ?
        """,
        [(client, account, issue_key, check_type) for issue_key, check_type in to_delete],
    )
    conn.commit()
    return len(to_delete)


_FINDING_LOAD_COLS = _FINDING_INSERT_COLS  # same shape, read back verbatim


def load_open_findings(conn, client, account) -> list:
    rows = conn.execute(
        f"SELECT {', '.join(_FINDING_LOAD_COLS)} FROM raid_hygiene_finding WHERE client = ? AND account = ?",
        (client, account),
    ).fetchall()
    return [dict(zip(_FINDING_LOAD_COLS, r)) for r in rows]


_SNAPSHOT_INSERT_COLS = [
    "client", "account", "issue_key", "snapshot_date", "issue_type", "status", "priority",
    "assignee", "is_closed", "cohort", "queue", "action_priority", "severity",
    "created_at", "due_date", "age_business_days", "staleness_business_days",
    "last_meaningful_update_date", "overdue_flag", "overdue_business_days", "sla_breach",
    "response_sla_business_days", "response_due_date", "insufficient_history",
    "is_duplicate", "is_duplicate_physical_row", "clean_compliance_eligible",
]

_SNAPSHOT_UPDATE_COLS = [c for c in _SNAPSHOT_INSERT_COLS if c not in (
    "client", "account", "issue_key", "snapshot_date",
)]


def upsert_snapshots(conn, client, account, snapshots: list, snapshot_date: str) -> None:
    placeholders = ", ".join("?" for _ in _SNAPSHOT_INSERT_COLS)
    update_clause = ", ".join(f"{c} = excluded.{c}" for c in _SNAPSHOT_UPDATE_COLS)
    sql = f"""
        INSERT INTO raid_hygiene_item_snapshot ({', '.join(_SNAPSHOT_INSERT_COLS)})
        VALUES ({placeholders})
        ON CONFLICT(client, account, issue_key, snapshot_date) DO UPDATE SET
            {update_clause}
    """
    # Deterministic write order — see load_canonical_fields()'s docstring on
    # avoiding nondeterministic overwrites of duplicate snapshot rows.
    for s in sorted(snapshots, key=lambda row: row["issue_key"]):
        row = {"client": client, "account": account, "snapshot_date": snapshot_date}
        row.update(s)
        conn.execute(sql, tuple(row.get(c) for c in _SNAPSHOT_INSERT_COLS))
    conn.commit()


# ---------------------------------------------------------------------------
# CSV output
# ---------------------------------------------------------------------------

_FINDING_COLS = [
    "severity", "theme", "check_type", "queue", "cohort", "action_priority", "issue_key",
    "issue_type", "status", "priority", "assignee", "summary", "created_at", "due_date",
    "age_business_days", "staleness_business_days", "last_meaningful_update_date",
    "overdue_flag", "overdue_business_days", "sla_breach", "response_sla_business_days",
    "response_due_date", "clean_compliance_eligible",
    "description", "first_detected_date", "last_seen_date",
]

_QUEUE_SUMMARY_COLS = [
    "queue", "count", "critical_count", "high_count", "medium_count", "routine_count",
    "oldest_staleness_business_days", "assignees_affected",
]


def _write_csv(path, rows, fieldnames):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def build_queue_summary(findings: list) -> list:
    by_queue: dict = {}
    for f in findings:
        q = by_queue.setdefault(f["queue"] or "unassigned", {"rows": [], "assignees": set()})
        q["rows"].append(f)
        assignee = (f.get("assignee") or "").strip()
        if assignee:
            q["assignees"].add(assignee)

    summary = []
    for queue, data in by_queue.items():
        rows = data["rows"]
        staleness_values = [r["staleness_business_days"] for r in rows if r.get("staleness_business_days") is not None]
        summary.append({
            "queue":                          queue,
            "count":                          len(rows),
            "critical_count":                 sum(1 for r in rows if r["severity"] == SEV_CRITICAL),
            "high_count":                     sum(1 for r in rows if r["severity"] == SEV_HIGH),
            "medium_count":                   sum(1 for r in rows if r["severity"] == SEV_MEDIUM),
            "routine_count":                  sum(1 for r in rows if r["severity"] == SEV_ROUTINE),
            "oldest_staleness_business_days": max(staleness_values) if staleness_values else 0,
            "assignees_affected":             len(data["assignees"]),
        })
    summary.sort(key=lambda s: (-s["critical_count"], -s["high_count"]))
    return summary


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(args) -> dict:
    root = os.path.abspath(args.root)
    config_path = os.path.abspath(args.config) if getattr(args, "config", None) else default_config_path(root)
    config = load_config(config_path)
    client = args.client or config.get("client", "unknown_client")
    account = args.account or config.get("account", "unknown_account")
    c_tok = safe_token(client)
    a_tok = safe_token(account)

    if getattr(args, "as_of", None):
        as_of_date = parse_iso_date(args.as_of)
        if as_of_date is None:
            raise RuntimeError(f"--as-of value is not a parseable date: {args.as_of!r}")
    else:
        as_of_date = utc_now().date()
    as_of_str = as_of_date.isoformat()

    calendar = BusinessCalendar.from_config(config)

    reporting_root = get_reporting_root(root)
    db_path = os.path.join(reporting_root, "shared", "db", "reporting.db")

    print(f"[raid_hygiene] root={root}")
    print(f"[raid_hygiene] client={client!r}  account={account!r}  as_of={as_of_str}")

    conn = open_db_with_migrations(db_path, reporting_root)

    max_freshness_days = int(
        (config.get("data_freshness") or {}).get(
            "max_source_age_business_days", _DEFAULT_DATA_FRESHNESS_MAX_BUSINESS_DAYS
        )
    )
    data_freshness = compute_data_freshness(conn, client, account, calendar, as_of_date, max_freshness_days)
    if data_freshness["status"] == "unavailable":
        print(f"[raid_hygiene] DATA FRESHNESS LIMITATION: {data_freshness['limitation']}")
    elif data_freshness["status"] == "data_freshness_exception":
        print(f"[raid_hygiene] DATA FRESHNESS EXCEPTION: source is "
              f"{data_freshness['age_business_days']} business day(s) old "
              f"(max allowed: {data_freshness['max_allowed_business_days']}).")
    else:
        print(f"[raid_hygiene] Data freshness OK: source is {data_freshness['age_business_days']} "
              f"business day(s) old (max allowed: {data_freshness['max_allowed_business_days']}).")

    issues = load_issues(conn, client, account)
    changes_by_issue = load_issue_changes(conn, client, account)
    canonical_by_issue, duplicate_physical_keys = load_canonical_fields(conn, client, account)

    print(f"[raid_hygiene] {len(issues)} RAID issue(s) loaded")

    findings, snapshots = process_issues(
        issues, changes_by_issue, canonical_by_issue, duplicate_physical_keys, config, calendar, as_of_date,
    )

    critical = [f for f in findings if f["severity"] == SEV_CRITICAL]
    high     = [f for f in findings if f["severity"] == SEV_HIGH]
    medium   = [f for f in findings if f["severity"] == SEV_MEDIUM]
    routine  = [f for f in findings if f["severity"] == SEV_ROUTINE]
    print(f"[raid_hygiene] Findings: {len(critical)} CRITICAL, {len(high)} HIGH, "
          f"{len(medium)} MEDIUM, {len(routine)} ROUTINE")

    by_check: dict = {}
    for f in findings:
        by_check[f["check_type"]] = by_check.get(f["check_type"], 0) + 1
    for check_type, count in sorted(by_check.items()):
        print(f"  {count:>3}  {check_type}")

    if args.dry_run:
        print("[raid_hygiene] --dry-run: no DB writes, no CSVs written.")
        conn.close()
        return {
            "finding_count":  len(findings),
            "critical_count": len(critical),
            "high_count":     len(high),
            "medium_count":   len(medium),
            "routine_count":  len(routine),
            "by_check_type":  by_check,
            "data_freshness": data_freshness,
            "status":         "dry-run",
        }

    upsert_findings(conn, client, account, findings, as_of_str)
    current_keys = {(f["issue_key"], f["check_type"]) for f in findings}
    pruned = prune_resolved(conn, client, account, current_keys)
    if pruned:
        print(f"[raid_hygiene] Pruned {pruned} resolved finding(s) no longer reproducing.")

    upsert_snapshots(conn, client, account, snapshots, as_of_str)
    print(f"[raid_hygiene] Wrote {len(snapshots)} item snapshot(s) for {as_of_str} "
          f"(including closed issues).")

    open_findings = load_open_findings(conn, client, account)
    queue_summary = build_queue_summary(open_findings)

    consumer_dir = os.path.join(root, "outputs", "consumer")
    findings_base = config.get("outputs", {}).get("findings_csv_basename", "raid_hygiene_findings")
    queue_base = config.get("outputs", {}).get("queue_summary_csv_basename", "raid_hygiene_queue_summary")
    findings_path = os.path.join(consumer_dir, f"{findings_base}_{c_tok}_{a_tok}.csv")
    queue_path = os.path.join(consumer_dir, f"{queue_base}_{c_tok}_{a_tok}.csv")

    _write_csv(findings_path, open_findings, _FINDING_COLS)
    _write_csv(queue_path, queue_summary, _QUEUE_SUMMARY_COLS)
    print(f"[raid_hygiene] {len(open_findings)} open findings -> {os.path.basename(findings_path)}")
    print(f"[raid_hygiene] {len(queue_summary)} queue(s) -> {os.path.basename(queue_path)}")

    conn.close()

    return {
        "finding_count":   len(open_findings),
        "critical_count":  len(critical),
        "high_count":      len(high),
        "medium_count":    len(medium),
        "routine_count":   len(routine),
        "by_check_type":   by_check,
        "pruned":          pruned,
        "findings_path":   findings_path,
        "queue_path":      queue_path,
        "data_freshness":  data_freshness,
        "status":          "success",
    }


def build_arg_parser():
    p = argparse.ArgumentParser(
        description="Detect RAID hygiene issues: mutually exclusive action-queue assignment "
                    "(owner_action / decision_required / pmo_remediation), an explicit status-based "
                    "cohort (new_intake / aged_new_intake / decision_review / execution_dependency / "
                    "monitor_mitigate), an Action Priority computed independently of Jira Priority, "
                    "plus cross-cutting data hygiene (duplicates, unparseable dates, negative age, "
                    "insufficient change history, missing required fields).",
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
    p.add_argument(
        "--as-of", default=None,
        help="ISO date (YYYY-MM-DD) to run as-of. Defaults to today (UTC). Business-day math "
             "and daily item snapshots are computed relative to this date, so re-running for "
             "the same date is idempotent.",
    )
    p.add_argument(
        "--dry-run", action="store_true",
        help="Compute and print findings without writing to the DB or CSVs.",
    )
    return p


def main() -> int:
    args = build_arg_parser().parse_args()
    try:
        result = run(args)
        print(f"\n[raid_hygiene] Done.  Status: {result['status']}")
        return 2 if result.get("critical_count") else 0
    except Exception as exc:
        print(f"\n[raid_hygiene] FAILED: {exc}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
