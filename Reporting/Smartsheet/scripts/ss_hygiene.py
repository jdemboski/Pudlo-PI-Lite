"""ss_hygiene.py — IPP Hygiene Detection for PI Enablement Lite (OPS-1).

Surfaces objective data-quality issues on the Integrated Project Plan itself
— not delivery risk, structural hygiene: the things a PMO needs to clean up
to trust the sheet.  This is the detection half of the Operations / IPP
Hygiene Console; ss_hygiene_pov.py adds a cached AI point-of-view on top,
and platform_server.py layers the human approve/reject workflow.

Checks computed (each tagged with a theme so similar items can be packaged
for routing to owners)
----------------------------------------------------------------------------
  missing_owner        Ownership Gaps           active milestone/subtask, blank activity_owner
  missing_dates        Schedule Data Gaps       active row, blank start_date or end_date
  blank_status         Schedule Data Gaps       active-depth row with no status at all
  stale_update         Stale Updates            active row, last_updated_date null or > --stale-days old
  orphaned_row         Structural Issues        parent_id points at a row that no longer exists
  duplicate_activity   Structural Issues        same activity + team under the same parent, more than once
  overdue_unflagged    Overdue & Unflagged      end_date in the past, non-terminal status, no flags note
  pending_archive      Pending Archive Cleanup  archive = 'Pending' — flagged for removal, not yet resolved

Scoping rules (learned from false-positive reviews against live data)
----------------------------------------------------------------------------
- A row already flagged archive='Pending' is exempt from every check EXCEPT
  pending_archive itself. It's already queued for removal — nagging about
  its owner/dates/staleness adds noise, not signal. (check_orphaned_row is
  the one exception that still reads Pending rows: it needs them present to
  correctly resolve OTHER rows' parent references, it just doesn't flag them.)
- duplicate_activity requires the SAME team_responsible, not just the same
  parent + activity text. Milestones in this IPP sit directly under one
  shared Release row (a release can have 70+ direct milestone children
  across every workstream), so two different teams legitimately running a
  same-named milestone in parallel (e.g. "Go-Live Change Enablement" under
  two different C&T sub-teams) is normal, not a duplicate.
- Planning-quality checks (missing_owner, missing_dates, blank_status,
  stale_update) are scoped to releases that are already in flight or starting
  within --near-term-days (default 90) of today. A release is in scope when:
    (a) any active-depth row has start_date <= today (already underway), OR
    (b) the release's earliest planned start_date is within near-term-days, OR
    (c) the release has active work (non-Not-Started rows) but no date data
        at all — included so missing_dates itself can surface the gap.
  Releases outside this window haven't been staffed or planned yet; expecting
  complete data there adds noise, not signal. Determined from start_date data
  itself, not a hardcoded release-name list — a release enters scope
  automatically as its dates approach.
  duplicate_activity, orphaned_row, overdue_unflagged, and pending_archive
  stay in scope for ALL releases regardless — structural and timing issues
  are caught early regardless of how far out a release is.

Findings are upserted into ipp_hygiene_finding (shared/migrations/0006_ipp_hygiene.sql),
keyed on (client, account, row_id, check_type).  A finding's first_detected_date is
preserved across runs; last_seen_date advances each time it still reproduces.
Findings that no longer reproduce are pruned after the upsert pass — i.e. hygiene
that gets fixed in Smartsheet disappears from the console on the next run.

Outputs
-------
  ss_ipp_hygiene_findings_{client}_{account}.csv
      One row per open finding.
  ss_ipp_hygiene_theme_summary_{client}_{account}.csv
      One row per theme: count, oldest days open, distinct owners affected, severity mix.

Usage
-----
    python ss_hygiene.py --root <Reporting/Smartsheet>
    python ss_hygiene.py --root <Reporting/Smartsheet> --stale-days 21 --dry-run
"""

import argparse
import csv
import os
import sys
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# Path setup — mirror ss_implicit_risk.py / ss_owner_risk.py pattern exactly
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "shared", "scripts"))
sys.path.insert(0, _HERE)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

from shared_lib import get_reporting_root, open_db_with_migrations, utc_now  # noqa: E402
from ss_shared import (  # noqa: E402
    ARCHIVE_PENDING,
    DEPTH_CLUSTER,
    DEPTH_MILESTONE,
    DEPTH_SUBTASK,
    STATUS_NOT_STARTED,
    TERMINAL_STATUSES,
    get_db_path,
    load_ss_config,
    safe_token,
)

