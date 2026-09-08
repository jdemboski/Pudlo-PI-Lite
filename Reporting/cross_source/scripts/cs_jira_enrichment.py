"""cs_jira_enrichment.py — JIRA cross-source enrichment for PI Enablement Lite.

Normalises JIRA fix_version assignments and builds a per-release pressure view
that joins all four JIRA content types (Features, Bugs, CRs, RAID) against the
IPP release hierarchy via release_mapping.

Key design decisions
--------------------
fix_version normalisation
    issue_history.payload_json$.fix_versions stores one or more release names
    as a semicolon-delimited string (e.g. "2026.Oct" or "2026.Oct; 2026.Q4.Nov").
    This script explodes those into one row per (issue_key, fix_version_name) in
    the issue_fix_version table.

Multi-release handling
    An item tagged to multiple releases is attributed to its MOST RECENT release
    only (determined by chronological sort of the fix_version name — e.g.
    "2026.Q4.Nov" is newer than "2026.Q3.Aug").  The canonical release is stored
    in issue_fix_version.canonical_release_flag=1; non-canonical rows keep
    canonical_release_flag=0 and are excluded from pressure aggregation.

    Items that slipped from an earlier release to this one are flagged via
    non_canonical_fix_versions (the earlier fix_version names, semicolon-delimited)
    and counted in the *_slipped_in columns of cs_jira_release_pressure.

    Example: a bug tagged to both 2026.Q3.Aug and 2026.Q4.Nov appears only in
    Q4.Nov's pressure, with bugs_slipped_in += 1 and Q3.Aug's bug count unchanged.

Client/account isolation
    JIRA data in the DB uses client='SW', account='BIOS'.
    IPP data uses client='sw_bios', account='bios_ipp'.
    This script accepts explicit --jira-client / --jira-account overrides so the
    two namespaces remain independently configurable.

Outputs
-------
  DB tables (additive, never drops):
    issue_fix_version            — normalised one-row-per-fix-version assignments
    cs_jira_release_pressure     — per (ipp_release, jira_fix_version) aggregation

  CSVs in cross_source/outputs/consumer/:
    cs_jira_release_pressure_{c}_{a}.csv
    cs_jira_fix_version_advisory_{c}_{a}.csv   — multi-release items for review

Usage
-----
    python cs_jira_enrichment.py --root <Reporting/>
    python cs_jira_enrichment.py --root <Reporting/> --jira-client SW --jira-account BIOS
"""

import argparse
import csv
import json
import os
import re
import sqlite3
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED = os.path.normpath(os.path.join(_HERE, "..", "..", "shared", "scripts"))
_SS_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "Smartsheet", "scripts"))
for p in [_SHARED, _SS_SCRIPTS]:
    if p not in sys.path:
        sys.path.insert(0, p)

import importlib.util as _ilu  # noqa: E402

from shared_lib import get_db_path, open_db, utc_now  # noqa: E402


def _load_release_normalizer():
    """Load release_normalizer from shared/scripts/ at runtime."""
    _rn_path = os.path.join(_SHARED, "release_normalizer.py")
    _spec    = _ilu.spec_from_file_location("release_normalizer", _rn_path)
    _mod     = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    return _mod

_release_normalizer = _load_release_normalizer()

# ---------------------------------------------------------------------------
# Constants — status classification
# ---------------------------------------------------------------------------

# Terminal / "done" statuses across all content types
_DONE_STATUSES = {
    "done", "closed", "resolved", "implemented",
    "done / change implemented", "abandoned", "rejected",
}

# Active / in-flight statuses
_ACTIVE_STATUSES = {
    "in progress", "in review", "analysis", "refinement",
    "ready for sit", "sit testing", "uat testing",
    "ready for development", "test", "qa", "review",
    "workstream review", "endorser review", "ready for ccb", "approved",
    "mitigation", "mitigate", "monitoring", "monitor",
    "escalated", "assessment",
}

# Open but not yet active (backlog / not started)
_BACKLOG_STATUSES = {
    "backlog", "to do", "selected for development", "new", "open", "plan",
}

