"""
release_report.py — Per-release status page generator for the PI Enablement Lite platform.

Outputs one HTML file per active release (plus a _latest symlink/copy) to
  exec_report/outputs/release_pages/

Usage:
  python release_report.py [--root REPORTING_ROOT] [--narrative] [--release "October 2026"] [--dry-run]

Flags:
  --root       Path to the Reporting/ root. Defaults to two levels above this file.
  --narrative  Enable Claude Haiku AI insight synthesis (costs ~$0.001 per cache miss).
  --release    Generate only the named release (exact match). Default: all active releases.
  --dry-run    Load and validate data, print payload summary; do not write HTML files.

Consumer-only — never writes to DB or calls upstream pipelines.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Shared platform library for AI model registry
_SHARED_SCRIPTS = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "shared", "scripts")
)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)
try:
    from release_context import (
        find_db as _find_db,
    )
    from release_context import (
        get_db_context as _get_db_context,
    )
    from release_context import (
        load_sentinel_warnings as _load_sentinel_warnings,
    )
    from release_context import (
        sentinel_for_release as _sentinel_for_release,
    )
except ImportError:
    def _find_db(root):
        return None  # type: ignore[misc]

    def _get_db_context(db_path, fix_version, limit=18):  # type: ignore[misc]
        return dict(features=[], bugs_open=[], bugs_done=[], raid_open=[], crs_open=[])

    def _load_sentinel_warnings(pages_dir):
        return []  # type: ignore[misc]

    def _sentinel_for_release(warnings, ipp_release):
        return []  # type: ignore[misc]

import shared_design as _shared_design  # noqa: E402

_FONTS_LINK = _shared_design.GOOGLE_FONTS_LINK
_CSS_BASE = _shared_design.CSS_BASE
_CSS_COMPONENTS = _shared_design.CSS_COMPONENTS

# Token-alias shim: maps this page's legacy CSS var names onto --pi-* tokens,
# so the drill-through finally matches the platform's "Enterprise Intelligence"
# design system instead of its own hardcoded navy/red/amber/green palette.
_CSS_PI_SHIM = """
:root {
  --navy:        var(--pi-chrome-bg);
  --red:         var(--pi-danger);
  --amber:       var(--pi-warning);
  --green:       var(--pi-success);
  --blue:        var(--pi-accent);
  --bg:          var(--pi-bg);
  --card-bg:     var(--pi-surface);
  --border:      var(--pi-border);
  --text:        var(--pi-text);
  --text-muted:  var(--pi-text-muted);
  --muted-bg:    var(--pi-surface-2);
  --blue-bg:     var(--pi-accent-dim);
  --insight-bg:  var(--pi-accent-dim);
  --insight-bdr: var(--pi-accent);
  --grey:        var(--pi-border-strong);
}
"""

# ---------------------------------------------------------------------------
# Root / path resolution
# ---------------------------------------------------------------------------

def _find_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    # Default: three levels up from this file (scripts/ -> exec_report/ -> Reporting/)
    return Path(__file__).resolve().parent.parent.parent


def _reporting_root(root: Path) -> Path:
    return root


# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------

_VELOCITY_ARROW = {
    "accelerating":  "↑↑",
    "progressing":   "↑",
    "flat":          "→",
    "stalling":      "↓",
    "decelerating":  "↓↓",
}


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _esc(s: Any) -> str:
    return (str(s or "")
            .replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _slugify(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    return s.strip("_")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _load_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def _load_json_config(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Source path helpers
# ---------------------------------------------------------------------------

class _Paths:
    def __init__(self, root: Path, cfg: dict):
        self.root = root
        self.ss_tok = cfg["sources"]["ss_consumer_token"]
        self.cs_tok = cfg["sources"].get("cs_consumer_token", self.ss_tok)

    def ss(self, name: str) -> Path:
        return self.root / "Smartsheet" / "outputs" / "consumer" / f"{name}_{self.ss_tok}.csv"

    def cs(self, name: str) -> Path:
        return self.root / "cross_source" / "outputs" / "consumer" / f"{name}_{self.cs_tok}.csv"

    def pages_dir(self) -> Path:
        return self.root / "exec_report" / "outputs" / "release_pages"


# ---------------------------------------------------------------------------
# Health verdict
# ---------------------------------------------------------------------------

_RED    = "red"
_AMBER  = "amber"
_GREEN  = "green"
_MUTED  = "muted"


def _health_verdict(
    signal: str,
    ipp_pct: float,
    trend: str,
    overdue: int,
    raid_escalated: int,
    bugs_critical: int,
) -> tuple[str, str]:
    """Returns (label, color) for release-level health."""
    if raid_escalated >= 1 or bugs_critical >= 5:
        return ("Critical", _RED)
    if signal in ("significant_gap", "critical"):
        return ("At Risk", _RED)
    if signal == "moderate_gap" or trend in ("stalling", "decelerating") or overdue > 30:
        return ("Caution", _AMBER)
    if ipp_pct >= 80 and signal in ("aligned", "on_track", "minor_gap"):
        return ("On Track", _GREEN)
    if ipp_pct >= 60:
        return ("Progressing", _GREEN)
    return ("Watch", _AMBER)


# ---------------------------------------------------------------------------
# Data loaders — one per CSV source
# ---------------------------------------------------------------------------

def _load_readiness(paths: _Paths, release: str) -> dict:
    rows = _load_csv(paths.ss("ss_ipp_release_readiness"))
    for r in rows:
        if (r.get("release") or "").strip() == release:
            return {
                "milestone_total":    _safe_int(r.get("milestone_total")),
                "milestone_complete": _safe_int(r.get("milestone_complete")),
                "milestone_at_risk":  _safe_int(r.get("milestone_at_risk")),
                "subtask_total":      _safe_int(r.get("subtask_total")),
                "subtask_complete":   _safe_int(r.get("subtask_complete")),
                "overdue_count":      _safe_int(r.get("overdue_flag_count")),
                "subtask_overdue_count": _safe_int(r.get("subtask_overdue_flag_count")),
                "stale_flag_count":   _safe_int(r.get("stale_flag_count")),
                "completion_pct":     _safe_float(r.get("milestone_completion_pct")),
                "subtask_pct":        _safe_float(r.get("subtask_completion_pct")),
            }
    return {k: 0 for k in ("milestone_total","milestone_complete","milestone_at_risk",
                            "subtask_total","subtask_complete","overdue_count",
                            "subtask_overdue_count","stale_flag_count","completion_pct","subtask_pct")}


def _load_momentum(paths: _Paths, release: str) -> dict:
    rows = _load_csv(paths.ss("ss_ipp_release_momentum"))
    for r in rows:
        if (r.get("release") or "").strip() == release:
            raw_trend = (r.get("trend") or "flat").strip().lower()
            return {
                "completion_pct":  _safe_float(r.get("completion_pct")),
                "prior_pct":       _safe_float(r.get("prior_completion_pct")),
                "delta_pct":       _safe_float(r.get("delta_pct")),
                "trend":           raw_trend,
                "trend_arrow":     _VELOCITY_ARROW.get(raw_trend, "→"),
            }
    return {"completion_pct": 0.0, "prior_pct": 0.0, "delta_pct": 0.0,
            "trend": "flat", "trend_arrow": "→"}


def _load_qualification(paths: _Paths, release: str) -> dict:
    rows = _load_csv(paths.cs("cross_source_qualification"))
    for r in rows:
        if (r.get("ipp_release") or "").strip() == release:
            return {
                "signal":       (r.get("signal") or "").strip(),
                "delta_pct":    _safe_float(r.get("delta_pct")),
                "ipp_pct":      _safe_float(r.get("ipp_completion_pct")),
                "jira_total":   _safe_int(r.get("jira_total_issues")),
                "jira_done":    _safe_int(r.get("jira_done_issues")),
                "jira_done_pct":_safe_float(r.get("jira_done_pct")),
                "notes":        (r.get("notes") or "").strip(),
                # Status-breakdown counts (non-overlapping, sum to total) — used
                # for the snapshot donuts, not trend charts.
                "ipp_terminal":       _safe_int(r.get("ipp_terminal_milestones")),
                "ipp_in_progress":    _safe_int(r.get("ipp_in_progress")),
                "ipp_at_risk":        _safe_int(r.get("ipp_at_risk")),
                "ipp_not_started":    _safe_int(r.get("ipp_not_started")),
                "ipp_archive_pending":_safe_int(r.get("ipp_archive_pending")),
                "jira_in_progress":   _safe_int(r.get("jira_in_progress_issues")),
                "jira_backlog":       _safe_int(r.get("jira_backlog_issues")),
            }
    return {"signal": "no_match", "delta_pct": 0.0, "ipp_pct": 0.0,
            "jira_total": 0, "jira_done": 0, "jira_done_pct": 0.0, "notes": "",
            "ipp_terminal": 0, "ipp_in_progress": 0, "ipp_at_risk": 0,
            "ipp_not_started": 0, "ipp_archive_pending": 0,
            "jira_in_progress": 0, "jira_backlog": 0}


def _load_pressure(paths: _Paths, release: str) -> dict:
    rows = _load_csv(paths.cs("cs_jira_release_pressure"))
    for r in rows:
        if (r.get("ipp_release") or "").strip() == release:
            return {
                "features_total":    _safe_int(r.get("features_total")),
                "features_done":     _safe_int(r.get("features_done")),
                "features_active":   _safe_int(r.get("features_active")),
                "features_backlog":  _safe_int(r.get("features_backlog")),
                "features_done_pct": _safe_float(r.get("features_done_pct")),
                "features_late":     _safe_int(r.get("features_late_stage")),
                "features_mid":      _safe_int(r.get("features_mid_stage")),
                "features_early":    _safe_int(r.get("features_early_stage")),
                "features_multi":    _safe_int(r.get("features_multi_release")),
                "bugs_total":        _safe_int(r.get("bugs_total")),
                "bugs_open":         _safe_int(r.get("bugs_open")),
                "bugs_done":         _safe_int(r.get("bugs_done")),
                "bugs_critical":     _safe_int(r.get("bugs_critical_open")),
                "cr_total":          _safe_int(r.get("cr_total")),
                "cr_open":           _safe_int(r.get("cr_open")),
                "cr_implemented":    _safe_int(r.get("cr_implemented")),
                "cr_rejected":       _safe_int(r.get("cr_rejected")),
                "raid_total":        _safe_int(r.get("raid_total")),
                "raid_open":         _safe_int(r.get("raid_open")),
                "raid_risk":         _safe_int(r.get("raid_risk_open")),
                "raid_issue":        _safe_int(r.get("raid_issue_open")),
                "raid_action":       _safe_int(r.get("raid_action_open")),
                "raid_escalated":    _safe_int(r.get("raid_escalated")),
                "total_open":        _safe_int(r.get("total_open_pressure")),
                "multi_release":     _safe_int(r.get("multi_release_shared_count")),
                "advisory":          (r.get("multi_release_advisory") or "").strip(),
            }
    return {k: 0 for k in ("features_total","features_done","features_active",
                            "features_backlog","features_done_pct","features_late",
                            "features_mid","features_early","features_multi",
                            "bugs_total","bugs_open","bugs_done","bugs_critical",
                            "cr_total","cr_open","cr_implemented","cr_rejected",
                            "raid_total","raid_open","raid_risk","raid_issue",
                            "raid_action","raid_escalated","total_open","multi_release")}


def _find_latest_glob(root: Path, pattern: str) -> Path | None:
    """Return the most recently modified file matching *pattern* under *root*, or None."""
    import glob as _glob
    matches = _glob.glob(str(root / pattern))
    return Path(max(matches, key=os.path.getmtime)) if matches else None


def _load_history(paths: _Paths, release: str) -> list[dict]:
    """Daily IPP%/JIRA%/gap snapshots for this release (TR-01 snapshot_history.py).

    The most-recently-dated qualification_history_*.csv already contains the
    full rolling window (not just that day's delta), so reading the latest
    file is sufficient. Returns points sorted oldest -> newest; missing
    numeric values become None so the chart can skip them cleanly.
    """
    path = _find_latest_glob(paths.root, "cross_source/outputs/consumer/qualification_history_*.csv")
    if not path:
        return []
    rows = _load_csv(path)
    points = []
    for r in rows:
        if (r.get("ipp_release") or "").strip() != release:
            continue
        points.append({
            "date":     (r.get("run_date") or "").strip(),
            "ipp_pct":  float(r["ipp_completion_pct"]) if (r.get("ipp_completion_pct") or "").strip() else None,
            "jira_pct": float(r["jira_done_pct"]) if (r.get("jira_done_pct") or "").strip() else None,
            "delta_pct":float(r["delta_pct"]) if (r.get("delta_pct") or "").strip() else None,
        })
    points.sort(key=lambda p: p["date"])
    return points[-60:]  # cap at ~2 months of daily snapshots


def _load_milestones(paths: _Paths, release: str) -> list[dict]:
    rows = _load_csv(paths.cs("gap_review_milestones"))
    result = []
    for r in rows:
        if (r.get("ipp_release") or "").strip() != release:
            continue
        # overdue_flag holds free text from ss_ipp_row_current.flags (e.g.
        # "<1 week late", ">4 weeks late"), NOT a boolean string — matching
        # against "TRUE"/"YES"/etc. (the old check) never fires on real data.
        # But a non-empty flag alone isn't "overdue" either: Smartsheet never
        # clears this note when a row is marked Complete/Not Applicable, so a
        # finished milestone can carry a stale "<3 weeks late" flag from
        # before it closed out (confirmed live: 7 of October 2026's 10
        # flagged milestones were already Complete/Not Applicable). Only
        # count it as actively overdue when the status is still open —
        # gap_review.py already computes this via its own is_terminal column
        # (_MILESTONE_TERMINAL_STATUSES = {"Complete","Not Applicable"}),
        # reused here instead of a second local copy of that set.
        flag_text = (r.get("overdue_flag") or "").strip()
        status    = (r.get("status") or "").strip()
        is_stale  = bool(flag_text) and (r.get("is_terminal") or "").strip().lower() == "yes"
        result.append({
            "activity":   (r.get("activity") or "").strip(),
            "milestone":  (r.get("project_milestone") or "").strip(),
            "team":       (r.get("team_responsible") or "").strip(),
            "workstream": (r.get("workstream") or "").strip(),
            "status":     status,
            "overdue":    bool(flag_text) and not is_stale,
            "stale_flag": is_stale,
            "overdue_label": flag_text,
            "end_date":   (r.get("end_date") or "").strip(),
            "owner":      (r.get("activity_owner") or "").strip(),
            "jira_keys":  (r.get("jira_issue_keys") or "").strip(),
        })
    # Sort: overdue first, then by end_date
    result.sort(key=lambda x: (0 if x["overdue"] else 1, x["end_date"]))
    return result[:50]  # cap for render performance


# ---------------------------------------------------------------------------
# Payload assembly
# ---------------------------------------------------------------------------

def _build_release_payload(release: str, fix_version: str, near_term: bool,
                           paths: _Paths, cfg: dict,
                           named: dict | None = None,
                           sentinel: list[dict] | None = None) -> dict:
    readiness  = _load_readiness(paths, release)
    momentum   = _load_momentum(paths, release)
    qual       = _load_qualification(paths, release)
    pressure   = _load_pressure(paths, release)
    milestones = _load_milestones(paths, release)
    history    = _load_history(paths, release)

    # Merge IPP data — readiness has overdue + at_risk; momentum has velocity
    ipp_pct = momentum["completion_pct"] if momentum["completion_pct"] > 0 else readiness["completion_pct"]

    health_label, health_color = _health_verdict(
        signal         = qual["signal"],
        ipp_pct        = ipp_pct,
        trend          = momentum["trend"],
        overdue        = readiness["overdue_count"],
        raid_escalated = pressure["raid_escalated"],
        bugs_critical  = pressure["bugs_critical"],
    )

    return {
        "release":       release,
        "fix_version":   fix_version,
        "near_term":     near_term,
        "health_label":  health_label,
        "health_color":  health_color,
        "generated_at":  _utc_now(),
        "ipp": {
            "milestone_total":    readiness["milestone_total"],
            "milestone_complete": readiness["milestone_complete"],
            "milestone_at_risk":  readiness["milestone_at_risk"],
            "subtask_total":      readiness["subtask_total"],
            "subtask_complete":   readiness["subtask_complete"],
            "subtask_pct":        readiness["subtask_pct"],
            "overdue_count":      readiness["overdue_count"],
            "subtask_overdue_count": readiness["subtask_overdue_count"],
            "stale_flag_count":   readiness["stale_flag_count"],
            "completion_pct":     ipp_pct,
            "prior_pct":          momentum["prior_pct"],
            "delta_pct":          momentum["delta_pct"],
            "trend":              momentum["trend"],
            "trend_arrow":        momentum["trend_arrow"],
            "trend_label":        momentum["trend"].capitalize(),
        },
        "gap": {
            "signal":       qual["signal"],
            "delta_pct":    qual["delta_pct"],
            "ipp_pct":      qual["ipp_pct"],
            "jira_done_pct":qual["jira_done_pct"],
            "jira_total":   qual["jira_total"],
            "jira_done":    qual["jira_done"],
            "notes":        qual["notes"],
            "ipp_terminal":        qual["ipp_terminal"],
            "ipp_in_progress":     qual["ipp_in_progress"],
            "ipp_at_risk":         qual["ipp_at_risk"],
            "ipp_not_started":     qual["ipp_not_started"] + qual["ipp_archive_pending"],
            "jira_in_progress":    qual["jira_in_progress"],
            "jira_backlog":        qual["jira_backlog"],
        },
        "features": {
            "total":    pressure["features_total"],
            "done":     pressure["features_done"],
            "active":   pressure["features_active"],
            "backlog":  pressure["features_backlog"],
            "done_pct": pressure["features_done_pct"],
            "late":     pressure["features_late"],
            "mid":      pressure["features_mid"],
            "early":    pressure["features_early"],
            "multi":    pressure["features_multi"],
        },
        "bugs": {
            "total":    pressure["bugs_total"],
            "open":     pressure["bugs_open"],
            "done":     pressure["bugs_done"],
            "critical": pressure["bugs_critical"],
        },
        "crs": {
            "total":       pressure["cr_total"],
            "open":        pressure["cr_open"],
            "implemented": pressure["cr_implemented"],
            "rejected":    pressure["cr_rejected"],
        },
        "raid": {
            "total":     pressure["raid_total"],
            "open":      pressure["raid_open"],
            "risk":      pressure["raid_risk"],
            "issue":     pressure["raid_issue"],
            "action":    pressure["raid_action"],
            "escalated": pressure["raid_escalated"],
        },
        "pressure": {
            "total_open":   pressure["total_open"],
            "multi_release":pressure["multi_release"],
            "advisory":     pressure["advisory"],
        },
        "milestones_detail": milestones,
        "history":  history,
        "named":    named or dict(features=[], bugs_open=[], bugs_done=[], raid_open=[], crs_open=[]),
        "sentinel": sentinel or [],
        "insight": {"text": "", "source": "pending"},
        "_meta": {
            "ss_consumer_token": cfg["sources"]["ss_consumer_token"],
            "program_name":      cfg["engagement"]["program_name"],
            "engagement_label":  cfg["engagement"]["engagement_label"],
        },
    }


# ---------------------------------------------------------------------------
# AI insight (Haiku) with SHA256 cache
# ---------------------------------------------------------------------------

_CACHE_FILE = ".insight_cache.json"


def _cache_key(p: dict) -> str:
    blob = json.dumps({
        # Core qualification signals
        "release":            p["release"],
        "ipp_pct":            p["ipp"]["completion_pct"],
        "jira_pct":           p["gap"]["jira_done_pct"],
        "signal":             p["gap"]["signal"],
        "delta_pct":          p["gap"]["delta_pct"],
        # IPP milestone state
        "trend":              p["ipp"]["trend"],
        "overdue":            p["ipp"]["overdue_count"],
        "milestone_total":    p["ipp"]["milestone_total"],
        "milestone_at_risk":  p["ipp"]["milestone_at_risk"],
        "milestone_complete": p["ipp"]["milestone_complete"],
        # Feature pipeline
        "features_pct":       p["features"]["done_pct"],
        "features_active":    p["features"]["active"],
        "features_late":      p["features"]["late"],
        # Bug breakdown (not just open count)
        "bugs_total":         p["bugs"]["total"],
        "bugs_open":          p["bugs"]["open"],
        "bugs_critical":      p["bugs"]["critical"],
        # CR composition
        "cr_open":            p["crs"]["open"],
        "cr_rejected":        p["crs"]["rejected"],
        # RAID breakdown (not just escalated)
        "raid_open":          p["raid"]["open"],
        "raid_escalated":     p["raid"]["escalated"],
        "raid_risk":          p["raid"]["risk"],
        "raid_action":        p["raid"]["action"],
        # History length — regenerate if trend data points change
        "history_len":        len(p.get("history", [])),
    }, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _load_insight_cache(pages_dir: Path) -> dict:
    cache_path = pages_dir / _CACHE_FILE
    if cache_path.exists():
        try:
            with open(cache_path, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            pass
    return {}


def _save_insight_cache(pages_dir: Path, cache: dict) -> None:
    pages_dir.mkdir(parents=True, exist_ok=True)
    with open(pages_dir / _CACHE_FILE, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, indent=2)


def _deterministic_insight(p: dict) -> str:
    ipp  = p["ipp"]
    gap  = p["gap"]
    feat = p["features"]
    bugs = p["bugs"]
    raid = p["raid"]
    rel  = p["release"]

    parts: list[str] = []

    # Primary delivery signal
    sig_label = {
        "significant_gap": "a significant gap between IPP milestone completion and JIRA delivery progress",
        "moderate_gap":    "a moderate gap between IPP plans and JIRA execution",
        "aligned":         "strong alignment between IPP milestones and JIRA delivery",
        "on_track":        "tracking well against delivery targets",
        "minor_gap":       "a minor gap between planning and execution",
        "no_match":        "no JIRA fix-version mapping — cross-source alignment cannot be assessed",
        "critical":        "a critical delivery gap requiring immediate attention",
    }.get(gap["signal"], "an unresolved delivery alignment status")

    if ipp["completion_pct"] >= 90 and gap["jira_done_pct"] < 20:
        parts.append(
            f"IPP milestones are {ipp['completion_pct']:.0f}% complete for {rel}, "
            f"but JIRA shows only {gap['jira_done_pct']:.0f}% of linked issues done — "
            f"this gap signals that plan-layer milestones may be closing ahead of actual feature delivery."
        )
    elif ipp["completion_pct"] < 50 and raid["escalated"] > 0:
        parts.append(
            f"{rel} is at {ipp['completion_pct']:.0f}% IPP completion with {raid['escalated']} "
            f"RAID item{'s' if raid['escalated'] != 1 else ''} escalated to CCB — "
            f"the combination of low milestone progress and active escalations indicates elevated delivery risk."
        )
    else:
        parts.append(
            f"{rel} shows {sig_label}: IPP completion is {ipp['completion_pct']:.0f}% "
            f"vs. JIRA done at {gap['jira_done_pct']:.0f}%."
        )

    # Velocity signal
    if ipp["trend"] in ("stalling", "decelerating"):
        parts.append(
            f"Velocity is {ipp['trend']} ({ipp['delta_pct']:+.1f}pp vs. prior period) — "
            f"release lead should verify whether capacity constraints or scope changes are driving the slowdown."
        )
    elif ipp["trend"] in ("accelerating", "progressing") and ipp["overdue_count"] < 10:
        parts.append(
            f"Momentum is {ipp['trend']} ({ipp['delta_pct']:+.1f}pp), "
            f"with {ipp['overdue_count']} overdue milestone{'s' if ipp['overdue_count'] != 1 else ''} — "
            f"trajectory is positive; maintain current execution cadence."
        )
    elif ipp["overdue_count"] > 50:
        parts.append(
            f"{ipp['overdue_count']} overdue milestones demand prioritized triage — "
            f"identify which are blocking downstream JIRA feature completion."
        )

    # Feature and bug concentration
    if feat["total"] > 0 and feat["done_pct"] < 40 and feat["late"] > 0:
        parts.append(
            f"Of {feat['total']} features, {feat['done']:.0f} are done ({feat['done_pct']:.0f}%) "
            f"with {feat['late']} in late stage — late-stage features represent near-term completions "
            f"that should be accelerated to close the JIRA gap."
        )
    if bugs["critical"] >= 3:
        parts.append(
            f"{bugs['critical']} critical open bug{'s' if bugs['critical'] != 1 else ''} "
            f"should be resolved before this release advances through final testing gates."
        )

    return " ".join(parts[:3])  # cap at 3 sentences for deterministic path


def _ai_insight(p: dict, _cfg: dict, cache: dict) -> tuple[str, str]:
    """Returns (insight_text, source_label). Source: 'ai_cached', 'ai', 'deterministic'."""
    key = _cache_key(p)
    if key in cache:
        return cache[key]["text"], "ai_cached"

    ipp  = p["ipp"]
    gap  = p["gap"]
    feat = p["features"]
    bugs = p["bugs"]
    raid = p["raid"]

    try:
        from shared_lib import load_ai_style_guide as _load_sg
        style_guide = _load_sg()
    except Exception:
        style_guide = ""

    prompt = f"""Program: BIOS ERP implementation (SW/BIOS engagement)
Release: {p['release']} (JIRA fix version: {p['fix_version'] or 'unmapped'})

Key signals:
- IPP milestone completion: {ipp['completion_pct']:.1f}% ({ipp['milestone_complete']}/{ipp['milestone_total']}, {ipp['overdue_count']} overdue)
- Velocity: {ipp['trend_label']} ({ipp['delta_pct']:+.1f}pp vs prior period)
- JIRA done: {gap['jira_done_pct']:.1f}% ({gap['jira_done']}/{gap['jira_total']}) — Gap signal: {gap['signal']}
- Features: {feat['done']}/{feat['total']} done ({feat['done_pct']:.0f}%), {feat['active']} active ({feat['late']} late-stage, {feat['mid']} mid, {feat['early']} early)
- Bugs: {bugs['open']} open ({bugs['critical']} critical)
- RAID: {raid['open']} open, {raid['escalated']} escalated to CCB

In 2-3 sentences summarise the delivery health of this release — what the combined signals mean for timeline confidence and where the primary risk is concentrated. This is a status summary for senior leaders, not a recommendation memo. Be direct. Use specific numbers. Do not start with the release name. No emojis."""

    try:
        from ai_client import AIUnavailableError
        from ai_client import call as _ai_call
        try:
            result = _ai_call(
                task="per_release_insight",
                messages=[{"role": "user", "content": prompt}],
                system=style_guide or None,
            )
            text = result.content
        except AIUnavailableError:
            text = ""
        if text:
            cache[key] = {"text": text, "ts": _utc_now(), "release": p["release"]}
            return text, "ai"
        return _deterministic_insight(p), "deterministic"
    except Exception as exc:
        print(f"  [warn] AI insight failed for {p['release']}: {exc}", file=sys.stderr)
        return _deterministic_insight(p), "deterministic"


# ---------------------------------------------------------------------------
# HTML renderer
# ---------------------------------------------------------------------------

_JIRA_BASE_URL = "https://shw-agile.atlassian.net/browse"


def _jira_link(key: str, text: str | None = None) -> str:
    """Anchor to the live JIRA issue — every named item is a real click-through,
    not dead text with a key printed next to it."""
    key = (key or "").strip()
    if not key:
        return _esc(text or "")
    return f'<a href="{_JIRA_BASE_URL}/{key}" target="_blank" rel="noopener" class="jira-link">{_esc(text or key)}</a>'


def _chip(label: str, color: str = "muted") -> str:
    cls = {"red": "chip-red", "amber": "chip-amber", "green": "chip-green",
           "muted": "chip-muted"}.get(color, "chip-muted")
    return f'<span class="chip {cls}">{label}</span>'


def _pct_bar(pct: float, color: str = "blue", show_pct: bool = True) -> str:
    pct = max(0.0, min(100.0, pct))
    bar_color = {"red":"#C8102E","amber":"#B45309","green":"#15803D","blue":"#1B4ED8"}.get(color,"#1B4ED8")
    pct_txt = f"<span style='font-size:10px;color:var(--text-muted);margin-left:6px'>{pct:.0f}%</span>" if show_pct else ""
    return (
        f'<div style="display:flex;align-items:center;gap:0">'
        f'<div class="prog-track" style="flex:1;min-width:60px">'
        f'<div class="prog-fill" style="width:{pct:.1f}%;background:{bar_color}"></div></div>'
        f'{pct_txt}</div>'
    )




def _signal_label(signal: str) -> tuple[str, str]:
    """Returns (human_label, color)."""
    return {
        "significant_gap": ("Significant Gap", "red"),
        "critical":        ("Critical Gap",    "red"),
        "moderate_gap":    ("Moderate Gap",    "amber"),
        "minor_gap":       ("Minor Gap",       "amber"),
        "aligned":         ("Aligned",         "green"),
        "on_track":        ("On Track",        "green"),
        "no_match":        ("No JIRA Mapping", "muted"),
    }.get(signal, (signal.replace("_", " ").title(), "muted"))


def _named_item_rows(items: list[dict], max_items: int) -> str:
    rows = "".join(
        f'<div class="named-item">'
        f'<span class="named-key">{_jira_link(it.get("issue_key"))}</span>'
        f'<span class="named-summary">{_esc((it.get("summary") or "")[:64])}</span>'
        f'<span class="named-assignee">{_esc((it.get("assignee") or "Unassigned"))}</span>'
        f'<span class="named-status">{_esc(it.get("status"))}</span>'
        f'</div>'
        for it in items[:max_items]
    )
    more = (f'<div class="note-txt">+{len(items) - max_items} more in JIRA — '
            f'<a href="{_JIRA_BASE_URL}" target="_blank" rel="noopener" class="jira-link">open JIRA</a></div>'
            if len(items) > max_items else "")
    return f'<div class="named-list">{rows}</div>{more}'


def _named_features_block(feat_total: int, items: list[dict], max_items: int = 15) -> str:
    """Named Feature list — independent of --narrative. Has its own tab now, so
    it can show considerably more than the old 6-row cap."""
    if feat_total <= 0:
        return ""
    if not items:
        return '<div class="note-txt" style="margin-top:6px">Named feature detail unavailable (reporting DB not found).</div>'
    return _named_item_rows(items, max_items=max_items)


def _named_pressure_block(open_count: int, items: list[dict], label: str, max_items: int = 8) -> str:
    """Named RAID/CR list — shown whenever there's an open count."""
    if open_count <= 0:
        return ""
    inner = (_named_item_rows(items, max_items=max_items) if items
             else f'<div class="note-txt">Named {label} detail unavailable (reporting DB not found).</div>')
    return f'<div><div class="feat-title">Open {label}</div>{inner}</div>'


def _sentinel_banner_html(sentinel: list[dict]) -> str:
    """Release-mapping drift banner — surfaces release_sentinel.py warnings
    on the per-release page (previously visible only on the Hub)."""
    if not sentinel:
        return ""
    top_critical = any(w.get("severity") == "critical" for w in sentinel)
    color = "#C8102E" if top_critical else "#B45309"
    lines = []
    for w in sentinel:
        icon = "🔴" if w.get("severity") == "critical" else "🟡"
        action = w.get("action") or ""
        action_html = f' <span class="sentinel-action">&rarr; {_esc(action)}</span>' if action else ""
        lines.append(f'<div class="sentinel-item">{icon} {_esc(w.get("message"))}{action_html}</div>')
    return (
        f'<div class="sentinel-banner" style="border-left-color:{color}">'
        f'<div class="sentinel-eyebrow" style="color:{color}">Release Mapping Watch</div>'
        + "".join(lines) +
        '</div>'
    )


# ---------------------------------------------------------------------------
# Delivery trend charts — hand-rolled inline SVG (self-contained, no JS lib)
# ---------------------------------------------------------------------------

_CHART_PAD = dict(l=32, r=14, t=14, b=20)


def _svg_line_chart(dates: list[str], series: list[tuple[str, str, list[float | None]]],
                     y_min: float, y_max: float, width: int = 520, height: int = 150,
                     unit: str = "%", zero_band: tuple[float, float] | None = None) -> str:
    """A minimal multi-line trend chart. `series` is [(label, css_color, values)],
    values aligned 1:1 with `dates`; None values are skipped (gap in the line)."""
    pad = _CHART_PAD
    plot_w = width - pad["l"] - pad["r"]
    plot_h = height - pad["t"] - pad["b"]
    n = len(dates)

    def x_of(i: int) -> float:
        return pad["l"] + (plot_w * i / (n - 1) if n > 1 else plot_w / 2)

    def y_of(v: float) -> float:
        span = (y_max - y_min) or 1
        return pad["t"] + plot_h - (plot_h * (v - y_min) / span)

    parts = []
    for frac in (0, 0.5, 1.0):
        gy  = pad["t"] + plot_h * (1 - frac)
        val = y_min + (y_max - y_min) * frac
        parts.append(f'<line x1="{pad["l"]}" y1="{gy:.1f}" x2="{width - pad["r"]}" y2="{gy:.1f}" '
                     f'stroke="var(--border)" stroke-width="1"/>')
        parts.append(f'<text x="{pad["l"] - 6}" y="{gy + 3:.1f}" font-size="9" fill="var(--text-muted)" '
                     f'text-anchor="end">{val:.0f}{unit}</text>')

    if zero_band:
        y_top = y_of(zero_band[1])
        y_bot = y_of(zero_band[0])
        parts.append(f'<rect x="{pad["l"]}" y="{y_top:.1f}" width="{plot_w:.1f}" '
                     f'height="{max(0.0, y_bot - y_top):.1f}" fill="var(--green)" opacity="0.10"/>')

    parts.append(f'<text x="{pad["l"]}" y="{height - 5}" font-size="9" fill="var(--text-muted)">{dates[0]}</text>')
    if n > 1:
        parts.append(f'<text x="{width - pad["r"]}" y="{height - 5}" font-size="9" fill="var(--text-muted)" '
                     f'text-anchor="end">{dates[-1]}</text>')

    for label, color, values in series:
        pts = [(x_of(i), y_of(v)) for i, v in enumerate(values) if v is not None]
        if not pts:
            continue
        if len(pts) == 1:
            x, y = pts[0]
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="{color}"/>')
        else:
            path_d = "M " + " L ".join(f"{x:.1f} {y:.1f}" for x, y in pts)
            parts.append(f'<path d="{path_d}" fill="none" stroke="{color}" stroke-width="2" '
                         f'stroke-linejoin="round" stroke-linecap="round"/>')
            for x, y in pts:
                parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.5" fill="{color}"/>')
        last_val = [v for v in values if v is not None][-1]
        lx, ly = pts[-1]
        parts.append(f'<text x="{min(lx + 6, width - 4):.1f}" y="{ly + 3:.1f}" font-size="10" '
                     f'font-weight="700" fill="{color}">{last_val:+.0f}{unit}</text>'
                     if unit == "pp" else
                     f'<text x="{min(lx + 6, width - 4):.1f}" y="{ly + 3:.1f}" font-size="10" '
                     f'font-weight="700" fill="{color}">{last_val:.0f}{unit}</text>')

    return (f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
            f'role="img" aria-label="Delivery trend chart">{"".join(parts)}</svg>')


def _delivery_trend_block(history: list[dict]) -> str:
    """Completion trend (burn-up: IPP% & JIRA% climbing toward 100) plus the
    alignment-gap trend (burn-down: the delta between them narrowing toward 0).
    Degrades to a plain note until at least 2 days of snapshots exist."""
    pts = [h for h in history if h.get("ipp_pct") is not None or h.get("jira_pct") is not None]
    if len(pts) < 2:
        return ('<div class="empty-txt">Delivery trend will appear once at least 2 days of daily '
                'snapshots have accumulated (TR-01 snapshot history).</div>')

    dates    = [h["date"] for h in pts]
    ipp_vals = [h["ipp_pct"] for h in pts]
    jira_vals= [h["jira_pct"] for h in pts]
    gap_vals = [h["delta_pct"] for h in pts]

    completion_chart = _svg_line_chart(
        dates,
        [("IPP Milestones", "var(--blue)", ipp_vals), ("JIRA Done", "var(--green)", jira_vals)],
        y_min=0, y_max=100, unit="%",
    )
    gap_chart = _svg_line_chart(
        dates,
        [("Alignment Gap", "var(--amber)", gap_vals)],
        y_min=min(0, min((v for v in gap_vals if v is not None), default=0)) - 5,
        y_max=max(20, max((v for v in gap_vals if v is not None), default=20)) + 5,
        unit="pp", zero_band=(-10, 10),
    )
    return f"""
<div class="two-col">
  <div>
    <div class="feat-title">Completion Trend (Burn-Up)</div>
    {completion_chart}
  </div>
  <div>
    <div class="feat-title">Alignment Gap (Burn-Down Toward 0)</div>
    {gap_chart}
  </div>
</div>"""


# ---------------------------------------------------------------------------
# Snapshot donuts — single-point-in-time composition visuals (not trend-driven;
# these read the current payload only, complementing the burn-up/burn-down
# charts above which read history).
# ---------------------------------------------------------------------------

def _svg_donut(segments: list[tuple[str, str, float]], size: int = 120, thickness: int = 16,
               center_val: str = "", center_sub: str = "") -> str:
    """Ring chart via stroke-dasharray. `segments` = [(label, css_color, value), ...]."""
    total = sum(max(v, 0) for _, _, v in segments)
    r  = (size - thickness) / 2
    c  = 2 * math.pi * r
    cx = cy = size / 2

    parts = [f'<circle cx="{cx}" cy="{cy}" r="{r:.1f}" fill="none" stroke="var(--border)" stroke-width="{thickness}"/>']
    offset = 0.0
    if total > 0:
        for label, color, value in segments:
            if value <= 0:
                continue
            dash = (value / total) * c
            pct  = value / total * 100
            parts.append(
                f'<circle cx="{cx}" cy="{cy}" r="{r:.1f}" fill="none" stroke="{color}" stroke-width="{thickness}" '
                f'stroke-dasharray="{dash:.2f} {(c - dash):.2f}" stroke-dashoffset="{-offset:.2f}" '
                f'transform="rotate(-90 {cx} {cy})">'
                f'<title>{_esc(label)}: {value:.0f} ({pct:.0f}%)</title></circle>'
            )
            offset += dash

    center = ""
    if center_val:
        center = (
            f'<text x="{cx}" y="{cy - 3}" text-anchor="middle" font-size="19" font-weight="800" '
            f'fill="var(--text)">{_esc(center_val)}</text>'
            f'<text x="{cx}" y="{cy + 12}" text-anchor="middle" font-size="8" letter-spacing="0.04em" '
            f'fill="var(--text-muted)">{_esc(center_sub.upper())}</text>'
        )

    svg = (f'<svg viewBox="0 0 {size} {size}" width="{size}" height="{size}" role="img" '
           f'aria-label="{_esc(center_sub)} breakdown">{"".join(parts)}{center}</svg>')
    legend = "".join(
        f'<span class="donut-legend-item"><span class="donut-dot" style="background:{color}"></span>'
        f'{_esc(label)} <b>{value:.0f}</b></span>'
        for label, color, value in segments if value > 0
    )
    if total <= 0:
        legend = '<span class="donut-legend-item" style="color:var(--text-muted)">No data yet</span>'
    return f'<div class="donut-wrap"><div class="donut-chart">{svg}</div><div class="donut-legend">{legend}</div></div>'


def _milestone_status_donut(gap: dict, ipp: dict) -> str:
    segments = [
        ("Complete",    "var(--green)", gap["ipp_terminal"]),
        ("In Progress", "var(--blue)",  gap["ipp_in_progress"]),
        ("At Risk",     "var(--amber)", gap["ipp_at_risk"]),
        ("Not Started", "var(--grey)",  gap["ipp_not_started"]),
    ]
    return _svg_donut(segments, center_val=f"{ipp['completion_pct']:.0f}%", center_sub="IPP Complete")


def _jira_status_donut(gap: dict) -> str:
    segments = [
        ("Done",        "var(--green)", gap["jira_done"]),
        ("In Progress", "var(--blue)",  gap["jira_in_progress"]),
        ("Backlog",     "var(--grey)",  gap["jira_backlog"]),
    ]
    return _svg_donut(segments, center_val=f"{gap['jira_done_pct']:.0f}%", center_sub="JIRA Done")


def _feature_pipeline_donut(feat: dict) -> str:
    segments = [
        ("Done",       "var(--green)", feat["done"]),
        ("Late-stage", "var(--blue)",  feat["late"]),
        ("Mid-stage",  "var(--amber)", feat["mid"]),
        ("Early-stage","var(--grey)",  feat["early"]),
        ("Backlog",    "var(--border)", feat["backlog"]),
    ]
    return _svg_donut(segments, center_val=str(feat["total"]), center_sub="Features")


def _raid_composition_donut(raid: dict) -> str:
    segments = [
        ("Risk",   "var(--red)",   raid["risk"]),
        ("Issue",  "var(--amber)", raid["issue"]),
        ("Action", "var(--blue)",  raid["action"]),
    ]
    return _svg_donut(segments, center_val=str(raid["open"]), center_sub="RAID Open")


def _cr_status_donut(crs: dict) -> str:
    """CR composition — the visual RAID got and CRs didn't, on the same tab."""
    segments = [
        ("Open",        "var(--amber)", crs["open"]),
        ("Implemented", "var(--green)", crs["implemented"]),
        ("Rejected",    "var(--grey)",  crs["rejected"]),
    ]
    return _svg_donut(segments, center_val=str(crs["total"]), center_sub="CRs Total")


def _bug_severity_donut(bugs: dict) -> str:
    """Bug composition — Risk & CRs previously had zero visual for bugs at all."""
    other_open = max(0, bugs["open"] - bugs["critical"])
    segments = [
        ("Critical",   "var(--red)",   bugs["critical"]),
        ("Other Open", "var(--amber)", other_open),
        ("Done",       "var(--green)", bugs["done"]),
    ]
    return _svg_donut(segments, center_val=str(bugs["open"]), center_sub="Bugs Open")


def _render_release_html(p: dict, cfg: dict) -> str:
    rel         = p["release"]
    fix_ver     = p["fix_version"] or "—"
    near_term   = p["near_term"]
    health_lab  = p["health_label"]
    health_col  = p["health_color"]
    gen_at      = p["generated_at"]
    prog        = cfg["engagement"]["program_name"]
    eng         = cfg["engagement"]["engagement_label"]
    ipp         = p["ipp"]
    gap         = p["gap"]
    feat        = p["features"]
    bugs        = p["bugs"]
    crs         = p["crs"]
    raid        = p["raid"]
    pressure    = p["pressure"]
    milestones  = p["milestones_detail"]
    history     = p.get("history") or []
    insight     = p["insight"]
    named       = p.get("named") or {}
    sentinel    = p.get("sentinel") or []
    why_status  = p.get("why_status") or {}
    why_explanation = why_status.get("explanation", "") if isinstance(why_status, dict) else ""

    # Pre-compute color classes
    hc = health_col   # "red" | "amber" | "green"
    ipp_color  = _RED if ipp["completion_pct"] < 50 else (_AMBER if ipp["completion_pct"] < 75 else _GREEN)
    jira_color = _RED if gap["jira_done_pct"] < 20  else (_AMBER if gap["jira_done_pct"] < 60  else _GREEN)
    bug_color  = _RED if bugs["critical"] >= 3 else (_AMBER if bugs["open"] > 20 else _GREEN)
    raid_color = _RED if raid["escalated"] >= 1 else (_AMBER if raid["open"] > 10 else _GREEN)
    sig_label, sig_color = _signal_label(gap["signal"])
    nt_banner = '<div class="nt-banner">Near-Term Release — Heightened Focus</div>' if near_term else ""

    # ---- Dual-bar chart: IPP vs JIRA ----
    ipp_pct_bar  = _pct_bar(ipp["completion_pct"],  ipp_color,  show_pct=False)
    jira_pct_bar = _pct_bar(gap["jira_done_pct"],   jira_color, show_pct=False)

    dual_bar_html = f"""
<div class="dual-bar-wrap">
  <div class="dual-bar-row">
    <span class="dual-bar-lbl">IPP Milestones</span>
    <div class="dual-bar-track-wrap">{ipp_pct_bar}</div>
    <span class="dual-bar-val">{ipp['completion_pct']:.0f}%</span>
  </div>
  <div class="dual-bar-row">
    <span class="dual-bar-lbl">JIRA Done</span>
    <div class="dual-bar-track-wrap">{jira_pct_bar}</div>
    <span class="dual-bar-val">{gap['jira_done_pct']:.0f}%</span>
  </div>
  <div class="dual-bar-gap-note">{_chip(sig_label, sig_color)}&nbsp; Delta: {gap['delta_pct']:+.1f}pp &middot; JIRA fix version: {fix_ver}</div>
</div>"""

    stacked_fallback_html = '<span style="color:var(--text-muted);font-size:11px">No features linked to this release</span>'
    named_features_html = _named_features_block(feat["total"], named.get("features", []))

    # ---- Named RAID / CR / Defect detail ----
    raid_named_html = _named_pressure_block(raid["open"], named.get("raid_open", []), "RAID Items")
    cr_named_html   = _named_pressure_block(crs["open"],  named.get("crs_open", []),  "Change Requests")
    defects_named_html = _named_pressure_block(bugs["open"], named.get("bugs_open", []), "Open Defects")
    pressure_named_html = (
        f'<div class="two-col" style="margin-top:14px">{raid_named_html}{cr_named_html}</div>'
        if (raid_named_html or cr_named_html) else ""
    )

    # ---- Sentinel drift banner ----
    sentinel_banner_html = _sentinel_banner_html(sentinel)

    # ---- Delivery trend (burn-up / burn-down) ----
    trend_block_html = _delivery_trend_block(history)

    # ---- Snapshot donuts (composition at a single point in time, not trend) ----
    milestone_donut_html = _milestone_status_donut(gap, ipp)
    jira_donut_html       = _jira_status_donut(gap)
    feature_donut_html    = _feature_pipeline_donut(feat) if feat["total"] > 0 else ""
    raid_donut_html       = _raid_composition_donut(raid) if raid["open"] > 0 else ""
    cr_donut_html         = _cr_status_donut(crs) if crs["total"] > 0 else ""
    bug_donut_html        = _bug_severity_donut(bugs) if bugs["open"] > 0 else ""
    risk_donuts = "".join(d for d in (raid_donut_html, cr_donut_html, bug_donut_html) if d)

    # ---- Pressure tiles ----
    def _tile(label: str, val: str, sub: str, color: str) -> str:
        border = {"red":"#C8102E","amber":"#B45309","green":"#15803D","muted":"var(--border)"}.get(color,"var(--border)")
        return (
            f'<div class="p-tile" style="border-top:3px solid {border}">'
            f'<div class="p-tile-val" style="color:{border}">{val}</div>'
            f'<div class="p-tile-lbl">{label}</div>'
            f'<div class="p-tile-sub">{sub}</div></div>'
        )

    tiles_html = (
        _tile("Open Bugs", str(bugs["open"]),
              f"{bugs['critical']} critical" if bugs["critical"] else f"{bugs['total']} total",
              bug_color) +
        _tile("Open CRs", str(crs["open"]),
              f"{crs['implemented']} implemented / {crs['rejected']} rejected",
              _AMBER if crs["open"] > 5 else _GREEN) +
        _tile("RAID Open", str(raid["open"]),
              f"{raid['escalated']} escalated to CCB",
              raid_color) +
        _tile("RAID Breakdown", f"R{raid['risk']} / I{raid['issue']} / A{raid['action']}",
              "Risk / Issue / Action",
              _MUTED) +
        _tile("Multi-Release", str(pressure["multi_release"]),
              "items shared across releases",
              _AMBER if pressure["multi_release"] > 20 else _MUTED)
    )

    # ---- Milestone detail table ----
    def _ms_row(ms: dict) -> str:
        if ms["overdue"]:
            overdue_chip = _chip(_esc(ms["overdue_label"].upper() or "OVERDUE"), _RED)
        elif ms["stale_flag"]:
            # Flagged late in Smartsheet but already Complete/Not Applicable —
            # informational, not urgent. Muted, not red.
            overdue_chip = (f'<span class="stale-flag-note" title="Smartsheet still shows a leftover '
                           f'&quot;{_esc(ms["overdue_label"])}&quot; note from before this closed out.">'
                           f'completed {_esc(ms["overdue_label"])}</span>')
        else:
            overdue_chip = ""
        if ms["jira_keys"]:
            keys = [k.strip() for k in re.split(r"[,;/\s]+", ms["jira_keys"]) if re.match(r"^[A-Z]+-\d+$", k.strip())]
            jira_txt = (' '.join(_jira_link(k) for k in keys[:6]) if keys
                        else f'<span style="font-size:9px;color:var(--text-muted)">{_esc(ms["jira_keys"][:40])}</span>')
            jira_txt = f'<div style="font-size:9px;margin-top:2px">{jira_txt}</div>'
        else:
            jira_txt = ""
        activity_short = ms["activity"][:60] + ("…" if len(ms["activity"]) > 60 else "")
        team = ms["team"] or "Unassigned"
        return (
            f'<tr class="{"overdue-row" if ms["overdue"] else ""}" '
            f'data-status="{_esc(ms["status"].lower())}" data-team="{_esc(team)}" '
            f'data-overdue="{"1" if ms["overdue"] else "0"}" '
            f'data-search="{_esc((ms["activity"] + " " + team + " " + ms["workstream"]).lower())}">'
            f'<td><span style="font-size:11px">{activity_short}</span><br>{jira_txt}</td>'
            f'<td style="white-space:nowrap">{ms["end_date"]}</td>'
            f'<td>{_esc(team)}</td>'
            f'<td>{_esc(ms["workstream"])}</td>'
            f'<td>{_esc(ms["status"])} {overdue_chip}</td>'
            f'</tr>'
        )

    if milestones:
        ms_rows_html = "\n".join(_ms_row(m) for m in milestones)
        teams = sorted({(m["team"] or "Unassigned") for m in milestones})
        team_opts = "".join(f'<option value="{_esc(t)}">{_esc(t)}</option>' for t in teams)
        ms_table_html = f"""
<div class="ms-filter-bar">
  <input type="search" id="ms-search" class="ms-filter-input" placeholder="Search activity, team, workstream…" oninput="rpFilterMilestones()">
  <select id="ms-team" class="ms-filter-select" onchange="rpFilterMilestones()">
    <option value="">All teams</option>
    {team_opts}
  </select>
  <label class="ms-filter-check"><input type="checkbox" id="ms-overdue-only" onchange="rpFilterMilestones()"> Overdue only</label>
  <span class="ms-filter-count" id="ms-filter-count"></span>
</div>
<div class="tbl-wrap">
<table class="data-tbl" id="ms-table">
<thead><tr><th>Activity</th><th>Due Date</th><th>Team</th><th>Workstream</th><th>Status</th></tr></thead>
<tbody>{ms_rows_html}</tbody>
</table>
</div>
<div class="empty-txt" id="ms-no-match" style="display:none">No milestones match the current filter.</div>"""
        if len(milestones) >= 50:
            ms_table_html += '<div class="note-txt">Showing top 50 milestones (overdue first). Run with --release for full detail.</div>'
    else:
        ms_table_html = '<div class="empty-txt">No milestone detail rows for this release.</div>'

    # ---- Insight box ----
    src_map = {"ai": "AI-synthesized (Claude Haiku)", "ai_cached": "AI-synthesized · cached",
               "deterministic": "Rules-based · AI disabled"}
    insight_src_lbl = src_map.get(insight["source"], insight["source"])
    insight_html = f"""
<div class="insight-box">
  <div class="insight-label">Program Intelligence</div>
  <p style="margin:0 0 8px">{insight['text'] or 'Insufficient data to generate insight for this release.'}</p>
  <div class="insight-src">{insight_src_lbl}</div>
</div>"""

    # ---- IPP detail strip ----
    ipp_detail_html = f"""
<div class="ipp-strip">
  <div class="ipp-cell">
    <div class="ipp-big">{ipp['milestone_complete']}<span style="font-size:12px;color:var(--text-muted)">/{ipp['milestone_total']}</span></div>
    <div class="ipp-sub">Milestones Complete</div>
  </div>
  <div class="ipp-cell">
    <div class="ipp-big" style="color:{'#C8102E' if ipp['milestone_at_risk'] > 0 else 'var(--text)'}">{ipp['milestone_at_risk']}</div>
    <div class="ipp-sub">At Risk</div>
  </div>
  <div class="ipp-cell" title="Still-open milestones only. {ipp['subtask_overdue_count']} subtask{'s' if ipp['subtask_overdue_count'] != 1 else ''} are also flagged overdue underneath these milestones.{f" {ipp['stale_flag_count']} more milestone{'s are' if ipp['stale_flag_count'] != 1 else ' is'} already Complete/Not Applicable but still carry a leftover late-flag from Smartsheet — see the Milestones tab." if ipp['stale_flag_count'] else ''}">
    <div class="ipp-big" style="color:{'#C8102E' if ipp['overdue_count'] > 30 else '#B45309' if ipp['overdue_count'] > 10 else 'var(--text)'}">{ipp['overdue_count']}</div>
    <div class="ipp-sub ipp-sub-hint">Overdue (Milestones)</div>
  </div>
  <div class="ipp-cell">
    <div class="ipp-big">{ipp['trend_arrow']}</div>
    <div class="ipp-sub">Velocity ({ipp['trend_label']})</div>
  </div>
  <div class="ipp-cell">
    <div class="ipp-big">{ipp['delta_pct']:+.1f}pp</div>
    <div class="ipp-sub">vs. Prior Period</div>
  </div>
</div>"""

    health_border = {"red":"#C8102E","amber":"#B45309","green":"#15803D"}.get(hc,"var(--border)")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{rel} — Release Status | {prog}</title>
{_FONTS_LINK}
<style>
{_CSS_BASE}
{_CSS_COMPONENTS}
{_CSS_PI_SHIM}
/* ---- Reset ---- */
*, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}