# ---------------------------------------------------------------------------
# Thresholds / constants
# ---------------------------------------------------------------------------
DEFAULT_STALE_DAYS = 14
_ACTIVE_DEPTHS = (DEPTH_MILESTONE, DEPTH_CLUSTER, DEPTH_SUBTASK)

SEV_HIGH   = "HIGH"
SEV_MEDIUM = "MEDIUM"
SEV_LOW    = "LOW"
_SEV_ORDER = {SEV_HIGH: 0, SEV_MEDIUM: 1, SEV_LOW: 2}

THEME_OWNERSHIP  = "Ownership Gaps"
THEME_SCHEDULE   = "Schedule Data Gaps"
THEME_STALE      = "Stale Updates"
THEME_STRUCTURAL = "Structural Issues"
THEME_OVERDUE    = "Overdue & Unflagged"
THEME_ARCHIVE    = "Pending Archive Cleanup"

_CHECK_META = {
    # check_type:          (theme,             severity)
    "missing_owner":       (THEME_OWNERSHIP,  SEV_MEDIUM),
    "missing_dates":       (THEME_SCHEDULE,   SEV_MEDIUM),
    "blank_status":        (THEME_SCHEDULE,   SEV_MEDIUM),
    "stale_update":        (THEME_STALE,      SEV_LOW),
    "orphaned_row":        (THEME_STRUCTURAL, SEV_HIGH),
    "duplicate_activity":  (THEME_STRUCTURAL, SEV_HIGH),
    "overdue_unflagged":   (THEME_OVERDUE,    SEV_HIGH),
    "pending_archive":     (THEME_ARCHIVE,    SEV_LOW),
}


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def _load_rows(conn, client, account):
    """All live (non-fully-archived) rows for this engagement."""
    sql = """
        SELECT row_id, parent_id, activity, release, team_responsible,
               activity_owner, depth_level, status, start_date, end_date,
               project_milestone, flags, archive, last_updated_date
        FROM ss_ipp_row_current
        WHERE client = ? AND account = ?
          AND (archive IS NULL OR archive != 'Y')
    """
    cols = [
        "row_id", "parent_id", "activity", "release", "team_responsible",
        "activity_owner", "depth_level", "status", "start_date", "end_date",
        "project_milestone", "flags", "archive", "last_updated_date",
    ]
    rows = conn.execute(sql, (client, account)).fetchall()
    return [dict(zip(cols, r)) for r in rows]


# ---------------------------------------------------------------------------
# Check detectors — each returns a list of finding dicts (pre-theme/severity)
# ---------------------------------------------------------------------------

def _blank(value) -> bool:
    return value is None or str(value).strip() == ""


def check_missing_owner(rows: list) -> list:
    findings = []
    for r in rows:
        if r["depth_level"] not in _ACTIVE_DEPTHS:
            continue
        if r["status"] in TERMINAL_STATUSES:
            continue
        if _blank(r["activity_owner"]):
            findings.append(_make(r, "missing_owner",
                'No activity owner assigned to this active item.'))
    return findings


def check_missing_dates(rows: list) -> list:
    findings = []
    for r in rows:
        if r["depth_level"] not in _ACTIVE_DEPTHS:
            continue
        if r["status"] in TERMINAL_STATUSES:
            continue
        missing = []
        if _blank(r["start_date"]):
            missing.append("start date")
        if _blank(r["end_date"]):
            missing.append("end date")
        if missing:
            findings.append(_make(r, "missing_dates",
                f'Missing {" and ".join(missing)} on an active item.'))
    return findings


def check_blank_status(rows: list) -> list:
    findings = []
    for r in rows:
        if r["depth_level"] not in _ACTIVE_DEPTHS:
            continue
        if _blank(r["status"]):
            findings.append(_make(r, "blank_status",
                'No status set on this item.'))
    return findings