# Feature-specific stage buckets (JIRA strips fix_version on Done, so
# done features are invisible here — in-flight stage breakdown is the
# meaningful signal for fix-versioned features)
_FEAT_LATE_STAGE  = {"uat testing", "sit testing", "ready for sit"}   # close to done
_FEAT_MID_STAGE   = {"in progress", "in review", "ready for development", "review"}
_FEAT_EARLY_STAGE = {"analysis", "refinement", "plan", "backlog",
                     "to do", "selected for development"}

# CR-specific terminal that counts as "implemented" (not abandoned/rejected)
# "Approved" = CCB has approved the CR; it completes the lifecycle for this engagement.
_CR_IMPLEMENTED = {"done / change implemented", "approved"}
_CR_REJECTED    = {"abandoned", "rejected"}
_CR_OPEN        = {"new", "workstream review", "endorser review", "ready for ccb"}

# RAID open = active attention needed
_RAID_OPEN = {"new", "open", "in progress", "mitigation", "mitigate",
              "monitoring", "monitor", "escalated", "assessment"}

# Canonical release sort key — maps fix_version name to (year, month) for
# chronological ordering so multi-release items land in their latest release.
_MONTH_ORD = {"jan":1,"feb":2,"mar":3,"apr":4,"may":5,"jun":6,
               "jul":7,"aug":8,"sep":9,"oct":10,"nov":11,"dec":12}

def _fix_version_sort_key(fv_name: str) -> tuple:
    """Return (year, month) for chronological sort of fix_version names.

    Handles YYYY.Mon3 (e.g. 2026.Oct → (2026,10)) and
    YYYY.Qn.Mon3 (e.g. 2026.Q3.Aug → (2026,8)). Unknown → (9999, 0).
    """
    m = re.match(r'^(\d{4})\.(?:Q[1-4]\.)?([A-Za-z]{3})$', (fv_name or "").strip())
    if m:
        return (int(m.group(1)), _MONTH_ORD.get(m.group(2).lower(), 0))
    return (9999, 0)


def _classify(status: str) -> str:
    s = (status or "").lower().strip()
    if s in _DONE_STATUSES:
        return "done"
    if s in _ACTIVE_STATUSES:
        return "active"
    if s in _BACKLOG_STATUSES:
        return "backlog"
    return "other"


# ---------------------------------------------------------------------------
# DB schema
# ---------------------------------------------------------------------------

_DDL_ISSUE_FIX_VERSION = """
CREATE TABLE IF NOT EXISTS issue_fix_version (
    ifv_id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    client                     TEXT    NOT NULL,
    account                    TEXT    NOT NULL,
    issue_key                  TEXT    NOT NULL,
    issue_type                 TEXT,
    route_bucket               TEXT,
    status                     TEXT,
    status_class               TEXT,
    priority                   TEXT,
    fix_version_name           TEXT    NOT NULL,
    fix_version_count          INTEGER NOT NULL DEFAULT 1,
    is_multi_release           INTEGER NOT NULL DEFAULT 0,
    canonical_release_flag     INTEGER NOT NULL DEFAULT 1,
    non_canonical_fix_versions TEXT,
    refreshed_utc              TEXT    NOT NULL,
    UNIQUE (client, account, issue_key, fix_version_name)
);
"""

_DDL_CS_JIRA_PRESSURE = """
CREATE TABLE IF NOT EXISTS cs_jira_release_pressure (
    pressure_id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_ts                       TEXT    NOT NULL,
    client                       TEXT    NOT NULL,
    account                      TEXT    NOT NULL,
    ipp_release                  TEXT    NOT NULL,
    jira_fix_version             TEXT    NOT NULL,
    match_type                   TEXT    NOT NULL,

    -- Features (JIRA strips fix_version on Done — all tagged features are in-flight)
    features_total               INTEGER,
    features_done                INTEGER,
    features_active              INTEGER,
    features_backlog             INTEGER,
    features_done_pct            REAL,
    features_multi_release       INTEGER,
    -- Stage buckets: late=UAT/SIT (close to done), mid=In Progress, early=Analysis/Backlog
    features_late_stage          INTEGER,
    features_mid_stage           INTEGER,
    features_early_stage         INTEGER,

    -- Bugs / Defects
    bugs_total                   INTEGER,
    bugs_open                    INTEGER,
    bugs_done                    INTEGER,
    bugs_critical_open           INTEGER,
    bugs_multi_release           INTEGER,

    -- Change Requests
    cr_total                     INTEGER,
    cr_open                      INTEGER,
    cr_implemented               INTEGER,
    cr_rejected                  INTEGER,
    cr_multi_release             INTEGER,

    -- RAID
    raid_total                   INTEGER,
    raid_open                    INTEGER,
    raid_risk_open               INTEGER,
    raid_issue_open              INTEGER,
    raid_action_open             INTEGER,
    raid_escalated               INTEGER,
    raid_multi_release           INTEGER,

    -- Cross-type summary
    total_open_pressure          INTEGER,
    multi_release_shared_count   INTEGER,
    multi_release_advisory       TEXT,

    -- Items that slipped into this release from an earlier tagged release
    features_slipped_in          INTEGER,
    bugs_slipped_in              INTEGER,
    cr_slipped_in                INTEGER,
    raid_slipped_in              INTEGER
);
"""

