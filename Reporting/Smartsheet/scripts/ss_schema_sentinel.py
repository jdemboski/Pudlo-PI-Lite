"""ss_schema_sentinel.py — Structural change detection for the IPP pipeline.

Computes per-extract fingerprints, diffs consecutive fingerprints, scores
column rename confidence, classifies changes into AUTO_HEAL / ACKNOWLEDGE /
SHOW_STOPPER tiers, and renders plain-language explanations for the
Data Provenance Panel.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
from difflib import SequenceMatcher
from typing import Optional

# ---------------------------------------------------------------------------
# Fingerprint generation
# ---------------------------------------------------------------------------

def compute_column_signature(values: list) -> dict:
    """Compute a structural fingerprint for one column's value distribution.

    Returns dict with keys: unique_hash, value_count, unique_count, stored_unique.
    stored_unique holds up to 50 sorted unique non-empty values for overlap scoring.
    """
    non_empty = [str(v).strip() for v in values if str(v).strip()]
    unique_vals = sorted(set(non_empty))
    unique_hash = hashlib.sha256(
        json.dumps(unique_vals, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {
        "unique_hash":   unique_hash,
        "value_count":   len(non_empty),
        "unique_count":  len(unique_vals),
        "stored_unique": unique_vals[:50],
    }


def compute_fingerprint(extract_path: str, col_map: dict) -> dict:
    """Read a CSV extract and produce a structural fingerprint dict.

    Args:
        extract_path: Absolute path to the extract CSV.
        col_map:      Column-mapping dict from the engagement config
                      (e.g. {"release": "Release", "depth": "Depth"}).

    Returns a fingerprint dict — see Global Constraints in the plan for
    all keys.  purge_count is 0 here; backfilled by ss_pipeline after
    purge_absent_rows() runs.
    """
    with open(extract_path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        headers = list(reader.fieldnames or [])
        rows = list(reader)

    # Collect per-column value lists
    col_values: dict = {h: [] for h in headers}
    for row in rows:
        for h in headers:
            col_values[h].append(row.get(h, ""))

    col_signatures = {h: compute_column_signature(col_values[h]) for h in headers}

    # Release set + per-release counts
    release_col = col_map.get("release", "Release")
    release_counts: dict = {}
    for v in col_values.get(release_col, []):
        v = v.strip()
        if v:
            release_counts[v] = release_counts.get(v, 0) + 1
    release_set = sorted(release_counts)

    # Depth distribution
    depth_col = col_map.get("depth", "Depth")
    depth_dist: dict = {}
    for v in col_values.get(depth_col, []):
        v = v.strip()
        if v:
            depth_dist[v] = depth_dist.get(v, 0) + 1

    return {
        "column_names":       headers,
        "column_signatures":  col_signatures,
        "release_set":        release_set,
        "release_counts":     release_counts,
        "row_count":          len(rows),
        "live_row_count":     len(rows),
        "purge_count":        0,
        "depth_distribution": depth_dist,
        "orphan_pct":         0.0,  # Not yet computed here; hierarchy_change detection requires post-upsert DB query
    }


# ---------------------------------------------------------------------------
# Impact registry
# ---------------------------------------------------------------------------

def load_impact_registry(config_dir: str) -> dict:
    """Load impact_registry.json from config_dir.

    Returns {"field_impacts": {...}, "change_type_impacts": {...}}.
    Falls back to empty dicts if file missing.
    """
    path = os.path.join(config_dir, "impact_registry.json")
    if not os.path.exists(path):
        return {"field_impacts": {}, "change_type_impacts": {}}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Confidence scoring
# ---------------------------------------------------------------------------

def name_similarity(a: str, b: str) -> float:
    """Normalized edit-distance similarity between two column name strings."""
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def value_overlap(sig_a: dict, sig_b: dict) -> float:
    """Jaccard similarity of unique value sets.

    If both signatures have identical unique_hash, returns 1.0 without
    loading stored_unique (fast path for identical columns).
    """
    if sig_a.get("unique_hash") == sig_b.get("unique_hash"):
        return 1.0
    vals_a = set(sig_a.get("stored_unique", []))
    vals_b = set(sig_b.get("stored_unique", []))
    if not vals_a and not vals_b:
        return 1.0
    if not vals_a or not vals_b:
        return 0.0
    intersection = len(vals_a & vals_b)
    union = len(vals_a | vals_b)
    return intersection / union


def confidence_score(name_sim: float, val_overlap: float) -> float:
    """Combined rename confidence: 0.35 * name_sim + 0.65 * val_overlap."""
    return 0.35 * name_sim + 0.65 * val_overlap


# ---------------------------------------------------------------------------
# Column diff
# ---------------------------------------------------------------------------

def diff_columns(prev_fp: dict, curr_fp: dict, col_map: dict) -> list:
    """Detect column-level changes between two fingerprints.

    col_map is the engagement column mapping dict {internal_field: sheet_col}.
    mapped_cols is derived from col_map values — these columns are critical
    because they feed report fields.

    Returns a list of change dicts with keys:
        change_type, impact_class, confidence_score, old_value, new_value,
        is_mapped, details
    """
    prev_cols = set(prev_fp["column_names"])
    curr_cols = set(curr_fp["column_names"])
    prev_sigs = prev_fp["column_signatures"]
    curr_sigs = curr_fp["column_signatures"]
    mapped_cols = set(col_map.values())

    removed = prev_cols - curr_cols
    added   = curr_cols - prev_cols
    changes = []
    matched_removed: set = set()
    matched_added:   set = set()

    for old_col in sorted(removed):
        best_score  = 0.0
        best_new    = None
        for new_col in sorted(added):
            if new_col in matched_added:
                continue
            n_sim  = name_similarity(old_col, new_col)
            v_ovlp = value_overlap(
                prev_sigs.get(old_col, {}), curr_sigs.get(new_col, {})
            )
            score = confidence_score(n_sim, v_ovlp)
            if score > best_score:
                best_score = score
                best_new   = new_col

        if best_new and best_score >= 0.55:
            impact = "AUTO_HEAL" if best_score >= 0.80 else "ACKNOWLEDGE"
            n_sim  = name_similarity(old_col, best_new)
            v_ovlp = value_overlap(
                prev_sigs.get(old_col, {}), curr_sigs.get(best_new, {})
            )
            changes.append({
                "change_type":      "column_renamed",
                "impact_class":     impact,
                "confidence_score": round(best_score, 4),
                "old_value":        old_col,
                "new_value":        best_new,
                "is_mapped":        old_col in mapped_cols,
                "details": {
                    "name_similarity": round(n_sim, 4),
                    "value_overlap":   round(v_ovlp, 4),
                },
            })
            matched_removed.add(old_col)
            matched_added.add(best_new)
        elif old_col in mapped_cols:
            changes.append({
                "change_type":      "column_removed",
                "impact_class":     "SHOW_STOPPER",
                "confidence_score": None,
                "old_value":        old_col,
                "new_value":        None,
                "is_mapped":        True,
                "details":          {"reason": "no rename candidate found"},
            })
            matched_removed.add(old_col)

    for new_col in sorted(added - matched_added):
        changes.append({
            "change_type":      "column_added",
            "impact_class":     "AUTO_HEAL",
            "confidence_score": None,
            "old_value":        None,
            "new_value":        new_col,
            "is_mapped":        False,
            "details":          {},
        })

    return changes


# ---------------------------------------------------------------------------
# Structural change detection
# ---------------------------------------------------------------------------

def diff_structural(
    prev_fp: dict,
    curr_fp: dict,
    purge_count: int,
    thresholds: dict,
) -> list:
    """Detect release-level and mass structural changes.

    thresholds keys: ack_purge (0.15), mass_purge (0.30), orphan_jump (0.20).
    purge_count is passed in from purge_absent_rows() — not available in the
    fingerprint at diff time.
    """
    ack_purge_t   = thresholds.get("ack_purge",   0.15)
    mass_purge_t  = thresholds.get("mass_purge",  0.30)
    orphan_jump_t = thresholds.get("orphan_jump", 0.20)

    prev_live = max(prev_fp.get("live_row_count", 1), 1)
    purge_pct = purge_count / prev_live

    prev_release_counts = prev_fp.get("release_counts", {})
    curr_release_counts = curr_fp.get("release_counts", {})
    prev_releases = set(prev_fp.get("release_set", []))
    curr_releases = set(curr_fp.get("release_set", []))

    removed_releases = prev_releases - curr_releases
    added_releases   = curr_releases - prev_releases

    changes = []
    matched_old: set = set()
    matched_new: set = set()

    # Release shift heuristic: old count within 25% of new count
    for old_rel in sorted(removed_releases):
        old_count = prev_release_counts.get(old_rel, 0)
        for new_rel in sorted(added_releases):
            if new_rel in matched_new:
                continue
            new_count = curr_release_counts.get(new_rel, 0)
            if old_count > 0 and abs(new_count - old_count) / old_count <= 0.25:
                changes.append({
                    "change_type":      "release_shifted",
                    "impact_class":     "ACKNOWLEDGE",
                    "confidence_score": None,
                    "old_value":        old_rel,
                    "new_value":        new_rel,
                    "is_mapped":        False,
                    "details": {
                        "old_count":   old_count,
                        "new_count":   new_count,
                        "purge_count": purge_count,
                        "purge_pct":   round(purge_pct * 100, 1),
                    },
                })
                matched_old.add(old_rel)
                matched_new.add(new_rel)
                break

    # Releases removed with no shift match
    for old_rel in sorted(removed_releases - matched_old):
        if purge_pct >= mass_purge_t:
            impact = "SHOW_STOPPER"
        elif purge_pct >= ack_purge_t:
            impact = "ACKNOWLEDGE"
        else:
            continue  # small purge — normal operation, no event needed
        changes.append({
            "change_type":      "mass_purge",
            "impact_class":     impact,
            "confidence_score": None,
            "old_value":        old_rel,
            "new_value":        None,
            "is_mapped":        False,
            "details": {
                "purge_count": purge_count,
                "purge_pct":   round(purge_pct * 100, 1),
                "prev_live":   prev_live,
            },
        })

    # Orphan rate jump
    prev_orphan = prev_fp.get("orphan_pct", 0.0)
    curr_orphan = curr_fp.get("orphan_pct", 0.0)
    if curr_orphan - prev_orphan > orphan_jump_t:
        changes.append({
            "change_type":      "hierarchy_change",
            "impact_class":     "ACKNOWLEDGE",
            "confidence_score": None,
            "old_value":        f"{round(prev_orphan * 100, 1)}% orphan rate",
            "new_value":        f"{round(curr_orphan * 100, 1)}% orphan rate",
            "is_mapped":        False,
            "details": {
                "prev_orphan_pct": prev_orphan,
                "curr_orphan_pct": curr_orphan,
            },
        })

    return changes


# ---------------------------------------------------------------------------
# Plain-language explanation engine
# ---------------------------------------------------------------------------

# Reverse-lookup: change_type → which internal field(s) are relevant
_CHANGE_TYPE_FIELD_MAP = {
    "release_shifted":  "release",
    "mass_purge":       "release",
    "column_renamed":   None,   # use old_value → match against col_map values
    "column_removed":   None,
    "column_added":     None,
    "hierarchy_change": "depth",
}


def get_affected_reports(
    change_type: str,
    internal_field: Optional[str],
    registry: dict,
) -> list:
    """Return list of report names affected by this change type + field.

    Falls back to registry["change_type_impacts"][change_type] (wrapped in a
    list) if the internal_field is absent or not found in field_impacts.
    """
    field_impacts  = registry.get("field_impacts", {})
    change_impacts = registry.get("change_type_impacts", {})

    if internal_field and internal_field in field_impacts:
        return list(field_impacts[internal_field])
    if change_type in change_impacts:
        return [change_impacts[change_type]]
    return []


def _col_to_internal_field(sheet_col: str, col_map: dict) -> Optional[str]:
    """Reverse-lookup: sheet column title → internal field name."""
    for field, col in col_map.items():
        if col == sheet_col:
            return field
    return None


def build_plain_language(change: dict, prev_batch_date: str, registry: dict) -> str:
    """Render a PMO-safe plain-language explanation. No DB terms, no batch IDs."""
    ct   = change.get("change_type", "")
    old  = change.get("old_value") or ""
    new  = change.get("new_value") or ""
    det  = change.get("details", {})
    conf = change.get("confidence_score")
    pct  = f"{round(conf * 100)}%" if conf is not None else "unknown"

    if ct == "release_shifted":
        old_count = det.get("old_count", 0)
        new_count = det.get("new_count", 0)
        return (
            f'"{old}" was last seen in the {prev_batch_date} data pull '
            f"({old_count:,} rows). In today's pull, those rows are gone and "
            f'"{new}" grew by a similar count '
            f"({old_count:,} → {new_count:,} rows). "
            f"This pattern strongly suggests a release rename or date shift in "
            f'Smartsheet. All release-filtered reports now reflect "{new}".'
        )

    if ct == "mass_purge":
        purge_count = det.get("purge_count", 0)
        purge_pct   = det.get("purge_pct", 0)
        return (
            f"{purge_count:,} rows ({purge_pct}% of the sheet) were removed in "
            f"today's data pull. They are no longer present in Smartsheet. "
            f"This is a large structural change — confirm with the IPP "
            f"owner before acknowledging."
        )

    if ct == "column_renamed":
        impact = change.get("impact_class", "")
        if impact == "AUTO_HEAL":
            return (
                f'The Smartsheet column "{old}" was renamed to "{new}". '
                f"The underlying data is unchanged (confidence: {pct}). "
                f"The mapping was updated automatically — no action needed."
            )
        return (
            f'The Smartsheet column "{old}" may have been renamed to '
            f'"{new}" (confidence: {pct}). The data appears similar but not '
            f"identical. Review before confirming — if incorrect, the "
            f"original mapping can be restored."
        )

    if ct == "column_removed":
        return (
            f'The Smartsheet column "{old}" is no longer present in the sheet. '
            f"Last-known values are being carried forward to preserve report "
            f"integrity, but new data for this field is unavailable until the "
            f"column is restored or remapped."
        )

    if ct == "column_added":
        return (
            f'A new Smartsheet column "{new}" was detected. It is not currently '
            f"mapped to any report field. If this data should appear in reports, "
            f"ask your platform operator to wire it up."
        )

    if ct == "hierarchy_change":
        return (
            f"A significant number of rows lost their parent reference in today's "
            f"pull ({old} → {new}). This may indicate a hierarchy "
            f"restructuring in Smartsheet. Affected rows will appear under their "
            f"release but without milestone grouping."
        )

    return f"Structural change detected: {ct}."


# ---------------------------------------------------------------------------
# Top-level sentinel orchestration
# ---------------------------------------------------------------------------

def run_sentinel(
    prev_fp: Optional[dict],
    curr_fp: dict,
    col_map: dict,
    purge_count: int,
    thresholds: dict,
    impact_registry: dict,
    prev_batch_date: str,
) -> list:
    """Diff two fingerprints and return fully-formed change event dicts.

    Returns [] on first run (prev_fp is None) — caller writes baseline only.

    Each returned dict includes all fields needed to INSERT into ss_change_ledger:
        change_type, impact_class, confidence_score, old_value, new_value,
        is_mapped, details, plain_language_text, affected_reports, status
    """
    if prev_fp is None:
        return []

    col_changes    = diff_columns(prev_fp, curr_fp, col_map)
    struct_changes = diff_structural(prev_fp, curr_fp, purge_count, thresholds)
    all_changes    = col_changes + struct_changes

    result = []
    for c in all_changes:
        # Resolve internal_field for impact lookup
        if c["change_type"] in ("column_renamed", "column_removed"):
            old_col        = c.get("old_value", "")
            internal_field = _col_to_internal_field(old_col, col_map)
        else:
            internal_field = _CHANGE_TYPE_FIELD_MAP.get(c["change_type"])

        affected = get_affected_reports(c["change_type"], internal_field, impact_registry)
        plain    = build_plain_language(c, prev_batch_date, impact_registry)
        status   = "auto_healed" if c["impact_class"] == "AUTO_HEAL" else "pending_ack"

        result.append({
            **c,
            "plain_language_text": plain,
            "affected_reports":    affected,
            "status":              status,
        })

    return result