def check_stale_update(rows: list, stale_days: int, now: datetime) -> list:
    findings = []
    cutoff = now - timedelta(days=stale_days)
    for r in rows:
        if r["depth_level"] not in _ACTIVE_DEPTHS:
            continue
        if r["status"] in TERMINAL_STATUSES:
            continue
        raw = r["last_updated_date"]
        if _blank(raw):
            findings.append(_make(r, "stale_update",
                'No last-updated timestamp recorded on this active item.'))
            continue
        try:
            ts = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if ts < cutoff:
            age_days = (now - ts).days
            findings.append(_make(r, "stale_update",
                f'Not updated in {age_days} days (threshold: {stale_days}).'))
    return findings


def check_orphaned_row(rows: list) -> list:
    """rows must be the FULL live set (including archive='Pending') so that a
    Pending-archive row still counts as an existing parent — otherwise we'd
    manufacture a false orphan out of a row that's merely queued for removal.
    Pending rows themselves are not flagged (see module docstring: a row
    already queued for archival doesn't need other hygiene checks re-run
    on it — its structural state stops mattering once it's on its way out)."""
    live_ids = {r["row_id"] for r in rows}
    findings = []
    for r in rows:
        if r["archive"] == ARCHIVE_PENDING:
            continue
        pid = r["parent_id"]
        if pid and pid not in live_ids:
            findings.append(_make(r, "orphaned_row",
                f'Parent row {pid} no longer exists — this row is structurally orphaned.'))
    return findings


def check_duplicate_activity(rows: list) -> list:
    """Flag activities repeated under the SAME parent row AND the SAME team.

    Root-level rows (parent_id blank) are excluded from grouping: many
    releases legitimately reuse the same top-level activity name (e.g.
    "Master Data Conversion" once per release) — that's normal recurring
    structure, not a duplicate data-entry error. Only a shared, real parent
    row_id is evidence of an accidental duplicate.

    Matching parent + activity alone is still not enough: in this IPP,
    milestones sit directly under one shared Release row (a release can have
    70+ direct milestone children across every workstream), so two DIFFERENT
    teams can legitimately each run their own milestone with the same name
    (e.g. "Go-Live Change Enablement" under both C&T: Communications and
    C&T: ECE in the same release) — that's parallel work, not a duplicate.
    Requiring team_responsible to also match keeps that case from firing.
    """
    groups: dict = {}
    for r in rows:
        act = (r["activity"] or "").strip()
        pid = r["parent_id"]
        team = (r["team_responsible"] or "").strip()
        if not act or not pid:
            continue
        key = (pid, act, team)
        groups.setdefault(key, []).append(r)

    findings = []
    for (_pid, act, _team), members in groups.items():
        if len(members) < 2:
            continue
        ids = ", ".join(m["row_id"] for m in members)
        for r in members:
            findings.append(_make(r, "duplicate_activity",
                f'Activity "{act}" appears {len(members)} times under the same '
                f'parent and team (row_ids: {ids}) — likely a duplicate entry.'))
    return findings


def check_overdue_unflagged(rows: list, today_str: str) -> list:
    findings = []
    for r in rows:
        if r["depth_level"] not in _ACTIVE_DEPTHS:
            continue
        if r["status"] in TERMINAL_STATUSES:
            continue
        end_date = r["end_date"]
        if _blank(end_date) or end_date >= today_str:
            continue
        if not _blank(r["flags"]):
            continue  # already flagged elsewhere — not silent
        findings.append(_make(r, "overdue_unflagged",
            f'End date {end_date} has passed, status is [{r["status"]}], '
            f'and no flags note has been added.'))
    return findings


def check_pending_archive(rows: list) -> list:
    findings = []
    for r in rows:
        if r["archive"] == ARCHIVE_PENDING:
            findings.append(_make(r, "pending_archive",
                'Flagged Pending archive — awaiting resolution or removal.'))
    return findings