_DDL_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_ifv_issue ON issue_fix_version (client, account, issue_key);",
    "CREATE INDEX IF NOT EXISTS idx_ifv_fv    ON issue_fix_version (client, account, fix_version_name);",
    "CREATE INDEX IF NOT EXISTS idx_csjp_rel  ON cs_jira_release_pressure (client, account, ipp_release);",
]


def _migrate_pressure_table(conn: sqlite3.Connection) -> None:
    """Add new columns to cs_jira_release_pressure if they don't exist yet."""
    existing = {row[1] for row in conn.execute(
        "PRAGMA table_info(cs_jira_release_pressure)"
    ).fetchall()}
    new_cols = [
        ("features_late_stage",  "INTEGER"),
        ("features_mid_stage",   "INTEGER"),
        ("features_early_stage", "INTEGER"),
        ("features_slipped_in",  "INTEGER"),
        ("bugs_slipped_in",      "INTEGER"),
        ("cr_slipped_in",        "INTEGER"),
        ("raid_slipped_in",      "INTEGER"),
    ]
    for col_name, col_type in new_cols:
        if col_name not in existing:
            conn.execute(
                f"ALTER TABLE cs_jira_release_pressure ADD COLUMN {col_name} {col_type}"
            )
    conn.commit()


def _migrate_issue_fix_version_table(conn: sqlite3.Connection) -> None:
    """Add canonical release columns to issue_fix_version if they don't exist yet."""
    existing = {row[1] for row in conn.execute(
        "PRAGMA table_info(issue_fix_version)"
    ).fetchall()}
    new_cols = [
        ("canonical_release_flag",     "INTEGER NOT NULL DEFAULT 1"),
        ("non_canonical_fix_versions", "TEXT"),
    ]
    for col_name, col_type in new_cols:
        if col_name not in existing:
            conn.execute(
                f"ALTER TABLE issue_fix_version ADD COLUMN {col_name} {col_type}"
            )
    conn.commit()


def init_tables(conn: sqlite3.Connection) -> None:
    conn.execute(_DDL_ISSUE_FIX_VERSION)
    conn.execute(_DDL_CS_JIRA_PRESSURE)
    for idx in _DDL_INDEXES:
        conn.execute(idx)
    conn.commit()
    _migrate_pressure_table(conn)
    _migrate_issue_fix_version_table(conn)


# ---------------------------------------------------------------------------
# Step 1 — Normalise fix_versions into issue_fix_version
# ---------------------------------------------------------------------------

def _parse_fix_versions(raw: str) -> list[str]:
    """Split a semicolon-delimited fix_version string into clean names.

    Handles: empty, single ("2026.Oct"), multi ("2026.Oct; 2026.Q4.Nov").
    Strips whitespace and skips blank tokens.
    """
    if not raw:
        return []
    return [v.strip() for v in raw.split(";") if v.strip()]


