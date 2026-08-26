#!/usr/bin/env python3
"""
release_sentinel.py — BIOS PI Enablement Lite
Detects release timing drift, JIRA fix-version renames, and unclaimed releases.

Runs standalone or as an import by release_hub.py.

Outputs (written to exec_report/outputs/release_pages/):
  release_drift_warnings.json   — consumed by release_hub.py (badges + Key Items)
  sentinel_log.json             — append-only event history for auditing
  sentinel_remediation.json     — auto-fix record for dashboard banner (NEW)

Auto-remediation (SN-01)
------------------------
When an ORPHANED_MAPPING is detected and the best candidate fix version has
similarity ≥ --confidence-threshold (default 0.80), the sentinel automatically:
  1. Updates the DB release_mapping table to point to the new fix version.
  2. Updates shared/config/release_mapping.json to persist the correction.
  3. Writes a row to the mapping_change_log DB table for audit / drift suppression.

When confidence < threshold the finding is written as a proposal in
sentinel_remediation.json but NOT applied — the pipeline is blocked (exit 1)
until a human resolves it.

Exit codes
----------
  0 — clean, or all CRITICAL findings were auto-remediated
  1 — at least one CRITICAL warning remains after auto-remediation
"""

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Naming pattern classifiers
# ---------------------------------------------------------------------------

_MONTH_ABBR = r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"

# Examples: 2026.Aug, 2026.Q3.Aug, 2027.Q1.Feb
_CALENDAR_RE = re.compile(
    rf"^\d{{4}}\.(Q[1-4]\.)?({_MONTH_ABBR})(\.\w+)?$", re.I
)

# Examples: 2026.NOAMCoil, 2026.EMEA, 2026.LATAM
_BUSINESS_RE = re.compile(
    rf"^\d{{4}}\.(?!Q[1-4])(?!{_MONTH_ABBR})[A-Z][A-Za-z]{{3,}}",
    re.I,
)

# Examples: 2026.JUL.Monthly.Rel, 2026.AUG.Monthly.Rel
_MONTHLY_RE = re.compile(r"^\d{4}\.[A-Z]{3,4}\.Monthly\.Rel$", re.I)

# Sprint / week sub-versions: 2026.Aug.Wk35
_SPRINT_RE = re.compile(r"^\d{4}\.\w+\.Wk\d+$", re.I)


def _naming_type(fv: str) -> str:
    """Classify a fix version string into a naming-convention bucket."""
    if _MONTHLY_RE.match(fv):
        return "monthly"
    if _SPRINT_RE.match(fv):
        return "sprint"
    if _CALENDAR_RE.match(fv):
        return "calendar"
    if _BUSINESS_RE.match(fv):
        return "business"
    return "other"


# ---------------------------------------------------------------------------
# String similarity helpers
# ---------------------------------------------------------------------------

def _levenshtein(a: str, b: str) -> int:
    """Classic DP Levenshtein distance."""
    a, b = a.upper(), b.upper()
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            curr.append(min(
                prev[j]   + 1,
                curr[j-1] + 1,
                prev[j-1] + (0 if ca == cb else 1),
            ))
        prev = curr
    return prev[len(b)]


def _fix_ver_similarity(a: str, b: str) -> float:
    """
    Return 0–1 similarity between two fix version strings.

    Weights:
      0.40 — same 4-digit year prefix
      0.60 — normalized inverse Levenshtein distance
    """
    a, b = a.strip(), b.strip()
    if a == b:
        return 1.0
    year_a = a[:4] if len(a) >= 4 and a[:4].isdigit() else ""
    year_b = b[:4] if len(b) >= 4 and b[:4].isdigit() else ""
    year_bonus = 0.40 if (year_a and year_a == year_b) else 0.0
    dist       = _levenshtein(a, b)
    max_len    = max(len(a), len(b), 1)
    lev_sim    = max(0.0, 1.0 - dist / max_len) * 0.60
    return year_bonus + lev_sim


def _best_candidates(
    broken_fv: str,
    all_fv_names: list,
    top_n: int = 3,
    min_similarity: float = 0.30,
) -> list:
    """Return top_n fix versions closest to broken_fv, excluding itself."""
    scored = [
        {"fix_version": fv, "similarity": round(_fix_ver_similarity(broken_fv, fv), 3)}
        for fv in all_fv_names
        if fv != broken_fv
    ]
    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return [s for s in scored[:top_n] if s["similarity"] >= min_similarity]


