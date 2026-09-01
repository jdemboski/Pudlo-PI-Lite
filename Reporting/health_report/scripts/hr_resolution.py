"""hr_resolution.py — Anchor resolution and manifest cache for health_report.

Separates fuzzy-ish anchor resolution from deterministic retrieval. Resolution
proposes concrete source values once, persists them, and lets the rest of the
pipeline work only from confirmed manifest values.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

_HR_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPORTING_ROOT = _HR_SCRIPTS_DIR.parents[1]
_SHARED_SCRIPTS_DIR = str(_REPORTING_ROOT / "shared" / "scripts")
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)

try:
    from release_normalizer import load_release_mapping_config
except ImportError:  # pragma: no cover - unit tests bootstrap sys.path directly
    load_release_mapping_config = None

_SCRIPT_NAME = "hr_resolution"

_DEFAULT_FIELD_MAP = {
    "ipp": {
        "release": "release",
        "team": "team_responsible",
    },
    "jira": {
        "fix_version": "fix_version_name",
        "issue_type": "issue_type",
        "status": "status",
        "priority": "priority",
        "updated_at": "updated_at",
        "due_date": "due_date",
        "resolved_at": "resolved_at",
        "business_unit": "Custom field (Business Unit)",
    },
    "raid": {
        "scope_fields": ["fix_version_name", "business_unit"],
        "type": "issue_type",
        "status": "status",
        "priority": "priority",
        "freshness": "updated_at",
        "due_date": "due_date",
    },
}


def _normalize_text(value: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else " " for ch in str(value or "")).strip()


def _tokenize(value: str) -> set[str]:
    ignored = {"release", "releases", "deployment", "update", "updates", "program", "health"}
    return {token for token in _normalize_text(value).split() if token and token not in ignored}


def _is_release_anchor(anchor: str) -> bool:
    tokens = _tokenize(anchor)
    months = {"january","february","march","april","may","june","july","august","september","october","november","december",
              "jan","feb","mar","apr","jun","jul","aug","sep","oct","nov","dec"}
    has_time_marker = any(token.startswith("q") and token[1:].isdigit() for token in tokens) or any(token.isdigit() and len(token) == 4 for token in tokens)
    has_month = any(token in months for token in tokens)
    return has_month or has_time_marker


def _is_workstream_anchor(anchor: str, teams: list[str], business_units: list[str]) -> bool:
    anchor_norm = _normalize_text(anchor)
    if any(keyword in anchor_norm for keyword in ("workstream", "team", "business unit", "product")):
        return True
    known_values = teams + business_units
    return any(_normalize_text(value) == anchor_norm for value in known_values if value)


def _safe_anchor_id(anchor: str) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "_" for ch in str(anchor or ""))
    collapsed = "_".join(part for part in cleaned.split("_") if part)
    return collapsed or "anchor"


def _json_hash(payload) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _merge_field_map(cfg: dict) -> dict:
    merged = json.loads(json.dumps(_DEFAULT_FIELD_MAP))
    for section_name, overrides in (cfg.get("field_map") or {}).items():
        if isinstance(overrides, dict):
            merged.setdefault(section_name, {}).update(overrides)
    return merged


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _load_release_mapping_rows(conn: sqlite3.Connection, reporting_root: Path) -> list[dict]:
    rows: list[dict] = []
    if _table_exists(conn, "release_mapping"):
        for ipp_release, jira_fix_version, match_type in conn.execute(
            "SELECT ipp_release, jira_fix_version, match_type FROM release_mapping ORDER BY ipp_release"
        ).fetchall():
            rows.append(
                {
                    "ipp_release": ipp_release or "",
                    "jira_fix_version": jira_fix_version or "",
                    "match_type": match_type or "",
                }
            )
    if rows or load_release_mapping_config is None:
        return rows

    mapping_cfg = load_release_mapping_config(str(reporting_root))
    for entry in mapping_cfg.get("mappings", []):
        rows.append(
            {
                "ipp_release": entry.get("ipp_release", "") or "",
                "jira_fix_version": entry.get("jira_fix_version", "") or "",
                "match_type": entry.get("match_type", "") or "",
            }
        )
    return rows


def _load_source_catalog(conn: sqlite3.Connection, reporting_root: Path, cfg: dict) -> dict:
    field_map = _merge_field_map(cfg)
    business_unit_field = field_map["jira"]["business_unit"]

    ipp_releases: list[str] = []
    ipp_teams: list[str] = []
    if _table_exists(conn, "ss_ipp_row_current"):
        ipp_releases = [
            row[0]
            for row in conn.execute(
                """
                SELECT DISTINCT release
                FROM ss_ipp_row_current
                WHERE release IS NOT NULL
                  AND release != ''
                  AND COALESCE(archive, '') NOT IN ('Y', 'Yes', 'Pending')
                ORDER BY release
                """
            ).fetchall()
        ]
        ipp_teams = [
            row[0]
            for row in conn.execute(
                """
                SELECT DISTINCT team_responsible
                FROM ss_ipp_row_current
                WHERE team_responsible IS NOT NULL
                  AND team_responsible != ''
                  AND COALESCE(archive, '') NOT IN ('Y', 'Yes', 'Pending')
                ORDER BY team_responsible
                """
            ).fetchall()
        ]

    mapping_rows = _load_release_mapping_rows(conn, reporting_root)

    jira_fix_versions: list[str] = []
    if _table_exists(conn, "issue_fix_version"):
        jira_fix_versions = [
            row[0]
            for row in conn.execute(
                """
                SELECT DISTINCT fix_version_name
                FROM issue_fix_version
                WHERE fix_version_name IS NOT NULL AND fix_version_name != ''
                ORDER BY fix_version_name
                """
            ).fetchall()
        ]

    business_units: list[str] = []
    if _table_exists(conn, "issue_current"):
        seen = set()
        for (extras_json,) in conn.execute(
            "SELECT extras_json FROM issue_current WHERE extras_json IS NOT NULL AND extras_json != ''"
        ).fetchall():
            try:
                extras = json.loads(extras_json)
            except json.JSONDecodeError:
                continue
            value = str(extras.get(business_unit_field) or "").strip()
            if value and value not in seen:
                seen.add(value)
                business_units.append(value)
        business_units.sort()

    return {
        "field_map": field_map,
        "ipp_releases": ipp_releases,
        "ipp_teams": ipp_teams,
        "release_mapping": mapping_rows,
        "jira_fix_versions": jira_fix_versions,
        "business_units": business_units,
    }


def _score_anchor(anchor: str, candidate: str) -> tuple[float, list[str]]:
    anchor_clean = _normalize_text(anchor)
    candidate_clean = _normalize_text(candidate)
    anchor_tokens = _tokenize(anchor)
    candidate_tokens = _tokenize(candidate)
    evidence: list[str] = []

    if not candidate_clean:
        return 0.0, evidence
    if anchor_clean == candidate_clean:
        return 0.99, ["exact match"]
    if anchor_clean and anchor_clean in candidate_clean:
        return 0.9, ["anchor substring match"]
    if candidate_clean and candidate_clean in anchor_clean:
        return 0.86, ["candidate substring match"]

    overlap = anchor_tokens & candidate_tokens
    if not overlap:
        return 0.0, evidence

    union = anchor_tokens | candidate_tokens
    coverage = len(overlap) / max(len(anchor_tokens), 1)
    jaccard = len(overlap) / max(len(union), 1)
    score = round(min(0.84, 0.45 + (coverage * 0.25) + (jaccard * 0.14)), 2)
    evidence.append(f"token overlap: {', '.join(sorted(overlap))}")
    return score, evidence


def _rank_candidates(anchor: str, candidates: list[str]) -> list[dict]:
    ranked = []
    for candidate in sorted({value for value in candidates if str(value or "").strip()}):
        score, evidence = _score_anchor(anchor, candidate)
        if score > 0:
            ranked.append({"value": candidate, "confidence": score, "evidence": evidence})
    ranked.sort(key=lambda item: (-item["confidence"], item["value"]))
    return ranked


def _build_manifest(anchor: str, catalog: dict, cfg: dict) -> dict:
    threshold = float((cfg.get("resolution") or {}).get("confidence_threshold", 0.75))
    release_ranked = _rank_candidates(
        anchor,
        catalog["ipp_releases"] + [row["ipp_release"] for row in catalog["release_mapping"]],
    )
    team_ranked = _rank_candidates(anchor, catalog["ipp_teams"] + catalog["business_units"])

    release_best = release_ranked[0] if release_ranked else None
    team_best = team_ranked[0] if team_ranked else None
    prefer_release_scope = _is_release_anchor(anchor)
    explicit_workstream_scope = _is_workstream_anchor(anchor, catalog["ipp_teams"], catalog["business_units"])
    use_team_scope = bool(
        team_best
        and (
            explicit_workstream_scope
            or not release_best
            or (team_best["confidence"] > release_best["confidence"] and not prefer_release_scope)
        )
    )

    review_queue: list[dict] = []
    resolved: dict = {}
    source_kind = "team" if use_team_scope else "release"

    if use_team_scope and team_best:
        team_value = team_best["value"]
        resolved["ipp_milestones"] = {
            "match_on": [catalog["field_map"]["ipp"]["team"]],
            "values": [team_value],
            "confidence": team_best["confidence"],
            "evidence": team_best["evidence"],
            "source_kind": source_kind,
        }
        resolved["raid"] = {
            "match_on": ["business_unit"],
            "values": [team_value],
            "confidence": team_best["confidence"],
            "evidence": ["matched team/business-unit scope", *team_best["evidence"]],
            "source_kind": source_kind,
        }
        resolved["delivery"] = {
            "features": {
                "business_unit_in": [team_value],
                "confidence": team_best["confidence"],
                "evidence": team_best["evidence"],
            },
            "bugs": {
                "business_unit_in": [team_value],
                "confidence": team_best["confidence"],
                "evidence": team_best["evidence"],
            },
        }
    elif release_best:
        release_value = release_best["value"]
        mapped_fix_versions = sorted(
            {
                row["jira_fix_version"]
                for row in catalog["release_mapping"]
                if row["ipp_release"] == release_value and row["jira_fix_version"]
            }
        )
        resolved["ipp_milestones"] = {
            "match_on": [catalog["field_map"]["ipp"]["release"]],
            "values": [release_value],
            "confidence": release_best["confidence"],
            "evidence": release_best["evidence"],
            "source_kind": source_kind,
        }
        resolved["raid"] = {
            "match_on": ["fix_version_name"],
            "values": mapped_fix_versions,
            "confidence": release_best["confidence"],
            "evidence": ["derived from release mapping", *release_best["evidence"]],
            "source_kind": source_kind,
        }
        resolved["delivery"] = {
            "features": {
                "fix_version_in": mapped_fix_versions,
                "confidence": release_best["confidence"],
                "evidence": release_best["evidence"],
            },
            "bugs": {
                "fix_version_in": mapped_fix_versions,
                "confidence": release_best["confidence"],
                "evidence": release_best["evidence"],
            },
        }

    for candidate in release_ranked[1:3]:
        if (
            release_best
            and candidate["confidence"] >= max(threshold - 0.2, 0.35)
            and (release_best["confidence"] - candidate["confidence"]) <= 0.15
        ):
            review_queue.append(
                {
                    "item": candidate["value"],
                    "confidence": candidate["confidence"],
                    "reason": "alternate release candidate requires review",
                }
            )
    for candidate in team_ranked[0:2]:
        if (
            team_best
            and candidate["value"] != team_best["value"]
            and candidate["confidence"] >= max(threshold - 0.2, 0.35)
            and (team_best["confidence"] - candidate["confidence"]) <= 0.15
        ):
            review_queue.append(
                {
                    "item": candidate["value"],
                    "confidence": candidate["confidence"],
                    "reason": "alternate team/business-unit candidate requires review",
                }
            )

    for key, value in resolved.items():
        if key == "delivery":
            for issue_class in ("features", "bugs"):
                if value[issue_class]["confidence"] < threshold:
                    review_queue.append(
                        {
                            "item": f"{issue_class}:{anchor}",
                            "confidence": value[issue_class]["confidence"],
                            "reason": "delivery scope confidence below threshold",
                        }
                    )
        elif value["confidence"] < threshold:
            review_queue.append(
                {
                    "item": f"{key}:{anchor}",
                    "confidence": value["confidence"],
                    "reason": "resolved value confidence below threshold",
                }
            )

    if not resolved:
        review_queue.append(
            {
                "item": anchor,
                "confidence": 0.0,
                "reason": "no matching release or team/business-unit candidates found",
            }
        )

    manifest = {
        "anchor": anchor,
        "resolved": resolved,
        "review_queue": review_queue,
        "status": "confirmed" if not review_queue else "pending",
        "field_map": catalog["field_map"],
        "source_state": build_source_state(catalog),
    }
    return manifest


def build_source_state(catalog: dict) -> dict:
    return {
        "ipp": {
            "values": sorted(catalog["ipp_releases"]),
            "hash": _json_hash(sorted(catalog["ipp_releases"])),
        },
        "release_mapping": {
            "values": catalog["release_mapping"],
            "hash": _json_hash(catalog["release_mapping"]),
        },
        "jira_fix_versions": {
            "values": sorted(catalog["jira_fix_versions"]),
            "hash": _json_hash(sorted(catalog["jira_fix_versions"])),
        },
        "business_units": {
            "values": sorted(catalog["business_units"]),
            "hash": _json_hash(sorted(catalog["business_units"])),
        },
    }


def _manifest_cache_dir(reporting_root: Path, cfg: dict) -> Path:
    rel = (cfg.get("resolution") or {}).get("cache_dir", "./manifests")
    rel_path = Path(rel)
    if rel_path.is_absolute():
        return rel_path
    return reporting_root / "health_report" / rel_path


def manifest_cache_path(reporting_root: Path, cfg: dict, anchor: str) -> Path:
    return _manifest_cache_dir(reporting_root, cfg) / f"{_safe_anchor_id(anchor)}.json"


def load_cached_manifest(reporting_root: Path, cfg: dict, anchor: str) -> dict | None:
    path = manifest_cache_path(reporting_root, cfg, anchor)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def save_manifest(reporting_root: Path, cfg: dict, manifest: dict) -> Path:
    path = manifest_cache_path(reporting_root, cfg, manifest["anchor"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def resolve_release(anchor: str, conn: sqlite3.Connection, reporting_root: Path, cfg: dict) -> dict:
    catalog = _load_source_catalog(conn, reporting_root, cfg)
    resolution_cfg = cfg.get("resolution") or {}
    rerun_mode = str(resolution_cfg.get("reresolve", "full"))
    cached = load_cached_manifest(reporting_root, cfg, anchor)
    manifest = _build_manifest(anchor, catalog, cfg)

    if cached and rerun_mode == "deltas_only" and cached.get("status") == "confirmed":
        current_state = manifest.get("source_state") or {}
        cached_state = cached.get("source_state") or {}
        if current_state == cached_state:
            return cached

        merged = json.loads(json.dumps(cached))
        merged["source_state"] = current_state
        for feed_name in ("ipp", "release_mapping", "jira_fix_versions", "business_units"):
            if (cached_state.get(feed_name) or {}).get("hash") != (current_state.get(feed_name) or {}).get("hash"):
                merged["resolved"] = manifest["resolved"]
                merged["review_queue"] = manifest["review_queue"]
                merged["status"] = manifest["status"]
                break
        manifest = merged

    save_manifest(reporting_root, cfg, manifest)
    return manifest


def resolve_release_manifests(conn: sqlite3.Connection, reporting_root: Path, cfg: dict) -> list[dict]:
    anchors = list(cfg.get("areas_requiring_update") or [])
    manifests = [resolve_release(anchor, conn, reporting_root, cfg) for anchor in anchors if str(anchor).strip()]
    return manifests


def build_section_from_manifest(anchor: str, manifest: dict) -> dict:
    resolved = manifest.get("resolved") or {}
    ipp_scope = resolved.get("ipp_milestones") or {}
    delivery = resolved.get("delivery") or {}
    feature_scope = delivery.get("features") or {}
    bug_scope = delivery.get("bugs") or {}

    fix_versions = sorted(
        {
            value
            for key in ("fix_version_in",)
            for value in list(feature_scope.get(key) or []) + list(bug_scope.get(key) or [])
            if value
        }
    )
    business_units = sorted(
        {
            value
            for key in ("business_unit_in",)
            for value in list(feature_scope.get(key) or []) + list(bug_scope.get(key) or [])
            if value
        }
    )
    match_fields = list(ipp_scope.get("match_on") or [])
    scope_values = list(ipp_scope.get("values") or [])

    return {
        "id": _safe_anchor_id(anchor),
        "label": anchor,
        "enabled": True,
        "section_type": "anchor",
        "leader": "",
        "ipp_release_filter": scope_values if "release" in match_fields else [],
        "ipp_team_filter": scope_values if "team_responsible" in match_fields else [],
        "jira_fix_versions": fix_versions,
        "jira_components": sorted(
            {
                value
                for key in ("component_in",)
                for value in list(feature_scope.get(key) or []) + list(bug_scope.get(key) or [])
                if value
            }
        ),
        "jira_business_units": business_units,
        "nl_scope_description": anchor,
        "nl_scope_resolved": manifest,
    }