def build_issue_fix_version(
    conn: sqlite3.Connection,
    jira_client: str,
    jira_account: str,
) -> int:
    """Populate issue_fix_version from the current snapshot of each JIRA issue.

    Uses issue_current.current_version_id → issue_history.payload_json to read
    fix_versions for the live record.  Falls back to querying issue_history
    directly for is_current=1 rows if current_version_id is NULL.

    Returns the number of (issue_key, fix_version) rows upserted.
    """
    refreshed = utc_now().isoformat()

    # Fetch current snapshot: prefer current_version_id join, fallback to is_current
    rows = conn.execute("""
        SELECT ic.issue_key, ic.issue_type, ic.route_bucket, ic.status, ic.priority,
               COALESCE(
                   json_extract(ih1.payload_json, '$.fix_versions'),
                   json_extract(ih2.payload_json, '$.fix_versions'),
                   ''
               ) AS fix_versions_raw
        FROM issue_current ic
        LEFT JOIN issue_history ih1
            ON ih1.version_id = ic.current_version_id
        LEFT JOIN issue_history ih2
            ON ih2.issue_key = ic.issue_key
           AND ih2.client    = ic.client
           AND ih2.account   = ic.account
           AND ih2.is_current = 1
        WHERE ic.client  = ?
          AND ic.account = ?
          -- Include inactive (active_flag=0) issues: all Done/Closed/Implemented
          -- records have active_flag=0 in this pipeline. Their fix_version is
          -- preserved in issue_history and is valid for delivery attribution.
          -- (issues without fix_versions are simply skipped by _parse_fix_versions)
    """, (jira_client, jira_account)).fetchall()

    upserted = 0
    for issue_key, issue_type, route_bucket, status, priority, fv_raw in rows:
        versions = _parse_fix_versions(fv_raw or "")
        if not versions:
            continue

        fv_count   = len(versions)
        is_multi   = 1 if fv_count > 1 else 0
        status_cls = _classify(status)

        # For multi-release items, the most recent fix_version is canonical;
        # earlier ones are non-canonical (excluded from pressure aggregation).
        canonical_fv = max(versions, key=_fix_version_sort_key)

        for fv_name in versions:
            is_canonical = 1 if fv_name == canonical_fv else 0
            # Store the other fix_versions on the canonical row for traceability.
            non_canonical_str = (
                ";".join(v for v in versions if v != fv_name)
                if is_canonical else ""
            )
            conn.execute("""
                INSERT INTO issue_fix_version
                    (client, account, issue_key, issue_type, route_bucket, status,
                     status_class, priority, fix_version_name, fix_version_count,
                     is_multi_release, canonical_release_flag,
                     non_canonical_fix_versions, refreshed_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client, account, issue_key, fix_version_name)
                DO UPDATE SET
                    issue_type                 = excluded.issue_type,
                    route_bucket               = excluded.route_bucket,
                    status                     = excluded.status,
                    status_class               = excluded.status_class,
                    priority                   = excluded.priority,
                    fix_version_count          = excluded.fix_version_count,
                    is_multi_release           = excluded.is_multi_release,
                    canonical_release_flag     = excluded.canonical_release_flag,
                    non_canonical_fix_versions = excluded.non_canonical_fix_versions,
                    refreshed_utc              = excluded.refreshed_utc
            """, (jira_client, jira_account, issue_key, issue_type, route_bucket,
                  status, status_cls, priority, fv_name, fv_count, is_multi,
                  is_canonical, non_canonical_str, refreshed))
            upserted += 1

    conn.commit()
    return upserted


# ---------------------------------------------------------------------------
# Step 2 — Aggregate pressure per (ipp_release × fix_version)
# ---------------------------------------------------------------------------

