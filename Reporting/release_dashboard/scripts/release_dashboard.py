"""release_dashboard.py — Interactive HTML release health dashboard.

Generates a self-contained, zero-dependency HTML dashboard from the
cross-source consumer CSVs.  Data is embedded as JSON in a <script> tag
so the file can be emailed or published as a shareable artifact without
any server infrastructure.

Features
--------
- KPI summary cards (releases, qualified, gaps, at-risk milestones, signal drifts)
- Signal drift alert banner — CRITICAL or WARNING when a release changed status
- Sortable, filterable qualification table with signal badges
- Δ Trend column showing IPP completion point movement since earliest snapshot
- Drift badges (🔴 / 🟡) on rows with signal changes since the last run
- Progress bars for IPP % and JIRA % side-by-side
- Click-to-expand row detail: full IPP/JIRA metric breakdown + notes
- At-risk milestone list per release (from ss_ipp_at_risk_overdue CSV)
- Light/dark theme-aware via CSS custom properties
- Search box to filter by release name

CLI
---
    python release_dashboard.py --root <Reporting/>
    python release_dashboard.py --root <Reporting/> --output <path.html>
    python release_dashboard.py --root <Reporting/> --dry-run
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import sys
from datetime import datetime, timezone
from typing import Optional

# ── Shared design system ──────────────────────────────────────────────────────
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS = os.path.normpath(
    os.path.join(_SCRIPT_DIR, "..", "..", "shared", "scripts")
)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)
import shared_design as _shared_design  # noqa: E402

_CSS_BASE = _shared_design.CSS_BASE
_CSS_COMPONENTS = _shared_design.CSS_COMPONENTS
_FONTS_LINK = _shared_design.GOOGLE_FONTS_LINK

try:
    from release_context import (  # noqa: E402
        load_sentinel_warnings as _load_sentinel_warnings,
    )
    from release_context import (
        sentinel_by_release as _sentinel_by_release,
    )
except ImportError:
    def _load_sentinel_warnings(pages_dir): return []  # type: ignore[misc]
    def _sentinel_by_release(warnings): return {}  # type: ignore[misc]

# Token-alias shim: maps release_dashboard legacy CSS vars to --pi-* tokens.
_CSS_PI_SHIM = """
:root {
  --bg:                  var(--pi-bg);
  --surface:             var(--pi-surface);
  --surface2:            var(--pi-surface-2);
  --border:              var(--pi-border);
  --text:                var(--pi-text);
  --text-muted:          var(--pi-text-muted);
  --accent:              var(--pi-accent);
  --header-bg:           var(--pi-chrome-bg);
  --header-text:         var(--pi-chrome-text);
  /* Signal colours */
  --sig-gap:             var(--pi-warning);
  --sig-gap-bg:          var(--pi-warning-dim);
  --sig-gap-text:        var(--pi-warning-text);
  --sig-qual-bg:         var(--pi-success-dim);
  --sig-qual-text:       var(--pi-success-text);
  --sig-align-bg:        var(--pi-success-dim);
  --sig-align-text:      var(--pi-success-text);
  --sig-marg-bg:         var(--pi-warning-dim);
  --sig-marg-text:       var(--pi-warning-text);
  --sig-none-bg:         var(--pi-surface-2);
  --sig-none-text:       var(--pi-text-muted);
  --sig-jira-bg:         var(--pi-accent-dim);
  --sig-jira-text:       var(--pi-accent-text);
  /* KPI tile colours */
  --kpi-gap-bg:          var(--pi-warning-dim);
  --kpi-gap-text:        var(--pi-warning-text);
  --kpi-ok-bg:           var(--pi-success-dim);
  --kpi-ok-text:         var(--pi-success-text);
  --kpi-drift-bg:        var(--pi-danger-dim);
  --kpi-drift-text:      var(--pi-danger-text);
  --kpi-warn-bg:         var(--pi-warning-dim);
  --kpi-warn-text:       var(--pi-warning-text);
  /* Table */
  --row-hover:           var(--pi-surface-2);
  --row-even:            var(--pi-surface);
  --expand-bg:           var(--pi-surface-2);
  --bar-track:           var(--pi-border);
  --bar-ipp:             var(--pi-accent);
  --bar-jira:            var(--pi-success);
  --bar-warn:            var(--pi-warning);
  /* Banners */
  --banner-critical-bg:     var(--pi-danger-dim);
  --banner-critical-border: var(--pi-danger);
  --banner-critical-text:   var(--pi-danger-text);
  --banner-warning-bg:      var(--pi-warning-dim);
  --banner-warning-border:  var(--pi-warning);
  --banner-warning-text:    var(--pi-warning-text);
}
"""


# ---------------------------------------------------------------------------
# Signal / match-type palette (mirrors the HTML CSS)
# ---------------------------------------------------------------------------

SIGNAL_LABELS: dict[str, str] = {
    "significant_gap":         "Significant Gap",
    "significant_gap_inverse": "Significant Gap ↑",
    "qualified":               "Qualified",
    "aligned":                 "Aligned",
    "marginal":                "Marginal",
    "no_match":                "No JIRA Match",
    "no_jira_data":            "No JIRA Data",
}


# ---------------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------------

def find_csv(reporting_root: str, glob_pattern: str) -> Optional[str]:
    """Return the most recently modified CSV matching *glob_pattern* under *reporting_root*."""
    pattern = os.path.normpath(os.path.join(reporting_root, glob_pattern))
    matches = glob.glob(pattern)
    return max(matches, key=os.path.getmtime) if matches else None


def _load_csv_dicts(path: str) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def _safe_float(s: str) -> Optional[float]:
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _safe_int(s: str) -> Optional[int]:
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Data loaders
# ---------------------------------------------------------------------------

def load_qualification_data(reporting_root: str) -> list[dict]:
    """Load and type the cross-source qualification CSV.

    Numeric columns are converted to float/int; missing values become None.
    Returns rows sorted by IPP completion % descending (active releases first).
    """
    path = find_csv(reporting_root, "cross_source/outputs/consumer/cross_source_qualification_*.csv")
    if not path:
        return []

    raw = _load_csv_dicts(path)
    typed = []
    for r in raw:
        typed.append({
            "ipp_release":              r.get("ipp_release", ""),
            "jira_fix_version":         r.get("jira_fix_version", ""),
            "match_type":               r.get("match_type", ""),
            "signal":                   r.get("signal", ""),
            "direction":                r.get("direction", ""),
            "delta_pct":                _safe_float(r.get("delta_pct", "")),
            "ipp_total_milestones":     _safe_int(r.get("ipp_total_milestones", "")),
            "ipp_terminal_milestones":  _safe_int(r.get("ipp_terminal_milestones", "")),
            "ipp_completion_pct":       _safe_float(r.get("ipp_completion_pct", "")),
            "ipp_in_progress":          _safe_int(r.get("ipp_in_progress", "")),
            "ipp_at_risk":              _safe_int(r.get("ipp_at_risk", "")),
            "ipp_not_started":          _safe_int(r.get("ipp_not_started", "")),
            "ipp_archive_pending":      _safe_int(r.get("ipp_archive_pending", "")),
            "ipp_subtask_completion_pct": _safe_float(r.get("ipp_subtask_completion_pct", "")),
            "jira_total_issues":        _safe_int(r.get("jira_total_issues", "")),
            "jira_done_issues":         _safe_int(r.get("jira_done_issues", "")),
            "jira_done_pct":            _safe_float(r.get("jira_done_pct", "")),
            "jira_in_progress_issues":  _safe_int(r.get("jira_in_progress_issues", "")),
            "jira_backlog_issues":      _safe_int(r.get("jira_backlog_issues", "")),
            "notes":                    r.get("notes", ""),
        })
    # Sort: significant gaps first, then by IPP completion descending
    def _sort_key(row):
        signal_rank = {"significant_gap": 0, "significant_gap_inverse": 1,
                       "no_jira_data": 2, "marginal": 3, "aligned": 4,
                       "qualified": 5, "no_match": 6}
        return (signal_rank.get(row["signal"], 9), -(row["ipp_completion_pct"] or 0))
    typed.sort(key=_sort_key)
    return typed


def load_at_risk_by_release(reporting_root: str) -> dict[str, list[dict]]:
    """Load the at-risk CSV and group milestones by release name."""
    path = find_csv(reporting_root,
                    "Smartsheet/outputs/consumer/ss_ipp_at_risk_overdue_*.csv")
    if not path:
        return {}

    raw        = _load_csv_dicts(path)
    result:    dict[str, list[dict]] = {}
    current_group: str | None = None

    for r in raw:
        release     = r.get("release", "").strip()
        depth       = _safe_int(r.get("depth", ""))
        activity    = r.get("activity", "").strip()
        depth_level = r.get("depth_level", "").strip()
        status      = r.get("status", "").strip()
        flags       = r.get("flags", "").strip()
        end_date    = r.get("end_date", "").strip()

        if depth == 1:
            current_group = activity
            continue

        if release:
            key = release
        elif current_group:
            key = current_group
        else:
            continue

        result.setdefault(key, []).append({
            "activity":    activity,
            "depth_level": depth_level,
            "status":      status,
            "flags":       flags,
            "end_date":    end_date,
        })

    return result


def load_trend_data(reporting_root: str) -> dict[str, dict]:
    """Load qualification_trend CSV; return {ipp_release: {change_pts, signal_latest}}.

    Returns an empty dict when no trend CSV exists (normal on day 1).
    """
    path = find_csv(reporting_root,
                    "cross_source/outputs/consumer/qualification_trend_*.csv")
    if not path:
        return {}
    raw    = _load_csv_dicts(path)
    result = {}
    for r in raw:
        release = r.get("ipp_release", "").strip()
        if not release:
            continue
        result[release] = {
            "change_pts":    r.get("change_pts", "").strip(),
            "signal_latest": r.get("signal_latest", "").strip(),
        }
    return result


def load_remediation_data(reporting_root: str) -> dict:
    """Load sentinel_remediation.json; return a summary dict for the banner.

    Returns an empty dict when the file doesn't exist (normal pre-SN-01).

    The returned dict has:
        auto_remediated      : list of remediation records
        proposed_not_applied : list of pending proposals
        run_date             : str
    """
    sentinel_dir = os.path.join(
        reporting_root, "exec_report", "outputs", "release_pages"
    )
    path = os.path.join(sentinel_dir, "sentinel_remediation.json")
    if not os.path.isfile(path):
        return {}
    try:
        data = json.loads(open(path, encoding="utf-8").read())
        return {
            "auto_remediated":      data.get("auto_remediated", []),
            "proposed_not_applied": data.get("proposed_not_applied", []),
            "run_date":             data.get("run_date", ""),
            "summary":              data.get("summary", {}),
        }
    except Exception:
        return {}


def load_drift_data(reporting_root: str) -> dict[str, dict]:
    """Load signal_drift CSV; return {ipp_release: {severity, drift_type, …}}.

    Keeps only the most-severe record per release (CSV is already sorted
    CRITICAL → WARNING → INFO).  Returns an empty dict when no drift CSV
    exists or when the detector skipped (< 2 snapshots).
    """
    path = find_csv(reporting_root,
                    "cross_source/outputs/consumer/signal_drift_*.csv")
    if not path:
        return {}
    raw    = _load_csv_dicts(path)
    result = {}
    for r in raw:
        release = r.get("ipp_release", "").strip()
        if not release or release in result:
            continue   # first occurrence = most severe
        result[release] = {
            "release":        release,
            "severity":       r.get("severity", ""),
            "drift_type":     r.get("drift_type", ""),
            "prior_signal":   r.get("prior_signal", ""),
            "current_signal": r.get("current_signal", ""),
            "pct_change":     r.get("pct_change", ""),
        }
    return result


def load_sentinel_by_release(reporting_root: str) -> dict[str, list[dict]]:
    """Load release_drift_warnings.json (written by release_sentinel.py) and
    group unresolved critical/warning entries by ipp_release.

    Previously this file only surfaced release_sentinel.py's *auto-fix* record
    (sentinel_remediation.json) — the underlying mapping-drift warnings
    themselves were visible only on the Hub. This makes them visible per-row
    here too. Returns {} when the file is absent (normal pre-sentinel-run).
    """
    from pathlib import Path
    pages_dir = Path(reporting_root) / "exec_report" / "outputs" / "release_pages"
    warnings = _load_sentinel_warnings(pages_dir)
    return _sentinel_by_release(warnings)


def compute_kpis(
    qual_rows:          list[dict],
    at_risk_by_release: dict,
    drift_data:         Optional[dict] = None,
) -> dict:
    """Compute top-line KPI values from the loaded data."""
    drift_data    = drift_data or {}
    total         = len(qual_rows)
    gaps          = sum(1 for r in qual_rows if r["signal"] in ("significant_gap", "significant_gap_inverse"))
    qualified     = sum(1 for r in qual_rows if r["signal"] in ("qualified", "aligned"))
    no_match      = sum(1 for r in qual_rows if r["signal"] in ("no_match", "no_jira_data"))
    at_risk_ms    = sum(len(v) for v in at_risk_by_release.values())
    drift_critical = sum(1 for d in drift_data.values() if d.get("severity") == "CRITICAL")
    drift_warning  = sum(1 for d in drift_data.values() if d.get("severity") == "WARNING")

    return {
        "total_releases":    total,
        "significant_gaps":  gaps,
        "qualified":         qualified,
        "no_match":          no_match,
        "at_risk_milestones": at_risk_ms,
        "drift_critical":    drift_critical,
        "drift_warning":     drift_warning,
        "drift_total":       len(drift_data),
    }


# ---------------------------------------------------------------------------
# HTML generation
# ---------------------------------------------------------------------------

_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
__GOOGLE_FONTS__
<title>Release Health Dashboard</title>
<style>
__CSS_SHARED__
body {
  font-size: 13px;
  min-height: 100vh;
}

/* ── Header ─── */
.site-header {
  background: var(--header-bg);
  color: var(--header-text);
  padding: 18px 24px 16px;
}
.site-header h1 { font-size: 1.25rem; font-weight: 700; letter-spacing: -.01em; }
.site-header .meta { font-size: 0.78rem; opacity: .65; margin-top: 4px; }

/* ── Layout ─── */
.container { max-width: 1400px; margin: 0 auto; padding: 20px 24px 40px; }

/* ── KPI cards ─── */
.kpi-row { display: flex; gap: 14px; flex-wrap: wrap; margin-bottom: 20px; }
.kpi-card {
  flex: 1; min-width: 140px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 14px 18px;
}
.kpi-card .kpi-value { font-size: 2rem; font-weight: 700; line-height: 1; }
.kpi-card .kpi-label { font-size: 0.72rem; text-transform: uppercase;
  letter-spacing: .06em; color: var(--text-muted); margin-top: 4px; }
.kpi-card.gap      { background: var(--kpi-gap-bg);   color: var(--kpi-gap-text);   border-color: var(--sig-gap); }
.kpi-card.ok       { background: var(--kpi-ok-bg);    color: var(--kpi-ok-text);    border-color: var(--bar-jira); }
.kpi-card.drift    { background: var(--kpi-drift-bg); color: var(--kpi-drift-text); border-color: #ef4444; }
.kpi-card.drift-w  { background: var(--kpi-warn-bg);  color: var(--kpi-warn-text);  border-color: var(--sig-gap); }

/* ── Drift banner ─── */
.drift-banner {
  border-radius: 8px;
  padding: 12px 16px;
  margin-bottom: 14px;
  font-size: 0.85rem;
  line-height: 1.5;
}
.drift-banner.critical {
  background: var(--banner-critical-bg);
  border: 1px solid var(--banner-critical-border);
  color: var(--banner-critical-text);
}
.drift-banner.warning {
  background: var(--banner-warning-bg);
  border: 1px solid var(--banner-warning-border);
  color: var(--banner-warning-text);
}
.drift-banner strong { font-weight: 700; }

/* ── Toolbar ─── */
.toolbar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 14px; }
.filter-btn {
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  border-radius: 6px;
  padding: 5px 12px;
  font-size: 0.8rem;
  cursor: pointer;
  transition: background 120ms;
}
.filter-btn:hover { background: var(--surface2); }
.filter-btn.active { background: var(--accent); color: #fff; border-color: var(--accent); }
.search-box {
  margin-left: auto;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  border-radius: 6px;
  padding: 5px 12px;
  font-size: 0.8rem;
  width: 220px;
  outline: none;
}
.search-box:focus { border-color: var(--accent); }

/* ── Table ─── */
.table-wrap { overflow-x: auto; border-radius: 8px; border: 1px solid var(--border); }
table { width: 100%; border-collapse: collapse; }
thead th {
  background: var(--header-bg);
  color: var(--header-text);
  padding: 10px 12px;
  text-align: left;
  font-size: 0.75rem;
  text-transform: uppercase;
  letter-spacing: .05em;
  white-space: nowrap;
  cursor: pointer;
  user-select: none;
}
thead th:hover { background: #334155; }
thead th .sort-arrow { margin-left: 4px; opacity: .4; }
thead th.sorted .sort-arrow { opacity: 1; }

tbody tr.data-row {
  border-bottom: 1px solid var(--border);
  cursor: pointer;
  transition: background 80ms;
}
tbody tr.data-row:nth-child(4n+3) { background: var(--row-even); }
tbody tr.data-row:hover { background: var(--row-hover); }
tbody tr.data-row.open { background: var(--surface2); }

tbody td { padding: 9px 12px; vertical-align: middle; }

.expand-row { display: none; background: var(--expand-bg); border-bottom: 1px solid var(--border); }
.expand-row.open { display: table-row; }
.expand-cell { padding: 14px 20px; }

/* ── Badges ─── */
.badge {
  display: inline-block;
  font-size: 0.72rem;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 12px;
  white-space: nowrap;
}
.badge-sig-gap  { background: var(--sig-gap-bg);    color: var(--sig-gap-text); }
.badge-qualified{ background: var(--sig-qual-bg);   color: var(--sig-qual-text); }
.badge-aligned  { background: var(--sig-align-bg);  color: var(--sig-align-text); }
.badge-marginal { background: var(--sig-marg-bg);   color: var(--sig-marg-text); }
.badge-no-match { background: var(--sig-none-bg);   color: var(--sig-none-text); }
.badge-no-jira  { background: var(--sig-jira-bg);   color: var(--sig-jira-text); }
.match-badge    { background: var(--surface2); color: var(--text-muted);
  font-size: 0.68rem; padding: 1px 6px; border-radius: 4px; }

/* ── Progress bars ─── */
.pct-cell { min-width: 120px; }
.bar-wrap { display: flex; align-items: center; gap: 6px; }
.bar-track { flex: 1; height: 8px; background: var(--bar-track); border-radius: 4px; overflow: hidden; }
.bar-fill { height: 100%; border-radius: 4px; transition: width .3s ease; }
.bar-pct { font-size: 0.75rem; color: var(--text-muted); min-width: 36px; text-align: right;
  font-variant-numeric: tabular-nums; }

/* ── Delta / trend ─── */
.delta { font-variant-numeric: tabular-nums; font-weight: 600; white-space: nowrap; }
.delta.pos { color: #f59e0b; }
.delta.neg { color: #10b981; }
.delta.zero { color: var(--text-muted); }
.trend-val { font-variant-numeric: tabular-nums; font-weight: 600; white-space: nowrap; }

/* ── Expand detail ─── */
.detail-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 14px; }
.detail-block { }
.detail-block h4 { font-size: 0.72rem; text-transform: uppercase; letter-spacing: .05em;
  color: var(--text-muted); margin-bottom: 8px; }
.detail-stat { display: flex; justify-content: space-between; align-items: center;
  padding: 3px 0; border-bottom: 1px solid var(--border); font-size: 0.82rem; }
.detail-stat:last-child { border-bottom: none; }
.detail-stat .stat-val { font-weight: 600; font-variant-numeric: tabular-nums; }
.at-risk-list { margin-top: 10px; }
.at-risk-item { font-size: 0.78rem; padding: 3px 0;
  border-bottom: 1px solid var(--border); display: flex; gap: 8px; align-items: baseline; }
.at-risk-item:last-child { border-bottom: none; }
.at-risk-flag { color: #f59e0b; font-size: 0.68rem; white-space: nowrap; }
.at-risk-date { margin-left: auto; font-size: 0.68rem; color: var(--text-muted);
  white-space: nowrap; font-variant-numeric: tabular-nums; }
.notes-text { font-size: 0.78rem; color: var(--text-muted); line-height: 1.55; margin-top: 10px; }

.expand-icon { float: right; font-size: 0.8rem; opacity: .5; }
.no-data { text-align: center; padding: 32px; color: var(--text-muted); }
</style>
</head>
<body>
<header class="site-header">
  <h1>&#9679; Release Health Dashboard</h1>
  <div class="meta" id="meta-line">Loading…</div>
</header>
<div class="container">
  <div class="kpi-row" id="kpi-row"></div>
  <div id="drift-banner-wrap"></div>
  <div id="remediation-banner-wrap"></div>
  <div class="toolbar" id="toolbar"></div>
  <div class="table-wrap">
    <table id="main-table">
      <thead id="table-head"></thead>
      <tbody id="table-body"></tbody>
    </table>
  </div>
</div>
<script>
// ── Injected data ─────────────────────────────────────────────────────────
const QUAL     = __QUAL_DATA__;
const AT_RISK  = __AT_RISK_DATA__;
const META     = __META_DATA__;
const TREND        = __TREND_DATA__;        // {release: {change_pts, signal_latest}}
const DRIFT        = __DRIFT_DATA__;        // {release: {severity, drift_type, prior_signal, current_signal}}
const REMEDIATION  = __REMEDIATION_DATA__;  // {auto_remediated: [...], proposed_not_applied: [...], run_date}
const SENTINEL     = __SENTINEL_DATA__;     // {release: [{type, severity, message, action}, ...]}

// ── Augment QUAL rows with trend data (enables sorting) ───────────────────
QUAL.forEach(r => {
  const t = TREND[r.ipp_release];
  if (t && t.change_pts) {
    r._trend_pts = parseFloat(t.change_pts);
    r._trend_str = t.change_pts;
  } else {
    r._trend_pts = null;
    r._trend_str = "";
  }
});

// ── Signal helpers ────────────────────────────────────────────────────────
const SIGNAL_CLASS = {
  significant_gap:         "badge-sig-gap",
  significant_gap_inverse: "badge-sig-gap",
  qualified:               "badge-qualified",
  aligned:                 "badge-aligned",
  marginal:                "badge-marginal",
  no_match:                "badge-no-match",
  no_jira_data:            "badge-no-jira",
};
const SIGNAL_LABEL = {
  significant_gap:         "Significant Gap",
  significant_gap_inverse: "Gap (Inverse)",
  qualified:               "Qualified",
  aligned:                 "Aligned",
  marginal:                "Marginal",
  no_match:                "No JIRA Match",
  no_jira_data:            "No JIRA Data",
};

function signalBadge(sig) {
  const cls = SIGNAL_CLASS[sig] || "badge-no-match";
  const lbl = SIGNAL_LABEL[sig] || sig;
  return `<span class="badge ${cls}">${lbl}</span>`;
}

function pctBar(pct, colorVar) {
  if (pct === null || pct === undefined) return '<span style="color:var(--text-muted)">—</span>';
  const w = Math.min(100, Math.max(0, pct));
  const warn = (colorVar === "--bar-ipp") && pct < 40;
  const fill = warn ? "var(--bar-warn)" : `var(${colorVar})`;
  return `<div class="bar-wrap">
    <div class="bar-track"><div class="bar-fill" style="width:${w}%;background:${fill}"></div></div>
    <span class="bar-pct">${pct.toFixed(0)}%</span>
  </div>`;
}

function deltaHtml(d, dir) {
  if (d === null || d === undefined) return '<span class="delta zero">—</span>';
  const cls = d > 1 ? "pos" : d < -1 ? "neg" : "zero";
  const arrow = dir === "ipp_ahead" ? "▲" : dir === "jira_ahead" ? "▼" : "";
  return `<span class="delta ${cls}">${arrow} ${d > 0 ? "+" : ""}${d.toFixed(1)}%</span>`;
}

function trendHtml(r) {
  if (!r._trend_str) return '<span style="color:var(--text-muted);font-size:.82rem">—</span>';
  const pts   = r._trend_pts;
  const arrow = pts > 0.5 ? "▲ " : pts < -0.5 ? "▼ " : "";
  // Improvement (↑ IPP%) = green; regression (↓) = amber; flat = muted
  const color = pts > 0.5 ? "#10b981" : pts < -0.5 ? "#f59e0b" : "var(--text-muted)";
  return `<span class="trend-val" style="color:${color}">${arrow}${r._trend_str} pts</span>`;
}

function driftBadgeHtml(release) {
  const d = DRIFT[release];
  if (!d) return "";
  const icon    = d.severity === "CRITICAL" ? "🔴" : "🟡";
  const tooltip = `${d.drift_type}: ${d.prior_signal} → ${d.current_signal}`;
  return ` <span title="${escHtml(tooltip)}" style="font-size:.75rem;cursor:default">${icon}</span>`;
}

function sentinelBadgeHtml(release) {
  const warnings = SENTINEL[release];
  if (!warnings || !warnings.length) return "";
  const worst   = warnings.some(w => w.severity === "critical") ? "critical" : "warning";
  const color   = worst === "critical" ? "var(--banner-critical-border)" : "var(--banner-warning-border)";
  const tooltip = warnings.map(w => w.message).join(" · ");
  return ` <span title="${escHtml(tooltip)}" style="font-size:.65rem;font-weight:700;letter-spacing:.03em;
    color:${color};border:1px solid ${color};border-radius:4px;padding:0 4px;cursor:default">MAPPING</span>`;
}

// ── Sort state ────────────────────────────────────────────────────────────
let sortCol = null, sortAsc = true;
const SORTABLE = [
  { key: "ipp_release",        label: "Release",  th: null },
  { key: "match_type",         label: "Match",    th: null },
  { key: "ipp_completion_pct", label: "IPP %",    th: null },
  { key: "jira_done_pct",      label: "JIRA %",   th: null },
  { key: "delta_pct",          label: "Delta",    th: null },
  { key: "_trend_pts",         label: "Δ Trend",  th: null },
  { key: "signal",             label: "Signal",   th: null },
  { key: "ipp_at_risk",        label: "At Risk",  th: null },
];

// ── Filter state ──────────────────────────────────────────────────────────
let filterSignal = "all";
let searchText   = "";

const FILTER_BTNS = [
  { key: "all",           label: "All" },
  { key: "significant_gap", label: "Gaps" },
  { key: "qualified",     label: "Qualified" },
  { key: "aligned",       label: "Aligned" },
  { key: "no_match",      label: "No Match" },
  { key: "no_jira_data",  label: "No JIRA" },
];

// ── Open rows ─────────────────────────────────────────────────────────────
const openRows = new Set();

// ── Init ──────────────────────────────────────────────────────────────────
document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("meta-line").textContent =
    `Generated ${META.run_ts} · ${QUAL.length} release(s) · Source: ${META.source}`;

  renderKpis();
  renderDriftBanner();
  renderRemediationBanner();
  renderToolbar();
  renderTableHead();
  renderTableBody();
});

// ── KPIs ──────────────────────────────────────────────────────────────────
function renderKpis() {
  const kpis = META.kpis;
  const cards = [
    { label: "Total Releases",      val: kpis.total_releases,    cls: "" },
    { label: "Significant Gaps",    val: kpis.significant_gaps,  cls: kpis.significant_gaps > 0 ? "gap" : "" },
    { label: "Qualified / Aligned", val: kpis.qualified,         cls: kpis.qualified > 0 ? "ok" : "" },
    { label: "No JIRA Mapping",     val: kpis.no_match,          cls: "" },
    { label: "At-Risk Milestones",  val: kpis.at_risk_milestones,cls: kpis.at_risk_milestones > 0 ? "gap" : "" },
  ];
  // Drift KPI — only show when there's data
  if ((kpis.drift_total || 0) > 0) {
    const driftCls = kpis.drift_critical > 0 ? "drift" : "drift-w";
    cards.push({ label: "Signal Drifts", val: kpis.drift_total, cls: driftCls });
  }
  document.getElementById("kpi-row").innerHTML = cards.map(c =>
    `<div class="kpi-card ${c.cls}"><div class="kpi-value">${c.val}</div><div class="kpi-label">${c.label}</div></div>`
  ).join("");
}

// ── Drift banner ──────────────────────────────────────────────────────────
function renderDriftBanner() {
  const wrap      = document.getElementById("drift-banner-wrap");
  const criticals = Object.values(DRIFT).filter(d => d.severity === "CRITICAL");
  const warnings  = Object.values(DRIFT).filter(d => d.severity === "WARNING");
  if (!criticals.length && !warnings.length) { wrap.innerHTML = ""; return; }

  const isCritical = criticals.length > 0;
  const cls        = isCritical ? "critical" : "warning";
  const icon       = isCritical ? "🔴" : "🟡";
  const sevLabel   = isCritical
    ? `<strong>${criticals.length} CRITICAL</strong>`
    : `<strong>${warnings.length} WARNING</strong>`;
  const affected   = (isCritical ? criticals : warnings)
    .map(d => escHtml(d.release))
    .join(", ");

  const detail = isCritical && warnings.length
    ? ` (also ${warnings.length} WARNING)`
    : "";

  wrap.innerHTML = `<div class="drift-banner ${cls}">
    ${icon} Signal drift detected since the prior run — ${sevLabel}${detail}:
    <strong>${affected}</strong>.
    Review before sharing dashboards.
  </div>`;
}

// ── Mapping-correction amber banner (SN-01) ───────────────────────────────
function renderRemediationBanner() {
  const wrap       = document.getElementById("remediation-banner-wrap");
  if (!wrap) return;
  const fixed      = (REMEDIATION.auto_remediated  || []);
  const pending    = (REMEDIATION.proposed_not_applied || []);
  if (!fixed.length && !pending.length) { wrap.innerHTML = ""; return; }

  let parts = [];
  if (fixed.length) {
    const items = fixed.map(r =>
      `<strong>${escHtml(r.ipp_release)}</strong>: `
      + `${escHtml(r.old_fix_version || "—")} → ${escHtml(r.new_fix_version)} `
      + `(${Math.round((r.confidence || 0) * 100)}% match)`
    ).join("; ");
    parts.push(`🔧 <strong>${fixed.length}</strong> mapping(s) auto-corrected this run: ${items}.`);
  }
  if (pending.length) {
    const items = pending.map(r => `<strong>${escHtml(r.ipp_release)}</strong>`).join(", ");
    parts.push(
      `⚠ <strong>${pending.length}</strong> mapping(s) below confidence threshold — `
      + `human review needed: ${items}. Check sentinel_remediation.json.`
    );
  }

  wrap.innerHTML = `<div class="drift-banner warning" style="border-left-color:#d97706">
    ${parts.join(" ")}
  </div>`;
}

// ── Toolbar ───────────────────────────────────────────────────────────────
function renderToolbar() {
  const toolbar = document.getElementById("toolbar");
  const btnHtml = FILTER_BTNS.map(b =>
    `<button class="filter-btn${filterSignal === b.key ? " active" : ""}" onclick="setFilter('${b.key}')">${b.label}</button>`
  ).join("");
  toolbar.innerHTML = btnHtml +
    `<input class="search-box" type="search" placeholder="Search release…" oninput="setSearch(this.value)" value="${searchText}">`;
}

function setFilter(key) {
  filterSignal = key;
  openRows.clear();
  renderToolbar();
  renderTableBody();
}
function setSearch(v) {
  searchText = v;
  openRows.clear();
  renderTableBody();
}

// ── Table head ────────────────────────────────────────────────────────────
function renderTableHead() {
  const head = document.getElementById("table-head");
  const ths = SORTABLE.map((col) => {
    const arrow    = sortCol === col.key ? (sortAsc ? " ▲" : " ▼") : " ⇅";
    const isSorted = sortCol === col.key ? " sorted" : "";
    return `<th class="${isSorted}" onclick="doSort('${col.key}')">${col.label}<span class="sort-arrow">${arrow}</span></th>`;
  }).join("");
  head.innerHTML = `<tr>${ths}</tr>`;
}

function doSort(key) {
  if (sortCol === key) sortAsc = !sortAsc;
  else { sortCol = key; sortAsc = true; }
  renderTableHead();
  renderTableBody();
}

// ── Table body ────────────────────────────────────────────────────────────
function filteredRows() {
  return QUAL.filter(r => {
    if (filterSignal !== "all") {
      if (filterSignal === "no_match") {
        if (!["no_match", "no_jira_data"].includes(r.signal)) return false;
      } else {
        if (r.signal !== filterSignal) return false;
      }
    }
    if (searchText && !r.ipp_release.toLowerCase().includes(searchText.toLowerCase())) return false;
    return true;
  });
}

function sortedRows() {
  const rows = filteredRows();
  if (!sortCol) return rows;
  return [...rows].sort((a, b) => {
    let va = a[sortCol], vb = b[sortCol];
    if (va === null || va === undefined) va = sortAsc ? Infinity : -Infinity;
    if (vb === null || vb === undefined) vb = sortAsc ? Infinity : -Infinity;
    if (typeof va === "string") return sortAsc ? va.localeCompare(vb) : vb.localeCompare(va);
    return sortAsc ? va - vb : vb - va;
  });
}

function renderTableBody() {
  const tbody = document.getElementById("table-body");
  const rows  = sortedRows();
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="no-data">No releases match the current filter.</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map((r, i) => {
    const open = openRows.has(r.ipp_release);
    return rowHtml(r, i, open) + detailRowHtml(r, open);
  }).join("");
}

function rowHtml(r, i, open) {
  const atRisk = r.ipp_at_risk;
  const atRiskBadge = atRisk > 0
    ? `<span class="badge badge-sig-gap">${atRisk}</span>`
    : `<span style="color:var(--text-muted)">0</span>`;

  return `<tr class="data-row${open ? " open" : ""}" onclick="toggleRow('${r.ipp_release.replace(/'/g,"\\'")}')">
    <td><strong>${escHtml(r.ipp_release)}</strong>${driftBadgeHtml(r.ipp_release)}${sentinelBadgeHtml(r.ipp_release)}<span class="expand-icon">${open ? "▲" : "▼"}</span></td>
    <td><span class="match-badge">${escHtml(r.match_type || "—")}</span></td>
    <td class="pct-cell">${pctBar(r.ipp_completion_pct, "--bar-ipp")}</td>
    <td class="pct-cell">${pctBar(r.jira_done_pct, "--bar-jira")}</td>
    <td>${deltaHtml(r.delta_pct, r.direction)}</td>
    <td>${trendHtml(r)}</td>
    <td>${signalBadge(r.signal)}</td>
    <td>${atRiskBadge}</td>
  </tr>`;
}

function detailRowHtml(r, open) {
  const atRiskItems = (AT_RISK[r.ipp_release] || []).slice(0, 12);
  const atRiskHtml  = atRiskItems.length
    ? atRiskItems.map(m =>
        `<div class="at-risk-item">
          <span>${escHtml(m.activity)}</span>
          <span class="at-risk-flag">${escHtml(m.flags || m.status || "")}</span>
          ${m.end_date ? `<span class="at-risk-date">Due ${escHtml(m.end_date)}</span>` : ""}
        </div>`
      ).join("")
    : "<em style='color:var(--text-muted);font-size:.78rem'>No at-risk milestones found for this release.</em>";

  const jiraVersion = r.jira_fix_version
    ? `<div class="detail-stat"><span>JIRA Fix Version</span><span class="stat-val">${escHtml(r.jira_fix_version)}</span></div>` : "";

  const driftInfo = DRIFT[r.ipp_release]
    ? `<div class="detail-block">
        <h4>Signal Drift</h4>
        <div class="detail-stat"><span>Severity</span><span class="stat-val">${escHtml(DRIFT[r.ipp_release].severity)}</span></div>
        <div class="detail-stat"><span>Type</span><span class="stat-val">${escHtml(DRIFT[r.ipp_release].drift_type)}</span></div>
        <div class="detail-stat"><span>Prior signal</span><span class="stat-val">${escHtml(DRIFT[r.ipp_release].prior_signal)}</span></div>
        <div class="detail-stat"><span>Current signal</span><span class="stat-val">${escHtml(DRIFT[r.ipp_release].current_signal)}</span></div>
        ${DRIFT[r.ipp_release].pct_change ? `<div class="detail-stat"><span>IPP change</span><span class="stat-val">${escHtml(DRIFT[r.ipp_release].pct_change)} pts</span></div>` : ""}
      </div>` : "";

  const sentinelWarnings = SENTINEL[r.ipp_release] || [];
  const sentinelInfo = sentinelWarnings.length
    ? `<div class="detail-block" style="grid-column: 1/-1">
        <h4>Release Mapping Watch</h4>
        ${sentinelWarnings.map(w => `<div class="at-risk-item">
          <span>${w.severity === "critical" ? "🔴" : "🟡"} ${escHtml(w.message)}</span>
          ${w.action ? `<span class="at-risk-date" style="margin-left:auto">${escHtml(w.action)}</span>` : ""}
        </div>`).join("")}
      </div>` : "";

  return `<tr class="expand-row${open ? " open" : ""}">
    <td class="expand-cell" colspan="8">
      <div class="detail-grid">
        <div class="detail-block">
          <h4>IPP Milestones</h4>
          <div class="detail-stat"><span>Total milestones</span><span class="stat-val">${r.ipp_total_milestones ?? "—"}</span></div>
          <div class="detail-stat"><span>Complete</span><span class="stat-val">${r.ipp_terminal_milestones ?? "—"}</span></div>
          <div class="detail-stat"><span>In Progress</span><span class="stat-val">${r.ipp_in_progress ?? "—"}</span></div>
          <div class="detail-stat"><span>At Risk</span><span class="stat-val">${r.ipp_at_risk ?? "—"}</span></div>
          <div class="detail-stat"><span>Not Started</span><span class="stat-val">${r.ipp_not_started ?? "—"}</span></div>
          <div class="detail-stat"><span>Subtask completion</span><span class="stat-val">${r.ipp_subtask_completion_pct != null ? r.ipp_subtask_completion_pct.toFixed(1)+"%" : "—"}</span></div>
        </div>
        <div class="detail-block">
          <h4>JIRA Issues</h4>
          ${jiraVersion}
          <div class="detail-stat"><span>Total issues</span><span class="stat-val">${r.jira_total_issues ?? "—"}</span></div>
          <div class="detail-stat"><span>Done</span><span class="stat-val">${r.jira_done_issues ?? "—"}</span></div>
          <div class="detail-stat"><span>In Progress</span><span class="stat-val">${r.jira_in_progress_issues ?? "—"}</span></div>
          <div class="detail-stat"><span>Backlog</span><span class="stat-val">${r.jira_backlog_issues ?? "—"}</span></div>
        </div>
        <div class="detail-block">
          <h4>At-Risk Milestones</h4>
          <div class="at-risk-list">${atRiskHtml}</div>
        </div>
        ${driftInfo}
        ${sentinelInfo}
        <div class="detail-block" style="grid-column: 1/-1">
          <h4>Qualification Notes</h4>
          <p class="notes-text">${escHtml(r.notes || "No notes.")}</p>
        </div>
      </div>
    </td>
  </tr>`;
}

function toggleRow(release) {
  if (openRows.has(release)) openRows.delete(release);
  else openRows.add(release);
  renderTableBody();
}

function escHtml(s) {
  return String(s ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
}
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# HTML builder
# ---------------------------------------------------------------------------

def generate_html(
    qual_rows:           list[dict],
    at_risk_by_release:  dict[str, list[dict]],
    kpis:                dict,
    run_ts:              str,
    source:              str = "cross_source_qualification",
    trend_data:          Optional[dict] = None,
    drift_data:          Optional[dict] = None,
    remediation_data:    Optional[dict] = None,
    sentinel_data:       Optional[dict] = None,
) -> str:
    """Return a complete, self-contained HTML string for the dashboard."""
    meta = {
        "run_ts":  run_ts,
        "source":  source,
        "kpis":    kpis,
    }
    html = _HTML
    html = html.replace("__GOOGLE_FONTS__", _FONTS_LINK)
    html = html.replace("__CSS_SHARED__",   _CSS_BASE + _CSS_COMPONENTS + _CSS_PI_SHIM)
    html = html.replace("__QUAL_DATA__",         json.dumps(qual_rows,               ensure_ascii=False))
    html = html.replace("__AT_RISK_DATA__",       json.dumps(at_risk_by_release,      ensure_ascii=False))
    html = html.replace("__META_DATA__",          json.dumps(meta,                   ensure_ascii=False))
    html = html.replace("__TREND_DATA__",         json.dumps(trend_data or {},       ensure_ascii=False))
    html = html.replace("__DRIFT_DATA__",         json.dumps(drift_data or {},       ensure_ascii=False))
    html = html.replace("__REMEDIATION_DATA__",   json.dumps(remediation_data or {}, ensure_ascii=False))
    html = html.replace("__SENTINEL_DATA__",      json.dumps(sentinel_data or {},    ensure_ascii=False))
    return html


# ---------------------------------------------------------------------------
# Output path
# ---------------------------------------------------------------------------

def default_output_path(reporting_root: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d")
    return os.path.normpath(
        os.path.join(reporting_root, "release_dashboard", "outputs",
                     f"release_dashboard_{stamp}.html")
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="PI Enablement Lite — release health dashboard generator.",
    )
    p.add_argument("--root",    required=True, help="Path to Reporting/ root.")
    p.add_argument("--output",  default="",    help="Output HTML path.")
    p.add_argument("--dry-run", action="store_true",
                   help="Print source file availability without writing HTML.")
    args = p.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[release_dashboard] ERROR: root not found: {root}", file=sys.stderr)
        return 1

    qual_csv     = find_csv(root, "cross_source/outputs/consumer/cross_source_qualification_*.csv")
    at_risk_csv  = find_csv(root, "Smartsheet/outputs/consumer/ss_ipp_at_risk_overdue_*.csv")
    trend_csv    = find_csv(root, "cross_source/outputs/consumer/qualification_trend_*.csv")
    drift_csv    = find_csv(root, "cross_source/outputs/consumer/signal_drift_*.csv")
    sentinel_dir = os.path.join(root, "exec_report", "outputs", "release_pages")
    remediation_json = os.path.join(sentinel_dir, "sentinel_remediation.json")
    drift_warnings_json = os.path.join(sentinel_dir, "release_drift_warnings.json")

    if args.dry_run:
        print(f"\nDry run — reporting root: {root}")
        print(f"  [{'✓' if qual_csv    else '—'}] Qualification CSV  : {os.path.basename(qual_csv)    if qual_csv    else '(not found)'}")
        print(f"  [{'✓' if at_risk_csv else '—'}] At-Risk CSV        : {os.path.basename(at_risk_csv) if at_risk_csv else '(not found)'}")
        print(f"  [{'✓' if trend_csv   else '—'}] Trend CSV          : {os.path.basename(trend_csv)   if trend_csv   else '(not found — day 1)'}")
        print(f"  [{'✓' if drift_csv   else '—'}] Drift CSV          : {os.path.basename(drift_csv)   if drift_csv   else '(not found — day 1)'}")
        print(f"  [{'✓' if os.path.isfile(remediation_json) else '—'}] Remediation JSON   : sentinel_remediation.json"
              f"{'' if os.path.isfile(remediation_json) else ' (not found — day 1)'}")
        print(f"  [{'✓' if os.path.isfile(drift_warnings_json) else '—'}] Drift Warnings JSON: release_drift_warnings.json"
              f"{'' if os.path.isfile(drift_warnings_json) else ' (not found — day 1)'}")
        return 0 if qual_csv else 1

    if not qual_csv:
        print("[release_dashboard] ERROR: qualification CSV not found. Run qualify step first.", file=sys.stderr)
        return 1

    run_ts              = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    qual_rows           = load_qualification_data(root)
    at_risk_by_release  = load_at_risk_by_release(root)
    trend_data          = load_trend_data(root)
    drift_data          = load_drift_data(root)
    remediation_data    = load_remediation_data(root)
    sentinel_data       = load_sentinel_by_release(root)
    kpis                = compute_kpis(qual_rows, at_risk_by_release, drift_data)

    html = generate_html(
        qual_rows, at_risk_by_release, kpis, run_ts,
        source            = os.path.basename(qual_csv),
        trend_data        = trend_data,
        drift_data        = drift_data,
        remediation_data  = remediation_data,
        sentinel_data     = sentinel_data,
    )

    output_path = os.path.normpath(args.output) if args.output else default_output_path(root)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as fh:
        fh.write(html)

    drift_note = f" · {kpis['drift_total']} drift(s)" if kpis.get("drift_total") else ""
    print(f"[release_dashboard] Dashboard written → {output_path}")
    print(f"[release_dashboard] {len(qual_rows)} releases · {kpis['significant_gaps']} gaps · "
          f"{kpis['at_risk_milestones']} at-risk milestones{drift_note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
