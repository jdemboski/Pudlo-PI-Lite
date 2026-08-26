"""release_normalizer.py — Cross-source IPP release → JIRA fix version mapping.

This module provides:
  - Deterministic normalization rules (e.g. "Q3 Aug 2026" → "2026.Q3.Aug")
  - A static lookup table (release_mapping.json) for known values including
    no-match and label-only entries
  - DB sync: upserts the release_mapping table in reporting.db and surfaces
    any new unrecognized IPP release values as hygiene findings

Intended callers
----------------
  ss_pipeline.py   — after every IPP ingest run
  qualify_progress.py — as the join key for cross-source qualification (Step 6)
"""

import json
import os
import re
import sqlite3
from typing import Optional

# ---------------------------------------------------------------------------
# Month abbreviation table (as used in JIRA fix version names)
# ---------------------------------------------------------------------------
_MONTH_ABBR: dict = {
    "january":   "Jan", "february": "Feb", "march":    "Mar",
    "april":     "Apr", "may":       "May", "june":     "Jun",
    "july":      "Jul", "august":   "Aug", "september":"Sep",
    "october":   "Oct", "november": "Nov", "december": "Dec",
    # Short forms already in JIRA convention
    "jan": "Jan", "feb": "Feb", "mar": "Mar", "apr": "Apr",
    "jun": "Jun", "jul": "Jul", "aug": "Aug", "sep": "Sep",
    "oct": "Oct", "nov": "Nov", "dec": "Dec",
}