def _agg_pressure(rows: list[dict]) -> dict:
    """Aggregate a flat list of issue rows into pressure metrics."""
    feat = [r for r in rows if (r.get("issue_type") or "").lower() == "feature"]
    bugs = [r for r in rows if (r.get("issue_type") or "").lower() == "bug"]
    crs  = [r for r in rows if (r.get("issue_type") or "").lower() == "change request"]
    raid = [r for r in rows if "raid" in (r.get("issue_type") or "").lower()]

    def _done(lst):   return sum(1 for r in lst if r["status_class"] == "done")
    def _active(lst): return sum(1 for r in lst if r["status_class"] == "active")
    def _backlog(lst):return sum(1 for r in lst if r["status_class"] == "backlog")
    def _multi(lst):  return sum(1 for r in lst if r["is_multi_release"])

    # Features
    ft  = len(feat)
    fd  = _done(feat)
    fpct = round(fd / ft * 100, 1) if ft else None

    # Feature stage breakdown (JIRA strips fix_version on Done → stages are the signal)
    feat_late  = sum(1 for r in feat if (r.get("status") or "").lower() in _FEAT_LATE_STAGE)
    feat_mid   = sum(1 for r in feat if (r.get("status") or "").lower() in _FEAT_MID_STAGE)
    feat_early = sum(1 for r in feat if (r.get("status") or "").lower() in _FEAT_EARLY_STAGE)

    # Bugs
    bug_open = sum(1 for r in bugs if r["status_class"] in ("active", "backlog"))
    bug_crit = sum(1 for r in bugs
                   if r["status_class"] in ("active","backlog")
                   and (r.get("priority") or "").lower() in ("critical","blocker","p1","highest"))

    # CRs
    cr_open = sum(1 for r in crs
                  if (r.get("status") or "").lower() in _CR_OPEN)
    cr_impl = sum(1 for r in crs
                  if (r.get("status") or "").lower() in _CR_IMPLEMENTED)
    cr_rej  = sum(1 for r in crs
                  if (r.get("status") or "").lower() in _CR_REJECTED)

    # RAID
    raid_open   = sum(1 for r in raid
                      if (r.get("status") or "").lower() in _RAID_OPEN)
    raid_risk   = sum(1 for r in raid
                      if "risk" in (r.get("issue_type") or "").lower()
                      and (r.get("status") or "").lower() in _RAID_OPEN)
    raid_issue  = sum(1 for r in raid
                      if "issue" in (r.get("issue_type") or "").lower()
                      and (r.get("status") or "").lower() in _RAID_OPEN)
    raid_action = sum(1 for r in raid
                      if "action" in (r.get("issue_type") or "").lower()
                      and (r.get("status") or "").lower() in _RAID_OPEN)
    raid_esc    = sum(1 for r in raid
                      if (r.get("status") or "").lower() == "escalated")

    multi_total = _multi(feat) + _multi(bugs) + _multi(crs) + _multi(raid)
    total_open  = bug_open + cr_open + raid_open + _active(feat)

    # Advisory text for multi-release items
    advisory = ""
    if multi_total > 0:
        advisory = (
            f"{multi_total} item(s) were also tagged to an earlier release — "
            f"they are counted here as their most recent (latest) release."
        )

    return {
        "features_total":         ft,
        "features_done":          fd,
        "features_active":        _active(feat),
        "features_backlog":       _backlog(feat),
        "features_done_pct":      fpct,
        "features_multi_release": _multi(feat),
        "features_late_stage":    feat_late,
        "features_mid_stage":     feat_mid,
        "features_early_stage":   feat_early,
        "bugs_total":             len(bugs),
        "bugs_open":              bug_open,
        "bugs_done":              _done(bugs),
        "bugs_critical_open":     bug_crit,
        "bugs_multi_release":     _multi(bugs),
        "cr_total":               len(crs),
        "cr_open":                cr_open,
        "cr_implemented":         cr_impl,
        "cr_rejected":            cr_rej,
        "cr_multi_release":       _multi(crs),
        "raid_total":             len(raid),
        "raid_open":              raid_open,
        "raid_risk_open":         raid_risk,
        "raid_issue_open":        raid_issue,
        "raid_action_open":       raid_action,
        "raid_escalated":         raid_esc,
        "raid_multi_release":     _multi(raid),
        "total_open_pressure":    total_open,
        "multi_release_shared_count": multi_total,
        "multi_release_advisory": advisory,
    }