# ---------------------------------------------------------------------------
# DB queries
# ---------------------------------------------------------------------------

def _get_db_fix_versions(conn: sqlite3.Connection) -> list:
    """All fix versions in DB with issue counts."""
    rows = conn.execute(
        """
        SELECT fix_version_name,
               COUNT(*) AS total,
               SUM(CASE WHEN status IN ('Done','Closed','Resolved','Cancelled')
                        THEN 1 ELSE 0 END) AS done
        FROM   issue_fix_version
        GROUP  BY fix_version_name
        ORDER  BY total DESC
        """
    ).fetchall()
    return [
        {
            "fix_version":  r[0],
            "total":        r[1] or 0,
            "done":         r[2] or 0,
            "naming_type":  _naming_type(r[0]),
        }
        for r in rows
        if r[0]
    ]


def _get_release_mapping(conn: sqlite3.Connection) -> list:
    """All rows from release_mapping (with a fix version assigned)."""
    rows = conn.execute(
        """
        SELECT ipp_release, jira_fix_version, match_type, notes,
               last_verified_utc
        FROM   release_mapping
        ORDER  BY ipp_release
        """
    ).fetchall()
    return [
        {
            "ipp_release":       r[0],
            "jira_fix_version":  r[1],
            "match_type":        r[2] or "auto",
            "notes":             r[3] or "",
            "last_verified_utc": r[4] or "",
        }
        for r in rows
        if r[1]   # only rows with a fix version set
    ]


# ---------------------------------------------------------------------------
# Signal 1 — Orphaned mappings
# ---------------------------------------------------------------------------

def detect_orphaned_mappings(
    mapping:   list,
    db_fvs:    list,
    min_candidate_issues: int = 30,
) -> list:
    """
    A mapped fix version has 0 issues (or is absent) in the DB.
    Most likely: JIRA renamed the fix version and existing tickets moved.
    """
    db_map       = {d["fix_version"]: d for d in db_fvs}
    all_fv_names = [d["fix_version"] for d in db_fvs]

    warnings = []
    for row in mapping:
        if row.get("match_type") == "manual_override":
            continue    # deliberate override — exempt from orphan detection

        fv     = row["jira_fix_version"]
        in_db  = db_map.get(fv)
        count  = in_db["total"] if in_db else 0

        if count > 0:
            continue    # fix version is alive and has issues — no problem

        # Find candidate replacements
        raw_candidates = _best_candidates(fv, all_fv_names)
        candidates_with_count = [
            {
                **c,
                "issue_count": db_map.get(c["fix_version"], {}).get("total", 0),
            }
            for c in raw_candidates
        ]
        high_volume = [c for c in candidates_with_count
                       if c["issue_count"] >= min_candidate_issues]

        best = high_volume[0] if high_volume else None

        warnings.append({
            "type":               "ORPHANED_MAPPING",
            "severity":           "critical" if high_volume else "warning",
            "ipp_release":        row["ipp_release"],
            "mapped_fix_version": fv,
            "issue_count_in_db":  count,
            "candidates":         high_volume,
            "message": (
                f"'{row['ipp_release']}' maps to fix version '{fv}' "
                f"but that version has {count} issues in JIRA. "
                + (
                    f"Likely renamed to '{best['fix_version']}' "
                    f"({best['issue_count']} issues, similarity {best['similarity']:.0%})."
                    if best else
                    "No obvious rename candidate found — investigate in JIRA."
                )
            ),
            "action": (
                f"Update release_mapping: set jira_fix_version='{best['fix_version']}' "
                f"for ipp_release='{row['ipp_release']}'."
                if best else
                f"Check JIRA admin: '{fv}' may have been renamed, merged, or deleted."
            ),
        })
    return warnings


# ---------------------------------------------------------------------------
# Signal 2 — Unclaimed fix versions
# ---------------------------------------------------------------------------