def compute_inscope_releases(rows: list, today_str: str, near_term_days: int = 90) -> set:
    """Releases in scope for planning-quality hygiene checks.

    A release is in scope when it has genuinely active or near-term work:

    (a) Already started: any active-depth row has start_date <= today.
    (b) Near-term start: the release's earliest start_date across active-depth
        rows falls within near_term_days days of today.
    (c) Active but undated: any active-depth row has a non-Not-Started,
        non-terminal status AND the release has no start_date data at all —
        included so missing_dates fires (the hygiene check itself surfaces
        the gap rather than silently skipping it).

    Releases outside this window are exempt from missing_owner, missing_dates,
    blank_status, and stale_update. Structural/timing checks (orphaned_row,
    duplicate_activity, overdue_unflagged, pending_archive) remain in scope
    for all releases regardless of their planning horizon.

    near_term_days is configurable (--near-term-days); default 90 days.
    """
    from datetime import date, timedelta
    cutoff_str = (date.fromisoformat(today_str) + timedelta(days=near_term_days)).isoformat()

    has_started: set = set()
    earliest_start: dict = {}
    has_active_work: set = set()

    for r in rows:
        if r["depth_level"] not in _ACTIVE_DEPTHS:
            continue
        rel = r["release"] or ""
        sd = r["start_date"]
        if sd and not _blank(sd):
            if sd <= today_str:
                has_started.add(rel)
            if rel not in earliest_start or sd < earliest_start[rel]:
                earliest_start[rel] = sd
        st = r["status"]
        if st and st not in TERMINAL_STATUSES and st != STATUS_NOT_STARTED:
            has_active_work.add(rel)

    all_releases = {(r["release"] or "") for r in rows if r["depth_level"] in _ACTIVE_DEPTHS}
    inscope: set = set()
    for rel in all_releases:
        es = earliest_start.get(rel)
        # In flight: has rows that started AND at least some non-Not-Started work.
        # Requiring both prevents a lone setup/planning row (start_date barely
        # in the past, all rows still Not Started) from pulling a 400-row
        # future release fully into scope.
        if rel in has_started and rel in has_active_work:
            inscope.add(rel)
            continue
        # Near-term start: earliest date within the window AND active work begun.
        if es is not None and es <= cutoff_str and rel in has_active_work:
            inscope.add(rel)
            continue
        # Undated but active: no date signal at all — include so missing_dates fires.
        if rel in has_active_work and es is None:
            inscope.add(rel)
    return inscope


def _make(r: dict, check_type: str, description: str) -> dict:
    theme, severity = _CHECK_META[check_type]
    return {
        "row_id":             r["row_id"],
        "check_type":         check_type,
        "theme":              theme,
        "severity":           severity,
        "release":            r.get("release") or "",
        "project_milestone":  r.get("project_milestone") or "",
        "activity":           r.get("activity") or "",
        "activity_owner":     r.get("activity_owner") or "",
        "team_responsible":   r.get("team_responsible") or "",
        "description":        description,
    }


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def upsert_findings(conn, client, account, findings: list, run_date: str) -> None:
    for f in findings:
        conn.execute(
            """
            INSERT INTO ipp_hygiene_finding
                (client, account, row_id, check_type, theme, severity,
                 release, project_milestone, activity, activity_owner,
                 team_responsible, description, first_detected_date, last_seen_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(client, account, row_id, check_type) DO UPDATE SET
                theme              = excluded.theme,
                severity           = excluded.severity,
                release            = excluded.release,
                project_milestone  = excluded.project_milestone,
                activity           = excluded.activity,
                activity_owner     = excluded.activity_owner,
                team_responsible   = excluded.team_responsible,
                description        = excluded.description,
                last_seen_date     = excluded.last_seen_date
            """,
            (
                client, account, f["row_id"], f["check_type"], f["theme"], f["severity"],
                f["release"], f["project_milestone"], f["activity"], f["activity_owner"],
                f["team_responsible"], f["description"], run_date, run_date,
            ),
        )
    conn.commit()


def prune_resolved(conn, client, account, current_keys: set) -> int:
    """Delete findings not in current_keys — i.e. hygiene that got fixed.

    current_keys is the set of (row_id, check_type) pairs that reproduced in
    THIS run. Deliberately membership-based, not date-based: last_seen_date
    alone can't disambiguate a same-day rerun (a manual rerun, a same-day
    logic fix) from the previous run earlier that day — both stamp today's
    date, so neither '<' nor '!=' against the date column can tell which
    findings actually reproduced in the latest run. Comparing against the
    real current result set is correct regardless of how many times per day
    the script runs.
    """
    existing = conn.execute(
        "SELECT row_id, check_type FROM ipp_hygiene_finding WHERE client = ? AND account = ?",
        (client, account),
    ).fetchall()
    to_delete = [(row_id, check_type) for row_id, check_type in existing
                 if (row_id, check_type) not in current_keys]
    conn.executemany(
        """
        DELETE FROM ipp_hygiene_finding
        WHERE client = ? AND account = ? AND row_id = ? AND check_type = ?
        """,
        [(client, account, row_id, check_type) for row_id, check_type in to_delete],
    )
    conn.commit()
    return len(to_delete)