def build_release_pressure(
    conn: sqlite3.Connection,
    ipp_client: str,
    ipp_account: str,
    jira_client: str,
    jira_account: str,
    run_ts: str,
) -> list[dict]:
    """Join issue_fix_version to release_mapping and aggregate pressure per release."""

    # Load release mappings (auto-matched only — label_only / no_match excluded)
    mappings = conn.execute("""
        SELECT ipp_release, jira_fix_version, match_type
        FROM release_mapping
        WHERE jira_fix_version IS NOT NULL AND jira_fix_version != ''
        ORDER BY ipp_release
    """).fetchall()

    # Build reverse index: jira_fix_version → {ipp_release, match_type}
    # A single fix_version could theoretically map to multiple IPP releases (unlikely
    # but handled gracefully — each gets its own pressure row)
    fv_to_ipp: dict[str, list] = {}
    for ipp_rel, jira_fv, match_type in mappings:
        fv_to_ipp.setdefault(jira_fv, []).append((ipp_rel, match_type))

    # Load all issue_fix_version rows for the JIRA client/account.
    # COALESCE canonical_release_flag so existing rows without the column default to 1.
    ifv_rows = conn.execute("""
        SELECT issue_key, issue_type, route_bucket, status, status_class,
               priority, fix_version_name, fix_version_count, is_multi_release,
               COALESCE(canonical_release_flag, 1) AS canonical_release_flag
        FROM issue_fix_version
        WHERE client = ? AND account = ?
    """, (jira_client, jira_account)).fetchall()

    ifv_cols = ["issue_key","issue_type","route_bucket","status","status_class",
                "priority","fix_version_name","fix_version_count","is_multi_release",
                "canonical_release_flag"]
    ifv_dicts = [dict(zip(ifv_cols, r)) for r in ifv_rows]

    # Group by fix_version_name (all rows, canonical + non-canonical)
    by_fv: dict[str, list] = {}
    for r in ifv_dicts:
        by_fv.setdefault(r["fix_version_name"], []).append(r)

    _zero_keys = [
        "features_total","features_done","features_active","features_backlog",
        "features_done_pct","features_multi_release",
        "features_late_stage","features_mid_stage","features_early_stage",
        "bugs_total","bugs_open","bugs_done","bugs_critical_open","bugs_multi_release",
        "cr_total","cr_open","cr_implemented","cr_rejected","cr_multi_release",
        "raid_total","raid_open","raid_risk_open","raid_issue_open",
        "raid_action_open","raid_escalated","raid_multi_release",
        "total_open_pressure","multi_release_shared_count",
        "features_slipped_in","bugs_slipped_in","cr_slipped_in","raid_slipped_in",
    ]

    pressure_rows = []

    for jira_fv, ipp_list in fv_to_ipp.items():
        raw = by_fv.get(jira_fv, [])

        # Only count items where this fix_version is their canonical (most recent) release.
        # Multi-release items whose canonical release is a later fix_version are excluded
        # here; they'll be counted in the later release's pressure row instead.
        issues = [r for r in raw if r["canonical_release_flag"]]

        if not raw:
            agg = {k: 0 for k in _zero_keys}
            agg["features_done_pct"] = None
            agg["multi_release_advisory"] = ""
        else:
            agg = _agg_pressure(issues)

        # Items that "slipped in": canonical to this release but also tagged to
        # an earlier release (is_multi_release=1 + canonical here).
        slipped = [r for r in issues if r["is_multi_release"]]
        agg["features_slipped_in"] = sum(
            1 for r in slipped if (r.get("issue_type") or "").lower() == "feature")
        agg["bugs_slipped_in"] = sum(
            1 for r in slipped if (r.get("issue_type") or "").lower() == "bug")
        agg["cr_slipped_in"] = sum(
            1 for r in slipped if (r.get("issue_type") or "").lower() == "change request")
        agg["raid_slipped_in"] = sum(
            1 for r in slipped if "raid" in (r.get("issue_type") or "").lower())

        for ipp_rel, match_type in ipp_list:
            pressure_rows.append({
                "run_ts":          run_ts,
                "client":          ipp_client,
                "account":         ipp_account,
                "ipp_release":     ipp_rel,
                "jira_fix_version": jira_fv,
                "match_type":      match_type,
                **agg,
            })

    return pressure_rows