_QUARTERLY_RE = re.compile(r"^Q([1-4])\s+(\w+)\s+(\d{4})$", re.IGNORECASE)
_MONTHLY_RE   = re.compile(r"^(\w+)\s+(\d{4})$", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Normalization rules
# ---------------------------------------------------------------------------

def _try_quarterly(ipp_release: str) -> Optional[str]:
    """Try to match 'Q[n] MonthName YYYY' and return 'YYYY.Q[n].Mon3', or None."""
    m = _QUARTERLY_RE.match(ipp_release.strip())
    if not m:
        return None
    q, month_raw, year = m.group(1), m.group(2).lower(), m.group(3)
    abbr = _MONTH_ABBR.get(month_raw)
    if not abbr:
        return None
    return f"{year}.Q{q}.{abbr}"


def _try_monthly(ipp_release: str) -> Optional[str]:
    """Try to match 'MonthName YYYY' and return 'YYYY.Mon3', or None."""
    m = _MONTHLY_RE.match(ipp_release.strip())
    if not m:
        return None
    month_raw, year = m.group(1).lower(), m.group(2)
    abbr = _MONTH_ABBR.get(month_raw)
    if not abbr:
        return None
    return f"{year}.{abbr}"


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------

def load_release_mapping_config(reporting_root: str) -> dict:
    """Load the release_mapping.json from Reporting/shared/config/.

    Args:
        reporting_root: the Reporting/ directory (parent of JIRA/, Smartsheet/, shared/)
    """
    path = os.path.join(reporting_root, "shared", "config", "release_mapping.json")
    if not os.path.exists(path):
        raise RuntimeError(f"release_mapping.json not found at: {path}")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _build_static_lookup(mapping_cfg: dict) -> dict:
    """Return {ipp_release: {jira_fix_version, match_type, notes}} from config."""
    return {
        m["ipp_release"]: {
            "jira_fix_version": m.get("jira_fix_version"),
            "match_type":       m.get("match_type", "no_match"),
            "notes":            m.get("notes", ""),
        }
        for m in mapping_cfg.get("mappings", [])
    }


# ---------------------------------------------------------------------------
# Core normalisation function
# ---------------------------------------------------------------------------

def normalize_ipp_release(ipp_release: str, mapping_cfg: dict) -> dict:
    """Resolve an IPP release string to its JIRA fix version (or None).

    Resolution order:
      1. Static lookup table (release_mapping.json) — handles known values
         including explicit no_match and label_only entries.
      2. Normalization rules — quarterly then monthly patterns.
      3. Unrecognized — returns match_type='unrecognized' for hygiene flagging.

    Returns a dict:
        {
            "ipp_release":     str,
            "jira_fix_version": str | None,
            "match_type":      "auto" | "no_match" | "label_only" | "unrecognized",
            "notes":           str,
            "rule_applied":    str | None,   # name of normalization rule, if used
        }
    """
    release = (ipp_release or "").strip()
    static  = _build_static_lookup(mapping_cfg)

    # 1. Static lookup (exact match, case-sensitive — IPP values are canonical)
    if release in static:
        entry = static[release]
        return {
            "ipp_release":      release,
            "jira_fix_version": entry["jira_fix_version"],
            "match_type":       entry["match_type"],
            "notes":            entry["notes"],
            "rule_applied":     None,
        }

    # 2. Normalization rules
    normalized = _try_quarterly(release) or _try_monthly(release)
    if normalized:
        rule = "quarterly" if _try_quarterly(release) else "monthly"
        return {
            "ipp_release":      release,
            "jira_fix_version": normalized,
            "match_type":       "auto",
            "notes":            f"Auto-normalized via '{rule}' rule.",
            "rule_applied":     rule,
        }

    # 3. Unrecognized — surface as hygiene finding
    return {
        "ipp_release":      release,
        "jira_fix_version": None,
        "match_type":       "unrecognized",
        "notes":            (
            "IPP release value not in static mapping table and does not match "
            "any normalization rule.  Add to release_mapping.json to resolve."
        ),
        "rule_applied":     None,
    }


def normalize_many(ipp_releases: list, mapping_cfg: dict) -> list:
    """Normalize a list of IPP release strings. Returns list of result dicts."""
    seen: set = set()
    results = []
    for r in ipp_releases:
        r = (r or "").strip()
        if r and r not in seen:
            seen.add(r)
            results.append(normalize_ipp_release(r, mapping_cfg))
    return results


# ---------------------------------------------------------------------------
# DB schema
# ---------------------------------------------------------------------------

_RM_SCHEMA_VERSION = "rm_1.0.0"


def init_release_mapping_db(conn: sqlite3.Connection) -> None:
    """Create release mapping tables if they don't exist (additive only)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS release_mapping (
            ipp_release         TEXT PRIMARY KEY,
            jira_fix_version    TEXT,
            match_type          TEXT NOT NULL,
            notes               TEXT,
            rule_applied        TEXT,
            first_seen_utc      TEXT NOT NULL,
            last_verified_utc   TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS release_mapping_hygiene (
            finding_id      INTEGER PRIMARY KEY AUTOINCREMENT,
            ipp_release     TEXT    NOT NULL,
            batch_id        INTEGER,
            finding_type    TEXT    NOT NULL,
            notes           TEXT,
            found_utc       TEXT    NOT NULL,
            resolved_utc    TEXT
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rm_hygiene_release "
        "ON release_mapping_hygiene (ipp_release);"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version "
        "(version TEXT PRIMARY KEY, applied_utc TEXT NOT NULL);"
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_version (version, applied_utc) "
        "VALUES (?, datetime('now'));",
        (_RM_SCHEMA_VERSION,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# DB sync
# ---------------------------------------------------------------------------

def sync_release_mapping(
    conn: sqlite3.Connection,
    ipp_releases: list,
    mapping_cfg: dict,
    batch_id: Optional[int] = None,
) -> dict:
    """Normalise all IPP release values and sync the release_mapping table.

    For each unique IPP release:
      - If already in the table with the same match_type and jira_fix_version:
            update last_verified_utc only.
      - Otherwise: upsert with full resolution result.
      - If match_type == 'unrecognized': insert a hygiene finding (once per
            release — skip if an unresolved finding already exists).

    Returns a summary dict with counts by match_type and a list of any new
    hygiene findings raised.
    """
    init_release_mapping_db(conn)
    results = normalize_many(ipp_releases, mapping_cfg)

    summary: dict = {
        "total":        len(results),
        "auto":         0,
        "no_match":     0,
        "label_only":   0,
        "unrecognized": 0,
        "new_hygiene_findings": [],
    }

    for r in results:
        match_type = r["match_type"]
        summary[match_type] = summary.get(match_type, 0) + 1

        conn.execute(
            """
            INSERT INTO release_mapping
                (ipp_release, jira_fix_version, match_type, notes,
                 rule_applied, first_seen_utc, last_verified_utc)
            VALUES (?, ?, ?, ?, ?, datetime('now'), datetime('now'))
            ON CONFLICT(ipp_release) DO UPDATE SET
                jira_fix_version  = excluded.jira_fix_version,
                match_type        = excluded.match_type,
                notes             = excluded.notes,
                rule_applied      = excluded.rule_applied,
                last_verified_utc = datetime('now');
            """,
            (
                r["ipp_release"],
                r["jira_fix_version"],
                match_type,
                r["notes"],
                r["rule_applied"],
            ),
        )

        # Surface unrecognized values as hygiene findings (one open finding per release)
        if match_type == "unrecognized":
            existing_open = conn.execute(
                "SELECT finding_id FROM release_mapping_hygiene "
                "WHERE ipp_release = ? AND resolved_utc IS NULL",
                (r["ipp_release"],),
            ).fetchone()
            if not existing_open:
                conn.execute(
                    "INSERT INTO release_mapping_hygiene "
                    "(ipp_release, batch_id, finding_type, notes, found_utc) "
                    "VALUES (?, ?, 'unrecognized_release', ?, datetime('now'))",
                    (r["ipp_release"], batch_id, r["notes"]),
                )
                summary["new_hygiene_findings"].append(r["ipp_release"])

    conn.commit()
    return summary


# ---------------------------------------------------------------------------
# Full-JSON sync (all mappings, not just encountered-in-batch releases)
# ---------------------------------------------------------------------------

def sync_all_from_json(
    conn: sqlite3.Connection,
    reporting_root: str,
) -> dict:
    """Upsert EVERY entry in release_mapping.json into the DB unconditionally.

    Unlike sync_release_mapping(), which only processes IPP releases encountered
    in the current Smartsheet batch, this function walks all JSON entries and
    applies them — ensuring that manual edits to release_mapping.json always
    propagate to the DB on the very next pipeline run, even if the affected
    release isn't in the current Smartsheet extract.

    Called at the start of cs_jira_enrichment.py so that by the time the
    sentinel runs (order 6), the DB reflects the current JSON state.

    Returns a summary dict:
        {total, upserted, skipped_null_fv, errors: [...]}
    """
    mapping_cfg = load_release_mapping_config(reporting_root)
    init_release_mapping_db(conn)

    mappings = mapping_cfg.get("mappings", [])
    total       = len(mappings)
    upserted    = 0
    skipped_null = 0
    errors: list = []

    for entry in mappings:
        ipp  = (entry.get("ipp_release") or "").strip()
        if not ipp:
            continue

        jira_fv    = entry.get("jira_fix_version")   # may be None
        match_type = entry.get("match_type", "auto")
        notes      = entry.get("notes", "") or ""

        # Derive rule_applied from match_type (no_match / label_only / manual_override
        # are explicit; auto entries may or may not have been auto-normalized).
        rule_applied = None
        if match_type == "auto" and jira_fv:
            # Detect which normalization rule would have produced this value
            if _try_quarterly(ipp):
                rule_applied = "quarterly"
            elif _try_monthly(ipp):
                rule_applied = "monthly"
            # else it came from the static lookup — rule_applied stays None

        try:
            conn.execute(
                """
                INSERT INTO release_mapping
                    (ipp_release, jira_fix_version, match_type, notes,
                     rule_applied, first_seen_utc, last_verified_utc)
                VALUES (?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(ipp_release) DO UPDATE SET
                    jira_fix_version  = excluded.jira_fix_version,
                    match_type        = excluded.match_type,
                    notes             = excluded.notes,
                    rule_applied      = excluded.rule_applied,
                    last_verified_utc = datetime('now');
                """,
                (ipp, jira_fv, match_type, notes, rule_applied),
            )
            if jira_fv is None:
                skipped_null += 1
            else:
                upserted += 1
        except Exception as exc:
            errors.append({"ipp_release": ipp, "error": str(exc)})

    conn.commit()
    return {
        "total":        total,
        "upserted":     upserted,
        "skipped_null_fv": skipped_null,
        "errors":       errors,
    }


# ---------------------------------------------------------------------------
# Reporting helpers
# ---------------------------------------------------------------------------

def get_mapping_summary(conn: sqlite3.Connection) -> dict:
    """Return a structured summary of the current release_mapping table."""
    rows = conn.execute(
        "SELECT ipp_release, jira_fix_version, match_type, notes, last_verified_utc "
        "FROM release_mapping ORDER BY match_type, ipp_release"
    ).fetchall()

    by_type: dict = {}
    for ipp, jira_fv, match_type, notes, verified in rows:
        by_type.setdefault(match_type, []).append({
            "ipp_release":      ipp,
            "jira_fix_version": jira_fv,
            "notes":            notes,
            "last_verified_utc": verified,
        })

    open_hygiene = conn.execute(
        "SELECT ipp_release, found_utc, notes "
        "FROM release_mapping_hygiene "
        "WHERE resolved_utc IS NULL "
        "ORDER BY found_utc DESC"
    ).fetchall()

    return {
        "total_mapped":       len(rows),
        "by_match_type":      {k: len(v) for k, v in by_type.items()},
        "mappings":           by_type,
        "open_hygiene_count": len(open_hygiene),
        "open_hygiene":       [
            {"ipp_release": r, "found_utc": f, "notes": n}
            for r, f, n in open_hygiene
        ],
    }