def detect_unclaimed_fix_versions(
    mapping:       list,
    db_fvs:        list,
    min_issues:    int = 50,
) -> list:
    """
    A fix version in the DB with ≥min_issues has no release_mapping entry.
    Suggests a new JIRA release was created without updating our config.

    Note: orphaned/renamed fix versions also appear here (the old name has issues but
    is no longer mapped). This is expected during the window between a JIRA rename and
    the next DB refresh — those will self-resolve.
    """
    mapped_fvs = {row["jira_fix_version"] for row in mapping}
    # Also track fix versions that were *recently replaced* (i.e. appear in notes as old name)
    notes_refs = set()
    for row in mapping:
        if "renamed from" in (row.get("notes") or "").lower():
            # Extract the old name from notes like "JIRA fix version renamed from X to Y"
            note = row.get("notes", "")
            m = re.search(r"renamed from ([^\s]+) to", note, re.I)
            if m:
                notes_refs.add(m.group(1))

    warnings = []
    for fv_data in db_fvs:
        fv = fv_data["fix_version"]
        if fv in mapped_fvs:
            continue   # already mapped
        if _MONTHLY_RE.match(fv):
            continue   # monthly releases intentionally untracked
        if _SPRINT_RE.match(fv):
            continue   # sprint sub-versions intentionally untracked
        if fv_data["total"] < min_issues:
            continue   # below noise floor

        # Check if this is a recently-renamed version (noted in another mapping's notes)
        is_old_name = fv in notes_refs

        warnings.append({
            "type":         "UNCLAIMED_FIX_VERSION",
            "severity":     "info" if is_old_name else "warning",
            "fix_version":  fv,
            "issue_count":  fv_data["total"],
            "done_count":   fv_data["done"],
            "naming_type":  fv_data["naming_type"],
            "likely_renamed": is_old_name,
            "message": (
                f"Fix version '{fv}' has {fv_data['total']} issues in JIRA "
                f"({fv_data['done']} done, {fv_data['naming_type']}-style naming) "
                + (
                    "and appears to be an old name recently replaced in release_mapping — "
                    "will self-resolve when DB refreshes after the JIRA rename propagates."
                    if is_old_name else
                    "but is not mapped to any IPP release."
                )
            ),
            "action": (
                "No action required — issues will migrate to the new fix version on next DB refresh."
                if is_old_name else
                f"Add a row to release_mapping: ipp_release=<matching IPP name>, "
                f"jira_fix_version='{fv}'. Or mark match_type='no_match' if intentionally untracked."
            ),
        })
    return warnings


# ---------------------------------------------------------------------------
# Signal 3 — Naming convention shift
# ---------------------------------------------------------------------------

def detect_naming_convention_shift(
    mapping: list,
    db_fvs:  list,
    min_unclaimed_issues: int = 20,
) -> list:
    """
    Existing mappings are calendar-based but new unclaimed fix versions are
    business/site-based (e.g., '2026.NOAMCoil').  Warns the team early that
    the naming convention is shifting before volumes build up.
    """
    mapped_fvs   = {row["jira_fix_version"] for row in mapping}
    mapped_types = {_naming_type(fv) for fv in mapped_fvs if fv}

    unclaimed = [
        d for d in db_fvs
        if d["fix_version"] not in mapped_fvs
        and d["total"] >= min_unclaimed_issues
        and d["naming_type"] not in ("monthly", "sprint", "other")
    ]
    unclaimed_types = {d["naming_type"] for d in unclaimed}

    warnings = []
    if "calendar" in mapped_types and "business" in unclaimed_types:
        biz_versions = [d for d in unclaimed if d["naming_type"] == "business"]
        examples     = [d["fix_version"] for d in biz_versions[:4]]
        warnings.append({
            "type":            "NAMING_CONVENTION_SHIFT",
            "severity":        "info",
            "current_pattern": "calendar  (e.g. 2026.Q4.Nov)",
            "new_pattern":     "business/site  (e.g. 2026.NOAMCoil)",
            "examples":        examples,
            "unclaimed_count": len(biz_versions),
            "message": (
                "JIRA fix version naming is shifting from calendar-based to "
                f"business/site-based. {len(biz_versions)} untracked business-named "
                f"fix version(s) detected: {', '.join(examples)}. "
                "Future releases may not auto-map by date pattern."
            ),
            "action": (
                "Review unclaimed business-named fix versions and add to release_mapping. "
                "Consider updating qualify_progress.py auto-mapping logic to handle site-based names. "
                "Add display_name_overrides in exec_report_config.json where JIRA name ≠ IPP name."
            ),
        })
    return warnings


# ---------------------------------------------------------------------------
# Signal 4 — Stale manual overrides
# ---------------------------------------------------------------------------