def persist_pressure(conn: sqlite3.Connection, rows: list[dict]) -> None:
    """Delete stale pressure rows for this client/account and insert fresh ones."""
    if not rows:
        return
    client  = rows[0]["client"]
    account = rows[0]["account"]

    conn.execute(
        "DELETE FROM cs_jira_release_pressure WHERE client=? AND account=?",
        (client, account)
    )
    cols = [
        "run_ts","client","account","ipp_release","jira_fix_version","match_type",
        "features_total","features_done","features_active","features_backlog",
        "features_done_pct","features_multi_release",
        "features_late_stage","features_mid_stage","features_early_stage",
        "bugs_total","bugs_open","bugs_done","bugs_critical_open","bugs_multi_release",
        "cr_total","cr_open","cr_implemented","cr_rejected","cr_multi_release",
        "raid_total","raid_open","raid_risk_open","raid_issue_open",
        "raid_action_open","raid_escalated","raid_multi_release",
        "total_open_pressure","multi_release_shared_count","multi_release_advisory",
        "features_slipped_in","bugs_slipped_in","cr_slipped_in","raid_slipped_in",
    ]
    conn.executemany(
        f"INSERT INTO cs_jira_release_pressure ({','.join(cols)}) "
        f"VALUES ({','.join(['?']*len(cols))})",
        [[r.get(c) for c in cols] for r in rows]
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Step 3 — Multi-release advisory CSV
# ---------------------------------------------------------------------------

def build_multi_release_advisory(
    conn: sqlite3.Connection,
    jira_client: str,
    jira_account: str,
) -> list[dict]:
    """Return all multi-release JIRA items with their full fix_version list."""
    rows = conn.execute("""
        SELECT issue_key, issue_type, status, status_class, priority,
               GROUP_CONCAT(fix_version_name, '; ') AS fix_versions,
               fix_version_count
        FROM issue_fix_version
        WHERE client=? AND account=? AND is_multi_release=1
        GROUP BY issue_key
        ORDER BY fix_version_count DESC, issue_type, issue_key
    """, (jira_client, jira_account)).fetchall()

    cols = ["issue_key","issue_type","status","status_class","priority",
            "fix_versions","fix_version_count"]
    return [dict(zip(cols, r)) for r in rows]


# ---------------------------------------------------------------------------
# CSV writer
# ---------------------------------------------------------------------------

def _write_csv(path: str, rows: list, fieldnames: list) -> int:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(args) -> dict:
    root         = os.path.abspath(args.root)
    jira_client  = getattr(args, "jira_client",  "SW")
    jira_account = getattr(args, "jira_account", "BIOS")

    # IPP client/account come from ss_engagement_config
    ss_cfg_path = os.path.join(root, "Smartsheet", "config", "ss_engagement_config.json")
    with open(ss_cfg_path, encoding="utf-8") as fh:
        ss_cfg = json.load(fh)
    ipp_client  = ss_cfg.get("client",  "sw_bios")
    ipp_account = ss_cfg.get("account", "bios_ipp")

    # DB is shared; derive path via the Smartsheet module root (same as qualify_progress)
    ss_module_root = os.path.join(root, "Smartsheet")
    db_path = get_db_path(ss_module_root)
    conn    = open_db(db_path)
    init_tables(conn)

    run_ts = utc_now().isoformat()

    print(f"[cs_jira_enrichment] root={root}")
    print(f"[cs_jira_enrichment] JIRA: client={jira_client!r}  account={jira_account!r}")
    print(f"[cs_jira_enrichment] IPP:  client={ipp_client!r}  account={ipp_account!r}")

    # Step 0: sync ALL release_mapping.json entries to DB unconditionally.
    # This ensures that manual edits to release_mapping.json always propagate
    # to the DB before the sentinel runs, even if the affected release isn't
    # in the current Smartsheet batch.
    try:
        sync_summary = _release_normalizer.sync_all_from_json(conn, root)
        print(
            f"[cs_jira_enrichment] release_mapping sync: "
            f"{sync_summary['total']} entries, "
            f"{sync_summary['upserted']} with fix_version, "
            f"{sync_summary['skipped_null_fv']} no-match/label-only"
        )
        if sync_summary.get("errors"):
            for e in sync_summary["errors"]:
                print(f"  WARNING: sync_all_from_json error for "
                      f"{e['ipp_release']!r}: {e['error']}")
    except Exception as exc:
        # Non-fatal — enrichment can still proceed without the full sync
        print(f"  WARNING: sync_all_from_json failed (non-fatal): {exc}")

    # Step 1: normalise fix_versions
    upserted = build_issue_fix_version(conn, jira_client, jira_account)
    print(f"[cs_jira_enrichment] issue_fix_version: {upserted} rows upserted")

    # Diagnostic: how many issues have fix_versions after normalisation
    totals = conn.execute("""
        SELECT issue_type,
               COUNT(DISTINCT issue_key) as issues,
               SUM(is_multi_release) as multi_release
        FROM issue_fix_version
        WHERE client=? AND account=?
        GROUP BY issue_type ORDER BY issues DESC
    """, (jira_client, jira_account)).fetchall()
    for t in totals:
        print(f"  {t[0]:<25} {t[1]:>5} issues  {t[2]:>3} multi-release")

    # Step 2: build pressure rows
    pressure_rows = build_release_pressure(
        conn, ipp_client, ipp_account, jira_client, jira_account, run_ts
    )
    persist_pressure(conn, pressure_rows)
    print(f"[cs_jira_enrichment] cs_jira_release_pressure: {len(pressure_rows)} rows written")

    # Print summary per release
    for pr in sorted(pressure_rows, key=lambda r: r["ipp_release"]):
        advisory = "⚠ multi-release" if pr["multi_release_shared_count"] else ""
        ft = pr["features_total"] or 0
        fl = pr.get("features_late_stage") or 0
        fm = pr.get("features_mid_stage") or 0
        fe = pr.get("features_early_stage") or 0
        print(
            f"  {pr['ipp_release']:<28} "
            f"feat={ft:>4} (late={fl} mid={fm} early={fe}) "
            f"bugs={pr['bugs_open']:>3}open "
            f"cr={pr['cr_open']:>3}open "
            f"raid={pr['raid_open']:>3}open  "
            f"{advisory}"
        )

    # Step 3: CSVs
    consumer_dir = os.path.join(root, "cross_source", "outputs", "consumer")

    pressure_cols = [
        "ipp_release","jira_fix_version","match_type",
        "features_total","features_done","features_active","features_backlog",
        "features_done_pct","features_multi_release",
        "features_late_stage","features_mid_stage","features_early_stage",
        "bugs_total","bugs_open","bugs_done","bugs_critical_open","bugs_multi_release",
        "cr_total","cr_open","cr_implemented","cr_rejected","cr_multi_release",
        "raid_total","raid_open","raid_risk_open","raid_issue_open",
        "raid_action_open","raid_escalated","raid_multi_release",
        "total_open_pressure","multi_release_shared_count","multi_release_advisory",
        "features_slipped_in","bugs_slipped_in","cr_slipped_in","raid_slipped_in",
    ]
    c_tok = ipp_client.replace(" ", "_").lower()
    a_tok = ipp_account.replace(" ", "_").lower()

    pressure_path = os.path.join(consumer_dir, f"cs_jira_release_pressure_{c_tok}_{a_tok}.csv")
    p_count = _write_csv(pressure_path, pressure_rows, pressure_cols)
    print(f"[cs_jira_enrichment] pressure CSV: {p_count} rows → {os.path.basename(pressure_path)}")

    advisory_rows = build_multi_release_advisory(conn, jira_client, jira_account)
    advisory_cols = ["issue_key","issue_type","status","status_class","priority",
                     "fix_versions","fix_version_count"]
    advisory_path = os.path.join(consumer_dir, f"cs_jira_fix_version_advisory_{c_tok}_{a_tok}.csv")
    a_count = _write_csv(advisory_path, advisory_rows, advisory_cols)
    print(f"[cs_jira_enrichment] multi-release advisory: {a_count} items → {os.path.basename(advisory_path)}")

    conn.close()

    return {
        "fix_version_rows":  upserted,
        "pressure_rows":     len(pressure_rows),
        "multi_release_items": a_count,
        "pressure_path":     pressure_path,
        "advisory_path":     advisory_path,
        "status":            "success",
    }


def build_arg_parser():
    p = argparse.ArgumentParser(
        description="Normalise JIRA fix_versions and build cross-source release pressure view.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--root", required=True,
                   help="Path to Reporting/ root directory.")
    p.add_argument("--jira-client",  default="SW",   dest="jira_client",
                   help="client key used in issue_current for JIRA data (default: SW).")
    p.add_argument("--jira-account", default="BIOS",  dest="jira_account",
                   help="account key used in issue_current for JIRA data (default: BIOS).")
    return p


def main():
    args = build_arg_parser().parse_args()
    try:
        result = run(args)
        print(f"\n[cs_jira_enrichment] Done.  Status: {result['status']}")
    except Exception as exc:
        print(f"\n[cs_jira_enrichment] FAILED: {exc}")
        import traceback

        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