body {{ font-family: var(--pi-font-sans); background: var(--bg); color: var(--text);
        font-size: 13px; line-height: 1.5; }}

/* ---- Header ---- */
.page-header {{ background: var(--navy); color: #fff; padding: 22px 32px 18px; }}
.header-top {{ display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; }}
.header-prog {{ font-size: 10px; text-transform: uppercase; letter-spacing: .1em;
                color: rgba(255,255,255,.55); margin-bottom: 6px; }}
.header-rel {{ font-size: 28px; font-weight: 800; letter-spacing: -.015em; line-height: 1.1; }}
.header-meta {{ font-size: 10.5px; color: rgba(255,255,255,.5); margin-top: 6px; }}
.health-badge {{
  display: inline-flex; align-items: center; gap: 7px; border-radius: 999px;
  padding: 7px 16px 7px 12px; font-size: 12px; font-weight: 800;
  letter-spacing: .05em; text-transform: uppercase; color: #fff;
  background: rgba(255,255,255,.08); border: 1.5px solid {health_border};
  align-self: center; white-space: nowrap; box-shadow: 0 0 0 3px {health_border}22;
}}
.health-badge::before {{
  content: ""; width: 9px; height: 9px; border-radius: 50%; background: {health_border};
  box-shadow: 0 0 6px {health_border}; flex-shrink: 0;
}}

/* ---- Near-term banner ---- */
.nt-banner {{ background: var(--blue); color: #fff; text-align: center; font-size: 10px;
              font-weight: 700; letter-spacing: .08em; text-transform: uppercase; padding: 5px; }}

/* ---- Layout ---- */
.page-body {{ max-width: 1000px; margin: 0 auto; padding: 24px 20px 48px; }}
.section {{ background: var(--card-bg); border: 1px solid var(--border);
            border-left: 4px solid var(--blue); margin-bottom: 20px; padding: 18px 20px;
            border-radius: 0 6px 6px 0; transition: box-shadow .15s; }}
.section:hover {{ box-shadow: 0 2px 10px rgba(0,0,0,.05); }}
.section.accent-red   {{ border-left-color: #C8102E; }}
.section.accent-amber {{ border-left-color: #B45309; }}
.section.accent-green {{ border-left-color: #15803D; }}
.section-title {{ font-size: 10px; font-weight: 800; text-transform: uppercase;
                  letter-spacing: .1em; color: var(--text-muted); margin-bottom: 14px; }}

/* ---- Dual bar ---- */
.dual-bar-wrap {{ display: flex; flex-direction: column; gap: 10px; }}
.dual-bar-row {{ display: flex; align-items: center; gap: 10px; }}
.dual-bar-lbl {{ font-size: 11px; color: var(--text-muted); width: 120px; flex-shrink: 0; }}
.dual-bar-track-wrap {{ flex: 1; }}
.dual-bar-val {{ font-size: 13px; font-weight: 700; font-variant-numeric: tabular-nums; width: 42px; text-align: right; }}
.dual-bar-gap-note {{ font-size: 10px; color: var(--text-muted); padding-top: 4px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
.prog-track {{ height: 8px; background: var(--border); width: 100%; }}
.prog-fill  {{ height: 100%; }}

/* ---- IPP strip ---- */
.ipp-strip {{ display: flex; gap: 0; border: 1px solid var(--border); background: var(--muted-bg); }}
.ipp-cell {{ flex: 1; padding: 12px 10px; border-right: 1px solid var(--border); text-align: center; }}
.ipp-cell:last-child {{ border-right: none; }}
.ipp-big {{ font-size: 20px; font-weight: 800; font-variant-numeric: tabular-nums; }}
.ipp-sub {{ font-size: 9px; color: var(--text-muted); text-transform: uppercase; letter-spacing: .05em; margin-top: 2px; }}
.ipp-cell[title] {{ cursor: help; }}
.ipp-sub-hint {{ border-bottom: 1px dotted var(--text-muted); display: inline-block; }}

/* ---- Pressure tiles ---- */
.tiles-grid {{ display: flex; gap: 10px; flex-wrap: wrap; }}
.p-tile {{ background: var(--muted-bg); border: 1px solid var(--border); border-radius: 4px;
           flex: 1; min-width: 130px; padding: 12px 14px; transition: transform .12s, box-shadow .12s; }}
.p-tile:hover {{ transform: translateY(-1px); box-shadow: 0 3px 10px rgba(0,0,0,.06); }}
.p-tile-val {{ font-size: 22px; font-weight: 800; font-variant-numeric: tabular-nums; }}
.p-tile-lbl {{ font-size: 10px; font-weight: 700; text-transform: uppercase;
               letter-spacing: .06em; color: var(--text-muted); margin-top: 2px; }}
.p-tile-sub {{ font-size: 10px; color: var(--text-muted); margin-top: 2px; }}

/* ---- Feature stacked bar ---- */
.feat-section {{ margin-top: 14px; }}
.feat-title {{ font-size: 10px; color: var(--text-muted); font-weight: 700;
               text-transform: uppercase; letter-spacing: .06em; margin-bottom: 8px; }}
.feat-total {{ font-size: 11px; color: var(--text-muted); margin-bottom: 6px; }}

/* ---- Milestone table ---- */
.tbl-wrap {{ overflow-x: auto; }}
.data-tbl {{ width: 100%; border-collapse: collapse; font-size: 11px; }}
.data-tbl th {{ background: var(--muted-bg); font-size: 9px; font-weight: 700;
                text-transform: uppercase; letter-spacing: .05em;
                padding: 6px 8px; border-bottom: 2px solid var(--border);
                text-align: left; color: var(--text-muted); white-space: nowrap; }}
.data-tbl td {{ padding: 6px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }}
.overdue-row td {{ background: rgba(200,16,46,.05); }}
.overdue-row:hover td {{ background: rgba(200,16,46,.08); }}

/* ---- Milestone filter bar (select-through, not scroll-all) ---- */
.ms-filter-bar {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }}
.ms-filter-input {{ flex: 1; min-width: 180px; padding: 7px 10px; font-size: 11px;
                     border: 1px solid var(--border); border-radius: 4px; background: var(--card-bg);
                     color: var(--text); font-family: inherit; }}
.ms-filter-input:focus {{ outline: none; border-color: var(--blue); }}
.ms-filter-select {{ padding: 7px 10px; font-size: 11px; border: 1px solid var(--border);
                      border-radius: 4px; background: var(--card-bg); color: var(--text); font-family: inherit; }}
.ms-filter-check {{ font-size: 11px; color: var(--text-muted); display: flex; align-items: center; gap: 5px;
                     white-space: nowrap; cursor: pointer; }}
.ms-filter-count {{ font-size: 10px; color: var(--text-muted); margin-left: auto; white-space: nowrap; }}

/* ---- Named item lists (Feature / RAID / CR detail) ---- */
.named-list {{ margin-top: 8px; border: 1px solid var(--border); border-radius: 4px; overflow: hidden; }}
.named-item {{ display: grid; grid-template-columns: 78px 1fr 110px 96px; align-items: baseline;
               gap: 8px; padding: 6px 10px; border-bottom: 1px solid var(--border); font-size: 10px;
               transition: background .1s; }}
.named-item:hover {{ background: var(--muted-bg); }}
.named-item:last-child {{ border-bottom: none; }}
.named-key {{ font-family: ui-monospace, 'SF Mono', Consolas, monospace; font-weight: 700; }}
.named-summary {{ color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.named-assignee {{ color: var(--text-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.named-status {{ color: var(--text-muted); text-align: right; text-transform: uppercase;
                  font-size: 9px; letter-spacing: .03em; white-space: nowrap; }}
@media (max-width: 640px) {{
  .named-item {{ grid-template-columns: 70px 1fr; }}
  .named-assignee, .named-status {{ display: none; }}
}}

/* ---- Actionable links ---- */
.jira-link {{ color: var(--blue); text-decoration: none; }}
.jira-link:hover {{ text-decoration: underline; }}

/* ---- Sentinel drift banner ---- */
.sentinel-banner {{ background: var(--muted-bg); border-left: 4px solid var(--amber);
                     padding: 12px 16px; margin-bottom: 16px; }}
.sentinel-eyebrow {{ font-size: 9px; font-weight: 800; text-transform: uppercase;
                      letter-spacing: .1em; margin-bottom: 6px; }}
.sentinel-item {{ font-size: 11px; color: var(--text); margin-bottom: 4px; }}
.sentinel-item:last-child {{ margin-bottom: 0; }}
.sentinel-action {{ color: var(--text-muted); font-size: 10px; }}

/* ---- Insight box ---- */
.insight-box {{ background: var(--insight-bg); border-left: 4px solid var(--insight-bdr);
                padding: 14px 16px; margin-bottom: 20px; }}
.insight-label {{ font-size: 9px; font-weight: 800; text-transform: uppercase;
                  letter-spacing: .1em; color: var(--insight-bdr); margin-bottom: 8px; }}
.insight-src {{ font-size: 9px; color: var(--text-muted); margin-top: 8px; }}

/* ---- Chips ---- */
.chip {{ border-radius: 0; padding: 2px 7px; font-size: 9px; font-weight: 800;
         display: inline-block; text-transform: uppercase; letter-spacing: .04em; }}
.chip-red   {{ background: #C8102E; color: #fff; }}
.chip-amber {{ background: #B45309; color: #fff; }}
.chip-green {{ background: #15803D; color: #fff; }}
.chip-muted {{ background: var(--border); color: var(--text-muted); }}
.stale-flag-note {{ font-size: 9px; color: var(--text-muted); font-style: italic;
                     cursor: help; border-bottom: 1px dotted var(--text-muted); }}

/* ---- Snapshot donuts ---- */
.snapshot-row {{ display: flex; flex-wrap: wrap; gap: 28px; }}
.snapshot-split {{ display: flex; flex-wrap: wrap; gap: 20px; align-items: center; }}
.snapshot-split-donut {{ flex-shrink: 0; }}
.snapshot-split-detail {{ flex: 1; min-width: 220px; }}
.donut-wrap {{ display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 6px;
               border-radius: 8px; transition: background .15s; }}
.donut-wrap:hover {{ background: var(--muted-bg); }}
.donut-chart svg {{ display: block; }}
.donut-chart svg circle {{ transition: opacity .1s; }}
.donut-chart:hover svg circle:hover {{ opacity: .75; }}
.donut-legend {{ display: flex; flex-wrap: wrap; gap: 4px 12px; justify-content: center; max-width: 200px; }}
.donut-legend-item {{ font-size: 10px; color: var(--text-muted); display: inline-flex; align-items: center; gap: 5px; }}
.donut-legend-item b {{ color: var(--text); font-variant-numeric: tabular-nums; }}
.donut-dot {{ width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex-shrink: 0; }}

/* ---- Misc ---- */
.note-txt {{ font-size: 10px; color: var(--text-muted); margin-top: 8px; }}
.empty-txt {{ font-size: 11px; color: var(--text-muted); padding: 16px 0; }}
.two-col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}

/* ---- Tabs (select-through, not scroll-all) ---- */
.rp-tabs {{
  display: flex; gap: 4px; padding: 0 20px; background: var(--card-bg);
  border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 5;
  overflow-x: auto;
}}
.rp-tab {{
  padding: 13px 16px; font-size: 11px; font-weight: 700; text-transform: uppercase;
  letter-spacing: .05em; color: var(--text-muted); cursor: pointer; white-space: nowrap;
  border-bottom: 2px solid transparent; transition: color .12s, border-color .12s;
  user-select: none; background: none; border-left: none; border-right: none; border-top: none;
  font-family: inherit;
}}
.rp-tab:hover {{ color: var(--text); }}
.rp-tab.active {{ color: var(--blue); border-bottom-color: var(--blue); }}
.rp-tab .rp-tab-badge {{
  display: inline-block; margin-left: 5px; padding: 1px 5px; border-radius: 8px;
  font-size: 9px; font-weight: 800; background: var(--muted-bg); color: var(--text-muted);
}}
.rp-panel {{ display: none; }}
.rp-panel.active {{ display: block; }}

/* ---- Print ---- */
@media print {{
  body {{ background: #fff; color: #000; }}
  .page-header {{ background: #0D1B2E !important; -webkit-print-color-adjust: exact; }}
  .section {{ break-inside: avoid; }}
  .data-tbl {{ font-size: 9px; }}
  .rp-tabs {{ display: none; }}
  .rp-panel {{ display: block !important; break-before: page; }}
}}

/* ---- Responsive ---- */
@media (max-width: 640px) {{
  .two-col {{ grid-template-columns: 1fr; }}
  .dual-bar-lbl {{ width: 80px; }}
  .ipp-strip {{ flex-wrap: wrap; }}
  .ipp-cell {{ min-width: 50%; }}
}}

/* ---- Why-status causal explanation ---- */
.why-status-bar {{
  margin-top: 12px; font-size: 12px; color: rgba(255,255,255,.8); line-height: 1.55;
  padding: 10px 14px; background: rgba(255,255,255,.06); border-radius: 4px;
  border-left: 3px solid rgba(255,255,255,.25);
}}
</style>
</head>
<body>

<div class="page-header">
  {nt_banner}
  <div class="header-top" style="margin-top:{'10px' if near_term else '0'}">
    <div>
      <div class="header-prog">{prog} &middot; {eng}</div>
      <div class="header-rel">{rel}</div>
      <div class="header-meta">JIRA Fix Version: {fix_ver} &middot; Generated {gen_at[:10]}</div>
    </div>
    <div class="health-badge">{health_lab}</div>
  </div>
  {f'<div class="why-status-bar">{_esc(why_explanation)}</div>' if why_explanation else ""}
</div>

<nav class="rp-tabs" role="tablist" onkeydown="rpTabKey(event)">
  <button class="rp-tab active" role="tab" tabindex="0" onclick="rpSetTab(0)">Overview</button>
  <button class="rp-tab" role="tab" tabindex="-1" onclick="rpSetTab(1)">Delivery<span class="rp-tab-badge">{feat['total']}</span></button>
  <button class="rp-tab" role="tab" tabindex="-1" onclick="rpSetTab(2)">Risk &amp; CRs<span class="rp-tab-badge">{raid['open'] + crs['open']}</span></button>
  <button class="rp-tab" role="tab" tabindex="-1" onclick="rpSetTab(3)">Milestones<span class="rp-tab-badge">{len(milestones)}</span></button>
  <button class="rp-tab" role="tab" tabindex="-1" onclick="rpSetTab(4)">Defects<span class="rp-tab-badge">{bugs['open']}</span></button>
</nav>

<div class="page-body">

<!-- Overview -->
<div class="rp-panel active">
  {sentinel_banner_html}
  {insight_html}

  <div class="section {'accent-red' if hc == 'red' else 'accent-amber' if hc == 'amber' else 'accent-green'}">
    <div class="section-title">Delivery Alignment</div>
    <div style="font-size:10px;color:var(--text-muted);margin-bottom:8px;font-weight:700;text-transform:uppercase;letter-spacing:.05em">IPP vs. JIRA Completion</div>
    {dual_bar_html}
  </div>

  <div class="section">
    <div class="section-title">Current Snapshot</div>
    <div class="note-txt" style="margin-top:-6px;margin-bottom:10px">Composition as of this run — not a trend; see Delivery Trend below for movement over time.</div>
    <div class="snapshot-row">
      {milestone_donut_html}
      {jira_donut_html}
    </div>
  </div>

  <div class="section">
    <div class="section-title">Delivery Trend</div>
    {trend_block_html}
  </div>

  <div class="section">
    <div class="section-title">IPP Milestone Health</div>
    {ipp_detail_html}
    <div style="margin-top:12px">{_pct_bar(ipp['completion_pct'], ipp_color)}</div>
  </div>
</div>

<!-- Delivery -->
<div class="rp-panel">
  <div class="section">
    <div class="section-title">Feature Pipeline</div>
    <div class="snapshot-split">
      <div class="snapshot-split-donut">{feature_donut_html or stacked_fallback_html}</div>
      <div class="snapshot-split-detail">
        <div class="feat-total">{feat['total']} features &middot; {feat['done_pct']:.0f}% done &middot; {feat['multi']} multi-release</div>
        <div class="note-txt">{feat['multi']} of these are shared across multiple releases — their status here may be driven by work happening on another release.</div>
      </div>
    </div>
    {named_features_html}
  </div>
</div>

<!-- Risk & CRs -->
<div class="rp-panel">
  <div class="section {'accent-red' if raid['escalated'] >= 1 or bugs['critical'] >= 3 else 'accent-amber' if bugs['open'] > 20 or crs['open'] > 10 else ''}">
    <div class="section-title">JIRA Pressure</div>
    <div class="tiles-grid">{tiles_html}</div>
    {'<div class="snapshot-row" style="margin-top:14px">' + risk_donuts + '</div>' if risk_donuts else ''}
    {pressure_named_html}
    {'<div class="note-txt" style="margin-top:12px">' + pressure["advisory"][:200] + '</div>' if pressure.get("advisory") else ''}
  </div>
</div>

<!-- Milestones -->
<div class="rp-panel">
  <div class="section">
    <div class="section-title">Milestone Detail</div>
    {ms_table_html}
  </div>
</div>

<!-- Defects -->
<div class="rp-panel">
  <div class="section {'accent-red' if bugs['critical'] >= 3 else 'accent-amber' if bugs['open'] > 20 else ''}">
    <div class="section-title">Open Defects ({bugs['open']} open &middot; {bugs['critical']} critical)</div>
    <div class="tiles-grid" style="margin-bottom:14px">
      {_tile("Open Bugs", str(bugs["open"]), f"{bugs['critical']} critical", bug_color)}
      {_tile("Total Bugs", str(bugs["total"]), f"{bugs['done']} resolved", _MUTED)}
    </div>
    {defects_named_html or '<div class="empty-txt">No open defects for this release — or defect data not yet available in this environment.</div>'}
    {'<div class="note-txt" style="margin-top:10px">Showing highest-priority open defects. Critical = P1 in JIRA.</div>' if named.get("bugs_open") else ''}
  </div>
</div>

</div><!-- /page-body -->

<div style="border-top:1px solid var(--border);padding:12px 32px;font-size:9px;color:var(--text-muted);display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px">
  <span>PI Enablement Lite &mdash; {prog} Release Report</span>
  <span>Generated {gen_at[:19].replace('T',' ')} UTC</span>
</div>

<script>
var RP_TAB_NAMES = ['overview', 'delivery', 'risk', 'milestones', 'defects'];

function rpSetTab(n, fromHash) {{
  var tabs = document.querySelectorAll('.rp-tab');
  tabs.forEach(function(t, i) {{
    t.classList.toggle('active', i === n);
    t.tabIndex = i === n ? 0 : -1;
  }});
  document.querySelectorAll('.rp-panel').forEach(function(p, i) {{ p.classList.toggle('active', i === n); }});
  if (!fromHash) {{
    history.replaceState(null, '', '#' + RP_TAB_NAMES[n]);
    window.scrollTo({{top: 0, behavior: 'instant'}});
  }}
}}

function rpTabKey(e) {{
  var tabs = Array.prototype.slice.call(document.querySelectorAll('.rp-tab'));
  var cur = tabs.findIndex(function(t) {{ return t.classList.contains('active'); }});
  var next = null;
  if (e.key === 'ArrowRight') next = (cur + 1) % tabs.length;
  else if (e.key === 'ArrowLeft') next = (cur - 1 + tabs.length) % tabs.length;
  else if (e.key === 'Home') next = 0;
  else if (e.key === 'End') next = tabs.length - 1;
  if (next !== null) {{ e.preventDefault(); rpSetTab(next); tabs[next].focus(); }}
}}

function rpInitTabFromHash() {{
  var idx = RP_TAB_NAMES.indexOf((location.hash || '').replace('#', ''));
  if (idx > 0) rpSetTab(idx, true);
}}
window.addEventListener('hashchange', function() {{
  var idx = RP_TAB_NAMES.indexOf((location.hash || '').replace('#', ''));
  if (idx >= 0) rpSetTab(idx, true);
}});
document.addEventListener('DOMContentLoaded', rpInitTabFromHash);

function rpFilterMilestones() {{
  var table = document.getElementById('ms-table');
  if (!table) return;
  var q       = (document.getElementById('ms-search').value || '').toLowerCase();
  var team    = document.getElementById('ms-team').value;
  var odOnly  = document.getElementById('ms-overdue-only').checked;
  var rows    = table.querySelectorAll('tbody tr');
  var shown   = 0;
  rows.forEach(function(row) {{
    var matchesQ    = !q || row.dataset.search.indexOf(q) !== -1;
    var matchesTeam = !team || row.dataset.team === team;
    var matchesOd   = !odOnly || row.dataset.overdue === '1';
    var visible     = matchesQ && matchesTeam && matchesOd;
    row.style.display = visible ? '' : 'none';
    if (visible) shown++;
  }});
  document.getElementById('ms-filter-count').textContent = shown + ' of ' + rows.length + ' shown';
  document.getElementById('ms-no-match').style.display = shown === 0 ? 'block' : 'none';
  table.style.display = shown === 0 ? 'none' : '';
}}
document.addEventListener('DOMContentLoaded', function() {{
  if (document.getElementById('ms-table')) rpFilterMilestones();
}});
</script>

</body>
</html>"""


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _find_fix_version(release: str, paths: _Paths) -> str:
    """Look up the JIRA fix version from the release pressure table."""
    rows = _load_csv(paths.cs("cs_jira_release_pressure"))
    for r in rows:
        if (r.get("ipp_release") or "").strip() == release:
            return (r.get("jira_fix_version") or "").strip()
    # Fall back to qualification table
    rows2 = _load_csv(paths.cs("cross_source_qualification"))
    for r in rows2:
        if (r.get("ipp_release") or "").strip() == release:
            return (r.get("jira_fix_version") or "").strip()
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Per-release status page generator")
    parser.add_argument("--root",      default=None, help="Path to Reporting/ root directory")
    parser.add_argument("--narrative", action="store_true", help="Enable Claude Haiku AI insight")
    parser.add_argument("--release",   default=None, help="Generate only this release (exact name)")
    parser.add_argument("--dry-run",   action="store_true", help="Print payload summary; do not write files")
    args = parser.parse_args()

    root = _find_root(args.root)
    cfg_path = root / "exec_report" / "config" / "exec_report_config.json"
    if not cfg_path.exists():
        print(f"[error] Config not found: {cfg_path}", file=sys.stderr)
        return 1

    cfg       = _load_json_config(cfg_path)
    paths     = _Paths(root, cfg)
    pages_dir = paths.pages_dir()
    pages_dir.mkdir(parents=True, exist_ok=True)

    active    = cfg["active_releases"]["include"]
    near_set  = set(cfg["active_releases"]["near_term"])
    tok       = cfg["sources"]["ss_consumer_token"]
    stamp     = _utc_stamp()

    if args.release:
        if args.release not in active:
            print(f"[error] Release '{args.release}' not in active_releases. Available: {active}",
                  file=sys.stderr)
            return 1
        releases = [args.release]
    else:
        releases = active

    cache = _load_insight_cache(pages_dir) if not args.dry_run else {}

    # Load per-release why_status from intelligence synthesis
    why_status_map: dict = {}
    intel_path = root / "exec_report" / "outputs" / "payloads" / "intelligence_latest.json"
    if intel_path.exists():
        try:
            intel_data = json.loads(intel_path.read_text(encoding="utf-8"))
            why_status_map = intel_data.get("why_status", {}) or {}
        except Exception:
            pass

    db_path = _find_db(root)
    if db_path:
        print(f"  [db] Found reporting DB: {db_path}")
    sentinel_warnings = _load_sentinel_warnings(pages_dir)
    if sentinel_warnings:
        crit = sum(1 for w in sentinel_warnings if w.get("severity") == "critical")
        warn = sum(1 for w in sentinel_warnings if w.get("severity") == "warning")
        if crit or warn:
            print(f"  [sentinel] {crit} critical / {warn} warning(s) loaded")

    errors = 0
    for rel in releases:
        slug     = _slugify(rel)
        fix_ver  = _find_fix_version(rel, paths)
        near_term= rel in near_set

        print(f"  Processing: {rel} (fix_version={fix_ver or 'none'}, near_term={near_term})")

        try:
            db_ctx   = _get_db_context(db_path, fix_ver, limit=20)
            rel_sent = _sentinel_for_release(sentinel_warnings, rel)
            payload  = _build_release_payload(rel, fix_ver, near_term, paths, cfg,
                                              named=db_ctx, sentinel=rel_sent)

            # Insight
            if args.narrative and not args.dry_run:
                text, source = _ai_insight(payload, cfg, cache)
            else:
                text   = _deterministic_insight(payload)
                source = "deterministic"
            payload["insight"]    = {"text": text, "source": source}
            payload["why_status"] = why_status_map.get(rel, {})

            if args.dry_run:
                ipp = payload["ipp"]
                print(f"    IPP: {ipp['completion_pct']:.1f}%  JIRA: {payload['gap']['jira_done_pct']:.1f}%  "
                      f"Signal: {payload['gap']['signal']}  Health: {payload['health_label']}")
                print(f"    Features: {payload['features']['total']}  Bugs open: {payload['bugs']['open']}  "
                      f"RAID escalated: {payload['raid']['escalated']}")
                print(f"    Milestones detail rows: {len(payload['milestones_detail'])}")
                print(f"    Named: {len(db_ctx['features'])} features, {len(db_ctx['raid_open'])} RAID open, "
                      f"{len(db_ctx['crs_open'])} CRs open  ·  Sentinel warnings: {len(rel_sent)}")
                print(f"    Insight ({source}): {text[:100]}...")
                continue

            html_body = _render_release_html(payload, cfg)

            # Write timestamped + latest
            ts_name     = f"release_{tok}_{slug}_{stamp}.html"
            latest_name = f"release_{tok}_{slug}_latest.html"
            ts_path     = pages_dir / ts_name
            latest_path = pages_dir / latest_name

            with open(ts_path, "w", encoding="utf-8") as fh:
                fh.write(html_body)
            with open(latest_path, "w", encoding="utf-8") as fh:
                fh.write(html_body)

            print(f"    -> {latest_path}")

        except Exception:
            print(f"  [error] Failed for release '{rel}':", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            errors += 1

    if not args.dry_run:
        # Prune cache entries for releases no longer in the active config.
        # Keeps the cache from growing indefinitely with retired release names.
        active_set = set(active)  # full active list, not the filtered `releases` subset
        stale_keys = [k for k, v in cache.items() if v.get("release") not in active_set]
        for k in stale_keys:
            del cache[k]
        if stale_keys:
            print(f"  Pruned {len(stale_keys)} stale cache entry/entries for retired releases.")
        _save_insight_cache(pages_dir, cache)

    print(f"\n  Done. {len(releases) - errors}/{len(releases)} releases processed.")
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