def detect_stale_manual_overrides(
    mapping:       list,
    stale_days:    int = 30,
) -> list:
    """
    A manual_override mapping hasn't been re-verified recently.
    Prompts a periodic sanity check that the mapping is still correct.
    """
    now    = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=stale_days)

    warnings = []
    for row in mapping:
        if row["match_type"] != "manual_override":
            continue
        ts_str = row.get("last_verified_utc") or ""
        if not ts_str:
            age_str = "never verified"
            stale   = True
        else:
            try:
                # Normalize: SQLite datetime('now') uses space separator; fromisoformat
                # requires 'T' on Python < 3.11. Also strip timezone info and compare naively.
                ts_clean = ts_str.strip().replace(" ", "T").replace("Z", "")
                # Strip offset (+HH:MM) if present so we work with naive UTC
                ts_clean = ts_clean[:19]
                ts       = datetime.fromisoformat(ts_clean)   # naive UTC
                cutoff_n = cutoff.replace(tzinfo=None)
                stale    = ts < cutoff_n
                age_str  = f"last verified {(now.replace(tzinfo=None) - ts).days} days ago"
            except Exception:
                stale   = True
                age_str = "unparseable timestamp"

        if stale:
            warnings.append({
                "type":       "MANUAL_OVERRIDE_VERIFY",
                "severity":   "info",
                "ipp_release": row["ipp_release"],
                "jira_fix_version": row["jira_fix_version"],
                "age":        age_str,
                "message": (
                    f"Manual mapping '{row['ipp_release']}' → '{row['jira_fix_version']}' "
                    f"is {age_str}. Confirm it is still correct in JIRA."
                ),
                "action": (
                    f"Run: sqlite3 reporting.db \"UPDATE release_mapping "
                    f"SET last_verified_utc=datetime('now') "
                    f"WHERE ipp_release='{row['ipp_release']}';\" after confirming."
                ),
            })
    return warnings


# ---------------------------------------------------------------------------
# Auto-remediation helpers (SN-01)
# ---------------------------------------------------------------------------

