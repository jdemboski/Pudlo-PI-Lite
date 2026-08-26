"""exec_report.py — Executive Intelligence Report for PI Enablement Lite.

Reads consumer CSVs produced by the SS, JIRA, and cross-source pipelines and
assembles a structured JSON payload, then renders a self-contained HTML report
for program executive, SteerCo, and PMO audiences.

Design principles
-----------------
  - Consumer only.  Reads CSVs already on disk; never writes to the DB or calls
    any upstream pipeline.  Safe to run at any time against whatever data is
    available.
  - Graceful degradation.  Every section handles missing CSVs by producing
    an empty section with a data-unavailable note — no hard crashes.
  - Deterministic narrative.  When --narrative is not passed (or the AI call
    fails), Sections 1 and 7 use a rules-based prose engine that is always
    available.
  - Transparent provenance.  Every rendered number shows its source file in
    the JSON payload metadata so executives can verify.

Directory layout expected
-------------------------
    Reporting/
      exec_report/
        config/exec_report_config.json
        scripts/exec_report.py          ← this file
        outputs/
          reports/                      ← HTML reports written here
          payloads/                     ← JSON payloads written here

Usage
-----
    python exec_report.py --root <Reporting/>
    python exec_report.py --root <Reporting/> --narrative
    python exec_report.py --root <Reporting/> --dry-run
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sys
from datetime import datetime
from typing import Any

# ── Path injection ─────────────────────────────────────────────────────────────
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_EXEC_ROOT  = os.path.normpath(os.path.join(_SCRIPT_DIR, ".."))           # exec_report/
_REPORTING_ROOT_GUESS = os.path.normpath(os.path.join(_EXEC_ROOT, ".."))  # Reporting/
_SHARED_SCRIPTS = os.path.normpath(
    os.path.join(_EXEC_ROOT, "..", "shared", "scripts")
)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

import shared_design as _shared_design  # noqa: E402
from shared_lib import load_json_config, safe_token, utc_now, utc_stamp, write_json  # noqa: E402

_CSS_BASE = _shared_design.CSS_BASE
_CSS_COMPONENTS = _shared_design.CSS_COMPONENTS
_FONTS_LINK = _shared_design.GOOGLE_FONTS_LINK

# ── Utility helpers ────────────────────────────────────────────────────────────

def _load_csv(path: str) -> list[dict]:
    """Read a CSV into a list of dicts. Returns [] if path does not exist."""
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _pct(value: Any) -> str:
    """Format a float as '69.1%' or '—' if missing."""
    f = _safe_float(value, None)  # type: ignore[arg-type]
    if f is None:
        return "—"
    return f"{f:.1f}%"


def _now_iso() -> str:
    return utc_now().isoformat()


# ── Config loader ──────────────────────────────────────────────────────────────

def _load_config(exec_root: str) -> dict:
    config_path = os.path.join(exec_root, "config", "exec_report_config.json")
    if not os.path.exists(config_path):
        raise FileNotFoundError(
            f"exec_report_config.json not found at {config_path}. "
            "Run from Reporting/exec_report/ or pass --root <Reporting/>."
        )
    return load_json_config(config_path)


# ── Source directory resolver ──────────────────────────────────────────────────

class SourcePaths:
    """Resolves consumer CSV paths for all three sources."""

    def __init__(self, reporting_root: str, cfg: dict) -> None:
        src = cfg["sources"]
        self.reporting_root    = reporting_root
        self.ss_token          = src["ss_consumer_token"]
        self.jira_token        = src["jira_consumer_token"]
        self.cs_token          = src["cs_consumer_token"]

        self.ss_consumer_dir   = os.path.join(
            reporting_root, "Smartsheet", "outputs", "consumer"
        )
        self.jira_consumer_dir = os.path.join(
            reporting_root, "JIRA", "outputs", "consumer"
        )
        self.cs_consumer_dir   = os.path.join(
            reporting_root, "cross_source", "outputs", "consumer"
        )

    # ── Smartsheet helpers ────────────────────────────────────────────────────
    def ss(self, name: str) -> str:
        return os.path.join(self.ss_consumer_dir, f"{name}_{self.ss_token}.csv")

    # ── JIRA helpers ──────────────────────────────────────────────────────────
    def jira(self, name: str) -> str:
        return os.path.join(self.jira_consumer_dir, f"{name}_{self.jira_token}.csv")

    # ── Cross-source helpers ──────────────────────────────────────────────────
    def cs(self, name: str) -> str:
        return os.path.join(self.cs_consumer_dir, f"{name}_{self.cs_token}.csv")


# ══════════════════════════════════════════════════════════════════════════════
# Section 2 — Release Health Radar
# ══════════════════════════════════════════════════════════════════════════════

_VELOCITY_ARROW = {
    "accelerating":  "↑↑",
    "progressing":   "↑",
    "flat":          "→",
    "decelerating":  "↓",
    "stalling":      "↓↓",
    "no_prior_data": "—",
}

_VELOCITY_LABEL = {
    "accelerating":  "Accelerating",
    "progressing":   "Progressing",
    "flat":          "Flat",
    "decelerating":  "Decelerating",
    "stalling":      "Stalling",
    "no_prior_data": "No prior data",
}

_GAP_SIGNAL_LABEL = {
    "significant_gap": "Significant gap",
    "ipp_ahead":       "IPP ahead",
    "jira_ahead":      "JIRA ahead",
    "aligned":         "Aligned",
    "no_ipp_data":     "No IPP data",
    "no_jira_data":    "No JIRA data",
    "no_match":        "No JIRA mapping",
}

_GAP_SIGNAL_SEVERITY = {
    "significant_gap": "critical",
    "ipp_ahead":       "warning",
    "jira_ahead":      "warning",
    "aligned":         "ok",
    "no_ipp_data":     "info",
    "no_jira_data":    "info",
    "no_match":        "info",
}


def _build_release_health(paths: SourcePaths, cfg: dict) -> dict:
    """Build the release-health radar payload (Section 2)."""
    active_releases = cfg["active_releases"]["include"]
    near_term       = set(cfg["active_releases"].get("near_term", []))

    # ── IPP readiness ─────────────────────────────────────────────────────────
    readiness_rows = {
        r["release"]: r
        for r in _load_csv(paths.ss("ss_ipp_release_readiness"))
        if r.get("release") in active_releases
    }

    # ── Momentum / velocity ───────────────────────────────────────────────────
    momentum_rows = {
        r["release"]: r
        for r in _load_csv(paths.ss("ss_ipp_release_momentum"))
        if r.get("release") in active_releases
    }

    # ── IPP at-risk / overdue ─────────────────────────────────────────────────
    overdue_by_release: dict[str, int] = {}
    for r in _load_csv(paths.ss("ss_ipp_at_risk_overdue")):
        rel = r.get("release", "")
        if rel in active_releases:
            overdue_by_release[rel] = overdue_by_release.get(rel, 0) + 1

    # ── Cross-source qualification ────────────────────────────────────────────
    qual_by_release: dict[str, dict] = {}
    for r in _load_csv(paths.cs("cross_source_qualification")):
        rel = r.get("ipp_release", "")
        if rel in active_releases:
            # Keep only the most recent row (qualification appends; last = latest)
            qual_by_release[rel] = r

    # ── JIRA release pressure ─────────────────────────────────────────────────
    pressure_by_release: dict[str, dict] = {}
    for r in _load_csv(paths.cs("cs_jira_release_pressure")):
        rel = r.get("ipp_release", "")
        if rel in active_releases:
            pressure_by_release[rel] = r

    # ── Assemble per-release rows ─────────────────────────────────────────────
    releases: list[dict] = []
    for rel in active_releases:
        rr  = readiness_rows.get(rel, {})
        mom = momentum_rows.get(rel, {})
        qual = qual_by_release.get(rel, {})
        press = pressure_by_release.get(rel, {})

        milestone_total    = _safe_int(rr.get("milestone_total"))
        milestone_complete = _safe_int(rr.get("milestone_complete"))
        milestone_at_risk  = _safe_int(rr.get("milestone_at_risk"))
        completion_pct     = _safe_float(rr.get("milestone_completion_pct"))
        overdue_count      = overdue_by_release.get(rel, _safe_int(rr.get("overdue_flag_count")))

        trend_label  = mom.get("trend", "no_prior_data")
        delta_pct    = _safe_float(mom.get("delta_pct"))
        data_as_of   = mom.get("current_run_ts_utc", "")

        signal       = qual.get("signal", "no_match")
        ipp_pct      = _safe_float(qual.get("ipp_completion_pct"))
        jira_pct     = _safe_float(qual.get("jira_done_pct"))
        delta_cross  = _safe_float(qual.get("delta_pct"))

        jira_open    = _safe_int(press.get("total_open_pressure"))
        jira_raid_esc = _safe_int(press.get("raid_escalated"))

        # ── Health assessment ─────────────────────────────────────────────────
        # Combine signals into a simple 3-level health verdict used by the UI.
        health = "green"
        if (
            signal == "significant_gap"
            or trend_label in ("stalling", "decelerating")
            or overdue_count >= cfg["thresholds"]["overdue_concern_count"]
            or milestone_at_risk > 0
        ):
            health = "red" if (
                signal == "significant_gap"
                and trend_label in ("stalling", "flat")
            ) else "amber"

        releases.append({
            "release":           rel,
            "near_term":         rel in near_term,
            "health":            health,
            # IPP metrics
            "milestone_total":    milestone_total,
            "milestone_complete": milestone_complete,
            "milestone_at_risk":  milestone_at_risk,
            "completion_pct":     round(completion_pct, 1),
            "overdue_count":      overdue_count,
            # Velocity
            "trend":              trend_label,
            "trend_arrow":        _VELOCITY_ARROW.get(trend_label, "—"),
            "trend_label":        _VELOCITY_LABEL.get(trend_label, trend_label),
            "delta_pct":          round(delta_pct, 1),
            "data_as_of":         data_as_of,
            # Cross-source integrity
            "gap_signal":         signal,
            "gap_signal_label":   _GAP_SIGNAL_LABEL.get(signal, signal),
            "gap_severity":       _GAP_SIGNAL_SEVERITY.get(signal, "info"),
            "ipp_pct":            round(ipp_pct, 1),
            "jira_done_pct":      round(jira_pct, 1),
            "delta_cross_pct":    round(abs(delta_cross), 1),
            # JIRA pressure
            "jira_open_pressure": jira_open,
            "jira_raid_escalated": jira_raid_esc,
            # Completion delta — populated below from history DB
            "completion_delta":  None,
            "completion_delta_str": "",
            "completion_prev_pct":  None,
            "completion_prev_date": None,
        })

    # ── Inject prior-period completion deltas from reporting.db ──────────────
    try:
        deltas = _load_completion_deltas(paths.reporting_root)
        for r in releases:
            d = deltas.get(r["release"])
            if d:
                r["completion_delta"]     = d["delta"]
                r["completion_delta_str"] = _delta_str(
                    r["completion_pct"], r["completion_pct"] - d["delta"]
                )
                r["completion_prev_pct"]  = d["prev_pct"]
                r["completion_prev_date"] = d["prev_date"]
    except Exception:
        pass   # never block pipeline on delta enrichment

    return {
        "releases":      releases,
        "source_files": {
            "readiness":  paths.ss("ss_ipp_release_readiness"),
            "momentum":   paths.ss("ss_ipp_release_momentum"),
            "overdue":    paths.ss("ss_ipp_at_risk_overdue"),
            "qual":       paths.cs("cross_source_qualification"),
            "pressure":   paths.cs("cs_jira_release_pressure"),
        },
    }


# ══════════════════════════════════════════════════════════════════════════════
# Section 3 — Escalation Radar (RAID / CCB)
# ══════════════════════════════════════════════════════════════════════════════

_ESCALATE_VERDICTS = {"ESCALATE_TO_CCB", "escalate_to_ccb"}
_AWARENESS_VERDICTS = {"CCB_AWARENESS", "ccb_awareness"}

_RAID_TYPE_LABELS = {
    "RAID: Risk":        "Risk",
    "RAID: Issue":       "Issue",
    "RAID: Decision":    "Decision",
    "RAID: Action Item": "Action Item",
}


def _find_raid_readiness_csv(reporting_root: str) -> str:
    """Locate the most recent raid_readiness_report.csv in insight run folders.

    raid_pre_validation.py writes to:
        JIRA/outputs/insight/runs/<run_folder>/raid_readiness_report.csv

    Returns the path if found, or '' if none exist yet.
    """
    runs_dir = os.path.join(
        reporting_root, "JIRA", "outputs", "insight", "runs"
    )
    if not os.path.exists(runs_dir):
        return ""
    # Sort run folders newest-first (ISO timestamp-based names sort correctly)
    folders = sorted(
        [d for d in os.listdir(runs_dir) if os.path.isdir(os.path.join(runs_dir, d))],
        reverse=True,
    )
    for folder in folders:
        candidate = os.path.join(runs_dir, folder, "raid_readiness_report.csv")
        if os.path.exists(candidate):
            return candidate
    return ""


def _build_escalation_radar(paths: SourcePaths, cfg: dict) -> dict:
    """Build the RAID escalation radar payload (Section 3)."""
    # raid_pre_validation.py writes raid_readiness_report.csv into the most
    # recent insight run folder, not the consumer directory.
    raid_pv_path = _find_raid_readiness_csv(paths.reporting_root)

    items_raw = _load_csv(raid_pv_path) if raid_pv_path else []

    escalate = []
    awareness = []

    for row in items_raw:
        verdict = row.get("verdict", "").upper()
        if verdict in {"ESCALATE_TO_CCB"}:
            escalate.append(_normalise_raid_row(row))
        elif verdict in {"CCB_AWARENESS"}:
            awareness.append(_normalise_raid_row(row))

    # Sort by severity score descending
    escalate.sort(key=lambda r: r["severity_score"], reverse=True)
    awareness.sort(key=lambda r: r["severity_score"], reverse=True)

    # ── AI brief excerpts ─────────────────────────────────────────────────────
    # If the CCB API runner has produced briefs, pick up the situation and
    # action-required paragraphs.  Look for the most recent cr_review run folder.
    brief_dir = os.path.join(
        paths.reporting_root, "JIRA", "outputs", "insight", "runs"
    )
    brief_excerpts = _load_raid_brief_excerpts(brief_dir)
    for item in escalate:
        key = item["issue_key"]
        if key in brief_excerpts:
            item["brief_situation"]       = brief_excerpts[key].get("situation", "")
            item["brief_action_required"] = brief_excerpts[key].get("action_required", "")

    return {
        "escalate_to_ccb": escalate,
        "ccb_awareness":   awareness[:10],  # cap at 10 for the report
        "escalate_count":  len(escalate),
        "awareness_count": len(awareness),
        "source_files": {
            "raid_readiness_report": raid_pv_path or "(not found — run raid_pre_validation.py)",
        },
    }


def _normalise_raid_row(row: dict) -> dict:
    return {
        "issue_key":       row.get("issue_key", ""),
        "issue_type":      row.get("issue_type", ""),
        "issue_type_short": _RAID_TYPE_LABELS.get(row.get("issue_type", ""), row.get("issue_type", "")),
        "status":          row.get("status", ""),
        "priority":        row.get("priority", ""),
        "summary":         row.get("summary", ""),
        "owner":           row.get("assignee", row.get("owner", "")),
        "severity_score":  _safe_int(row.get("severity_score", row.get("priority_score", 0))),
        "verdict":         row.get("verdict", ""),
        "due_date":        row.get("due_date", ""),
        "days_overdue":    _safe_int(row.get("days_to_due", row.get("overdue_days", 0))),
        "situation":       row.get("situation", ""),
        "recommended_posture": row.get("recommended_posture", row.get("recommended_ccb_posture", "")),
        "brief_situation":        "",
        "brief_action_required":  "",
    }


def _load_raid_brief_excerpts(runs_dir: str) -> dict[str, dict]:
    """Scan CCB RAID brief response files and extract situation / action paragraphs.

    Expects markdown files at:
        runs/<run_folder>/responses/<ISSUE_KEY>_brief.md
    or JSON records at:
        runs/<run_folder>/responses/<ISSUE_KEY>_record.json
    """
    excerpts: dict[str, dict] = {}
    if not os.path.exists(runs_dir):
        return excerpts

    # Walk run folders newest-first to prefer the most recent briefs
    run_folders = sorted(
        [d for d in os.listdir(runs_dir) if os.path.isdir(os.path.join(runs_dir, d))],
        reverse=True,
    )

    for folder in run_folders:
        responses_dir = os.path.join(runs_dir, folder, "responses")
        if not os.path.exists(responses_dir):
            continue
        for fname in os.listdir(responses_dir):
            if fname.endswith("_record.json"):
                key = fname.replace("_record.json", "")
                if key in excerpts:
                    continue
                try:
                    with open(os.path.join(responses_dir, fname), encoding="utf-8") as fh:
                        rec = json.load(fh)
                    # Record schema: {"issue_key": ..., "brief_text": ..., ...}
                    brief_text = rec.get("brief_text", rec.get("response", ""))
                    excerpts[key] = _parse_brief_sections(brief_text)
                except Exception:
                    pass
            elif fname.endswith("_brief.md"):
                key = fname.replace("_brief.md", "")
                if key in excerpts:
                    continue
                try:
                    with open(os.path.join(responses_dir, fname), encoding="utf-8") as fh:
                        text = fh.read()
                    excerpts[key] = _parse_brief_sections(text)
                except Exception:
                    pass
    return excerpts


def _parse_brief_sections(text: str) -> dict:
    """Extract Situation and CCB Action Required from a brief markdown string."""
    situation = ""
    action_required = ""
    lines = text.splitlines()
    section = None
    buf: list[str] = []

    for line in lines:
        lower = line.strip().lower()
        if "situation" in lower and line.startswith("#"):
            if section and buf:
                _store(section, buf, situation, action_required)
            section = "situation"
            buf = []
        elif ("action required" in lower or "ccb action" in lower) and line.startswith("#"):
            if section == "situation" and buf:
                situation = " ".join(buf).strip()
            section = "action_required"
            buf = []
        elif line.startswith("#") and section:
            # New unrelated section — stop collecting
            if section == "action_required" and buf:
                action_required = " ".join(buf).strip()
            break
        elif section and line.strip():
            buf.append(line.strip())

    if section == "situation" and buf and not situation:
        situation = " ".join(buf).strip()
    if section == "action_required" and buf and not action_required:
        action_required = " ".join(buf).strip()

    return {"situation": situation[:600], "action_required": action_required[:400]}


def _store(section, buf, situation, action_required):
    pass  # placeholder — unused; logic inlined above


# ══════════════════════════════════════════════════════════════════════════════
# Section 4 — Decisions Requiring Leadership Action
# ══════════════════════════════════════════════════════════════════════════════

_OPEN_DECISION_STATUSES = {"New", "Open", "Assessment", "Review"}
_JIRA_BASE_URL = "https://shw-agile.atlassian.net/browse"

# Token-alias shim: maps exec_report legacy CSS vars to --pi-* tokens so
# all existing component CSS continues to work under the shared design system.
_CSS_EXEC_SHIM = """
:root {
  --navy:      var(--pi-chrome-bg);
  --bg:        var(--pi-bg);
  --surface:   var(--pi-surface);
  --border:    var(--pi-border);
  --red:       var(--pi-danger);
  --red-bg:    var(--pi-danger-dim);
  --red-bdr:   var(--pi-danger);
  --amber:     var(--pi-warning);
  --amber-bg:  var(--pi-warning-dim);
  --amber-bdr: var(--pi-warning);
  --green:     var(--pi-success);
  --green-bg:  var(--pi-success-dim);
  --green-bdr: var(--pi-success);
  --blue:      var(--pi-accent);
  --blue-bg:   var(--pi-accent-dim);
  --blue-bdr:  var(--pi-accent);
  --muted-bg:  var(--pi-surface-2);
  --muted-bdr: var(--pi-border);
  --text:      var(--pi-text);
  --text-2:    var(--pi-text-muted);
  --text-m:    var(--pi-text-subtle);
  --font:      var(--pi-font-sans);
  --mono:      var(--pi-font-mono);
}
"""


def _days_overdue(due_date_str: str) -> int:
    """Return positive int if due_date is in the past, 0 if future/missing."""
    if not due_date_str:
        return 0
    from datetime import date
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            due = datetime.strptime(due_date_str[:10], fmt).date()
            delta = (date.today() - due).days
            return max(0, delta)
        except ValueError:
            continue
    return 0


def _jira_link(key: str) -> str:
    """Return an HTML anchor for a JIRA issue key, or plain text if key is empty."""
    if not key:
        return ""
    return f'<a href="{_JIRA_BASE_URL}/{key}" target="_blank" class="jira-link">{key}</a>'


# ── Snapshot delta helpers ────────────────────────────────────────────────────

_KPI_SNAPSHOT_REL = os.path.join("exec_report", "outputs", "kpi_snapshot_latest.json")
_DB_REL           = os.path.join("shared", "db", "reporting.db")


def _load_completion_deltas(root: str) -> dict:
    """Read two most-recent readiness_history snapshots; return per-release delta dict.

    Returns: {release_name: {"delta": float, "prev_date": str, "prev_pct": float}}
    Returns {} on any error or if <2 snapshots exist.
    """
    db_path = os.path.join(root, _DB_REL)
    if not os.path.exists(db_path):
        return {}
    try:
        import sqlite3
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        dates = conn.execute(
            "SELECT DISTINCT run_date FROM readiness_history "
            "ORDER BY run_date DESC LIMIT 2"
        ).fetchall()
        if len(dates) < 2:
            conn.close()
            return {}
        latest_dt, prev_dt = dates[0]["run_date"], dates[1]["run_date"]
        latest = {
            r["release"]: r["milestone_completion_pct"]
            for r in conn.execute(
                "SELECT release, milestone_completion_pct FROM readiness_history "
                "WHERE run_date = ?", (latest_dt,)
            )
        }
        prev = {
            r["release"]: r["milestone_completion_pct"]
            for r in conn.execute(
                "SELECT release, milestone_completion_pct FROM readiness_history "
                "WHERE run_date = ?", (prev_dt,)
            )
        }
        conn.close()
        result = {}
        for rel, cur in latest.items():
            if rel in prev and cur is not None and prev[rel] is not None:
                result[rel] = {
                    "delta":     round(cur - prev[rel], 1),
                    "prev_date": prev_dt,
                    "prev_pct":  round(prev[rel], 1),
                }
        return result
    except Exception:
        return {}


def _load_kpi_snapshot(root: str) -> dict:
    """Load the KPI snapshot written by the previous exec_report run."""
    p = os.path.join(root, _KPI_SNAPSHOT_REL)
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_kpi_snapshot(root: str, payload: dict) -> None:
    """Persist current KPIs so the next run can show deltas."""
    er   = payload.get("escalation_radar", {})
    dn   = payload.get("decisions_needed", {})
    op   = payload.get("operational_pulse", {})
    snap = {
        "run_date":             payload.get("_meta", {}).get("generated_at", "")[:10],
        "escalate_count":       er.get("escalate_count", 0),
        "awareness_count":      er.get("awareness_count", 0),
        "open_decisions_count": dn.get("open_decisions_count", 0),
        "stuck_p1_p2_count":    dn.get("stuck_p1_p2_count", 0),
        "breach_pct":           op.get("sla", {}).get("breach_pct", 0),
        "hygiene_total":        op.get("hygiene", {}).get("total_items", 0),
    }
    p = os.path.join(root, _KPI_SNAPSHOT_REL)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    try:
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(snap, fh, indent=2)
    except Exception:
        pass


def _delta_str(current: float, prev: float, decimals: int = 1, invert: bool = False) -> str:
    """Return formatted delta string: '▲ +3.2' or '▼ −1.0' (empty if negligible)."""
    delta = current - prev
    if abs(delta) < 0.05:
        return ""
    improving = delta > 0
    if invert:
        improving = not improving
    arrow = "▲" if improving else "▼"
    sign  = "+" if delta > 0 else "−"
    mag   = abs(delta)
    fmt   = f"{mag:.{decimals}f}" if decimals > 0 else str(int(round(mag)))
    return f"{arrow} {sign}{fmt}"


def _build_decisions_needed(paths: SourcePaths, cfg: dict) -> dict:
    """Build the open-decisions + dwell watchlist payload (Section 4)."""
    threshold_days = cfg["thresholds"]["decisions_open_concern_days"]

    # ── Decision register: open items ─────────────────────────────────────────
    all_decisions = _load_csv(paths.jira("decision_register"))
    open_decisions: list[dict] = []
    for row in all_decisions:
        status = row.get("status", "")
        if status in _OPEN_DECISION_STATUSES:
            due_date = row.get("due_date", "")
            days_ov  = _days_overdue(due_date)
            # Urgency bucket: OVERDUE, DUE_THIS_WEEK, UPCOMING, NO_DATE
            if days_ov > 0:
                urgency = "OVERDUE"
            elif due_date:
                urgency = "UPCOMING"
            else:
                urgency = "NO_DATE"
            open_decisions.append({
                "issue_key":    row.get("issue_key", ""),
                "status":       status,
                "summary":      row.get("summary", ""),
                "owner":        row.get("owner", row.get("assignee", "")),
                "due_date":     due_date,
                "days_overdue": days_ov,
                "urgency":      urgency,
                "category":     row.get("decision_category", "RAID Decision"),
                "missing_fields": row.get("missing_required_fields", ""),
            })

    # Sort by urgency priority: overdue (most days first) → upcoming → no_date
    def _dec_sort(d: dict) -> tuple:
        urgency_rank = {"OVERDUE": 0, "UPCOMING": 1, "NO_DATE": 2}
        return (urgency_rank.get(d["urgency"], 2), -d["days_overdue"])
    open_decisions.sort(key=_dec_sort)

    # ── Dwell watchlist: P1/P2 items stuck ───────────────────────────────────
    dwell_rows = _load_csv(paths.jira("status_dwell_watchlist"))
    stuck_items: list[dict] = []
    for row in dwell_rows:
        priority = row.get("priority", "")
        stuck    = row.get("stuck_flag", "0")
        dwell    = _safe_int(row.get("status_dwell_days"))
        if priority in ("P1 Critical", "P2 High") and stuck == "1" and dwell >= threshold_days:
            stuck_items.append({
                "issue_key":   row.get("issue_key", ""),
                "issue_type":  row.get("issue_type", ""),
                "status":      row.get("status", ""),
                "priority":    priority,
                "dwell_days":  dwell,
                "threshold":   _safe_int(row.get("status_dwell_threshold_days")),
                "severity":    row.get("severity", "medium"),
                "recommended_action": row.get("recommended_action", ""),
            })

    # Sort by dwell days descending
    stuck_items.sort(key=lambda r: r["dwell_days"], reverse=True)

    return {
        "open_decisions":       open_decisions,
        "open_decisions_count": len(open_decisions),
        "stuck_p1_p2":          stuck_items[:15],
        "stuck_p1_p2_count":    len(stuck_items),
        "source_files": {
            "decision_register":     paths.jira("decision_register"),
            "status_dwell_watchlist": paths.jira("status_dwell_watchlist"),
        },
    }


# ══════════════════════════════════════════════════════════════════════════════
# Section 5 — Data Integrity Signal (IPP / JIRA Alignment)
# ══════════════════════════════════════════════════════════════════════════════

def _build_data_integrity(paths: SourcePaths, cfg: dict) -> dict:
    """Build the cross-source qualification gap payload (Section 5)."""
    sig_gap_threshold = cfg["thresholds"]["significant_gap_pct"]

    qual_rows = _load_csv(paths.cs("cross_source_qualification"))

    # Keep most recent row per release (file appends on each run)
    latest_qual: dict[str, dict] = {}
    for r in qual_rows:
        rel = r.get("ipp_release", "")
        latest_qual[rel] = r  # last row wins

    releases_with_gaps: list[dict] = []
    releases_aligned:   list[dict] = []

    for rel in cfg["active_releases"]["include"]:
        row = latest_qual.get(rel, {})
        if not row:
            continue
        signal   = row.get("signal", "no_match")
        ipp_pct  = _safe_float(row.get("ipp_completion_pct"))
        jira_pct = _safe_float(row.get("jira_done_pct"))
        delta    = abs(_safe_float(row.get("delta_pct")))
        notes    = row.get("notes", "")

        item = {
            "release":      rel,
            "signal":       signal,
            "signal_label": _GAP_SIGNAL_LABEL.get(signal, signal),
            "severity":     _GAP_SIGNAL_SEVERITY.get(signal, "info"),
            "ipp_pct":      round(ipp_pct, 1),
            "jira_pct":     round(jira_pct, 1),
            "delta_pct":    round(delta, 1),
            "notes":        notes,
            "ipp_milestones":    _safe_int(row.get("ipp_total_milestones")),
            "jira_issues":       _safe_int(row.get("jira_total_issues")),
            "jira_done_issues":  _safe_int(row.get("jira_done_issues")),
        }

        if signal in ("significant_gap", "ipp_ahead", "jira_ahead"):
            releases_with_gaps.append(item)
        elif signal in ("aligned",):
            releases_aligned.append(item)

    # Overall integrity verdict
    sig_gap_count = sum(1 for r in releases_with_gaps if r["signal"] == "significant_gap")
    integrity_verdict = "ok"
    if sig_gap_count >= 3:
        integrity_verdict = "critical"
    elif sig_gap_count >= 1:
        integrity_verdict = "warning"

    # Interpretation — plain-English blurb for the deterministic fallback
    interp = _qualify_gap_interpretation(releases_with_gaps, sig_gap_threshold)

    return {
        "releases_with_gaps":  releases_with_gaps,
        "releases_aligned":    releases_aligned,
        "sig_gap_count":       sig_gap_count,
        "total_gap_count":     len(releases_with_gaps),
        "integrity_verdict":   integrity_verdict,
        "interpretation":      interp,
        "source_files": {
            "qualification": paths.cs("cross_source_qualification"),
            "gap_review":    paths.cs("gap_review_summary"),
            "advisory":      paths.cs("cs_jira_fix_version_advisory"),
        },
    }


def _qualify_gap_interpretation(gaps: list[dict], threshold: float) -> str:
    if not gaps:
        return "IPP and JIRA completion data are aligned across active releases."
    sig = [g for g in gaps if g["signal"] == "significant_gap"]
    if not sig:
        return (
            f"{len(gaps)} release(s) show minor IPP/JIRA divergence within manageable range. "
            "No significant gap detected."
        )
    examples = ", ".join(
        f"{g['release']} (IPP {g['ipp_pct']}% / JIRA {g['jira_pct']}%)"
        for g in sig[:3]
    )
    return (
        f"{len(sig)} release(s) show a significant IPP/JIRA gap (>{threshold}pp delta): {examples}. "
        "This pattern typically indicates teams are closing IPP milestones without closing "
        "corresponding JIRA fix-version tickets, or that JIRA fix-version tagging is inconsistent. "
        "Completion figures reported in IPP should be validated against JIRA before presenting "
        "to external stakeholders."
    )


# ══════════════════════════════════════════════════════════════════════════════
# Section 6 — Operational Pulse
# ══════════════════════════════════════════════════════════════════════════════

def _build_operational_pulse(paths: SourcePaths, cfg: dict) -> dict:
    """Build the hygiene / SLA / volatility operational pulse (Section 6)."""

    # ── Hygiene summary ───────────────────────────────────────────────────────
    hygiene_rows = _load_csv(paths.jira("hygiene_findings_summary"))
    hygiene_by_type: list[dict] = []
    total_hygiene = 0
    for row in hygiene_rows:
        count = _safe_int(row.get("issue_count"))
        total_hygiene += count
        hygiene_by_type.append({
            "finding_type": row.get("finding_type", ""),
            "severity":     row.get("severity", ""),
            "count":        count,
        })
    hygiene_by_type.sort(key=lambda r: r["count"], reverse=True)

    # ── SLA summary ───────────────────────────────────────────────────────────
    sla_rows = _load_csv(paths.jira("status_sla_summary"))
    sla_summary: list[dict] = []
    total_sla_breaches = 0
    total_issues = 0
    for row in sla_rows:
        count  = _safe_int(row.get("issue_count"))
        breach = _safe_int(row.get("breach_count"))
        total_issues += count
        total_sla_breaches += breach
        sla_summary.append({
            "route_bucket": row.get("route_bucket", ""),
            "priority":     row.get("priority", ""),
            "issue_count":  count,
            "breach_count": breach,
            "breach_pct":   round(breach / count * 100, 1) if count else 0.0,
        })

    # ── Volatility watchlist ──────────────────────────────────────────────────
    volatile_rows = _load_csv(paths.jira("volatility_and_reopen_watchlist"))
    volatile_top: list[dict] = []
    for row in volatile_rows:
        volatile_top.append({
            "issue_key":         row.get("issue_key", ""),
            "issue_type":        row.get("issue_type", ""),
            "summary":           row.get("summary", "")[:80],
            "status":            row.get("status", ""),
            "priority":          row.get("priority", ""),
            "transitions_21d":   _safe_int(row.get("status_transition_count_21d",
                                                    row.get("transition_count_21d", 0))),
            "severity":          row.get("severity", ""),
        })
    volatile_top.sort(key=lambda r: r["transitions_21d"], reverse=True)
    volatile_top = volatile_top[:10]

    # ── Implicit risk counts ──────────────────────────────────────────────────
    implicit_rows = _load_csv(paths.ss("ss_ipp_implicit_risk"))
    implicit_high   = sum(1 for r in implicit_rows if r.get("severity") == "HIGH")
    implicit_medium = sum(1 for r in implicit_rows if r.get("severity") == "MEDIUM")
    implicit_by_signal: dict[str, int] = {}
    for r in implicit_rows:
        sig = r.get("signal_type", "OTHER")
        implicit_by_signal[sig] = implicit_by_signal.get(sig, 0) + 1

    # ── Control tower top P1 ─────────────────────────────────────────────────
    ct_rows = _load_csv(paths.jira("control_tower_priority_queue"))
    top_p1: list[dict] = []
    for row in ct_rows[:10]:  # already ranked
        top_p1.append({
            "issue_key":   row.get("issue_key", ""),
            "issue_type":  row.get("issue_type", ""),
            "status":      row.get("status", ""),
            "priority":    row.get("priority", ""),
            "summary":     row.get("summary", "")[:80],
            "assignee":    row.get("assignee", ""),
            "score":       _safe_int(row.get("priority_score")),
            "days_to_due": _safe_int(row.get("days_to_due")),
            "sla_breach":  row.get("sla_breach_flag", "0") == "1",
        })

    return {
        "hygiene": {
            "by_type":     hygiene_by_type,
            "total_items": total_hygiene,
        },
        "sla": {
            "by_route": sla_summary,
            "total_issues":   total_issues,
            "total_breaches": total_sla_breaches,
            "breach_pct":     round(total_sla_breaches / total_issues * 100, 1) if total_issues else 0.0,
        },
        "volatility": {
            "top_items": volatile_top,
            "total":     len(volatile_rows),
        },
        "implicit_risk": {
            "high":     implicit_high,
            "medium":   implicit_medium,
            "by_signal": implicit_by_signal,
        },
        "control_tower_top_p1": top_p1,
        "source_files": {
            "hygiene_summary":   paths.jira("hygiene_findings_summary"),
            "sla_summary":       paths.jira("status_sla_summary"),
            "volatility":        paths.jira("volatility_and_reopen_watchlist"),
            "implicit_risk":     paths.ss("ss_ipp_implicit_risk"),
            "control_tower":     paths.jira("control_tower_priority_queue"),
        },
    }


# ══════════════════════════════════════════════════════════════════════════════
# Section 1 — Executive Summary (deterministic fallback)
# ══════════════════════════════════════════════════════════════════════════════

def _build_executive_summary_deterministic(payload: dict, cfg: dict) -> dict:
    """Generate a deterministic executive summary from the assembled payload.

    This is the Phase 1 / fallback narrative.  Phase 3 will replace the
    'narrative_paragraphs' list with AI-composed prose when --narrative is
    active.  The structure is identical so the HTML renderer doesn't care
    which source was used.
    """
    rh   = payload["release_health"]
    er   = payload["escalation_radar"]
    di   = payload["data_integrity"]
    op   = payload["operational_pulse"]
    dn   = payload["decisions_needed"]

    releases        = rh["releases"]
    near_term_rels  = [r for r in releases if r["near_term"]]
    stalling        = [r for r in releases if r["trend"] in ("stalling", "decelerating")]
    at_risk_rels    = [r for r in releases if r["health"] in ("red", "amber")]
    sig_gaps        = di["releases_with_gaps"]
    escalate_count  = er["escalate_count"]
    stuck_count     = dn["stuck_p1_p2_count"]
    open_dec_count  = dn["open_decisions_count"]
    implicit_high   = op["implicit_risk"]["high"]

    # Overall program verdict
    if escalate_count >= 3 or len(stalling) >= 2 or di["sig_gap_count"] >= 3:
        verdict = "at risk"
        verdict_color = "red"
    elif escalate_count >= 1 or len(at_risk_rels) >= 2 or di["sig_gap_count"] >= 1:
        verdict = "requires attention"
        verdict_color = "amber"
    else:
        verdict = "on track"
        verdict_color = "green"

    # ── Paragraph 1: overall health ───────────────────────────────────────────
    p1_parts = [
        f"The BIOS program is currently assessed as **{verdict}**."
    ]
    if near_term_rels:
        completed_near = [r for r in near_term_rels if r["completion_pct"] >= 95]
        active_near    = [r for r in near_term_rels if r["completion_pct"] < 95]
        if completed_near:
            p1_parts.append(
                f"{', '.join(r['release'] for r in completed_near)} "
                f"{'is' if len(completed_near)==1 else 'are'} complete or near-complete."
            )
        if active_near:
            tpl = (
                "{rel} is at {pct}% completion with {trend} velocity"
                "{overdue_str}."
            )
            for r in active_near:
                p1_parts.append(tpl.format(
                    rel=r["release"],
                    pct=r["completion_pct"],
                    trend=r["trend_label"].lower(),
                    overdue_str=f" and {r['overdue_count']} overdue milestone(s)" if r["overdue_count"] else "",
                ))
    paragraph_1 = " ".join(p1_parts)

    # ── Paragraph 2: top risks ────────────────────────────────────────────────
    p2_parts = []
    if escalate_count:
        p2_parts.append(
            f"**{escalate_count} RAID item(s) are escalated to CCB** and require "
            "board attention or a formal decision posture."
        )
    if sig_gaps:
        gap_rels = ", ".join(g["release"] for g in sig_gaps[:3])
        p2_parts.append(
            f"**A significant IPP/JIRA integrity gap** exists for {gap_rels}: "
            "milestones are reported complete in IPP while JIRA fix-version tickets remain "
            "largely open. Completion figures for these releases should not be cited "
            "externally without validation."
        )
    if stalling:
        stalling_str = ", ".join(r["release"] for r in stalling)
        p2_parts.append(
            f"**{stalling_str} {'is' if len(stalling)==1 else 'are'} showing stalling "
            "or decelerating velocity** — momentum has not improved since the prior data pull."
        )
    if not p2_parts:
        p2_parts.append(
            "No critical program-level risks were detected in the current data pull. "
            "Monitoring continues across all active releases."
        )
    paragraph_2 = " ".join(p2_parts)

    # ── Paragraph 3: leadership items ─────────────────────────────────────────
    p3_parts = []
    if open_dec_count:
        p3_parts.append(
            f"**{open_dec_count} decisions** remain open in the decision register "
            "and require owner or leadership response."
        )
    if stuck_count:
        p3_parts.append(
            f"**{stuck_count} P1/P2 items** have been in the same status for more than "
            f"{cfg['thresholds']['decisions_open_concern_days']} days without progression "
            "— these may need executive air cover to unblock."
        )
    if implicit_high:
        p3_parts.append(
            f"**{implicit_high} high-severity implicit risk signal(s)** were detected in "
            "IPP — including milestones marked Complete with incomplete children, and "
            "stalled In Progress items with no active subtasks."
        )
    if not p3_parts:
        p3_parts.append(
            "No immediate leadership actions are pending based on current data."
        )
    paragraph_3 = " ".join(p3_parts)

    return {
        "verdict":         verdict,
        "verdict_color":   verdict_color,
        "narrative_paragraphs": [paragraph_1, paragraph_2, paragraph_3],
        "narrative_source": "deterministic",
        "generated_at":    _now_iso(),
    }


# ══════════════════════════════════════════════════════════════════════════════
# Section 7 — Next Period Focus (deterministic fallback)
# ══════════════════════════════════════════════════════════════════════════════

def _build_next_period_focus(payload: dict, cfg: dict) -> dict:
    """Generate 3–5 forward-looking focus bullets (deterministic)."""
    rh   = payload["release_health"]
    er   = payload["escalation_radar"]
    di   = payload["data_integrity"]
    dn   = payload["decisions_needed"]

    bullets: list[str] = []
    near_term = cfg["active_releases"]["near_term"]

    # Bullet 1: near-term release execution
    for rel_name in near_term:
        rel = next((r for r in rh["releases"] if r["release"] == rel_name), None)
        if rel and rel["completion_pct"] < 100:
            pct  = rel["completion_pct"]
            over = rel["overdue_count"]
            trend = rel["trend_label"]
            jira_open = rel["jira_open_pressure"]
            bullets.append(
                f"**{rel_name} execution:** {pct}% complete, {trend.lower()} velocity. "
                + (f"{over} overdue milestone(s) require resolution. " if over else "")
                + (f"{jira_open} JIRA items remain open against this release. " if jira_open else "")
                + "Confirm daily standup cadence with workstream leads this week."
            )

    # Bullet 2: RAID escalations
    if er["escalate_count"]:
        top_item = er["escalate_to_ccb"][0] if er["escalate_to_ccb"] else {}
        bullets.append(
            f"**CCB RAID escalations ({er['escalate_count']} items):** "
            + (f"Highest severity: {top_item.get('issue_key','')} — {top_item.get('summary','')[:70]}. " if top_item else "")
            + "Board posture recommendations are in Section 3; confirm owner confirmation and "
            "CCB agenda placement before next board session."
        )

    # Bullet 3: IPP/JIRA gap remediation
    sig_gaps = di["releases_with_gaps"]
    if sig_gaps:
        names = ", ".join(g["release"] for g in sig_gaps if g["signal"] == "significant_gap")
        if names:
            bullets.append(
                f"**IPP/JIRA data integrity ({names}):** Engage release leads to either "
                "close JIRA fix-version tickets matching IPP completions, or correct "
                "IPP completion status. Integrity gaps must be resolved before these "
                "releases are cited in external progress communications."
            )

    # Bullet 4: open decisions
    if dn["open_decisions_count"] >= 3:
        bullets.append(
            f"**Decision governance ({dn['open_decisions_count']} open decisions):** "
            "Schedule a decision triage with PMO leadership. "
            "Decisions in Assessment/Review status for >30 days should receive an "
            "explicit owner and target resolution date."
        )

    # Bullet 5: hygiene
    sla_breach_pct = payload["operational_pulse"]["sla"]["breach_pct"]
    if sla_breach_pct >= cfg["thresholds"]["hygiene_concern_pct"]:
        bullets.append(
            f"**Data hygiene ({sla_breach_pct:.0f}% SLA breach rate):** "
            "Assign a hygiene sprint to address the top breach categories. "
            "Prioritize P1/P2 items — SLA compliance improves the credibility of "
            "the control tower priority queue for executive audiences."
        )

    # Cap at 5
    bullets = bullets[:5]
    if not bullets:
        bullets.append(
            "No immediate forward-looking actions were generated from the current data. "
            "Continue standard monitoring cadence."
        )

    return {
        "bullets":          bullets,
        "bullet_count":     len(bullets),
        "narrative_source": "deterministic",
        "generated_at":     _now_iso(),
    }


# ══════════════════════════════════════════════════════════════════════════════
# Payload assembly
# ══════════════════════════════════════════════════════════════════════════════

def _assemble_payload(paths: SourcePaths, cfg: dict, as_of: str) -> dict:
    """Build the full structured payload from all data sources."""

    print("  [2/7] Building release health radar …")
    release_health = _build_release_health(paths, cfg)

    print("  [3/7] Building escalation radar …")
    escalation_radar = _build_escalation_radar(paths, cfg)

    print("  [4/7] Building decisions needed …")
    decisions_needed = _build_decisions_needed(paths, cfg)

    print("  [5/7] Building data integrity signal …")
    data_integrity = _build_data_integrity(paths, cfg)

    print("  [6/7] Building operational pulse …")
    operational_pulse = _build_operational_pulse(paths, cfg)

    # Partial payload for Section 1 / 7 (they depend on the others)
    partial = {
        "release_health":    release_health,
        "escalation_radar":  escalation_radar,
        "decisions_needed":  decisions_needed,
        "data_integrity":    data_integrity,
        "operational_pulse": operational_pulse,
    }

    print("  [1/7] Building executive summary …")
    executive_summary = _build_executive_summary_deterministic(partial, cfg)

    print("  [7/7] Building next period focus …")
    next_period_focus = _build_next_period_focus(partial, cfg)

    # ── Load prior-run KPI snapshot (for delta display) ────────────────────────
    prev_snapshot: dict = {}
    try:
        prev_snapshot = _load_kpi_snapshot(paths.reporting_root)
    except Exception:
        pass

    payload: dict = {
        "_meta": {
            "tool":        "exec_report.py",
            "version":     "1.0.0",
            "generated_at": as_of,
            "program_name": cfg["engagement"]["program_name"],
            "engagement_label": cfg["engagement"]["engagement_label"],
            "ss_consumer_token":   cfg["sources"]["ss_consumer_token"],
            "jira_consumer_token": cfg["sources"]["jira_consumer_token"],
            "cs_consumer_token":   cfg["sources"]["cs_consumer_token"],
            "prev_snapshot":       prev_snapshot,
        },
        "executive_summary":  executive_summary,
        "release_health":     release_health,
        "escalation_radar":   escalation_radar,
        "decisions_needed":   decisions_needed,
        "data_integrity":     data_integrity,
        "operational_pulse":  operational_pulse,
        "next_period_focus":  next_period_focus,
    }

    # ── AI narrative augmentation (graceful no-op if key absent) ──────────────
    try:
        from ai_narrative import augment_payload  # noqa: PLC0415
        payload = augment_payload(payload, cfg)
    except Exception as _ai_err:
        print(f"  [ai_narrative] import/augment failed: {_ai_err}", flush=True)

    # ── Persist KPI snapshot for next-run delta comparison ────────────────────
    try:
        _save_kpi_snapshot(paths.reporting_root, payload)
    except Exception:
        pass

    return payload


# ══════════════════════════════════════════════════════════════════════════════
# Console summary printer
# ══════════════════════════════════════════════════════════════════════════════

def _print_summary(payload: dict) -> None:
    """Print a compact summary of the assembled payload to stdout."""
    es   = payload["executive_summary"]
    rh   = payload["release_health"]
    er   = payload["escalation_radar"]
    di   = payload["data_integrity"]
    op   = payload["operational_pulse"]
    dn   = payload["decisions_needed"]
    npf  = payload["next_period_focus"]

    print()
    print("=" * 65)
    print("  EXEC REPORT — PAYLOAD SUMMARY")
    print("=" * 65)
    print(f"  Program:        {payload['_meta']['program_name']}")
    print(f"  Generated:      {payload['_meta']['generated_at']}")
    print(f"  Overall verdict: {es['verdict'].upper()} ({es['verdict_color']})")
    print()

    # Release health
    print("  RELEASE HEALTH")
    for r in rh["releases"]:
        flag = "⚠" if r["health"] in ("red", "amber") else "✓"
        gap  = f"  gap:{r['gap_signal']}" if r["gap_signal"] not in ("aligned", "no_match", "no_jira_data") else ""
        print(
            f"    {flag} {r['release']:<20} "
            f"{r['completion_pct']:5.1f}%  {r['trend_arrow']} {r['trend_label']:<14}"
            f"  overdue:{r['overdue_count']:>3}{gap}"
        )

    print()
    print("  ESCALATION RADAR")
    print(f"    ESCALATE_TO_CCB: {er['escalate_count']}   CCB_AWARENESS: {er['awareness_count']}")
    for item in er["escalate_to_ccb"]:
        print(f"    ✗ {item['issue_key']}  sev={item['severity_score']}  {item['summary'][:55]}")

    print()
    print("  DATA INTEGRITY")
    print(f"    Significant gaps: {di['sig_gap_count']}   Verdict: {di['integrity_verdict']}")
    for g in di["releases_with_gaps"]:
        print(f"    ⚠ {g['release']:<20} IPP:{g['ipp_pct']:5.1f}%  JIRA:{g['jira_pct']:5.1f}%  Δ{g['delta_pct']:.1f}pp")

    print()
    print("  OPERATIONAL PULSE")
    print(f"    SLA breach rate: {op['sla']['breach_pct']:.1f}%  ({op['sla']['total_breaches']} / {op['sla']['total_issues']} items)")
    print(f"    Hygiene findings: {op['hygiene']['total_items']} total")
    print(f"    Volatile items: {op['volatility']['total']}")
    print(f"    Implicit risk HIGH: {op['implicit_risk']['high']}  MEDIUM: {op['implicit_risk']['medium']}")

    print()
    print("  DECISIONS NEEDED")
    print(f"    Open decisions: {dn['open_decisions_count']}   Stuck P1/P2: {dn['stuck_p1_p2_count']}")

    print()
    print("  NEXT PERIOD FOCUS")
    for i, b in enumerate(npf["bullets"], 1):
        # Strip markdown for console
        clean = b.replace("**", "").replace("*", "")
        print(f"    {i}. {clean[:90]}" + ("…" if len(clean) > 90 else ""))

    print()
    print("=" * 65)


# ══════════════════════════════════════════════════════════════════════════════
# Phase 2 — Full HTML renderer
# ══════════════════════════════════════════════════════════════════════════════

def _render_full_html(payload: dict, cfg: dict) -> str:  # noqa: C901
    """Render the complete seven-section executive HTML report.

    Fully self-contained — no external fonts, scripts, or stylesheets.
    Supports light and dark themes via CSS custom properties.
    Print-friendly via @media print.
    """
    es   = payload["executive_summary"]
    rh   = payload["release_health"]
    er   = payload["escalation_radar"]
    di   = payload["data_integrity"]
    dn   = payload["decisions_needed"]
    op   = payload["operational_pulse"]
    npf  = payload["next_period_focus"]
    meta = payload["_meta"]

    near_term_set = set(cfg["active_releases"].get("near_term", []))

    # ── Colour constants ───────────────────────────────────────────────────────
    _VC = {"green": "#15803D", "amber": "#B45309", "red": "#C8102E"}

    import re as _re

    def _md(text: str) -> str:
        """Render **bold** markdown to HTML."""
        return _re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)

    # ── Section 1: Executive Summary ──────────────────────────────────────────
    para_html = "\n".join(
        f'<p class="narrative-para">{_md(p)}</p>'
        for p in es["narrative_paragraphs"]
    )

    # ── Section 2: Release Health Radar ───────────────────────────────────────
    def _bar(pct: float, col: str) -> str:
        fill = max(0.0, min(100.0, pct))
        return (
            f'<div class="prog-track">'
            f'<div class="prog-fill" style="width:{fill:.1f}%;background:{col}"></div>'
            f'</div>'
            f'<span class="prog-label">{pct:.1f}%</span>'
        )

    def _release_row(r: dict) -> str:
        hc    = _VC.get(r["health"], "#64748B")
        nt    = " nt-row" if r["release"] in near_term_set else ""
        sig   = r["gap_signal"]
        if sig == "significant_gap":
            gap = (
                f'<span class="chip chip-red">'
                f'Sig. Gap &nbsp;{r["ipp_pct"]:.0f}% vs {r["jira_done_pct"]:.0f}%'
                f'</span>'
            )
        elif sig in ("ipp_ahead", "jira_ahead"):
            gap = f'<span class="chip chip-amber">{r["gap_signal_label"]}</span>'
        elif sig == "aligned":
            gap = '<span class="chip chip-green">Aligned</span>'
        elif sig == "no_jira_data":
            gap = '<span class="chip chip-muted">No JIRA data</span>'
        else:
            gap = f'<span class="chip chip-muted">{r["gap_signal_label"]}</span>'
        ov = (
            f'<span class="overdue-badge">{r["overdue_count"]}</span>'
            if r["overdue_count"] else '<span class="text-muted">&mdash;</span>'
        )
        nt_tag = '<span class="nr-tag">Near-term</span>' if r["release"] in near_term_set else ""
        delta_str = r.get("completion_delta_str", "")
        delta_cls = ""
        if delta_str.startswith("▲"):
            delta_cls = "delta-up"
        elif delta_str.startswith("▼"):
            delta_cls = "delta-down"
        delta_html = (
            f' <span class="kpi-delta {delta_cls}" style="display:inline;font-size:9px">'
            f'{delta_str}</span>'
            if delta_str else ""
        )
        return (
            f'<tr class="rh-row{nt}">'
            f'<td class="rh-release">{r["release"]}{nt_tag}</td>'
            f'<td class="rh-progress">{_bar(r["completion_pct"], hc)}{delta_html}</td>'
            f'<td class="rh-velocity">'
            f'<span class="vel-sym">{r["trend_arrow"]}</span>&nbsp;{r["trend_label"]}'
            f'</td>'
            f'<td class="rh-overdue">{ov}</td>'
            f'<td class="rh-gap">{gap}</td>'
            f'</tr>'
        )

    release_rows = "\n".join(_release_row(r) for r in rh["releases"])

    # ── Section 3: Escalation Radar ───────────────────────────────────────────
    _TYPE_CHIP = {
        "Risk": "RISK", "Issue": "ISSUE",
        "Action": "ACTION", "Decision": "DECISION",
    }

    def _escalate_card(item: dict) -> str:
        sev    = item.get("severity_score", 0)
        stripe = "#C8102E" if sev >= 7 else ("#B45309" if sev >= 5 else "#6B7280")
        ttype  = _TYPE_CHIP.get(item.get("issue_type_short", ""), item.get("issue_type_short", ""))
        owner_raw  = (item.get("owner") or "").strip()
        owner_html = (
            f'<a href="mailto:{owner_raw}" class="owner-link">{owner_raw}</a>'
            if owner_raw else '<span style="color:#B45309">Unassigned</span>'
        )
        due    = item.get("due_date") or "&mdash;"
        pri    = item.get("priority", "")
        key_html = _jira_link(item["issue_key"]) or item["issue_key"]
        return (
            f'<div class="raid-card" style="border-left-color:{stripe}">'
            f'<div class="raid-head">'
            f'<span class="raid-key">{key_html}</span>'
            f'<span class="chip chip-muted">{ttype}</span>'
            f'<span class="chip chip-muted">{pri}</span>'
            f'<span class="sev-badge" style="background:{stripe}">SEV&nbsp;{sev}</span>'
            f'</div>'
            f'<div class="raid-summary">{item["summary"]}</div>'
            f'<div class="raid-meta">'
            f'Owner: {owner_html}&nbsp;&nbsp;&middot;&nbsp;&nbsp;Due: {due}'
            f'</div>'
            f'</div>'
        )

    escalate_html = (
        "\n".join(_escalate_card(i) for i in er["escalate_to_ccb"])
        if er["escalate_to_ccb"]
        else '<p class="empty-state">No ESCALATE_TO_CCB items found in the current RAID validation run.</p>'
    )

    # ── Section 4: Decisions Needed ───────────────────────────────────────────
    def _urgency_chip(d: dict) -> str:
        urg = d.get("urgency", "NO_DATE")
        ov  = d.get("days_overdue", 0)
        if urg == "OVERDUE":
            return f'<span class="chip chip-red">OVERDUE&nbsp;{ov}d</span>'
        if urg == "UPCOMING":
            return '<span class="chip chip-amber">UPCOMING</span>'
        return '<span class="chip chip-muted">NO DATE</span>'

    def _dec_row(d: dict) -> str:
        key_html  = _jira_link(d["issue_key"]) or d["issue_key"]
        owner_raw = (d.get("owner") or "").strip()
        owner_html = (
            f'<a href="mailto:{owner_raw}" class="owner-link">{owner_raw}</a>'
            if owner_raw else "&mdash;"
        )
        return (
            f'<tr>'
            f'<td class="dec-key">{key_html}</td>'
            f'<td>{_urgency_chip(d)}</td>'
            f'<td><span class="chip chip-muted">{d.get("category","Decision")}</span></td>'
            f'<td class="dec-summary">{d["summary"][:80]}</td>'
            f'<td>{owner_html}</td>'
            f'<td>{d.get("due_date") or "&mdash;"}</td>'
            f'</tr>'
        )

    top_dec  = dn["open_decisions"][:15]
    dec_rows = "\n".join(_dec_row(d) for d in top_dec)
    dec_table = (
        '<div class="table-wrap"><table class="data-table"><thead><tr>'
        '<th>Key</th><th>Urgency</th><th>Category</th><th>Summary</th>'
        '<th>Owner</th><th>Due</th>'
        f'</tr></thead><tbody>{dec_rows}</tbody></table></div>'
        if top_dec
        else '<p class="empty-state">No open decisions in the register.</p>'
    )
    dec_overflow_note = (
        '<p style="margin-top:10px;font-size:11px;color:var(--text-m)">'
        f'Showing {len(top_dec)} of {len(dn["open_decisions"])} open decisions, sorted by urgency. '
        'See full decision register for complete list.</p>'
        if len(dn["open_decisions"]) > len(top_dec) else ""
    )
    stuck_bar = (
        f'<div class="alert-bar alert-amber">'
        f'<strong>{dn["stuck_p1_p2_count"]} P1/P2 item(s)</strong> have exceeded the '
        f'{cfg["thresholds"]["decisions_open_concern_days"]}-day dwell threshold without '
        f'status progression &mdash; these may require executive air cover to unblock.'
        f'</div>'
        if dn["stuck_p1_p2_count"] else ""
    )

    # ── Section 5: Data Integrity Signal ──────────────────────────────────────
    _IV_COL = {"critical": "#C8102E", "warning": "#B45309", "ok": "#15803D"}
    iv_col = _IV_COL.get(di["integrity_verdict"], "#6B7280")

    def _gap_row(g: dict) -> str:
        stripe   = "#C8102E" if g["signal"] == "significant_gap" else "#B45309"
        chip_cls = "chip-red" if g["signal"] == "significant_gap" else "chip-amber"
        return (
            f'<tr style="border-left:3px solid {stripe}">'
            f'<td class="gap-rel">{g["release"]}</td>'
            f'<td class="num">{g["ipp_pct"]:.1f}%</td>'
            f'<td class="num">{g["jira_pct"]:.1f}%</td>'
            f'<td class="num">+{g["delta_pct"]:.1f}pp</td>'
            f'<td><span class="chip {chip_cls}">{g["signal_label"]}</span></td>'
            f'</tr>'
        )

    gap_rows = "\n".join(_gap_row(g) for g in di["releases_with_gaps"])
    gap_table = (
        '<div class="table-wrap"><table class="data-table"><thead><tr>'
        '<th>Release</th>'
        '<th class="num">IPP Completion</th>'
        '<th class="num">JIRA Done</th>'
        '<th class="num">Delta</th>'
        '<th>Signal</th>'
        f'</tr></thead><tbody>{gap_rows}</tbody></table></div>'
        if di["releases_with_gaps"]
        else '<p class="empty-state">No significant IPP / JIRA alignment gaps detected.</p>'
    )

    # ── Section 6: Operational Pulse ──────────────────────────────────────────
    sla = op["sla"]
    hyg = op["hygiene"]
    ir  = op["implicit_risk"]
    vol = op["volatility"]

    sla_col = "#C8102E" if sla["breach_pct"] > 40 else ("#B45309" if sla["breach_pct"] > 20 else "#15803D")
    hyg_col = "#C8102E" if hyg["total_items"] > 200 else ("#B45309" if hyg["total_items"] > 50 else "#15803D")
    ir_col  = "#C8102E" if ir["high"] >= 3 else ("#B45309" if ir["high"] >= 1 else "#15803D")

    def _ct_row(item: dict) -> str:
        breach     = '<span class="chip chip-red">SLA</span>&nbsp;' if item["sla_breach"] else ""
        dtd        = str(item["days_to_due"]) if item["days_to_due"] is not None else "&mdash;"
        key_html   = _jira_link(item["issue_key"]) or item["issue_key"]
        owner_raw  = (item.get("assignee") or "").strip()
        owner_html = (
            f'<a href="mailto:{owner_raw}" class="owner-link">{owner_raw}</a>'
            if owner_raw else "&mdash;"
        )
        return (
            f'<tr>'
            f'<td class="dec-key">{key_html}</td>'
            f'<td><span class="chip chip-muted">{item["issue_type"]}</span></td>'
            f'<td class="dec-summary">{breach}{item["summary"]}</td>'
            f'<td>{owner_html}</td>'
            f'<td class="num">{dtd}</td>'
            f'</tr>'
        )

    ct_rows_html = "\n".join(_ct_row(i) for i in op["control_tower_top_p1"][:8])
    ct_table = (
        '<div class="table-wrap"><table class="data-table" style="margin-top:14px"><thead><tr>'
        '<th>Key</th><th>Type</th><th>Summary</th><th>Assignee</th><th class="num">Days to Due</th>'
        f'</tr></thead><tbody>{ct_rows_html}</tbody></table></div>'
        if op["control_tower_top_p1"] else ""
    )

    # ── Volatility watchlist table ─────────────────────────────────────────────
    def _vol_row(item: dict) -> str:
        key_html = _jira_link(item["issue_key"]) or item["issue_key"]
        t21      = item.get("transitions_21d", 0)
        sev      = item.get("severity", "")
        sev_cls  = "chip-red" if sev == "HIGH" else ("chip-amber" if sev == "MEDIUM" else "chip-muted")
        return (
            f'<tr>'
            f'<td class="dec-key">{key_html}</td>'
            f'<td><span class="chip chip-muted">{item["issue_type"]}</span></td>'
            f'<td class="dec-summary">{item.get("summary","")[:70]}</td>'
            f'<td><span class="chip {sev_cls}">{sev}</span></td>'
            f'<td class="num">{t21}</td>'
            f'</tr>'
        )

    vol_rows_html = "\n".join(_vol_row(i) for i in vol["top_items"][:8])
    vol_table = (
        '<p style="margin-top:16px;margin-bottom:4px;font-size:11px;font-weight:700;'
        'letter-spacing:.06em;text-transform:uppercase;color:var(--text-m)">'
        'Volatility Watchlist — frequent status changes (21-day window)</p>'
        '<div class="table-wrap"><table class="data-table"><thead><tr>'
        '<th>Key</th><th>Type</th><th>Summary</th><th>Severity</th><th class="num">Transitions</th>'
        f'</tr></thead><tbody>{vol_rows_html}</tbody></table></div>'
        if vol["top_items"] else ""
    )

    def _hyg_rows() -> str:
        rows = []
        for h in hyg["by_type"][:6]:
            sev = h["severity"]
            cls = "chip-red" if sev == "HIGH" else ("chip-amber" if sev == "MEDIUM" else "chip-muted")
            rows.append(
                f'<tr>'
                f'<td>{h["finding_type"]}</td>'
                f'<td><span class="chip {cls}">{sev}</span></td>'
                f'<td class="num">{h["count"]}</td>'
                f'</tr>'
            )
        return "\n".join(rows)

    hyg_table = (
        '<div class="table-wrap" style="margin-top:14px"><table class="data-table"><thead><tr>'
        '<th>Finding Type</th><th>Severity</th><th class="num">Count</th>'
        f'</tr></thead><tbody>{_hyg_rows()}</tbody></table></div>'
        if hyg["by_type"] else ""
    )

    # ── Section 7: Next Period Focus ──────────────────────────────────────────
    focus_items = "\n".join(
        f'<li class="focus-item">{_md(b)}</li>'
        for b in npf["bullets"]
    )

    # ── Derived metrics for header / KPI strip ────────────────────────────────
    active_count = len([r for r in rh["releases"] if r["completion_pct"] < 95])
    gen_ts       = meta["generated_at"][:19].replace("T", " ")

    # ── Pre-computed accent & colour classes ──────────────────────────────────
    verdict_accent = {
        "green": "accent-green", "amber": "accent-amber", "red": "accent-red",
    }.get(es["verdict_color"], "accent-blue")
    esc_accent = "accent-red" if er["escalate_count"] > 0 else "accent-green"
    dec_accent = "accent-amber" if dn["open_decisions_count"] > 0 else "accent-green"
    di_accent  = {
        "critical": "accent-red", "warning": "accent-amber", "ok": "accent-green",
    }.get(di["integrity_verdict"], "accent-blue")
    esc_cls = "kv-red" if er["escalate_count"] > 0 else "kv-green"
    sla_cls = "kv-red" if sla["breach_pct"] > 40 else ("kv-amber" if sla["breach_pct"] > 20 else "kv-green")
    dec_cls = "kv-amber" if dn["open_decisions_count"] > 10 else "kv-navy"

    # ── KPI strip deltas from prior run ──────────────────────────────────────
    prev_snap = meta.get("prev_snapshot", {})

    def _kpi_delta_html(current: int, prev_key: str, invert: bool = False) -> str:
        """Return a <div class="kpi-delta ...">▲ +N</div> or '' if no prior data."""
        if not prev_snap:
            return ""
        prev_val = prev_snap.get(prev_key)
        if prev_val is None:
            return ""
        try:
            delta = int(current) - int(prev_val)
        except (TypeError, ValueError):
            return ""
        if delta == 0:
            return '<div class="kpi-delta delta-flat">No change vs last run</div>'
        sign   = "+" if delta > 0 else ""
        # invert=True means higher is worse (escalations, breaches)
        good   = (delta < 0) if invert else (delta > 0)
        css    = "delta-up" if good else "delta-down"
        arrow  = "▲" if delta > 0 else "▼"
        return f'<div class="kpi-delta {css}">{arrow} {sign}{delta} vs last run</div>'

    esc_delta_html = _kpi_delta_html(er["escalate_count"], "escalate_count", invert=True)
    dec_delta_html = _kpi_delta_html(dn["open_decisions_count"], "open_decisions_count", invert=True)

    # Build shared CSS outside the f-string (CSS_BASE/CSS_COMPONENTS contain
    # literal { } which would require escaping inside an f-string).
    _shared_css = _CSS_BASE + _CSS_COMPONENTS + _CSS_EXEC_SHIM

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
{_FONTS_LINK}
<title>{meta['program_name']} &mdash; Executive Report</title>
<style>
{_shared_css}

/* ── Layout ── */
.page-wrap {{ max-width: 1100px; margin: 0 auto; padding: 0 24px 56px; }}

/* ── Header ── */
.rpt-header {{
  background: var(--navy);
  padding: 28px 0 22px;
}}
.rpt-header-inner {{
  max-width: 1100px;
  margin: 0 auto;
  padding: 0 24px;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 20px;
  flex-wrap: wrap;
}}
.hdr-program {{
  font-size: 22px;
  font-weight: 700;
  color: #FFFFFF;
  letter-spacing: -.01em;
  margin-bottom: 5px;
}}
.hdr-meta {{
  font-size: 10.5px;
  color: rgba(255,255,255,.48);
  letter-spacing: .06em;
  text-transform: uppercase;
}}
.hdr-right {{ display: flex; flex-direction: column; align-items: flex-end; gap: 8px; }}
.verdict-chip {{
  display: inline-block;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: .11em;
  text-transform: uppercase;
  padding: 5px 16px;
  border-radius: 0;
  color: #FFFFFF;
}}
.verdict-chip.red   {{ background: #C8102E; }}
.verdict-chip.amber {{ background: #B45309; }}
.verdict-chip.green {{ background: #15803D; }}

/* ── KPI strip ── */
.kpi-strip {{
  display: flex;
  background: var(--border);
  gap: 1px;
  margin-bottom: 22px;
}}
.kpi-tile {{
  flex: 1;
  background: var(--surface);
  padding: 14px 18px 12px;
  min-width: 0;
}}
.kpi-label {{
  font-size: 9px;
  font-weight: 800;
  letter-spacing: .11em;
  text-transform: uppercase;
  color: var(--text-m);
  margin-bottom: 4px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.kpi-value {{
  font-size: 26px;
  font-weight: 700;
  line-height: 1.05;
  font-variant-numeric: tabular-nums;
  color: var(--text);
}}
.kpi-sub {{ font-size: 10px; color: var(--text-m); margin-top: 3px; }}
.kpi-delta {{ font-size: 10px; font-weight: 600; margin-top: 2px; font-variant-numeric: tabular-nums; letter-spacing: .01em; }}
.delta-up   {{ color: #15803D; }}
.delta-down {{ color: #C8102E; }}
.delta-flat {{ color: var(--text-m); }}
.kv-red   {{ color: #C8102E; }}
.kv-amber {{ color: #B45309; }}
.kv-green {{ color: #15803D; }}
.kv-navy  {{ color: var(--navy); }}
@media (prefers-color-scheme: dark) {{ .kv-navy {{ color: var(--text); }} }}
:root[data-theme="dark"]  .kv-navy {{ color: var(--text); }}
:root[data-theme="light"] .kv-navy {{ color: var(--navy); }}

/* ── Section card ── */
.section {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 0;
  margin-bottom: 16px;
  overflow: hidden;
}}
.section-hdr {{
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 11px 20px;
  border-bottom: 1px solid var(--border);
  background: var(--muted-bg);
}}
.sec-num {{
  font-size: 9px;
  font-weight: 800;
  letter-spacing: .13em;
  color: var(--text-m);
  min-width: 22px;
}}
.sec-title {{
  font-size: 11px;
  font-weight: 800;
  letter-spacing: .08em;
  text-transform: uppercase;
  color: var(--text);
}}
.sec-badge {{
  margin-left: auto;
  font-size: 11px;
  color: var(--text-m);
  white-space: nowrap;
}}
.section-body {{ padding: 20px 24px; }}
.section-accent {{ border-left: 4px solid var(--blue); }}
.accent-red   {{ border-left-color: #C8102E; }}
.accent-amber {{ border-left-color: #B45309; }}
.accent-green {{ border-left-color: #15803D; }}

/* ── Narrative ── */
.narrative-para {{
  font-size: 14px;
  color: var(--text-2);
  line-height: 1.78;
  margin-bottom: 12px;
}}
.narrative-para:last-child {{ margin-bottom: 0; }}
.narrative-para strong {{ color: var(--text); }}

/* ── Progress bar ── */
.prog-track {{
  display: inline-block;
  width: 130px;
  height: 8px;
  background: var(--border);
  vertical-align: middle;
  overflow: hidden;
  position: relative;
}}
.prog-fill {{ position: absolute; top: 0; left: 0; height: 100%; }}
.prog-label {{
  display: inline-block;
  font-size: 12px;
  font-weight: 600;
  vertical-align: middle;
  margin-left: 8px;
  min-width: 44px;
  font-variant-numeric: tabular-nums;
  color: var(--text);
}}

/* ── Release health ── */
.rh-release {{ font-weight: 600; color: var(--text); white-space: nowrap; }}
.nr-tag {{
  display: inline-block;
  font-size: 8px;
  font-weight: 800;
  letter-spacing: .08em;
  text-transform: uppercase;
  padding: 1px 5px;
  background: var(--blue-bg);
  border: 1px solid var(--blue-bdr);
  color: var(--blue);
  margin-left: 6px;
  vertical-align: middle;
}}
.rh-progress {{ min-width: 200px; white-space: nowrap; }}
.rh-velocity {{ white-space: nowrap; font-size: 13px; }}
.vel-sym {{ font-weight: 700; font-size: 15px; display: inline-block; width: 24px; color: var(--text-m); }}
.rh-overdue {{ text-align: right; white-space: nowrap; }}
.rh-gap {{ min-width: 160px; }}
.nt-row {{ background: var(--blue-bg); }}

/* ── Data table ── */
.table-wrap {{ overflow-x: auto; }}
.data-table {{
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}}
.data-table th {{
  background: var(--muted-bg);
  text-align: left;
  padding: 8px 12px;
  font-size: 9px;
  font-weight: 800;
  letter-spacing: .09em;
  text-transform: uppercase;
  color: var(--text-m);
  white-space: nowrap;
}}
.data-table td {{
  padding: 9px 12px;
  border-bottom: 1px solid var(--border);
  color: var(--text-2);
  vertical-align: top;
}}
.data-table tr:last-child td {{ border-bottom: none; }}
.data-table tbody tr:hover td {{ background: var(--muted-bg); }}
.num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}

/* ── Actionable links ── */
.jira-link {{
  color: var(--blue);
  text-decoration: none;
  font-weight: 700;
  font-family: var(--mono);
  font-size: 12px;
}}
.jira-link:hover {{ text-decoration: underline; }}
.owner-link {{
  color: inherit;
  text-decoration: underline;
  text-decoration-style: dotted;
  text-underline-offset: 2px;
}}
.owner-link:hover {{ text-decoration-style: solid; }}

/* ── Chips ── */
.chip {{
  display: inline-block;
  font-size: 9px;
  font-weight: 800;
  letter-spacing: .07em;
  text-transform: uppercase;
  padding: 2px 7px;
  border-radius: 0;
  white-space: nowrap;
  vertical-align: middle;
}}
.chip-red   {{ background: var(--red-bg);   border: 1px solid var(--red-bdr);   color: #C8102E; }}
.chip-amber {{ background: var(--amber-bg); border: 1px solid var(--amber-bdr); color: #B45309; }}
.chip-green {{ background: var(--green-bg); border: 1px solid var(--green-bdr); color: #15803D; }}
.chip-muted {{ background: var(--muted-bg); border: 1px solid var(--muted-bdr); color: var(--text-m); }}

/* ── Overdue badge ── */
.overdue-badge {{
  display: inline-block;
  background: var(--red-bg);
  border: 1px solid var(--red-bdr);
  color: #C8102E;
  font-size: 11px;
  font-weight: 700;
  padding: 1px 7px;
  border-radius: 0;
  font-variant-numeric: tabular-nums;
}}

/* ── RAID cards ── */
.raid-card {{
  border-left: 4px solid var(--border);
  background: var(--muted-bg);
  padding: 12px 16px 10px;
  margin-bottom: 10px;
}}
.raid-card:last-child {{ margin-bottom: 0; }}
.raid-head {{
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 7px;
}}
.raid-key {{
  font-size: 13px;
  font-weight: 700;
  font-family: var(--mono);
  color: var(--text);
}}
.sev-badge {{
  margin-left: auto;
  color: #fff;
  font-size: 9px;
  font-weight: 800;
  letter-spacing: .07em;
  padding: 3px 8px;
  border-radius: 0;
  white-space: nowrap;
}}
.raid-summary {{ font-size: 13.5px; color: var(--text-2); line-height: 1.5; margin-bottom: 5px; }}
.raid-meta {{ font-size: 11px; color: var(--text-m); }}

/* ── Alert bar ── */
.alert-bar {{
  padding: 10px 14px;
  font-size: 13px;
  margin-bottom: 14px;
  border-left: 4px solid;
  line-height: 1.55;
}}
.alert-amber {{ background: var(--amber-bg); border-color: #B45309; color: var(--text-2); }}
.alert-red   {{ background: var(--red-bg);   border-color: #C8102E; color: var(--text-2); }}

/* ── Pulse tiles ── */
.pulse-tiles {{ display: flex; gap: 14px; margin-bottom: 20px; flex-wrap: wrap; }}
.pulse-tile {{
  flex: 1;
  min-width: 130px;
  border: 1px solid var(--border);
  padding: 14px 16px 12px;
  background: var(--surface);
}}
.pulse-tile-label {{
  font-size: 9px;
  font-weight: 800;
  letter-spacing: .10em;
  text-transform: uppercase;
  color: var(--text-m);
  margin-bottom: 4px;
}}
.pulse-tile-value {{
  font-size: 28px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  line-height: 1.05;
}}
.pulse-tile-sub {{ font-size: 10px; color: var(--text-m); margin-top: 3px; }}

/* ── Focus list ── */
.focus-list {{ list-style: none; padding: 0; }}
.focus-item {{
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 0;
  border-bottom: 1px solid var(--border);
  font-size: 13.5px;
  color: var(--text-2);
  line-height: 1.65;
}}
.focus-item:last-child {{ border-bottom: none; }}
.focus-item::before {{
  content: '\2192';
  font-weight: 700;
  color: var(--blue);
  flex-shrink: 0;
  margin-top: 2px;
}}
.focus-item strong {{ color: var(--text); }}

/* ── Misc ── */
.interp-text {{ font-size: 13px; color: var(--text-2); line-height: 1.72; margin-bottom: 16px; }}
.empty-state {{ font-size: 13px; color: var(--text-m); font-style: italic; }}
.text-muted {{ color: var(--text-m); }}
.dec-key {{ font-family: var(--mono); font-size: 12px; color: var(--text); white-space: nowrap; }}
.dec-summary {{ max-width: 340px; }}
.gap-rel {{ font-weight: 600; color: var(--text); }}

/* ── Footer ── */
.rpt-footer {{
  margin-top: 14px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
  display: flex;
  gap: 20px;
  flex-wrap: wrap;
  font-size: 10px;
  color: var(--text-m);
  letter-spacing: .03em;
}}

/* ── Print ── */
@media print {{
  body {{ background: #fff; }}
  .rpt-header {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  .section, .kpi-strip, .raid-card, .pulse-tile {{ break-inside: avoid; }}
}}

/* ── Responsive ── */
@media (max-width: 680px) {{
  .kpi-strip {{ flex-direction: column; gap: 0; }}
  .pulse-tiles {{ flex-direction: column; }}
  .rpt-header-inner {{ flex-direction: column; }}
  .hdr-right {{ align-items: flex-start; }}
  .prog-track {{ width: 90px; }}
}}
</style>
</head>
<body>

<!-- ── HEADER ── -->
<header class="rpt-header">
  <div class="rpt-header-inner">
    <div>
      <div class="hdr-program">{meta['program_name']}</div>
      <div class="hdr-meta">
        {meta['engagement_label']}&nbsp;&nbsp;&middot;&nbsp;&nbsp;Executive Intelligence Report&nbsp;&nbsp;&middot;&nbsp;&nbsp;{gen_ts} UTC
      </div>
    </div>
    <div class="hdr-right">
      <span class="verdict-chip {es['verdict_color']}">{es['verdict'].upper()}</span>
    </div>
  </div>
</header>

<div class="page-wrap">

<!-- ── KPI STRIP ── -->
<div class="kpi-strip">
  <div class="kpi-tile">
    <div class="kpi-label">Program Status</div>
    <div class="kpi-value kv-{es['verdict_color']}">{es['verdict'].title()}</div>
    <div class="kpi-sub">Overall assessment</div>
  </div>
  <div class="kpi-tile">
    <div class="kpi-label">Active Releases</div>
    <div class="kpi-value kv-navy">{active_count}</div>
    <div class="kpi-sub">of {len(rh['releases'])} tracked</div>
  </div>
  <div class="kpi-tile">
    <div class="kpi-label">CCB Escalations</div>
    <div class="kpi-value {esc_cls}">{er['escalate_count']}</div>
    <div class="kpi-sub">Items escalated to board</div>
    {esc_delta_html}
  </div>
  <div class="kpi-tile">
    <div class="kpi-label">SLA Breach Rate</div>
    <div class="kpi-value {sla_cls}">{sla['breach_pct']:.1f}%</div>
    <div class="kpi-sub">{sla['total_breaches']} of {sla['total_issues']} items</div>
  </div>
  <div class="kpi-tile">
    <div class="kpi-label">Open Decisions</div>
    <div class="kpi-value {dec_cls}">{dn['open_decisions_count']}</div>
    <div class="kpi-sub">Awaiting response</div>
    {dec_delta_html}
  </div>
</div>

{'<div class="alert-bar alert-red" style="margin-bottom:16px"><strong>⚠ Data Integrity Alert — Do Not Cite Externally:</strong> ' + str(di["sig_gap_count"]) + ' release(s) show a significant gap between IPP completion figures and JIRA fix-version data. IPP reports higher completion than JIRA reflects. Validate with release leads before sharing these figures in external communications. See Section 06 for details.</div>' if di.get("sig_gap_count", 0) >= 1 else ''}

<!-- ══ 01 EXECUTIVE SUMMARY ══ -->
<div class="section section-accent {verdict_accent}">
  <div class="section-hdr">
    <span class="sec-num">01</span>
    <span class="sec-title">Executive Summary</span>
    <span class="sec-badge">{es.get('narrative_source','deterministic').title()} narrative</span>
  </div>
  <div class="section-body">
    {para_html}
  </div>
</div>


<!-- ══ 02 NEXT PERIOD FOCUS ══ -->
<div class="section section-accent">
  <div class="section-hdr">
    <span class="sec-num">02</span>
    <span class="sec-title">Next Period Focus</span>
    <span class="sec-badge">{npf['bullet_count']} action item(s) for this week</span>
  </div>
  <div class="section-body">
    <ul class="focus-list">
      {focus_items}
    </ul>
  </div>
</div>


<!-- ══ 03 RELEASE HEALTH RADAR ══ -->
<div class="section section-accent">
  <div class="section-hdr">
    <span class="sec-num">03</span>
    <span class="sec-title">Release Health Radar</span>
    <span class="sec-badge">{len(rh['releases'])} releases &nbsp;&middot;&nbsp; Near-term highlighted &nbsp;&middot;&nbsp; Completion = IPP milestones</span>
  </div>
  <div class="section-body">
    <div class="table-wrap">
      <table class="data-table">
        <thead>
          <tr>
            <th>Release</th>
            <th>Completion</th>
            <th>Velocity</th>
            <th class="num">Overdue</th>
            <th>IPP / JIRA Integrity</th>
          </tr>
        </thead>
        <tbody>
          {release_rows}
        </tbody>
      </table>
    </div>
    <p style="margin-top:8px;font-size:10px;color:var(--text-m)">Completion % = IPP milestone terminal count / total milestones (Smartsheet source). The IPP / JIRA Integrity column shows a cross-source comparison using the qualify_progress engine — methodology differences between these two counts are expected and documented in Section 05.</p>
  </div>
</div>


<!-- ══ 04 ESCALATION RADAR ══ -->
<div class="section section-accent {esc_accent}">
  <div class="section-hdr">
    <span class="sec-num">04</span>
    <span class="sec-title">Escalation Radar</span>
    <span class="sec-badge">{er['escalate_count']} ESCALATE_TO_CCB &nbsp;&middot;&nbsp; {er['awareness_count']} CCB_AWARENESS</span>
  </div>
  <div class="section-body">
    {escalate_html}
    <div style="margin-top:14px;padding-top:10px;border-top:1px solid var(--border);font-size:11px;color:var(--text-m)">
      CCB_AWARENESS items (lower-urgency monitoring):
      <strong style="color:var(--text)">{er['awareness_count']}</strong>
    </div>
  </div>
</div>


<!-- ══ 05 DECISIONS NEEDED ══ -->
<div class="section section-accent {dec_accent}">
  <div class="section-hdr">
    <span class="sec-num">05</span>
    <span class="sec-title">Decisions Needed</span>
    <span class="sec-badge">{dn['open_decisions_count']} open, sorted oldest-overdue first &nbsp;&middot;&nbsp; {dn['stuck_p1_p2_count']} stuck P1/P2</span>
  </div>
  <div class="section-body">
    {stuck_bar}
    {dec_table}
    {dec_overflow_note}
  </div>
</div>


<!-- ══ 06 DATA INTEGRITY SIGNAL ══ -->
<div class="section section-accent {di_accent}">
  <div class="section-hdr">
    <span class="sec-num">06</span>
    <span class="sec-title">IPP / JIRA Data Integrity</span>
    <span class="sec-badge" style="color:{iv_col};font-weight:700">{di['sig_gap_count']} significant gap(s) across active releases</span>
  </div>
  <div class="section-body">
    <p class="interp-text">{di['interpretation']}</p>
    {gap_table}
  </div>
</div>


<!-- ══ 07 OPERATIONAL PULSE ══ -->
<div class="section section-accent">
  <div class="section-hdr">
    <span class="sec-num">07</span>
    <span class="sec-title">Operational Pulse</span>
    <span class="sec-badge">Hygiene &nbsp;&middot;&nbsp; SLA &nbsp;&middot;&nbsp; Implicit Risk</span>
  </div>
  <div class="section-body">
    <div class="pulse-tiles">
      <div class="pulse-tile">
        <div class="pulse-tile-label">SLA Breach Rate</div>
        <div class="pulse-tile-value" style="color:{sla_col}">{sla['breach_pct']:.1f}%</div>
        <div class="pulse-tile-sub">{sla['total_breaches']} / {sla['total_issues']} issues</div>
      </div>
      <div class="pulse-tile">
        <div class="pulse-tile-label">Hygiene Findings</div>
        <div class="pulse-tile-value" style="color:{hyg_col}">{hyg['total_items']}</div>
        <div class="pulse-tile-sub">Open hygiene items</div>
      </div>
      <div class="pulse-tile">
        <div class="pulse-tile-label">Implicit Risk HIGH</div>
        <div class="pulse-tile-value" style="color:{ir_col}">{ir['high']}</div>
        <div class="pulse-tile-sub">+ {ir['medium']} MEDIUM signals</div>
      </div>
      <div class="pulse-tile">
        <div class="pulse-tile-label">Volatile Items</div>
        <div class="pulse-tile-value" style="color:var(--text)">{vol['total']}</div>
        <div class="pulse-tile-sub">Frequent status changes (21d)</div>
      </div>
    </div>
    {hyg_table}
    {ct_table}
    {vol_table}
  </div>
</div>


<div class="rpt-footer">
  <span>Generated {gen_ts} UTC</span>
  <span>SS token: {meta['ss_consumer_token']}</span>
  <span>JIRA token: {meta['jira_consumer_token']}</span>
  <span>PI Enablement Lite &mdash; Executive Intelligence Report v2</span>
</div>

</div><!-- /page-wrap -->
</body>
</html>"""


# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

def main() -> int:
    parser = argparse.ArgumentParser(
        description="PI Enablement Lite — Executive Intelligence Report"
    )
    parser.add_argument(
        "--root",
        default=_REPORTING_ROOT_GUESS,
        help="Path to Reporting/ root directory (default: auto-detected)",
    )
    parser.add_argument(
        "--narrative",
        action="store_true",
        help="Call the Claude API for AI-composed narrative (Phase 3). "
             "Falls back to deterministic prose if API is unavailable.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Assemble the payload and print the summary but do not write files.",
    )
    args = parser.parse_args()

    reporting_root = os.path.abspath(args.root)
    exec_root      = os.path.join(reporting_root, "exec_report")
    outputs_dir    = os.path.join(exec_root, "outputs")
    reports_dir    = os.path.join(outputs_dir, "reports")
    payloads_dir   = os.path.join(outputs_dir, "payloads")

    print("\nexec_report.py — PI Enablement Lite Executive Report")
    print(f"  Reporting root: {reporting_root}")

    # Load config
    cfg = _load_config(exec_root)
    paths = SourcePaths(reporting_root, cfg)
    as_of = _now_iso()
    stamp = utc_stamp()

    # Assemble payload
    print("\nAssembling payload …")
    payload = _assemble_payload(paths, cfg, as_of)

    # Print summary
    _print_summary(payload)

    if args.dry_run:
        print("  [dry-run] No files written.")
        return 0

    # Ensure output directories exist
    os.makedirs(reports_dir, exist_ok=True)
    os.makedirs(payloads_dir, exist_ok=True)

    tok = safe_token(cfg["sources"]["ss_consumer_token"])

    # Write JSON payload
    payload_path = os.path.join(payloads_dir, f"exec_report_payload_{tok}_{stamp}.json")
    write_json(payload_path, payload)
    print(f"\n  Payload written → {payload_path}")

    # Write HTML report (full seven-section renderer — Phase 2)
    html_content = _render_full_html(payload, cfg)
    html_path = os.path.join(reports_dir, f"exec_report_{tok}_{stamp}.html")
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(html_content)
    print(f"  Report written  → {html_path}")

    # Keep a stable "latest" copy
    latest_html = os.path.join(reports_dir, f"exec_report_{tok}_latest.html")
    shutil.copy2(html_path, latest_html)
    print(f"  Latest copy     → {latest_html}")

    print("\n  Done.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