def load_open_findings(conn, client, account) -> list:
    rows = conn.execute(
        """
        SELECT row_id, check_type, theme, severity, release, project_milestone,
               activity, activity_owner, team_responsible, description,
               first_detected_date, last_seen_date
        FROM ipp_hygiene_finding
        WHERE client = ? AND account = ?
        """,
        (client, account),
    ).fetchall()
    cols = [
        "row_id", "check_type", "theme", "severity", "release", "project_milestone",
        "activity", "activity_owner", "team_responsible", "description",
        "first_detected_date", "last_seen_date",
    ]
    return [dict(zip(cols, r)) for r in rows]


# ---------------------------------------------------------------------------
# CSV output
# ---------------------------------------------------------------------------

_FINDING_COLS = [
    "severity", "theme", "check_type", "row_id", "release", "project_milestone",
    "activity", "activity_owner", "team_responsible", "description",
    "first_detected_date", "last_seen_date",
]

_THEME_SUMMARY_COLS = [
    "theme", "count", "high_count", "medium_count", "low_count",
    "oldest_days_open", "owners_affected",
]


def _write_csv(path, rows, fieldnames):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def build_theme_summary(findings: list, today: datetime) -> list:
    by_theme: dict = {}
    for f in findings:
        t = by_theme.setdefault(f["theme"], {"rows": [], "owners": set()})
        t["rows"].append(f)
        owner = (f.get("activity_owner") or "").strip()
        if owner:
            t["owners"].add(owner)

    summary = []
    for theme, data in by_theme.items():
        rows = data["rows"]
        ages = []
        for r in rows:
            try:
                d = datetime.strptime(r["first_detected_date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                ages.append((today - d).days)
            except (ValueError, TypeError):
                pass
        summary.append({
            "theme":             theme,
            "count":             len(rows),
            "high_count":        sum(1 for r in rows if r["severity"] == SEV_HIGH),
            "medium_count":      sum(1 for r in rows if r["severity"] == SEV_MEDIUM),
            "low_count":         sum(1 for r in rows if r["severity"] == SEV_LOW),
            "oldest_days_open":  max(ages) if ages else 0,
            "owners_affected":   len(data["owners"]),
        })
    summary.sort(key=lambda s: -s["high_count"])
    return summary


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(args) -> dict:
    root    = os.path.abspath(args.root)
    cfg     = load_ss_config(root)
    client  = cfg.get("client",  "unknown_client")
    account = cfg.get("account", "unknown_account")
    c_tok   = safe_token(client)
    a_tok   = safe_token(account)

    reporting_root = get_reporting_root(root)
    db_path = get_db_path(root)

    now       = utc_now()
    today_str = now.strftime("%Y-%m-%d")

    print(f"[ss_hygiene] root={root}")
    print(f"[ss_hygiene] client={client!r}  account={account!r}  stale_days={args.stale_days}")

    conn = open_db_with_migrations(db_path, reporting_root)

    # rows = full live set (excludes only fully-archived archive='Y').
    # active_rows = rows NOT already queued for archival (archive='Pending').
    # A row already flagged Pending doesn't need other hygiene checks re-run
    # on it — it's on its way out; only check_pending_archive should look at
    # it. check_orphaned_row is the one exception: it needs the FULL set to
    # resolve parent references (a Pending row still counts as an existing
    # parent) but internally skips flagging Pending rows themselves.
    rows = _load_rows(conn, client, account)
    active_rows = [r for r in rows if r["archive"] != ARCHIVE_PENDING]

    # scoped_rows = active_rows restricted to releases that are in flight or
    # near-term. Planning-quality checks (missing_owner, missing_dates,
    # blank_status, stale_update) only run on this set — see
    # compute_inscope_releases() for the full scoping logic.
    inscope_releases = compute_inscope_releases(active_rows, today_str, args.near_term_days)
    scoped_rows = [r for r in active_rows if (r["release"] or "") in inscope_releases]
    all_active_releases = {(r["release"] or "") for r in active_rows if r["depth_level"] in _ACTIVE_DEPTHS}
    out_of_scope = sorted(all_active_releases - inscope_releases - {""})

    print(f"[ss_hygiene] {len(rows)} live rows loaded "
          f"({len(active_rows)} not queued for archival, "
          f"{len(inscope_releases)} release(s) in scope for planning hygiene, "
          f"out of scope: {out_of_scope if out_of_scope else 'none'})")

    findings = []
    findings += check_missing_owner(scoped_rows)
    findings += check_missing_dates(scoped_rows)
    findings += check_blank_status(scoped_rows)
    findings += check_stale_update(scoped_rows, args.stale_days, now)
    findings += check_orphaned_row(rows)
    findings += check_duplicate_activity(active_rows)
    findings += check_overdue_unflagged(active_rows, today_str)
    findings += check_pending_archive(rows)

    findings.sort(key=lambda f: (_SEV_ORDER.get(f["severity"], 9), f["theme"], f["row_id"]))

    high   = [f for f in findings if f["severity"] == SEV_HIGH]
    medium = [f for f in findings if f["severity"] == SEV_MEDIUM]
    low    = [f for f in findings if f["severity"] == SEV_LOW]
    print(f"[ss_hygiene] Findings: {len(high)} HIGH, {len(medium)} MEDIUM, {len(low)} LOW")

    by_check: dict = {}
    for f in findings:
        by_check[f["check_type"]] = by_check.get(f["check_type"], 0) + 1
    for check_type, count in sorted(by_check.items()):
        print(f"  {count:>3}  {check_type}")

    if args.dry_run:
        print("[ss_hygiene] --dry-run: no DB writes, no CSVs written.")
        conn.close()
        return {
            "finding_count": len(findings),
            "high_count":    len(high),
            "medium_count":  len(medium),
            "low_count":     len(low),
            "by_check_type": by_check,
            "status":        "dry-run",
        }

    upsert_findings(conn, client, account, findings, today_str)
    current_keys = {(f["row_id"], f["check_type"]) for f in findings}
    pruned = prune_resolved(conn, client, account, current_keys)
    if pruned:
        print(f"[ss_hygiene] Pruned {pruned} resolved finding(s) no longer reproducing.")

    open_findings = load_open_findings(conn, client, account)
    theme_summary = build_theme_summary(open_findings, now)

    consumer_dir = os.path.join(root, "outputs", "consumer")
    findings_path = os.path.join(consumer_dir, f"ss_ipp_hygiene_findings_{c_tok}_{a_tok}.csv")
    theme_path    = os.path.join(consumer_dir, f"ss_ipp_hygiene_theme_summary_{c_tok}_{a_tok}.csv")

    _write_csv(findings_path, open_findings, _FINDING_COLS)
    _write_csv(theme_path, theme_summary, _THEME_SUMMARY_COLS)
    print(f"[ss_hygiene] {len(open_findings)} open findings -> {os.path.basename(findings_path)}")
    print(f"[ss_hygiene] {len(theme_summary)} themes -> {os.path.basename(theme_path)}")

    conn.close()

    return {
        "finding_count":   len(open_findings),
        "high_count":      len(high),
        "medium_count":    len(medium),
        "low_count":       len(low),
        "by_check_type":   by_check,
        "pruned":          pruned,
        "findings_path":   findings_path,
        "theme_path":      theme_path,
        "status":          "success",
    }


def build_arg_parser():
    p = argparse.ArgumentParser(
        description="Detect IPP hygiene issues: missing owners, blank dates, stale updates, "
                    "orphaned/duplicate rows, unflagged overdue items, pending-archive cleanup.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        help="Root directory of the Smartsheet module.",
    )
    p.add_argument(
        "--stale-days", type=int, default=DEFAULT_STALE_DAYS,
        help=f"Days since last_updated_date before an active item is flagged stale (default {DEFAULT_STALE_DAYS}).",
    )
    p.add_argument(
        "--near-term-days", type=int, default=90,
        help="Days from today within which a release's earliest planned start_date is considered "
             "near-term. Only releases that have already started or start within this window are "
             "checked for missing_owner / missing_dates / blank_status / stale_update. "
             "Structural checks (orphaned_row, duplicate_activity, overdue_unflagged, "
             "pending_archive) are unaffected. Default: 90.",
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
        print(f"\n[ss_hygiene] Done.  Status: {result['status']}")
        return 2 if result.get("high_count") else 0
    except Exception as exc:
        print(f"\n[ss_hygiene] FAILED: {exc}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