def _ensure_mapping_change_log(conn: sqlite3.Connection) -> None:
    """Create mapping_change_log table if it doesn't exist yet."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mapping_change_log (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            corrected_on     TEXT NOT NULL,
            ipp_release      TEXT NOT NULL,
            old_fix_version  TEXT,
            new_fix_version  TEXT NOT NULL,
            confidence       REAL,
            auto_remediated  INTEGER NOT NULL DEFAULT 1,
            old_signal       TEXT,
            notes            TEXT,
            created_utc      TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mcl_corrected_on "
        "ON mapping_change_log (corrected_on);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mcl_ipp_release "
        "ON mapping_change_log (ipp_release);"
    )
    conn.commit()


def _apply_db_remap(
    conn:        sqlite3.Connection,
    ipp_release: str,
    new_fv:      str,
    old_fv:      str,
    confidence:  float,
    run_date:    str,
    notes:       str,
) -> None:
    """Update DB release_mapping and write a mapping_change_log row."""
    conn.execute(
        """
        UPDATE release_mapping
        SET jira_fix_version  = ?,
            notes             = ?,
            last_verified_utc = datetime('now')
        WHERE ipp_release = ?
        """,
        (new_fv, notes, ipp_release),
    )
    _ensure_mapping_change_log(conn)
    conn.execute(
        """
        INSERT INTO mapping_change_log
            (corrected_on, ipp_release, old_fix_version, new_fix_version,
             confidence, auto_remediated, notes)
        VALUES (?, ?, ?, ?, ?, 1, ?)
        """,
        (run_date, ipp_release, old_fv, new_fv, round(confidence, 4), notes),
    )
    conn.commit()


def _apply_json_remap(
    reporting_root: Path,
    ipp_release:    str,
    new_fv:         str,
    notes:          str,
) -> bool:
    """Update release_mapping.json in-place for the given ipp_release.

    Returns True if the entry was found and updated, False if not found.
    """
    json_path = reporting_root / "shared" / "config" / "release_mapping.json"
    if not json_path.exists():
        return False
    try:
        cfg = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return False

    updated = False
    for entry in cfg.get("mappings", []):
        if entry.get("ipp_release") == ipp_release:
            entry["jira_fix_version"] = new_fv
            entry["notes"] = notes
            updated = True
            break

    if updated:
        json_path.write_text(
            json.dumps(cfg, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    return updated


def remediate_orphaned_mappings(
    warnings:        list,
    conn:            sqlite3.Connection,
    reporting_root:  Path,
    run_date:        str,
    confidence_threshold: float = 0.80,
) -> tuple[list, list, list]:
    """Attempt auto-remediation for ORPHANED_MAPPING CRITICAL findings.

    For each finding where best candidate similarity ≥ confidence_threshold:
      - Updates DB release_mapping row.
      - Updates release_mapping.json.
      - Writes mapping_change_log entry.
      - Removes the warning from the active list.

    For findings below threshold:
      - Leaves the warning in-place (pipeline will still block).

    Returns:
        (remaining_warnings, auto_remediated, proposed_not_applied)
        - remaining_warnings : warnings NOT resolved (includes non-ORPHANED findings)
        - auto_remediated    : list of remediation result dicts
        - proposed_not_applied : ORPHANED findings below threshold (human review needed)
    """
    remaining: list = []
    auto_remediated: list = []
    proposed_not_applied: list = []

    for w in warnings:
        if w.get("type") != "ORPHANED_MAPPING" or w.get("severity") != "critical":
            remaining.append(w)
            continue

        best = (w.get("candidates") or [None])[0]
        if not best:
            # No candidate at all — leave in remaining, can't auto-fix
            remaining.append(w)
            proposed_not_applied.append({
                "ipp_release":    w["ipp_release"],
                "old_fix_version": w["mapped_fix_version"],
                "reason":         "no_candidate",
                "message":        w["message"],
            })
            continue

        confidence = best.get("similarity", 0.0)
        new_fv     = best["fix_version"]
        old_fv     = w["mapped_fix_version"]
        ipp_rel    = w["ipp_release"]

        if confidence >= confidence_threshold:
            # AUTO-REMEDIATE
            notes = (
                f"Sentinel {run_date}: auto-remediated ORPHANED_MAPPING. "
                f"'{old_fv}' had 0 issues; corrected to '{new_fv}' "
                f"({best['issue_count']} issues, {confidence:.0%} similarity)."
            )
            try:
                _apply_db_remap(conn, ipp_rel, new_fv, old_fv, confidence, run_date, notes)
                json_updated = _apply_json_remap(reporting_root, ipp_rel, new_fv, notes)
                auto_remediated.append({
                    "ipp_release":     ipp_rel,
                    "old_fix_version": old_fv,
                    "new_fix_version": new_fv,
                    "confidence":      round(confidence, 4),
                    "json_updated":    json_updated,
                    "notes":           notes,
                })
                # Don't add to remaining — finding is resolved
            except Exception as exc:
                # Remediation failed — put it back in remaining as CRITICAL
                w["remediation_error"] = str(exc)
                remaining.append(w)
        else:
            # BELOW THRESHOLD — propose but don't apply
            remaining.append(w)
            proposed_not_applied.append({
                "ipp_release":     ipp_rel,
                "old_fix_version": old_fv,
                "best_candidate":  new_fv,
                "confidence":      round(confidence, 4),
                "threshold":       confidence_threshold,
                "reason":          "below_threshold",
                "message": (
                    f"Best candidate '{new_fv}' has {confidence:.0%} similarity "
                    f"(threshold {confidence_threshold:.0%}). "
                    "Manual review required before auto-remediation can proceed."
                ),
            })

    return remaining, auto_remediated, proposed_not_applied


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

def run_sentinel(
    db_path:   Path,
    cfg:       dict,
    output_dir: Path,
    verbose:   bool = True,
    auto_remediate: bool = True,
    confidence_threshold: float = 0.80,
    reporting_root: Optional[Path] = None,
) -> list:
    """
    Run all detection signals.  Optionally auto-remediates ORPHANED_MAPPING
    findings with high-confidence candidates.  Returns the list of REMAINING
    (unresolved) warnings after remediation.

    Writes:
      release_drift_warnings.json  — remaining warnings (hub / release_hub input)
      sentinel_remediation.json    — auto-fix record (dashboard amber banner)
      sentinel_log.json            — append-only audit log (keep 90 runs)
    """
    run_ts   = datetime.now(timezone.utc).isoformat()
    run_date = run_ts[:10]

    conn = sqlite3.connect(str(db_path))
    try:
        db_fvs  = _get_db_fix_versions(conn)
        mapping = _get_release_mapping(conn)

        # Run detectors
        raw_warnings: list = []
        raw_warnings += detect_orphaned_mappings(mapping, db_fvs)
        raw_warnings += detect_unclaimed_fix_versions(mapping, db_fvs)
        raw_warnings += detect_naming_convention_shift(mapping, db_fvs)
        raw_warnings += detect_stale_manual_overrides(mapping)

        # Auto-remediation pass (SN-01)
        auto_remediated: list = []
        proposed_not_applied: list = []
        if auto_remediate and reporting_root is not None:
            warnings, auto_remediated, proposed_not_applied = remediate_orphaned_mappings(
                raw_warnings, conn, reporting_root, run_date, confidence_threshold
            )
        else:
            warnings = raw_warnings

    finally:
        conn.close()

    # Annotate remaining warnings with run timestamp
    for w in warnings:
        w["detected_at"]  = run_ts
        w["acknowledged"] = False

    # ------------------------------------------------------------------
    # Write sentinel_remediation.json (amber banner source)
    # ------------------------------------------------------------------
    output_dir.mkdir(parents=True, exist_ok=True)
    remediation_path = output_dir / "sentinel_remediation.json"
    remediation_payload = {
        "run_date":            run_date,
        "run_ts":              run_ts,
        "auto_remediated":     auto_remediated,
        "proposed_not_applied": proposed_not_applied,
        "unresolved_critical": [
            w for w in warnings if w.get("severity") == "critical"
        ],
        "summary": {
            "auto_remediated_count":    len(auto_remediated),
            "proposed_not_applied_count": len(proposed_not_applied),
            "unresolved_critical_count": sum(
                1 for w in warnings if w.get("severity") == "critical"
            ),
        },
    }
    remediation_path.write_text(
        json.dumps(remediation_payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # ------------------------------------------------------------------
    # Write release_drift_warnings.json (hub / release_hub input)
    # ------------------------------------------------------------------
    drift_path = output_dir / "release_drift_warnings.json"
    drift_path.write_text(
        json.dumps(
            {
                "run_ts":   run_ts,
                "db_path":  str(db_path),
                "warnings": warnings,
                "summary": {
                    "critical": sum(1 for w in warnings if w.get("severity") == "critical"),
                    "warning":  sum(1 for w in warnings if w.get("severity") == "warning"),
                    "info":     sum(1 for w in warnings if w.get("severity") == "info"),
                },
                "auto_remediated_count": len(auto_remediated),
            },
            indent=2, ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # ------------------------------------------------------------------
    # Append to audit log (keep last 90 runs)
    # ------------------------------------------------------------------
    log_path = output_dir / "sentinel_log.json"
    log_entries: list = []
    if log_path.exists():
        try:
            log_entries = json.loads(log_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    log_entries.append({
        "run_ts":                   run_ts,
        "warning_count":            len(warnings),
        "critical_count":           sum(1 for w in warnings if w.get("severity") == "critical"),
        "auto_remediated_count":    len(auto_remediated),
        "warnings_summary": [
            {
                "type":     w["type"],
                "severity": w["severity"],
                "release":  w.get("ipp_release", w.get("fix_version", "")),
            }
            for w in warnings
        ],
        "auto_remediated_summary": [
            {
                "ipp_release":     r["ipp_release"],
                "old_fix_version": r["old_fix_version"],
                "new_fix_version": r["new_fix_version"],
                "confidence":      r["confidence"],
            }
            for r in auto_remediated
        ],
    })
    log_path.write_text(
        json.dumps(log_entries[-90:], indent=2),
        encoding="utf-8",
    )

    if verbose:
        _print_summary(warnings, auto_remediated, proposed_not_applied, drift_path)

    return warnings


# ---------------------------------------------------------------------------
# Console summary
# ---------------------------------------------------------------------------

def _print_summary(
    warnings: list,
    auto_remediated: list,
    proposed_not_applied: list,
    output: Path,
) -> None:
    crit = [w for w in warnings if w.get("severity") == "critical"]
    warn = [w for w in warnings if w.get("severity") == "warning"]
    info = [w for w in warnings if w.get("severity") == "info"]

    # Print auto-remediation results first
    if auto_remediated:
        print(f"\n  [sentinel] ✅ Auto-remediated {len(auto_remediated)} ORPHANED_MAPPING finding(s):")
        for r in auto_remediated:
            print(f"  ╠─ REMEDIATED  {r['ipp_release']}")
            print(f"  ║  '{r['old_fix_version']}' → '{r['new_fix_version']}' "
                  f"(confidence {r['confidence']:.0%})")
            print("  ║  DB + JSON updated.  mapping_change_log row written.")

    if proposed_not_applied:
        print(f"\n  [sentinel] ⚠  {len(proposed_not_applied)} finding(s) below confidence threshold — human review needed:")
        for p in proposed_not_applied:
            if p.get("reason") == "no_candidate":
                print(f"  ╠─ NEEDS REVIEW  {p['ipp_release']}  (no candidate found)")
            else:
                print(f"  ╠─ NEEDS REVIEW  {p['ipp_release']}")
                print(f"  ║  Best candidate: '{p.get('best_candidate')}' "
                      f"({p.get('confidence', 0):.0%} < {p.get('threshold', 0):.0%} threshold)")

    total = len(warnings)
    if total == 0 and not auto_remediated:
        print("  [sentinel] ✓ All release mappings healthy — no drift detected.")
        print(f"  [sentinel] Written → {output}")
        return

    if total > 0:
        print(f"\n  [sentinel] {total} remaining finding(s) — "
              f"{len(crit)} critical / {len(warn)} warning / {len(info)} info")

        for w in crit:
            rel = w.get("ipp_release", w.get("fix_version", "?"))
            print(f"  ╔═ CRITICAL  {w['type']}  [{rel}]")
            print(f"  ║  {w['message']}")
            print(f"  ║  → {w['action']}")
            if w.get("candidates"):
                tops = w["candidates"][:2]
                print("  ║  Candidates: " + ", ".join(
                    f"{c['fix_version']} ({c['issue_count']} issues, {c['similarity']:.0%} match)"
                    for c in tops
                ))
        for w in warn:
            rel = w.get("ipp_release", w.get("fix_version", "?"))
            print(f"  ╠─ WARNING   {w['type']}  [{rel}]")
            print(f"  ║  {w['message'][:140]}")
        for w in info:
            print(f"  ╠─ INFO      {w['type']}")
            print(f"  ║  {w['message'][:140]}")

    print(f"  ╚═ Written → {output}")


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _find_db(root: Path) -> Optional[Path]:
    candidates = [
        root / "shared" / "db" / "reporting.db",
        root.parent / "shared" / "db" / "reporting.db",
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def _find_cfg(root: Path) -> dict:
    candidates = [
        root / "exec_report" / "config" / "exec_report_config.json",
        root.parent / "exec_report" / "config" / "exec_report_config.json",
        Path(__file__).parent.parent / "config" / "exec_report_config.json",
    ]
    for c in candidates:
        if c.exists():
            try:
                return json.loads(c.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description="BIOS Release Sentinel — detects JIRA fix version drift and naming shifts."
    )
    ap.add_argument("--root",  type=Path, default=None, help="Reporting/ root directory")
    ap.add_argument("--db",    type=Path, default=None, help="Path to reporting.db")
    ap.add_argument("--out",   type=Path, default=None, help="Output directory for JSON files")
    ap.add_argument("--quiet", action="store_true",     help="Suppress console output")
    ap.add_argument(
        "--no-auto-remediate",
        dest="auto_remediate",
        action="store_false",
        default=True,
        help="Disable auto-remediation of ORPHANED_MAPPING findings (dry-run / inspection mode).",
    )
    ap.add_argument(
        "--confidence-threshold",
        dest="confidence_threshold",
        type=float,
        default=0.80,
        help=(
            "Minimum similarity score (0–1) for auto-remediation. "
            "Findings below this threshold are flagged but not applied. "
            "Default: 0.80."
        ),
    )
    args = ap.parse_args()

    script_dir = Path(__file__).parent                 # scripts/
    root       = args.root or script_dir.parent.parent  # → exec_report/ → Reporting/

    db_path = args.db or _find_db(root)
    if not db_path or not db_path.exists():
        print("ERROR: reporting.db not found. Pass --db <path>", file=sys.stderr)
        sys.exit(1)

    cfg     = _find_cfg(root)
    out_dir = args.out or root / "exec_report" / "outputs" / "release_pages"

    warnings = run_sentinel(
        db_path,
        cfg,
        out_dir,
        verbose=not args.quiet,
        auto_remediate=args.auto_remediate,
        confidence_threshold=args.confidence_threshold,
        reporting_root=root,
    )

    crit_count = sum(1 for w in warnings if w.get("severity") == "critical")
    sys.exit(1 if crit_count > 0 else 0)
