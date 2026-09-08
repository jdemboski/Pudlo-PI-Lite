"""
release_hub.py — BIOS Program Release Status Hub (v2)

SW-branded, sidebar-navigation release hub replacing the PPT weekly status report.
Generates a single self-contained HTML page with:
  - Fixed sidebar listing all releases with health indicators
  - Per-release panels: "What This Means" / KPI strip / Accomplished–Planned–At Risk /
    Delivery alignment dual-bar / Feature pipeline / Velocity indicator / RAID strip

Usage:
  python release_hub.py [--root REPORTING_ROOT] [--narrative] [--dry-run]

Output: exec_report/outputs/release_pages/release_hub_{token}_latest.html
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

# Shared platform library for AI model registry
_SHARED_SCRIPTS = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "shared", "scripts")
)
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)
try:
    from shared_lib import get_model as _get_model
except ImportError:
    def _get_model(task, fallback="claude-haiku-4-5-20251001"):
        return fallback  # type: ignore[misc]

try:
    from ai_client import AIUnavailableError
    from ai_client import call as _ai_call
except ImportError:
    _ai_call = None  # type: ignore[assignment]
    class AIUnavailableError(Exception):
        pass  # type: ignore[no-redef]

import shared_design as _shared_design  # noqa: E402

_CSS_BASE = _shared_design.CSS_BASE
_CSS_COMPONENTS = _shared_design.CSS_COMPONENTS
_FONTS_LINK = _shared_design.GOOGLE_FONTS_LINK

# Token-alias shim: maps release_hub legacy CSS vars to --pi-* tokens.
_CSS_PI_SHIM = """
:root {
  --page-bg:       var(--pi-bg);
  --surface:       var(--pi-surface);
  --surface-2:     var(--pi-surface-2);
  --border:        var(--pi-border);
  --border-strong: var(--pi-border-strong);
  --text-1:        var(--pi-text);
  --text-2:        var(--pi-text-muted);
  --text-3:        var(--pi-text-subtle);
  --sw-navy:       var(--pi-accent);
  --sw-navy-wash:  var(--pi-accent-dim);
  --sw-orange:     var(--pi-warning);
  --sw-orange-wash:var(--pi-warning-dim);
  --nav-bg:        var(--pi-chrome-bg);
  --s-good:        var(--pi-success);
  --s-warn:        var(--pi-warning);
  --s-serious:     oklch(0.62 0.18 50);
  --s-crit:        var(--pi-danger);
  --s-muted:       var(--pi-text-subtle);
  --pipe-bg:       var(--pi-accent-dim);
  --pipe-early:    oklch(0.62 0.10 222);
  --pipe-mid:      oklch(0.54 0.14 222);
  --pipe-late:     oklch(0.46 0.18 222);
  --pipe-done:     var(--pi-accent);
}
"""

# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

_VEL = {"accelerating":"↑↑","progressing":"↑","flat":"→","stalling":"↓","decelerating":"↓↓"}

def _f(v, d=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d

def _i(v, d=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return d

def _slug(s):
    return re.sub(r"[^a-z0-9]+", "_", s.lower().strip()).strip("_")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

def _csv(path):
    if not Path(path).exists():
        return []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))

def _json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)

def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def _find_root(explicit):
    if explicit:
        return Path(explicit).resolve()
    return Path(__file__).resolve().parent.parent.parent


def _load_why_status(root: Path) -> dict:
    """Load why_status from intelligence_latest.json. Returns {} if unavailable."""
    path = root / "exec_report" / "outputs" / "payloads" / "intelligence_latest.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("why_status") or {}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

class _P:
    def __init__(self, root, cfg):
        self.root   = Path(root)
        self.ss_tok = cfg["sources"]["ss_consumer_token"]
        self.cs_tok = cfg["sources"].get("cs_consumer_token", self.ss_tok)

    def ss(self, n): return self.root/"Smartsheet"/"outputs"/"consumer"/f"{n}_{self.ss_tok}.csv"
    def cs(self, n): return self.root/"cross_source"/"outputs"/"consumer"/f"{n}_{self.cs_tok}.csv"
    def pages(self): return self.root/"exec_report"/"outputs"/"release_pages"


# ---------------------------------------------------------------------------
# Data loaders
# ---------------------------------------------------------------------------

def _get_readiness(rows, release):
    for r in rows:
        if (r.get("release") or "").strip() == release:
            return dict(
                total=_i(r.get("milestone_total")),
                complete=_i(r.get("milestone_complete")),
                at_risk=_i(r.get("milestone_at_risk")),
                overdue=_i(r.get("overdue_flag_count")),
                pct=_f(r.get("milestone_completion_pct")),
                subtask_total=_i(r.get("subtask_total")),
                subtask_complete=_i(r.get("subtask_complete")),
            )
    return dict(total=0,complete=0,at_risk=0,overdue=0,pct=0.0,subtask_total=0,subtask_complete=0)

def _get_momentum(rows, release):
    for r in rows:
        if (r.get("release") or "").strip() == release:
            t = (r.get("trend") or "flat").strip().lower()
            return dict(
                pct=_f(r.get("completion_pct")),
                prior=_f(r.get("prior_completion_pct")),
                delta=_f(r.get("delta_pct")),
                trend=t,
                arrow=_VEL.get(t,"→"),
            )
    return dict(pct=0.0,prior=0.0,delta=0.0,trend="flat",arrow="→")

def _get_qual(rows, release):
    for r in rows:
        if (r.get("ipp_release") or "").strip() == release:
            return dict(
                signal=(r.get("signal") or "").strip(),
                delta=_f(r.get("delta_pct")),
                jira_pct=_f(r.get("jira_done_pct")),
                jira_total=_i(r.get("jira_total_issues")),
                jira_done=_i(r.get("jira_done_issues")),
                fix_ver=(r.get("jira_fix_version") or "").strip(),
                notes=(r.get("notes") or "").strip(),
            )
    return dict(signal="no_match",delta=0.0,jira_pct=0.0,jira_total=0,jira_done=0,fix_ver="",notes="")

def _get_pressure(rows, release):
    for r in rows:
        if (r.get("ipp_release") or "").strip() == release:
            return dict(
                feat_total=_i(r.get("features_total")),
                feat_done=_i(r.get("features_done")),
                feat_pct=_f(r.get("features_done_pct")),
                feat_late=_i(r.get("features_late_stage")),
                feat_mid=_i(r.get("features_mid_stage")),
                feat_early=_i(r.get("features_early_stage")),
                feat_active=_i(r.get("features_active")),
                feat_backlog=_i(r.get("features_backlog")),
                feat_multi=_i(r.get("features_multi_release")),
                bugs_open=_i(r.get("bugs_open")),
                bugs_crit=_i(r.get("bugs_critical_open")),
                bugs_total=_i(r.get("bugs_total")),
                cr_open=_i(r.get("cr_open")),
                cr_total=_i(r.get("cr_total")),
                raid_open=_i(r.get("raid_open")),
                raid_esc=_i(r.get("raid_escalated")),
                raid_risk=_i(r.get("raid_risk_open")),
                raid_issue=_i(r.get("raid_issue_open")),
                raid_action=_i(r.get("raid_action_open")),
                multi=_i(r.get("multi_release_shared_count")),
            )
    return {k:0 for k in ("feat_total","feat_done","feat_pct","feat_late","feat_mid","feat_early",
                           "feat_active","feat_backlog","feat_multi","bugs_open","bugs_crit","bugs_total",
                           "cr_open","cr_total","raid_open","raid_esc","raid_risk","raid_issue",
                           "raid_action","multi")}

def _get_milestones(rows, release):
    out = []
    for r in rows:
        if (r.get("ipp_release") or "").strip() != release:
            continue
        # overdue_flag holds free text from ss_ipp_row_current.flags (e.g.
        # "<1 week late"), NOT a boolean string — matching against
        # "TRUE"/"YES"/etc. never fires on real data. A non-empty flag alone
        # isn't "overdue" either: Smartsheet never clears this note when a
        # row is marked Complete/Not Applicable, so a finished milestone can
        # carry a stale "<3 weeks late" flag from before it closed out —
        # exclude terminal rows (is_terminal, already computed by
        # gap_review.py) so only still-open, genuinely-late rows count.
        terminal = (r.get("is_terminal") or "").lower() in ("yes","true","1")
        flagged  = bool((r.get("overdue_flag") or "").strip())
        out.append(dict(
            activity=(r.get("activity") or "").strip(),
            milestone=(r.get("project_milestone") or "").strip(),
            team=(r.get("team_responsible") or "").strip(),
            workstream=(r.get("workstream") or "").strip(),
            status=(r.get("status") or "").strip(),
            terminal=terminal,
            overdue=flagged and not terminal,
            end_date=(r.get("end_date") or "").strip(),
            owner=(r.get("activity_owner") or "").strip(),
        ))
    return out


# ---------------------------------------------------------------------------
# Health verdict
# ---------------------------------------------------------------------------

def _health(signal, ipp_pct, trend, overdue, raid_esc, bugs_crit):
    if raid_esc >= 1 or bugs_crit >= 5:
        return ("Critical", "red")
    if signal in ("significant_gap", "critical"):
        return ("At Risk", "red")
    if signal == "moderate_gap" or trend in ("stalling","decelerating") or overdue > 30:
        return ("Caution", "amber")
    if ipp_pct >= 80 and signal in ("aligned","on_track","minor_gap"):
        return ("On Track", "green")
    if ipp_pct >= 60:
        return ("Progressing", "green")
    return ("Watch", "amber")


def _health_drivers(signal, ipp_delta, trend, overdue_count, raid_esc, bugs_crit):
    """Return 1-2 short strings explaining what drove the health verdict."""
    drivers: list[str] = []
    if raid_esc >= 1:
        drivers.append(f"{raid_esc} RAID Escalation{'s' if raid_esc > 1 else ''}")
    if bugs_crit >= 5 and len(drivers) < 2:
        drivers.append(f"{bugs_crit} Critical Bug{'s' if bugs_crit > 1 else ''}")
    if signal in ("significant_gap", "critical") and len(drivers) < 2:
        drivers.append("Significant Alignment Gap")
    if signal == "moderate_gap" and len(drivers) < 2:
        drivers.append("Moderate Alignment Gap")
    if trend in ("stalling", "decelerating") and len(drivers) < 2:
        drivers.append(f"Velocity {trend.title()}")
    if overdue_count > 0 and len(drivers) < 2:
        drivers.append(f"{overdue_count} Overdue Milestone{'s' if overdue_count > 1 else ''}")
    if not drivers and ipp_delta and ipp_delta > 2:
        drivers.append(f"IPP +{int(ipp_delta)}%pts")
    return drivers[:2]


def _release_year(fix_ver: str) -> int:
    """Extract 4-digit year from fix version string, e.g. '2026.Oct' -> 2026."""
    m = re.search(r'\b(20\d{2})\b', fix_ver or "")
    return int(m.group(1)) if m else datetime.now().year


def _release_state(ipp_pct: float, accomplished: list, release_year: int, current_year: int) -> str:
    """Classify a release as historical, not_started, or active."""
    if release_year < current_year:
        return "historical"
    if ipp_pct == 0 and not accomplished:
        return "not_started"
    return "active"


def _next_milestones(milestones_detail: list, n: int = 2) -> list:
    """Return next n upcoming (not overdue, not complete) milestones sorted by end_date.

    Milestones with dates are preferred and sorted ascending.  When none have
    dates (the consumer CSV may omit them), fall back to the first n non-terminal
    activities so the card strip always shows something useful.
    """
    _skip_status = {"complete", "completed", "not applicable"}
    candidates = [
        m for m in milestones_detail
        if not m.get("overdue")
        and m.get("status", "").lower() not in _skip_status
        and m.get("activity", "").strip()
    ]
    with_dates    = [m for m in candidates if m.get("end_date", "").strip()]
    without_dates = [m for m in candidates if not m.get("end_date", "").strip()]

    if with_dates:
        with_dates.sort(key=lambda x: x["end_date"])
        return [{"activity": m["activity"], "end_date": m["end_date"][:10]} for m in with_dates[:n]]

    # Fallback: first n activities without dates
    return [{"activity": m["activity"], "end_date": ""} for m in without_dates[:n]]


def _overdue_count(milestones_detail: list) -> int:
    """Count milestones marked overdue."""
    return sum(1 for m in milestones_detail if m.get("overdue"))


# ---------------------------------------------------------------------------
# Activity categorisation + editorial language synthesis
# ---------------------------------------------------------------------------

# Keywords → category (order matters; first match wins)
_ACT_CATEGORIES = [
    ("sit",         ["sit cycle", "sit 1", "sit 2", "sit 3", "sit exit",
                     "system integration test", "uat data conversion",
                     "stress test", "uat prep", "uat execution"]),
    ("uat",         ["uat", "user acceptance", "defect resolution", "defect triage",
                     "test execution", "test factory", "testing"]),
    ("training",    ["end user training", "super user training", "eut", "sut",
                     "training material", "training prep", "walkme", "walk-me",
                     "training delivery", "power hour"]),
    ("data",        ["data conversion", "data migration", "dcaas", "data discovery",
                     "data readiness", "data defect", "data object"]),
    ("change",      ["change enablement", "process alignment", "process walk",
                     "pre-discovery", "discovery", "business readiness",
                     "site readiness", "impact assessment", "stakeholder"]),
    ("cutover",     ["cutover", "go-live", "prod prep", "production prep",
                     "code migration", "production readiness", "hypercare",
                     "hyper-care", "clone sequence", "config migration"]),
    ("raid_cr",     ["raid", "change request", "cr submitted", "ccb", "escalat"]),
    ("build",       ["sprint", "solution build", "build", "development", "develop",
                     "refinement", "design", "blueprint", "architecture"]),
    ("integration", ["integration", "boundary", "interface", "scada", "api",
                     "erp", "otm", "pmx", "reach", "dromont"]),
]

def _categorise(label: str) -> str:
    t = label.lower()
    for cat, keywords in _ACT_CATEGORIES:
        if any(k in t for k in keywords):
            return cat
    return "other"

_IRREGULAR = {
    "activity":  "activities",
    "category":  "categories",
    "defect":    "defects",
    "request":   "requests",
    "milestone": "milestones",
    "issue":     "issues",
    "feature":   "features",
    "item":      "items",
}

def _plural(word, n):
    if n == 1:
        return word
    return _IRREGULAR.get(word, word + "s")


def _summarise_done(done_cats: dict, total: int, pr: dict) -> list[str]:
    """Synthesise 'accomplished' bullets from completed-milestone categories + JIRA/CR data."""
    out = []

    # Testing layer
    sit_n  = done_cats.get("sit", 0)
    uat_n  = done_cats.get("uat", 0)
    if sit_n > 0 and uat_n > 0:
        out.append(f"SIT and UAT preparation activities complete ({sit_n + uat_n} milestones) — "
                   f"testing cycle progression on track.")
    elif sit_n > 0:
        out.append(f"SIT {_plural('activity', sit_n)} finalized ({sit_n} {_plural('milestone', sit_n)}) — "
                   f"system integration testing cycle complete.")
    elif uat_n > 0:
        out.append(f"UAT execution and defect resolution activities complete ({uat_n} {_plural('milestone', uat_n)}).")

    # Data layer
    data_n = done_cats.get("data", 0)
    if data_n > 0:
        out.append(f"Data conversion and migration {_plural('activity', data_n)} completed "
                   f"({data_n} {_plural('milestone', data_n)}).")

    # Change & Training
    trn_n  = done_cats.get("training", 0)
    chg_n  = done_cats.get("change", 0)
    if trn_n > 0 and chg_n > 0:
        out.append(f"Change enablement and training activities finalized across C&T workstream "
                   f"({trn_n + chg_n} {_plural('milestone', trn_n + chg_n)}).")
    elif trn_n > 0:
        out.append(f"{trn_n} training {_plural('activity', trn_n)} completed — "
                   f"Super User and/or End User Training content delivered.")
    elif chg_n > 0:
        out.append(f"Process alignment and change enablement {_plural('activity', chg_n)} "
                   f"completed ({chg_n} {_plural('milestone', chg_n)}).")

    # Cutover
    cut_n  = done_cats.get("cutover", 0)
    if cut_n > 0:
        out.append(f"{cut_n} cutover and production readiness {_plural('activity', cut_n)} complete.")

    # JIRA features delivered
    if pr["feat_done"] > 0:
        scope = f" ({pr['feat_pct']:.0f}% of release scope)" if pr["feat_total"] > 0 else ""
        out.append(f"{pr['feat_done']} {_plural('feature', pr['feat_done'])} delivered to JIRA "
                   f"fix version{scope}.")

    # CRs implemented
    cr_impl = pr.get("cr_total", 0) - pr.get("cr_open", 0)
    if cr_impl > 0:
        out.append(f"{cr_impl} change {_plural('request', cr_impl)} implemented"
                   f"{(' ; ' + str(pr.get('cr_open',0)) + ' remaining in review') if pr.get('cr_open',0) > 0 else ''}.")

    # Fallback: aggregate if nothing specific matched
    if not out and total > 0:
        out.append(f"{total} {_plural('milestone', total)} marked complete this period.")

    return out[:5]


def _summarise_inprog(prog_cats: dict, ms_prog: list, pr: dict, ql: dict) -> list[str]:
    """Synthesise 'in progress / completing soon' bullets."""
    out = []

    trn_n = prog_cats.get("training", 0)
    uat_n = prog_cats.get("uat",      0)
    chg_n = prog_cats.get("change",   0)
    cut_n = prog_cats.get("cutover",  0)
    dat_n = prog_cats.get("data",     0)

    if uat_n > 0 or dat_n > 0:
        pieces = []
        if uat_n > 0:
            pieces.append(f"UAT execution / defect resolution ({uat_n} {_plural('activity', uat_n)})")
        if dat_n > 0:
            pieces.append(f"data conversion ({dat_n} {_plural('activity', dat_n)})")
        out.append(f"{' and '.join(pieces)} actively in progress — milestone completion expected this period.")

    if trn_n > 0:
        out.append(f"End User Training and Super User Training delivery underway "
                   f"({trn_n} C&T {_plural('activity', trn_n)} in progress).")

    if chg_n > 0:
        out.append(f"Change enablement and process alignment activities in active progress ({chg_n}).")

    if cut_n > 0:
        out.append(f"Cutover preparation and production readiness activities initiated ({cut_n}).")

    # Late-stage features — near completion signal
    if pr["feat_late"] > 0:
        out.append(f"{pr['feat_late']} {_plural('feature', pr['feat_late'])} in late-stage — "
                   f"expected to close within this release window.")
    if pr["feat_mid"] > 0:
        out.append(f"{pr['feat_mid']} {_plural('feature', pr['feat_mid'])} in mid-stage development "
                   f"({pr['feat_early']} in early-stage behind them).")

    # JIRA issue progression
    remaining = max(0, ql["jira_total"] - ql["jira_done"])
    if ql["jira_total"] > 0 and remaining > 0:
        out.append(f"JIRA delivery in active progress — {remaining} of {ql['jira_total']} "
                   f"{_plural('issue', remaining)} open ({ql['jira_pct']:.0f}% closed).")

    if not out:
        out.append("No milestone activities currently flagged as in progress.")

    return out[:5]


def _summarise_atrisk(risk_cats: dict, ms_risk: list, pr: dict, ql: dict,
                      mn: dict, ipp_pct: float, ms_wait: list) -> list[str]:
    """Synthesise 'at risk / monitoring' bullets — editorial, specific, action-framed."""
    out = []

    # IPP vs JIRA delivery gap — biggest signal
    sig = ql["signal"]
    if sig == "significant_gap":
        direction = ("Plan-layer milestone completion is outpacing JIRA feature delivery"
                     if ql["delta"] > 0 else
                     "JIRA delivery is running ahead of IPP milestone tracking")
        out.append(
            f"{direction}: {ipp_pct:.0f}% IPP complete vs. {ql['jira_pct']:.0f}% JIRA done "
            f"({ql['delta']:+.1f}pp gap) — reconciliation required to confirm true delivery readiness."
        )
    elif sig == "moderate_gap":
        out.append(
            f"Moderate alignment gap between IPP ({ipp_pct:.0f}%) and JIRA delivery "
            f"({ql['jira_pct']:.0f}%) — monitor for widening and confirm scope coverage."
        )

    # Named at-risk milestones
    if ms_risk:
        names = [ms["activity"] or ms["milestone"] or "unnamed" for ms in ms_risk[:3]]
        named = "; ".join(names)
        n = len(ms_risk)
        out.append(
            f"{n} {_plural('milestone', n)} flagged at risk or overdue: {named}"
            f"{'…' if n > 3 else ''} — release lead to triage and assign resolution owners."
        )

    # Not-started activities that represent near-term readiness risk
    cut_wait = sum(1 for ms in ms_wait if _categorise(ms["activity"] or ms["milestone"]) == "cutover")
    if cut_wait > 0:
        out.append(
            f"{cut_wait} cutover / production readiness {_plural('activity', cut_wait)} not yet initiated — "
            f"confirm start dates to protect go-live schedule."
        )

    # Critical defects
    if pr["bugs_crit"] >= 1:
        out.append(
            f"{pr['bugs_crit']} critical open {_plural('defect', pr['bugs_crit'])} — "
            f"testing gate exit and release advancement at risk until resolved."
        )
    elif pr["bugs_open"] > 15:
        out.append(
            f"{pr['bugs_open']} open defects require active resolution — "
            f"track closure rate against testing exit criteria."
        )

    # RAID escalations
    if pr["raid_esc"] >= 1:
        out.append(
            f"{pr['raid_esc']} RAID {_plural('item', pr['raid_esc'])} escalated to CCB — "
            f"disposition and resolution timeline must be confirmed before next board session."
        )
    elif pr["raid_open"] > 10:
        out.append(
            f"{pr['raid_open']} RAID items open (R:{pr['raid_risk']} / I:{pr['raid_issue']} / A:{pr['raid_action']}) — "
            f"monitor for escalation risk."
        )

    # Stalling velocity
    if mn["trend"] in ("stalling", "decelerating"):
        out.append(
            f"Delivery velocity is {mn['trend']} — {mn['delta']:+.1f}pp movement vs. prior period. "
            f"Capacity constraints or scope changes should be reviewed with the delivery team."
        )

    # Open CRs (scope risk)
    if pr["cr_open"] > 5:
        out.append(
            f"{pr['cr_open']} open change requests — confirm scope impact and schedule risk "
            f"before next release checkpoint."
        )

    if not out:
        out.append("No material risks or escalations identified at this time — maintain monitoring cadence.")

    return out[:5]


def _build_update(release, ms_rows, rd, mn, ql, pr):
    """Return structured update dict with synthesised editorial language."""
    # Classify each milestone by status and activity category
    done_cats, prog_cats, risk_cats = {}, {}, {}
    ms_prog, ms_risk, ms_wait = [], [], []
    total_done = 0

    for ms in ms_rows:
        st  = ms["status"].lower()
        cat = _categorise(ms["activity"] or ms["milestone"] or "")
        ov  = ms["overdue"]

        if st in ("complete","done","completed") and ms["terminal"]:
            done_cats[cat] = done_cats.get(cat, 0) + 1
            total_done += 1
        elif st == "in progress":
            prog_cats[cat] = prog_cats.get(cat, 0) + 1
            ms_prog.append(ms)
        elif ov or st == "at risk":
            risk_cats[cat] = risk_cats.get(cat, 0) + 1
            ms_risk.append(ms)
        elif st == "not started":
            ms_wait.append(ms)

    ipp_pct = rd["pct"]

    accomplished = _summarise_done(done_cats, total_done, pr)
    coming_soon  = _summarise_inprog(prog_cats, ms_prog, pr, ql)
    at_risk      = _summarise_atrisk(risk_cats, ms_risk, pr, ql, mn, ipp_pct, ms_wait)

    # Key actions — one concrete ask per major issue, maximum 3
    actions = []
    sig = ql["signal"]
    if sig == "significant_gap":
        actions.append(
            f"Confirm whether IPP milestone closures reflect actual feature delivery — "
            f"{ipp_pct:.0f}% IPP vs. {ql['jira_pct']:.0f}% JIRA done is a {ql['delta']:.0f}pp gap "
            f"that requires a reconciliation session with workstream leads this week."
        )
    if ms_risk:
        n = len(ms_risk)
        actions.append(
            f"Release lead to triage {n} at-risk {_plural('milestone', n)} — "
            f"assign resolution owners and assess go-live schedule impact before next checkpoint."
        )
    if pr["raid_esc"] >= 1:
        actions.append(
            f"Bring {pr['raid_esc']} escalated RAID {_plural('item', pr['raid_esc'])} to CCB "
            f"with disposition recommendation — resolution timeline must be set this period."
        )
    if pr["bugs_crit"] >= 3 and not any("defect" in a for a in actions):
        actions.append(
            f"Prioritise closure of {pr['bugs_crit']} critical defects — "
            f"testing gate exit is blocked until P1/P2 resolution targets are met."
        )
    if mn["trend"] in ("stalling","decelerating") and len(actions) < 3:
        actions.append(
            f"Address {mn['trend']} velocity ({mn['delta']:+.1f}pp) — "
            f"review resource capacity and scope clarity with delivery team; "
            f"determine if schedule buffer is being consumed."
        )
    if not actions:
        actions.append(
            "No immediate escalations required — maintain current execution cadence "
            "and monitor JIRA delivery rate against IPP milestone targets."
        )

    return dict(
        accomplished=accomplished,
        coming_soon=coming_soon,
        at_risk=at_risk,
        actions=actions[:3],
        key_ask=actions[0] if actions else None,
    )


# ---------------------------------------------------------------------------
# DB context loader — pulls actual feature/bug/RAID names per fix version
# ---------------------------------------------------------------------------

def _find_db(root: Path) -> Path | None:
    candidates = [
        root / "shared" / "db" / "reporting.db",
        root / "JIRA" / "db" / "jira_reporting.db",
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def _get_db_context(db_path: Path, fix_version: str, limit: int = 18) -> dict:
    """
    Query issue_fix_version + issue_current for actual JIRA item summaries.
    Returns dict with keys: features, bugs_open, bugs_done, raid_open, crs_open.
    Each value is a list of (issue_key, summary, status, priority) tuples.
    Falls back to empty lists if DB unavailable.
    """
    empty = dict(features=[], bugs_open=[], bugs_done=[], raid_open=[], crs_open=[])
    if not db_path or not fix_version:
        return empty
    try:
        import sqlite3
        con = sqlite3.connect(str(db_path))
        con.row_factory = sqlite3.Row

        def _q(sql, params=()):
            return [(r["issue_key"], r["summary"] or "", r["status"], r["priority"])
                    for r in con.execute(sql, params).fetchall()]

        base = """
            SELECT DISTINCT ifv.issue_key, COALESCE(ic.summary, '') AS summary,
                   ifv.status, ifv.priority
            FROM issue_fix_version ifv
            LEFT JOIN issue_current ic ON ic.issue_key = ifv.issue_key
            WHERE ifv.fix_version_name = ?"""

        features = _q(base + " AND ifv.issue_type = 'Feature' ORDER BY ifv.issue_key LIMIT ?",
                      (fix_version, limit))

        bugs_open = _q(base + """
            AND ifv.issue_type = 'Bug'
            AND ifv.status NOT IN ('Done','Closed','Resolved','Cancelled')
            ORDER BY CASE ifv.priority WHEN 'P1 Critical' THEN 1 WHEN 'P2 High' THEN 2 ELSE 3 END, ifv.issue_key
            LIMIT 8""", (fix_version,))

        bugs_done = _q(base + """
            AND ifv.issue_type = 'Bug'
            AND ifv.status IN ('Done','Closed','Resolved')
            ORDER BY ifv.issue_key LIMIT 5""", (fix_version,))

        raid_open = _q(base + """
            AND ifv.issue_type LIKE 'RAID%'
            AND ifv.status NOT IN ('Done','Closed','Resolved','Cancelled')
            ORDER BY CASE ifv.priority WHEN 'P1 Critical' THEN 1 WHEN 'P2 High' THEN 2 ELSE 3 END, ifv.issue_key
            LIMIT 8""", (fix_version,))

        crs_open = _q(base + """
            AND ifv.issue_type IN ('Change Request','CR')
            AND ifv.status NOT IN ('Done','Closed','Resolved','Cancelled','Rejected','Implemented')
            ORDER BY ifv.issue_key LIMIT 6""", (fix_version,))

        con.close()
        return dict(features=features, bugs_open=bugs_open, bugs_done=bugs_done,
                    raid_open=raid_open, crs_open=crs_open)
    except Exception as e:
        print(f"  [warn] DB context failed for {fix_version}: {e}", file=sys.stderr)
        return empty


def _fmt_issues(items: list, max_items: int = 8) -> str:
    """Format issue list for prompt: 'KEY: Summary (Status)' lines."""
    if not items:
        return "  (none)"
    lines = []
    for key, summary, status, priority in items[:max_items]:
        pri = f" [{priority}]" if priority and "critical" in priority.lower() else ""
        lines.append(f"  {key}: {summary[:80]}{pri} ({status})")
    if len(items) > max_items:
        lines.append(f"  ... and {len(items) - max_items} more")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# AI narrative (optional, Haiku, SHA256-cached)
# Returns (accomplished_bullets, coming_soon_bullets, at_risk_bullets,
#          actions_bullets, wtm_text), source_label
# ---------------------------------------------------------------------------

_CACHE = ".hub_cache.json"

def _ckey(rel, rd, mn, ql, pr, db_ctx, mn_ctx=None):
    feat_keys = sorted(k for k,*_ in db_ctx.get("features",[]))[:10]
    mn_hash = hashlib.sha256(
        json.dumps(mn_ctx or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:8]
    blob = json.dumps({
        "r": rel, "v": 3,               # bump version to bust old cache entries
        "ipp": rd["pct"], "feat_pct": pr.get("feat_pct", 0),
        "trend": mn["trend"],
        "late": pr["feat_late"], "crit": pr["bugs_crit"], "esc": pr["raid_esc"],
        "fk": feat_keys, "mn": mn_hash,
    }, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]

def _load_cache(d):
    p = Path(d) / f"../{_CACHE}"
    if not p.exists():
        p = Path(d) / _CACHE
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh), p
    except (OSError, json.JSONDecodeError):
        return {}, Path(d) / _CACHE

def _save_cache(cache, path):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, indent=2)




def _load_meeting_notes(paths) -> list:
    """Load rolling 14-day meeting notes JSON if present. Returns list of meeting dicts."""
    candidates = [
        paths.root / "exec_report" / "inputs" / "meeting_notes" / "extracted" / "rolling_14days.json",
        Path(__file__).parent.parent / "inputs" / "meeting_notes" / "extracted" / "rolling_14days.json",
    ]
    for p in candidates:
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
            except Exception:
                pass
    return []


def _load_sentinel_warnings(pages_dir: "Path") -> list:
    """Load release_drift_warnings.json written by release_sentinel.py.

    Returns a flat list of warning dicts, or [] if the file is absent/unreadable.
    """
    candidates = [
        pages_dir / "release_drift_warnings.json",
        pages_dir.parent.parent / "outputs" / "release_pages" / "release_drift_warnings.json",
    ]
    for p in candidates:
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                return data.get("warnings", [])
            except Exception:
                pass
    return []


def _sentinel_for_release(sentinel_warnings: list, ipp_release: str) -> list:
    """Return sentinel warnings that apply to a specific IPP release (critical/warning only)."""
    return [
        w for w in sentinel_warnings
        if w.get("ipp_release") == ipp_release
        and w.get("severity") in ("critical", "warning")
        and not w.get("acknowledged", False)
    ]


def _fmt_meeting_context(mn_ctx: list, limit: int = 6) -> str:
    """Format meeting notes list into a context block for the AI prompt.
    Schema (from meeting_notes_intake.py):
      meeting_date: str (ISO), header_line: str, decisions: [str],
      risks: [{text, owner, severity}], commitments: [{action, owner, due, confirmed}],
      non_jira_metrics: [str or {metric, value, ...}]
    """
    if not mn_ctx:
        return ""

    def _text(item) -> str:
        """Extract text string from a str or dict entry."""
        if isinstance(item, str):
            return item.strip()
        if isinstance(item, dict):
            return (item.get("text") or item.get("action") or item.get("metric") or "").strip()
        return str(item).strip()

    lines = ["RECENT PROGRAM CONTEXT (from meeting notes, last 14 days):"]
    shown = 0
    for m in mn_ctx:
        decisions   = [_text(d) for d in (m.get("decisions") or []) if _text(d)][:2]
        # Only include high/critical risks
        risks_raw   = (m.get("risks") or [])
        risks       = [_text(r) for r in risks_raw
                       if isinstance(r, str) or r.get("severity") in ("high","critical","medium")][:2]
        risks       = [r for r in risks if r][:2]
        # Only confirmed commitments or all if fewer than 3
        comms_raw   = m.get("commitments") or []
        commitments = [_text(c) for c in comms_raw if _text(c)][:2]
        metrics_raw = m.get("non_jira_metrics") or []
        metrics     = [_text(x) for x in metrics_raw if _text(x)][:1]

        if not (decisions or risks or commitments or metrics):
            continue

        date_str = m.get("meeting_date") or m.get("date") or ""
        title    = m.get("header_line") or m.get("title") or m.get("source") or "meeting"
        header   = f"[{date_str} — {title}]" if date_str else f"[{title}]"
        lines.append(header)
        for d in decisions:
            lines.append(f"  Decision: {d}")
        for r in risks:
            lines.append(f"  Risk: {r}")
        for c in commitments:
            lines.append(f"  Commitment: {c}")
        for mx in metrics:
            lines.append(f"  Non-JIRA metric: {mx}")
        shown += 1
        if shown >= limit:
            break
    if shown == 0:
        return ""
    return "\n".join(lines)


def _ai_update(rel, rd, mn, ql, pr, upd, db_ctx, cfg, cache, mn_ctx=None):
    """
    Full AI-authored update: returns (accomplished, coming_soon, at_risk, actions, wtm_text), source.
    Auto-selects claude CLI (no key needed) or SDK (if ANTHROPIC_API_KEY present).
    Falls back to (None, None, None, None, ""), "unavailable" on failure — caller uses deterministic.
    mn_ctx: optional list of meeting-note dicts from rolling_14days.json
    """
    key = _ckey(rel, rd, mn, ql, pr, db_ctx, mn_ctx)
    if key in cache:
        cached = cache[key]
        return (cached.get("accomplished"), cached.get("coming_soon"),
                cached.get("at_risk"), cached.get("actions"),
                cached.get("wtm", "")), "ai_cached"

    feat_txt  = _fmt_issues(db_ctx["features"])
    bugs_txt  = _fmt_issues(db_ctx["bugs_open"])
    raid_txt  = _fmt_issues(db_ctx["raid_open"])
    crs_txt   = _fmt_issues(db_ctx["crs_open"])
    mn_block  = _fmt_meeting_context(mn_ctx or [])

    prompt = f"""You are a senior Deloitte program manager preparing the weekly executive release status narrative for the BIOS ERP implementation at Sherwin-Williams (Oracle Cloud ERP replacing Oracle 11i across NOAM Coil, EMEA, and LATAM manufacturing and distribution sites). Workstreams: PMI (process/manufacturing), OTI (order/transportation), ITC/Finance, STP (procurement), C&T (change management & training), Data.

Your audience is the program sponsor and executive steering committee. Write with the confidence and specificity of a McKinsey or Deloitte status deck. Every bullet should answer "so what?" — name the specific item, its workstream, and its business consequence.

RELEASE: {rel}  |  JIRA Fix Version: {ql.get("fix_ver","unmapped")}

DELIVERY SNAPSHOT:
- IPP milestone completion: {rd["pct"]:.0f}%
- Feature delivery: {pr["feat_pct"]:.0f}% ({pr["feat_done"]} of {pr["feat_total"]} features closed to Done)
- Pipeline: {pr["feat_late"]} late-stage | {pr["feat_mid"]} mid-stage | {pr["feat_early"]} early-stage
- Open defects: {pr["bugs_open"]} total ({pr["bugs_crit"]} critical/P1)
- RAID items escalated: {pr["raid_esc"]}  |  Open CRs: {pr["cr_open"]}
- Delivery velocity: {mn["trend"]}

JIRA FEATURES IN THIS RELEASE ({pr["feat_total"]} total):
{feat_txt}

OPEN DEFECTS (critical/high first):
{bugs_txt}

OPEN RAID ITEMS:
{raid_txt}

OPEN CHANGE REQUESTS:
{crs_txt}

{mn_block}

---
WRITING RULES — follow without exception:

1. Write like a senior PM briefing their program sponsor — direct, confident, past tense for accomplishments, active voice for next steps.
2. Do NOT start any bullet with a percentage, metric count, or statistic. Numbers can appear mid-sentence ("UAT exit completed ahead of schedule; 98.4% data readiness confirmed") but never as the opening word or phrase.
3. Do NOT reference "IPP-to-JIRA gap," "tracking gap," "alignment gap," "delta," or similar internal pipeline signals. Those are system artifacts, not program facts.
4. "Accomplished" bullets: what closed or was delivered this period. Name the workstream, feature or milestone, and outcome. Group related features by theme rather than listing individually.
5. "Coming soon" bullets: what is actively in flight with a concrete target date or gate. Name the specific feature, milestone, or event.
6. "At risk" bullets: name the specific risk (defect ID, RAID item, dependency), its workstream owner, and the business consequence if unresolved. No generic risks.
7. "Actions" bullets: one concrete action per bullet. Owner (role, not name), deadline, and what "done" looks like.
8. "wtm" (What This Means): 1–2 sentences for the exec. Lead with the most important program fact or risk — name it specifically. Close with the single most urgent ask this week.
9. If meeting-notes context is provided above, ground at least one bullet per section in a real program event, decision, or commitment from those notes. Prefer named facts over statistical inferences.

Return ONLY a JSON object — no markdown fences, no preamble, no trailing text:
{{
  "accomplished": ["<3-5 bullets>"],
  "coming_soon":  ["<3-4 bullets>"],
  "at_risk":      ["<2-4 bullets>"],
  "actions":      ["<2-3 bullets>"],
  "wtm":          "<1-2 sentence executive synthesis>"
}}"""

    try:
        try:
            from shared_lib import load_ai_style_guide as _load_sg
            _style = _load_sg()
        except Exception:
            _style = ""
        ai_result = _ai_call(
            task="brief_generation",
            messages=[{"role": "user", "content": prompt}],
            system=_style or None,
        )
        raw = ai_result.content
        src_tag = "ai"

        # Strip markdown code fences if present
        raw = re.sub(r"^```(?:json)?\s*", "", raw.strip())
        raw = re.sub(r"\s*```$", "", raw)
        data = json.loads(raw)

        result = (
            data.get("accomplished", upd["accomplished"]),
            data.get("coming_soon",  upd["coming_soon"]),
            data.get("at_risk",      upd["at_risk"]),
            data.get("actions",      upd["actions"]),
            data.get("wtm", ""),
        )
        cache[key] = {
            "accomplished": result[0], "coming_soon": result[1],
            "at_risk": result[2], "actions": result[3], "wtm": result[4],
            "ts": _now(), "release": rel,
        }
        return result, src_tag

    except AIUnavailableError:
        return (None, None, None, None, ""), "unavailable"
    except Exception as e:
        print(f"  [warn] AI update failed for {rel}: {e}", file=sys.stderr)
        return (None, None, None, None, ""), "failed"


# ---------------------------------------------------------------------------
# Key items synthesis
# ---------------------------------------------------------------------------

_KI_STOP = frozenset([
    'the','a','an','and','or','of','in','is','are','to','with','for',
    'if','not','will','by','at','be','from','as','on','has','have',
    'this','that','its','it','which','into','their','been','would',
    'when','than','they','also','any','all','each','may','can','more',
    'release','releases','program','bios','jira',
])

_JIRA_RE = re.compile(r'\bBDEV-\d{4,6}\b')

def _ki_tokens(text: str) -> frozenset:
    """Extract significant words from the FIRST 120 chars of a bullet (topic phrase)."""
    snippet = text[:120]
    words = re.findall(r'\b[a-zA-Z]{4,}\b', snippet.lower())
    return frozenset(w for w in words if w not in _KI_STOP)

def _ki_similar(a: str, b: str, threshold: float = 0.22) -> bool:
    """True if two bullet texts are about the same topic."""
    # 1. Shared JIRA IDs — instant match
    ids_a = set(_JIRA_RE.findall(a))
    ids_b = set(_JIRA_RE.findall(b))
    if ids_a and ids_b and ids_a & ids_b:
        return True
    # 2. Token overlap on the opening topic phrase
    ta, tb = _ki_tokens(a), _ki_tokens(b)
    if not ta or not tb:
        return False
    overlap = len(ta & tb) / max(len(ta | tb), 1)
    return overlap > threshold

def _ki_dedupe(items: list) -> list:
    """Remove bullets that are substantially similar to an already-kept one."""
    kept = []
    for item in items:
        if not any(_ki_similar(item['text'], k['text']) for k in kept):
            kept.append(item)
    return kept

def _key_items(all_rd):
    """Collect top 5 at_risk bullets for the Key Items card — diverse across releases, deduplicated."""
    # Pass 1: one distinct bullet per release (top priority)
    pass1 = []
    for rd in all_rd:
        if rd["health_color"] not in ("red", "amber"):
            continue
        for bullet in rd["update"]["at_risk"]:
            candidate = {"text": bullet, "release": rd["release"], "src": rd.get("wtm_src", "")}
            if not any(_ki_similar(bullet, k['text']) for k in pass1):
                pass1.append(candidate)
                break  # one per release in pass 1

    # Pass 2: fill to 5 with additional bullets (second at_risk from each red release)
    pass2 = list(pass1)
    if len(pass2) < 5:
        for rd in all_rd:
            if rd["health_color"] != "red":
                continue
            for bullet in rd["update"]["at_risk"][1:3]:  # skip first (already in pass1)
                candidate = {"text": bullet, "release": rd["release"], "src": rd.get("wtm_src", "")}
                if not any(_ki_similar(bullet, k['text']) for k in pass2):
                    pass2.append(candidate)
                    if len(pass2) >= 5:
                        break
            if len(pass2) >= 5:
                break

    if not pass2:
        return [{"text": "No material risks identified across active releases at this time.",
                 "release": "", "src": "deterministic"}]

    return pass2[:5]


# ---------------------------------------------------------------------------
# JSON serialization
# ---------------------------------------------------------------------------

def _rd_to_js(rd):
    """Serialize one release dict to a JSON-safe dict for JS consumption."""
    return {
        "release":      rd.get("display", rd["release"]),   # human-facing label (respects display_name_overrides)
        "release_key":  rd["release"],                       # IPP lookup key — kept for JS filtering
        "near_term":    rd["near_term"],
        "health_code":  rd["health_color"],
        "health_label": rd["health_label"],
        "ipp_pct":      rd["ipp"]["pct"],
        "ipp_trend":    rd["ipp"]["trend"],
        "ipp_delta":    rd["ipp"]["delta"],
        "feat_total":   rd["pr"]["feat_total"],
        "feat_done":    rd["pr"]["feat_done"],
        "feat_pct":     rd["pr"]["feat_pct"],
        "feat_late":    rd["pr"]["feat_late"],
        "feat_mid":     rd["pr"]["feat_mid"],
        "feat_early":   rd["pr"]["feat_early"],
        "bugs_open":    rd["pr"]["bugs_open"],
        "bugs_crit":    rd["pr"]["bugs_crit"],
        "raid_open":    rd["pr"]["raid_open"],
        "raid_esc":     rd["pr"]["raid_esc"],
        "cr_open":      rd["pr"]["cr_open"],
        "fix_ver":      rd["gap"].get("fix_ver", ""),
        "gap_signal":   rd["gap"]["signal"],
        "accomplished": rd["update"]["accomplished"],
        "coming_soon":  rd["update"]["coming_soon"],
        "at_risk":      rd["update"]["at_risk"],
        "actions":      rd["update"]["actions"],
        "key_ask":      rd["update"].get("key_ask"),
        "wtm":          rd.get("wtm", ""),
        "wtm_src":      rd.get("wtm_src", ""),
        # Sentinel drift warnings (list of {type, severity, message, action})
        "sentinel":     [
            {
                "type":     w.get("type", ""),
                "severity": w.get("severity", "warning"),
                "message":  w.get("message", ""),
                "action":   w.get("action", ""),
            }
            for w in rd.get("sentinel", [])
        ],
        # Real Activity Log rows (previously a "coming soon" placeholder)
        "milestones": [
            {
                "activity":   m.get("activity", ""),
                "end_date":   m.get("end_date", ""),
                "team":       m.get("team", ""),
                "workstream": m.get("workstream", ""),
                "status":     m.get("status", ""),
                "overdue":    m.get("overdue", False),
            }
            for m in rd.get("milestones_detail", [])
        ],
        # Cockpit redesign fields
        "health_drivers":  _health_drivers(
                               rd["gap"]["signal"], rd["ipp"].get("delta", 0),
                               rd["ipp"]["trend"],
                               _overdue_count(rd.get("milestones_detail", [])),
                               rd["pr"]["raid_esc"], rd["pr"]["bugs_crit"]),
        "release_year":    _release_year(rd["gap"].get("fix_ver", "")),
        "release_state":   _release_state(
                               rd["ipp"]["pct"], rd["update"]["accomplished"],
                               _release_year(rd["gap"].get("fix_ver", "")),
                               datetime.now().year),
        "next_milestones": _next_milestones(rd.get("milestones_detail", [])),
        "overdue_count":   _overdue_count(rd.get("milestones_detail", [])),
        "why_status":      rd.get("why_status", {}),
    }


# ---------------------------------------------------------------------------
# HTML: CSS (Power BI-style design system)
# ---------------------------------------------------------------------------

_CSS = """
/* ── Page-specific overrides (base CSS injected from shared_design) ── */
html,body{ height:100%; font-size:13.5px; }

/* ---- Top nav bar (52px fixed) ---- */
.nav{
  position:fixed;top:0;left:0;right:0;
  height:52px;background:var(--nav-bg);
  display:flex;align-items:center;
  padding:0 24px;z-index:100;gap:10px;
}
.nav-prog{
  font-size:11px;font-weight:700;text-transform:uppercase;
  letter-spacing:.1em;color:rgba(255,255,255,.6);
  white-space:nowrap;
}
.nav-sep{color:rgba(255,255,255,.3);font-size:15px;padding:0 2px}
.nav-title{font-size:14px;font-weight:700;color:#fff;white-space:nowrap}
.nav-date{margin-left:auto;font-size:11px;color:rgba(255,255,255,.55);white-space:nowrap}
.nav-ai-badge{
  background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.22);
  color:rgba(255,255,255,.85);font-size:9px;font-weight:700;
  text-transform:uppercase;letter-spacing:.08em;padding:3px 8px;
  white-space:nowrap;
}

/* ---- Page body ---- */
.page-body{
  margin-top:52px;
  padding:20px 28px 60px;
  max-width:1400px;
  margin-left:auto;margin-right:auto;
}

/* ---- Key Items to Know card ---- */
.ki-card{
  background:var(--surface);
  border:1px solid var(--border);
  border-left:4px solid var(--sw-navy);
  padding:14px 18px;
  margin-bottom:16px;
}
.ki-header{display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap}
.ki-title{
  font-size:11px;font-weight:800;text-transform:uppercase;
  letter-spacing:.1em;color:var(--sw-navy);
}
.ki-badge{
  font-size:9px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;
  background:var(--sw-navy-wash);color:var(--sw-navy);
  border:1px solid var(--sw-navy);padding:2px 8px;
}
.ki-edit{
  margin-left:auto;font-size:10px;color:var(--sw-navy);
  cursor:pointer;text-decoration:underline;
}
.ki-list{list-style:none;display:flex;flex-direction:column;gap:7px}
.ki-list li{
  font-size:12.5px;color:var(--text-2);
  line-height:1.5;
  display:flex;align-items:flex-start;gap:9px;
}
.ki-list li::before{
  content:'';display:block;flex-shrink:0;
  width:7px;height:7px;border-radius:50%;
  background:var(--s-crit);margin-top:6px;
}
.ki-bullet-text{flex:1}
.ki-rel-tag{
  font-size:9px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;
  color:var(--sw-navy);background:var(--sw-navy-wash);
  border:1px solid var(--sw-navy);
  padding:1px 6px;white-space:nowrap;flex-shrink:0;
  margin-left:auto;
}

/* ---- Program KPI row (4 tiles) ---- */
.kpi-row{
  display:flex;gap:1px;background:var(--border);
  border:1px solid var(--border);
  margin-bottom:16px;
}
.kpi-tile{
  flex:1;background:var(--surface);
  padding:14px 16px;text-align:center;
}
.kpi-val{
  font-size:28px;font-weight:800;line-height:1;
  font-variant-numeric:tabular-nums;
}
.kpi-label{
  font-size:9px;font-weight:700;text-transform:uppercase;
  letter-spacing:.08em;color:var(--text-3);margin-top:4px;
}
.kpi-sub{font-size:11px;color:var(--text-2);margin-top:2px}

/* ---- Release grid ---- */
.release-grid{
  display:grid;
  grid-template-columns:repeat(auto-fill,minmax(300px,1fr));
  gap:12px;
}

/* ---- Release card ---- */
.rel-card{
  background:var(--surface);
  border:1px solid var(--border);
  border-left-width:4px;
  cursor:pointer;
  transition:box-shadow .15s,transform .15s;
  display:flex;flex-direction:column;
  outline:none;
}
.rel-card:hover,.rel-card:focus{
  box-shadow:0 4px 18px rgba(0,0,0,.11);
  transform:translateY(-1px);
}
.card-header{
  display:flex;align-items:center;gap:8px;
  padding:10px 14px 8px;flex-wrap:wrap;
}
.health-chip{
  font-size:9px;font-weight:800;text-transform:uppercase;
  letter-spacing:.06em;color:#fff;padding:3px 8px;flex-shrink:0;
}
.card-rel-name{
  font-size:14px;font-weight:700;color:var(--text-1);
  flex:1;min-width:0;
}
.near-term-badge{
  font-size:8px;font-weight:800;text-transform:uppercase;letter-spacing:.05em;
  background:var(--sw-orange);color:#fff;padding:2px 6px;flex-shrink:0;
}
.sentinel-badge{
  font-size:8px;font-weight:800;text-transform:uppercase;letter-spacing:.04em;
  background:#92400e;color:#fef3c7;padding:2px 6px;flex-shrink:0;
  cursor:help;margin-left:4px;
}

/* Sentinel drift warning banner (inside modal drawer) */
.sentinel-banner{
  margin:0 0 14px;padding:10px 14px;
  background:#fffbeb;border-left:3px solid #d97706;
  border-radius:0 4px 4px 0;
}
:root[data-theme="dark"] .sentinel-banner{background:#292108;border-left-color:#d97706;}
@media (prefers-color-scheme:dark){
  :root:not([data-theme="light"]) .sentinel-banner{background:#292108;border-left-color:#d97706;}
}
.sentinel-row{display:flex;align-items:flex-start;gap:8px;margin-bottom:8px}
.sentinel-row:last-child{margin-bottom:0}
.sentinel-icon{font-size:14px;flex-shrink:0;line-height:1.4}
.sentinel-body{flex:1;min-width:0}
.sentinel-msg{font-size:12px;font-weight:600;color:var(--text-1);margin-bottom:3px;line-height:1.45}
.sentinel-action{font-size:11px;color:var(--text-3);font-style:italic;line-height:1.4}

/* Pipeline bar (card) */
.pipeline-bar-wrap{padding:0 14px 6px}
.pipeline-bar-track{
  display:flex;height:10px;background:var(--pipe-bg);overflow:hidden;
}
.pipe-seg{height:100%;flex-shrink:0}
.pipe-gap{width:2px;height:100%;background:var(--surface);flex-shrink:0}
.pipe-legend{
  display:flex;align-items:center;justify-content:space-between;
  flex-wrap:wrap;gap:4px 8px;margin-top:5px;
}
.pipe-legend-items{display:flex;flex-wrap:wrap;gap:4px 8px}
.pipe-leg-item{
  display:flex;align-items:center;gap:3px;
  font-size:9px;color:var(--text-3);
}
.pipe-swatch{width:8px;height:8px;flex-shrink:0;display:inline-block}
.pipe-feat-count{
  font-size:10px;color:var(--text-2);
  font-weight:600;white-space:nowrap;
}

/* Card stat row */
.card-stats{
  display:flex;gap:1px;background:var(--border);
  border-top:1px solid var(--border);
}
.stat-cell{
  flex:1;padding:8px 10px;text-align:center;background:var(--surface);
}
.stat-val{
  font-size:18px;font-weight:800;
  font-variant-numeric:tabular-nums;color:var(--text-1);
}
.stat-lbl{
  font-size:8px;font-weight:700;text-transform:uppercase;
  letter-spacing:.06em;color:var(--text-3);margin-top:2px;
}

/* Risk preview */
.card-risk{padding:8px 14px;flex:1}
.risk-eyebrow{
  font-size:8px;font-weight:800;text-transform:uppercase;
  letter-spacing:.08em;color:var(--s-crit);margin-bottom:3px;
}
.risk-text{
  font-size:11px;color:var(--text-2);line-height:1.4;
  display:-webkit-box;-webkit-line-clamp:2;
  -webkit-box-orient:vertical;overflow:hidden;
}

/* Card footer */
.card-footer{
  padding:6px 14px 8px;border-top:1px solid var(--border);
  text-align:right;
}
.card-footer a{
  font-size:11px;color:var(--sw-navy);
  text-decoration:none;font-weight:600;
}
.card-footer a:hover{text-decoration:underline}

/* ---- Overlay ---- */
.overlay{
  display:none;position:fixed;inset:0;
  background:rgba(10,14,24,.52);
  backdrop-filter:blur(3px);z-index:200;
  align-items:center;justify-content:center;
}
.overlay.open{display:flex}

/* ---- Modal (centered, 900px wide) ---- */
.drawer{
  position:relative;
  width:min(96vw,1160px);
  max-height:min(92vh,880px);
  background:var(--surface);
  border:1px solid var(--border);
  box-shadow:0 24px 60px rgba(0,0,0,.28);
  z-index:201;
  opacity:0;
  transform:scale(.96) translateY(12px);
  transition:opacity .18s ease,transform .18s ease;
  display:flex;flex-direction:column;
  overflow:hidden;
}
.drawer.open{opacity:1;transform:scale(1) translateY(0)}

.drawer-header{
  padding:18px 22px 14px;
  border-bottom:1px solid var(--border);
  display:flex;align-items:flex-start;gap:12px;
  flex-shrink:0;
  background:var(--surface-2);
}
.drawer-title-col{flex:1;min-width:0}
.drawer-rel-name{
  font-size:20px;font-weight:800;color:var(--text-1);line-height:1.2;
}
.drawer-fix-ver{font-size:12px;color:var(--text-3);margin-top:3px}
.drawer-chip-wrap{padding-top:3px;flex-shrink:0}
.drawer-close{
  background:none;border:none;cursor:pointer;
  font-size:22px;color:var(--text-3);padding:0 4px;flex-shrink:0;line-height:1;
}
.drawer-close:hover{color:var(--text-1)}

/* Modal tabs */
.drawer-tabs{
  display:flex;border-bottom:1px solid var(--border);flex-shrink:0;
  padding:0 22px;
}
.drawer-tab{
  padding:10px 18px;font-size:12px;font-weight:600;cursor:pointer;
  border-bottom:2px solid transparent;color:var(--text-3);margin-right:4px;
  transition:color .1s,border-color .1s;
  user-select:none;
}
.drawer-tab:hover{color:var(--text-1)}
.drawer-tab.active{color:var(--sw-navy);border-bottom-color:var(--sw-navy)}

/* Modal body */
.drawer-body{flex:1;overflow-y:auto;padding:20px 22px}

/* WTM "What This Means" box — prominent, full-width */
.wtm-box{
  background:var(--sw-navy);color:#fff;
  border-left:5px solid var(--sw-orange);
  padding:16px 20px;margin-bottom:20px;
}
.wtm-eyebrow{
  font-size:10px;font-weight:800;text-transform:uppercase;
  letter-spacing:.12em;color:rgba(255,255,255,.55);margin-bottom:8px;
}
.wtm-text{font-size:13.5px;line-height:1.65;color:rgba(255,255,255,.95)}
.wtm-src-row{
  margin-top:10px;display:flex;align-items:center;gap:5px;
  font-size:9px;color:rgba(255,255,255,.4);
}

/* Modal pipeline bar */
.drawer-pipe-wrap{margin-bottom:18px}
.drawer-pipe-label{
  font-size:10px;font-weight:700;text-transform:uppercase;
  letter-spacing:.1em;color:var(--text-3);margin-bottom:8px;
}
.drawer-pipe-track{
  display:flex;height:16px;background:var(--pipe-bg);overflow:hidden;
}

/* 3-column update section — more room in 920px modal */
.update-3col{
  display:grid;grid-template-columns:1fr 1fr 1fr;
  gap:1px;background:var(--border);margin-bottom:18px;
}
.update-col{background:var(--surface);padding:14px 16px}
.ucol-title{
  font-size:9px;font-weight:800;text-transform:uppercase;
  letter-spacing:.08em;margin-bottom:8px;
  display:flex;align-items:center;gap:5px;
}
.ucol-dot{width:5px;height:5px;border-radius:50%;flex-shrink:0}
.ucol-list{list-style:none;display:flex;flex-direction:column;gap:6px}
.ucol-list li{
  font-size:12px;color:var(--text-2);
  display:flex;align-items:flex-start;gap:7px;line-height:1.45;
}
.ucol-list li::before{
  content:'';display:block;flex-shrink:0;
  width:5px;height:5px;border-radius:50%;
  background:currentColor;margin-top:5px;
}
.ucol-empty{font-size:11.5px;color:var(--text-3);font-style:italic}

/* Actions list */
.action-item{
  display:flex;gap:10px;align-items:flex-start;
  padding:10px 12px;
  border-left:3px solid var(--sw-orange);
  background:var(--sw-orange-wash);
  margin-bottom:8px;
}
.action-num{
  font-size:12px;font-weight:800;color:var(--sw-orange);
  flex-shrink:0;min-width:18px;text-align:right;
}
.action-text{font-size:12px;color:var(--text-1);line-height:1.5;flex:1}

/* ---- Modal stat bar (top of overview) ---- */
.modal-stat-bar{
  display:flex;gap:1px;background:var(--border);
  border:1px solid var(--border);margin-bottom:20px;
}
.modal-stat-tile{
  flex:1;background:var(--surface-2);
  padding:10px 14px;text-align:center;
}
.modal-stat-val{
  font-size:22px;font-weight:800;font-variant-numeric:tabular-nums;
  line-height:1;
}
.modal-stat-lbl{
  font-size:8px;font-weight:700;text-transform:uppercase;
  letter-spacing:.08em;color:var(--text-3);margin-top:3px;
}
.modal-stat-sub{font-size:10.5px;color:var(--text-2);margin-top:1px}

/* Source provenance dot */
.src-dot{
  display:inline-block;width:7px;height:7px;
  border-radius:50%;cursor:help;vertical-align:middle;
}

/* ---- Responsive ---- */
@media(max-width:900px){
  .page-body{padding:14px 12px 40px}
  .drawer{width:100vw}
  .update-3col{grid-template-columns:1fr}
  .update-col{border-bottom:1px solid var(--border)}
}
@media(max-width:600px){
  .release-grid{grid-template-columns:1fr}
  .kpi-row{flex-wrap:wrap}
  .kpi-tile{min-width:calc(50% - 1px)}
  .nav-prog{display:none}
  .nav-sep{display:none}
}
@media print{
  .nav{position:static;height:auto}
  .overlay,.drawer{display:none!important}
  .rel-card{page-break-inside:avoid;break-inside:avoid}
}

/* ---- Filter bar (above release grid) ---- */
.rh-filter-bar{
  display:flex;align-items:center;flex-wrap:wrap;
  gap:var(--sp-2);padding-bottom:var(--sp-4);
}
.rh-filter-group{display:flex;gap:6px;align-items:center}
.rh-filter-sep{
  width:1px;height:20px;background:var(--border);
  margin:0 var(--sp-1);flex-shrink:0;
}
.rh-filter-pill{
  font-family:"DM Sans",-apple-system,sans-serif;
  font-size:11px;font-weight:600;
  padding:4px 12px;cursor:pointer;
  border:1px solid var(--border);
  background:var(--surface);color:var(--text-2);
  transition:background .12s,color .12s,border-color .12s;
  white-space:nowrap;
}
.rh-filter-pill:hover{border-color:var(--sw-navy);color:var(--sw-navy)}
.rh-filter-pill.active{
  background:var(--sw-navy);color:#fff;border-color:var(--sw-navy);
}
.rh-filter-pill.active-red{
  background:oklch(0.50 0.18 22);color:#fff;
  border-color:oklch(0.50 0.18 22);
}
.rh-filter-pill.active-amber{
  background:oklch(0.55 0.14 68);color:#fff;
  border-color:oklch(0.55 0.14 68);
}
.rh-filter-pill.active-green{
  background:oklch(0.52 0.16 142);color:#fff;
  border-color:oklch(0.52 0.16 142);
}
.rh-filter-count{
  font-size:10px;color:var(--text-3);margin-left:auto;
  white-space:nowrap;
}

/* ---- Verdict band (card header) ---- */
.rh-verdict-band{
  padding:12px 14px 10px;
  border-radius:0;
  flex-shrink:0;
}
.rh-verdict-top{
  display:flex;align-items:center;gap:8px;flex-wrap:wrap;
  margin-bottom:6px;
}
.rh-verdict-label{
  font-size:15px;font-weight:800;
  color:oklch(1 0 0 / .95);
  letter-spacing:.01em;
}
.rh-drivers{
  display:flex;flex-wrap:wrap;gap:5px;min-height:16px;
}
.rh-driver-chip{
  font-size:10px;font-weight:500;
  padding:2px 8px;
  background:oklch(1 0 0 / .18);
  color:oklch(1 0 0 / .92);
  white-space:nowrap;
}
.rh-why-explanation{
  font-size:13px;line-height:1.6;color:var(--text-2);
  margin:6px 0 0;max-width:680px;
}

/* ---- Card body section (name + bar + stats) ---- */
.card-body-section{
  padding:10px 14px 0;
}
.card-body-section .card-rel-name{
  font-size:13px;font-weight:700;color:var(--text-1);
  margin-bottom:8px;
}
.card-body-section .pipeline-bar-wrap{
  padding:0 0 6px;
}

/* Remove left border on cards (verdict band replaces it) */
.rel-card{border-left-width:1px}

/* ---- Milestone strip (below stats, above footer) ---- */
.rh-milestone-strip{
  padding:8px 14px 4px;
  border-top:1px solid var(--border);
  display:flex;flex-direction:column;gap:4px;
  flex:1;
}
.rh-milestone-row{
  display:flex;align-items:baseline;justify-content:space-between;
  gap:8px;font-size:11px;color:var(--text-2);line-height:1.4;
}
.rh-milestone-row span:first-child{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rh-milestone-row span:last-child{font-size:10px;color:var(--text-3);white-space:nowrap;flex-shrink:0;font-family:"DM Mono",monospace}
.rh-milestone-overdue{
  color:var(--s-crit);font-weight:600;
}
.rh-milestone-overdue span:last-child{color:var(--s-crit)}

/* Trend arrow in stat val */
.trend-arrow{font-size:12px;font-weight:700;margin-left:2px}
.stat-unit{font-size:11px;color:var(--text-3)}
"""


# ---------------------------------------------------------------------------
# JavaScript (module-level string — no f-string escaping required)
# ---------------------------------------------------------------------------

_JS = r"""
/* ---- HTML escape utility ---- */
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

/* ---- Health config ---- */
const HEALTH_MAP = {
  red:   { bg: '#d03b3b', verdictBg: 'oklch(0.50 0.18 22)',  label: 'At Risk'     },
  amber: { bg: '#fab219', verdictBg: 'oklch(0.58 0.14 68)',  label: 'Caution'     },
  green: { bg: '#0ca30c', verdictBg: 'oklch(0.52 0.16 142)', label: 'On Track'    },
  blue:  { bg: '#8796A9', verdictBg: 'oklch(0.50 0.10 240)', label: 'Watch'       },
};
function healthInfo(code) { return HEALTH_MAP[code] || HEALTH_MAP.blue; }

function healthChipHTML(rd) {
  const h = healthInfo(rd.health_code);
  return `<span class="health-chip" style="background:${h.bg}">${esc(h.label)}</span>`;
}

/* ---- Source provenance dot ---- */
function srcDot(src) {
  const MAP = {
    'ai_cli':        ['#8796A9', 'AI-synthesized · Claude CLI'],
    'ai':            ['#8796A9', 'AI-synthesized · Claude SDK'],
    'ai_cached':     ['#8796A9', 'AI-synthesized · cached'],
    'deterministic': ['#5878B8', 'Rules-based · pipeline data'],
    'failed':        ['#EA7324', 'AI unavailable · rules-based'],
    'unavailable':   ['#EA7324', 'AI unavailable · rules-based'],
    'disabled':      ['#5878B8', 'Rules-based · AI disabled'],
  };
  const [color, tip] = MAP[src] || ['#8796A9', src || 'unknown'];
  return `<span class="src-dot" style="background:${color}" title="${esc(tip)}"></span>`;
}

/* ---- Pipeline bar ---- */
function pipelineBarHTML(rd, compact) {
  const total = Math.max(rd.feat_total, 1);
  const segs = [
    [rd.feat_done  / total * 100, 'var(--pipe-done)',  rd.feat_done,  'Done'],
    [rd.feat_late  / total * 100, 'var(--pipe-late)',  rd.feat_late,  'Late Stage'],
    [rd.feat_mid   / total * 100, 'var(--pipe-mid)',   rd.feat_mid,   'Mid Stage'],
    [rd.feat_early / total * 100, 'var(--pipe-early)', rd.feat_early, 'Early Stage'],
  ];

  let bars = '';
  let first = true;
  for (const [pct, bg, count] of segs) {
    if (pct <= 0) continue;
    if (!first) bars += '<div class="pipe-gap"></div>';
    bars += `<div class="pipe-seg" style="width:${pct.toFixed(2)}%;background:${bg}"></div>`;
    first = false;
  }

  const trackClass = compact ? 'pipeline-bar-track' : 'drawer-pipe-track';
  const wrapClass  = compact ? 'pipeline-bar-wrap'   : 'drawer-pipe-wrap';

  const legendItems = segs
    .filter(([, , count]) => count > 0)
    .map(([, bg, count, label]) =>
      `<span class="pipe-leg-item"><span class="pipe-swatch" style="background:${bg}"></span>${esc(label)} (${count})</span>`
    ).join('');

  const featCount = rd.feat_total > 0
    ? `<span class="pipe-feat-count">${rd.feat_done} of ${rd.feat_total} features (${Math.round(rd.feat_pct)}%)</span>`
    : '';

  return `<div class="${wrapClass}">
    <div class="${trackClass}">${bars}</div>
    <div class="pipe-legend">
      <div class="pipe-legend-items">${legendItems}</div>
      ${featCount}
    </div>
  </div>`;
}

/* ---- Filter state + filter bar ---- */
const CURRENT_YEAR = new Date().getFullYear();
let filterState = {
  activeOnly:     true,   // hide release_year < CURRENT_YEAR
  hideNotStarted: true,   // hide release_state === "not_started"
  healthCodes:    null,   // null = all; Set of codes to show
};

function applyFilters() {
  let list = RELEASES;
  if (filterState.activeOnly) {
    list = list.filter(r => (r.release_year || CURRENT_YEAR) >= CURRENT_YEAR);
  }
  if (filterState.hideNotStarted) {
    list = list.filter(r => r.release_state !== 'not_started');
  }
  if (filterState.healthCodes) {
    list = list.filter(r => filterState.healthCodes.has(r.health_code));
  }
  renderGrid(list);
  refreshFilterBar();
}

function refreshFilterBar() {
  const countEl = document.getElementById('rh-filter-count');
  if (countEl) {
    const total = RELEASES.length;
    let visible = RELEASES;
    if (filterState.activeOnly)     visible = visible.filter(r => (r.release_year || CURRENT_YEAR) >= CURRENT_YEAR);
    if (filterState.hideNotStarted) visible = visible.filter(r => r.release_state !== 'not_started');
    if (filterState.healthCodes)    visible = visible.filter(r => filterState.healthCodes.has(r.health_code));
    countEl.textContent = visible.length === total
      ? `${total} releases`
      : `${visible.length} of ${total} releases`;
  }
  // Sync pill states
  document.querySelectorAll('.rh-filter-pill[data-key]').forEach(btn => {
    const key = btn.dataset.key;
    const val = btn.dataset.val;
    if (key === 'activeOnly') {
      btn.classList.toggle('active', filterState.activeOnly);
    } else if (key === 'hideNotStarted') {
      btn.classList.toggle('active', filterState.hideNotStarted);
    } else if (key === 'health') {
      const isActive = !filterState.healthCodes || filterState.healthCodes.has(val);
      btn.classList.toggle('active-' + val, isActive);
      btn.classList.toggle('active', false);
    }
  });
}

function renderFilterBar() {
  const bar = document.getElementById('filter-bar');
  if (!bar) return;

  // Build unique health codes present in data
  const healthCodes = [...new Set(RELEASES.map(r => r.health_code))];
  const healthLabels = { red: 'At Risk', amber: 'Caution', green: 'On Track', blue: 'Watch' };

  const healthPills = healthCodes.map(code =>
    `<button class="rh-filter-pill active-${code}" data-key="health" data-val="${code}"
      onclick="toggleHealthFilter('${code}')">${healthLabels[code] || code}</button>`
  ).join('');

  bar.innerHTML = `
    <div class="rh-filter-group">
      <button class="rh-filter-pill active" data-key="activeOnly"
        onclick="toggleBoolFilter('activeOnly')">Active Only</button>
      <button class="rh-filter-pill active" data-key="hideNotStarted"
        onclick="toggleBoolFilter('hideNotStarted')">Hide Not Started</button>
    </div>
    <div class="rh-filter-sep"></div>
    <div class="rh-filter-group">${healthPills}</div>
    <span class="rh-filter-count" id="rh-filter-count"></span>
  `;
  refreshFilterBar();
}

function toggleBoolFilter(key) {
  filterState[key] = !filterState[key];
  applyFilters();
}

function toggleHealthFilter(code) {
  if (!filterState.healthCodes) {
    // All were selected — deselect all except this one
    const allCodes = [...new Set(RELEASES.map(r => r.health_code))];
    filterState.healthCodes = new Set(allCodes.filter(c => c !== code));
  } else if (filterState.healthCodes.has(code)) {
    filterState.healthCodes.delete(code);
    if (filterState.healthCodes.size === 0) filterState.healthCodes = null; // all off → reset to all on
  } else {
    filterState.healthCodes.add(code);
    const allCodes = [...new Set(RELEASES.map(r => r.health_code))];
    if (filterState.healthCodes.size === allCodes.length) filterState.healthCodes = null; // all on → null
  }
  applyFilters();
}

/* ---- Release card ---- */
function renderCard(rd, idx) {
  const h = healthInfo(rd.health_code);
  const ntBadge    = rd.near_term ? '<span class="near-term-badge">NOW</span>' : '';
  const driftBadge = rd.sentinel && rd.sentinel.length
    ? `<span class="sentinel-badge" title="${esc(rd.sentinel[0].message)}">⚠ Timing</span>` : '';

  // Verdict band: health label + driver chips (or why_status explanation when available)
  const whyExplanation = rd.why_status && rd.why_status.explanation
    ? rd.why_status.explanation : null;
  const drivers = whyExplanation
    ? `<p class="rh-why-explanation">${esc(whyExplanation)}</p>`
    : (rd.health_drivers || []).map(d => `<span class="rh-driver-chip">${esc(d)}</span>`).join('');

  // Stats coloring
  const bugColor  = rd.bugs_crit >= 3 ? 'var(--s-crit)' : rd.bugs_open > 10  ? 'var(--s-warn)' : 'var(--text-1)';
  const raidColor = rd.raid_esc  >= 1 ? 'var(--s-crit)' : rd.raid_open > 10  ? 'var(--s-warn)' : 'var(--text-1)';
  const trendMap  = { accelerating:'↑', progressing:'↑', flat:'→', stalling:'↓', decelerating:'↓' };
  const trendArrow = trendMap[rd.ipp_trend] || '';
  const trendColor = (rd.ipp_trend === 'decelerating' || rd.ipp_trend === 'stalling')
    ? 'var(--s-warn)' : (rd.ipp_trend === 'accelerating' || rd.ipp_trend === 'progressing')
    ? 'var(--s-good)' : 'var(--text-3)';

  // Milestone strip
  const overdueRow = rd.overdue_count > 0
    ? `<div class="rh-milestone-row rh-milestone-overdue">
        <span>⚠ ${rd.overdue_count} overdue milestone${rd.overdue_count > 1 ? 's' : ''}</span>
        <span></span>
       </div>` : '';
  const msRows = (rd.next_milestones || []).map(m =>
    `<div class="rh-milestone-row">
      <span>→ ${esc(m.activity)}</span>
      <span>${m.end_date ? esc(m.end_date) : ''}</span>
    </div>`
  ).join('');
  const milestoneStrip = (overdueRow || msRows)
    ? `<div class="rh-milestone-strip">${overdueRow}${msRows}</div>` : '';

  return `<div class="rel-card"
      onclick="openDrawer(${idx})"
      role="button" tabindex="0"
      onkeydown="if(event.key==='Enter'||event.key===' ')openDrawer(${idx})"
      data-health="${esc(rd.health_code)}" data-state="${esc(rd.release_state || 'active')}" data-year="${rd.release_year || CURRENT_YEAR}">
    <div class="rh-verdict-band" style="background:${h.verdictBg}">
      <div class="rh-verdict-top">
        <span class="rh-verdict-label">${esc(rd.health_label)}</span>
        ${ntBadge}${driftBadge}
      </div>
      <div class="rh-drivers">${drivers}</div>
    </div>
    <div class="card-body-section">
      <div class="card-rel-name">${esc(rd.release)}</div>
      ${pipelineBarHTML(rd, true)}
      <div class="card-stats">
        <div class="stat-cell">
          <div class="stat-val">${Math.round(rd.ipp_pct)}<span class="stat-unit">%</span><span class="trend-arrow" style="color:${trendColor}">${trendArrow}</span></div>
          <div class="stat-lbl">IPP</div>
        </div>
        <div class="stat-cell">
          <div class="stat-val" style="color:${bugColor}">${rd.bugs_open}</div>
          <div class="stat-lbl">Bugs</div>
        </div>
        <div class="stat-cell">
          <div class="stat-val" style="color:${raidColor}">${rd.raid_open}</div>
          <div class="stat-lbl">RAID</div>
        </div>
      </div>
    </div>
    ${milestoneStrip}
    <div class="card-footer">
      <a href="#" onclick="event.preventDefault();openDrawer(${idx})">View details &rarr;</a>
    </div>
  </div>`;
}

/* ---- Drawer tab content renderers ---- */
function renderDrawerOverview(rd) {
  // Sentinel drift warning banner (shown if this release has unacknowledged warnings)
  const sentinelBanner = (rd.sentinel && rd.sentinel.length > 0)
    ? `<div class="sentinel-banner">
        ${rd.sentinel.map(w => `
          <div class="sentinel-row">
            <span class="sentinel-icon">${w.severity === 'critical' ? '🔴' : '🟡'}</span>
            <div class="sentinel-body">
              <div class="sentinel-msg">${esc(w.message)}</div>
              <div class="sentinel-action">Action: ${esc(w.action)}</div>
            </div>
          </div>`).join('')}
      </div>`
    : '';

  // Stat bar
  const bugColor  = rd.bugs_crit  >= 3 ? 'var(--s-crit)' : rd.bugs_open  > 8 ? 'var(--s-warn)' : 'var(--text-1)';
  const raidColor = rd.raid_esc   >= 1 ? 'var(--s-crit)' : rd.raid_open  > 3 ? 'var(--s-warn)' : 'var(--text-1)';
  const featColor = rd.feat_pct   < 25 ? 'var(--s-crit)' : rd.feat_pct   < 60 ? 'var(--s-warn)' : 'var(--s-good)';
  const ippColor  = rd.ipp_pct    < 50 ? 'var(--s-crit)' : rd.ipp_pct    < 80 ? 'var(--s-warn)' : 'var(--s-good)';
  const statBar = `<div class="modal-stat-bar">
    <div class="modal-stat-tile">
      <div class="modal-stat-val" style="color:${ippColor}">${Math.round(rd.ipp_pct)}<span style="font-size:13px">%</span></div>
      <div class="modal-stat-lbl">IPP Complete</div>
    </div>
    <div class="modal-stat-tile">
      <div class="modal-stat-val" style="color:${featColor}">${Math.round(rd.feat_pct)}<span style="font-size:13px">%</span></div>
      <div class="modal-stat-lbl">Feature Delivery</div>
      <div class="modal-stat-sub">${rd.feat_done} of ${rd.feat_total} done</div>
    </div>
    <div class="modal-stat-tile">
      <div class="modal-stat-val" style="color:${bugColor}">${rd.bugs_open}</div>
      <div class="modal-stat-lbl">Open Defects</div>
      <div class="modal-stat-sub">${rd.bugs_crit} critical</div>
    </div>
    <div class="modal-stat-tile">
      <div class="modal-stat-val" style="color:${raidColor}">${rd.raid_open}</div>
      <div class="modal-stat-lbl">RAID Open</div>
      <div class="modal-stat-sub">${rd.raid_esc} escalated</div>
    </div>
    <div class="modal-stat-tile">
      <div class="modal-stat-val">${rd.cr_open}</div>
      <div class="modal-stat-lbl">Open CRs</div>
    </div>
  </div>`;

  // What This Means — prominent full-width
  const wtmHTML = rd.wtm
    ? `<div class="wtm-box">
        <div class="wtm-eyebrow">What This Means</div>
        <div class="wtm-text">${esc(rd.wtm)}</div>
        <div class="wtm-src-row">${srcDot(rd.wtm_src)}&nbsp;${esc(rd.wtm_src === 'ai_cli' ? 'AI-generated narrative' : rd.wtm_src === 'ai_cached' ? 'AI narrative (cached)' : rd.wtm_src || 'deterministic')}</div>
      </div>`
    : `<div class="wtm-box" style="background:var(--surface-2);border-left-color:var(--border-strong)">
        <div class="wtm-eyebrow" style="color:var(--text-3)">What This Means</div>
        <div class="wtm-text" style="color:var(--text-3);font-style:italic">Run with --narrative flag to generate AI executive summary for this release.</div>
      </div>`;

  const pipeHTML = `<div class="drawer-pipe-wrap">
    <div class="drawer-pipe-label">Feature Pipeline &mdash; ${rd.feat_total} Total</div>
    ${pipelineBarHTML(rd, false)}
  </div>`;

  function col(items, dotColor, emptyText) {
    if (!items || items.length === 0)
      return `<span class="ucol-empty">${esc(emptyText)}</span>`;
    return `<ul class="ucol-list" style="color:${dotColor}">
      ${items.map(t => `<li style="color:var(--text-2)">${esc(t)}</li>`).join('')}
    </ul>`;
  }

  const update3col = `<div class="update-3col">
    <div class="update-col">
      <div class="ucol-title" style="color:var(--s-good)">
        <span class="ucol-dot" style="background:var(--s-good)"></span>Completed This Period
      </div>
      ${col(rd.accomplished, 'var(--s-good)', 'No completions recorded this period')}
    </div>
    <div class="update-col">
      <div class="ucol-title" style="color:var(--sw-navy)">
        <span class="ucol-dot" style="background:var(--sw-navy)"></span>In Progress / Completing Soon
      </div>
      ${col(rd.coming_soon, 'var(--sw-navy)', 'No near-completion items identified')}
    </div>
    <div class="update-col">
      <div class="ucol-title" style="color:var(--s-crit)">
        <span class="ucol-dot" style="background:var(--s-crit)"></span>At Risk / Monitoring
      </div>
      ${col(rd.at_risk, 'var(--s-crit)', 'No at-risk milestones')}
    </div>
  </div>`;

  return sentinelBanner + statBar + wtmHTML + pipeHTML + update3col;
}

function renderDrawerActions(rd) {
  if (!rd.actions || rd.actions.length === 0)
    return '<p style="font-size:12px;color:var(--text-3)">No actions recorded for this release.</p>';
  return rd.actions.map((a, i) =>
    `<div class="action-item">
      <span class="action-num">${i + 1}</span>
      <span class="action-text">${esc(a)}</span>
    </div>`
  ).join('');
}

function renderDrawerActivity(rd) {
  const rows = rd.milestones || [];
  if (!rows.length) {
    return '<p style="font-size:12px;color:var(--text-3)">No milestone detail available for this release.</p>';
  }
  const trs = rows.map(m => `<tr>
    <td>${esc(m.activity)}${m.overdue ? ' <span style="color:var(--s-crit);font-weight:700;font-size:9px;text-transform:uppercase;letter-spacing:.03em">&nbsp;OVERDUE</span>' : ''}</td>
    <td style="white-space:nowrap">${esc(m.end_date)}</td>
    <td>${esc(m.team)}</td>
    <td>${esc(m.workstream)}</td>
    <td>${esc(m.status)}</td>
  </tr>`).join('');
  const capNote = rows.length >= 30
    ? '<div style="font-size:10px;color:var(--text-3);margin-top:8px">Showing top 30 milestones (overdue first).</div>' : '';
  return `<div style="overflow-x:auto">
    <table class="pi-table">
      <thead><tr><th>Activity</th><th>Due</th><th>Team</th><th>Workstream</th><th>Status</th></tr></thead>
      <tbody>${trs}</tbody>
    </table>
  </div>${capNote}`;
}

/* ---- Drawer open / close / tab ---- */
let _curIdx = -1;
const _tabRenderers = [renderDrawerOverview, renderDrawerActions, renderDrawerActivity];

function openDrawer(idx) {
  _curIdx = idx;
  const rd = RELEASES[idx];

  document.getElementById('dr-rel-name').textContent = rd.release;
  document.getElementById('dr-fix-ver').textContent  = rd.fix_ver ? 'Fix Version: ' + rd.fix_ver : '';
  document.getElementById('dr-chip').innerHTML = healthChipHTML(rd);

  setTab(0);

  document.getElementById('overlay').classList.add('open');
  document.getElementById('drawer').classList.add('open');
  document.body.style.overflow = 'hidden';
}

function closeDrawer() {
  document.getElementById('overlay').classList.remove('open');
  document.getElementById('drawer').classList.remove('open');
  document.body.style.overflow = '';
  _curIdx = -1;
}

function handleOverlayClick(e) {
  if (e.target === document.getElementById('overlay')) closeDrawer();
}

function setTab(n) {
  [0, 1, 2].forEach(i => {
    const t = document.getElementById('tab-' + i);
    if (t) t.classList.toggle('active', i === n);
  });
  if (_curIdx < 0) return;
  document.getElementById('drawer-body').innerHTML = _tabRenderers[n](RELEASES[_curIdx]);
}

/* ---- Top-level renderers ---- */
function renderKPIRow() {
  const m = META;
  const tiles = [
    { val: m.n_risk,    label: 'At Risk',       color: 'var(--s-crit)',  sub: 'releases at risk'  },
    { val: m.n_caution, label: 'Caution',        color: 'var(--s-warn)',  sub: 'releases in caution' },
    { val: m.feat_done + '​/​' + m.feat_total,
                        label: 'Features Done',  color: 'var(--sw-navy)', sub: m.feat_pct + '% complete' },
    { val: m.bugs_open, label: 'Open Defects',   color: 'var(--text-1)', sub: m.bugs_crit + ' critical'  },
  ];
  document.getElementById('kpi-row').innerHTML = tiles.map(t =>
    `<div class="kpi-tile">
      <div class="kpi-val" style="color:${t.color}">${esc(String(t.val))}</div>
      <div class="kpi-label">${esc(t.label)}</div>
      <div class="kpi-sub">${esc(t.sub)}</div>
    </div>`
  ).join('');
}

function renderKeyItems() {
  const badge = document.getElementById('ki-badge');
  const list  = document.getElementById('ki-list');
  const n = KEY_ITEMS.length;
  badge.textContent = n + ' item' + (n !== 1 ? 's' : '') + ' · PM Review Pending';
  list.innerHTML = KEY_ITEMS.map(item =>
    `<li><span class="ki-bullet-text">${esc(item.text)}</span>${item.release
      ? `<span class="ki-rel-tag">${esc(item.release)}</span>` : ''}</li>`
  ).join('');
}

function renderGrid(releases) {
  const list = releases || RELEASES;
  document.getElementById('release-grid').innerHTML =
    list.map((rd, i) => renderCard(rd, i)).join('');
}

/* ---- Initialise ---- */
function init() {
  document.getElementById('nav-prog').textContent = META.prog + ' · ' + META.eng;
  document.getElementById('nav-date').textContent = (META.gen_at || '').slice(0, 10);
  if (META.narrative_on) {
    document.getElementById('nav-ai-badge').style.display = '';
  }
  renderKPIRow();
  renderKeyItems();
  renderFilterBar();
  applyFilters();
}

document.addEventListener('DOMContentLoaded', init);
document.addEventListener('keydown', function(e) {
  if (e.key === 'Escape') closeDrawer();
});
"""


# ---------------------------------------------------------------------------
# HTML: full document (JSON data injection + JS rendering)
# ---------------------------------------------------------------------------

def _render_hub(all_rd, cfg, gen_at, narrative_on):
    prog = cfg["engagement"]["program_name"]
    eng  = cfg["engagement"]["engagement_label"]

    # Program-level stats
    n_risk        = sum(1 for rd in all_rd if rd["health_color"] == "red")
    n_caution     = sum(1 for rd in all_rd if rd["health_color"] == "amber")
    total_feat_done = sum(rd["pr"]["feat_done"]  for rd in all_rd)
    total_feat      = sum(rd["pr"]["feat_total"] for rd in all_rd)
    total_bugs      = sum(rd["pr"]["bugs_open"]  for rd in all_rd)
    total_p1        = sum(rd["pr"]["bugs_crit"]  for rd in all_rd)
    feat_pct        = round(total_feat_done / total_feat * 100) if total_feat > 0 else 0

    # Serialize data for JS injection
    releases_js  = json.dumps([_rd_to_js(rd) for rd in all_rd], ensure_ascii=False)
    key_items_js = json.dumps(_key_items(all_rd), ensure_ascii=False)
    meta_js = json.dumps({
        "prog":         prog,
        "eng":          eng,
        "gen_at":       gen_at,
        "narrative_on": narrative_on,
        "n_risk":       n_risk,
        "n_caution":    n_caution,
        "feat_done":    total_feat_done,
        "feat_total":   total_feat,
        "feat_pct":     feat_pct,
        "bugs_open":    total_bugs,
        "bugs_crit":    total_p1,
    }, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>BIOS Release Status Hub — {_esc(prog)}</title>
{_FONTS_LINK}
<style>{_CSS_BASE + _CSS_COMPONENTS + _CSS_PI_SHIM + _CSS}</style>
</head>
<body>

<!-- Data injection -->
<script>
const RELEASES  = {releases_js};
const KEY_ITEMS = {key_items_js};
const META      = {meta_js};
</script>

<!-- Fixed nav -->
<nav class="nav">
  <span class="nav-prog" id="nav-prog"></span>
  <span class="nav-sep">/</span>
  <span class="nav-title">Release Status Hub</span>
  <span class="nav-date" id="nav-date"></span>
  <span class="nav-ai-badge" id="nav-ai-badge" style="display:none">AI Narrative</span>
</nav>

<!-- Overlay + Modal (nested so flex centering works) -->
<div class="overlay" id="overlay" onclick="handleOverlayClick(event)">
  <div class="drawer" id="drawer" role="dialog" aria-modal="true" aria-label="Release detail" onclick="event.stopPropagation()">
    <div class="drawer-header">
      <div class="drawer-title-col">
        <div class="drawer-rel-name" id="dr-rel-name"></div>
        <div class="drawer-fix-ver" id="dr-fix-ver"></div>
      </div>
      <div class="drawer-chip-wrap" id="dr-chip"></div>
      <button class="drawer-close" onclick="closeDrawer()" aria-label="Close">&times;</button>
    </div>
    <div class="drawer-tabs">
      <div class="drawer-tab active" id="tab-0" onclick="setTab(0)">Overview</div>
      <div class="drawer-tab"        id="tab-1" onclick="setTab(1)">Actions</div>
      <div class="drawer-tab"        id="tab-2" onclick="setTab(2)">Activity Log</div>
    </div>
    <div class="drawer-body" id="drawer-body"></div>
  </div>
</div>

<!-- Page -->
<div class="page-body">

  <!-- Key Items to Know -->
  <div class="ki-card">
    <div class="ki-header">
      <span class="ki-title">Key Items to Know</span>
      <span class="ki-badge" id="ki-badge">Loading&hellip;</span>
      <span class="ki-edit">Edit &amp; Confirm</span>
    </div>
    <ul class="ki-list" id="ki-list"></ul>
  </div>

  <!-- Program KPI row -->
  <div class="kpi-row" id="kpi-row"></div>

  <!-- Filter bar -->
  <div id="filter-bar" class="rh-filter-bar"></div>

  <!-- Release grid -->
  <div class="release-grid" id="release-grid"></div>

</div>

<script>
{_JS}
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root",      default=None)
    parser.add_argument("--narrative", action="store_true")
    parser.add_argument("--dry-run",   action="store_true")
    args = parser.parse_args()

    root     = _find_root(args.root)
    why_status_map = _load_why_status(root)
    cfg_path = root/"exec_report"/"config"/"exec_report_config.json"
    if not cfg_path.exists():
        print(f"[error] Config not found: {cfg_path}", file=sys.stderr)
        return 1
    cfg = _json(cfg_path)

    paths    = _P(root, cfg)
    pages    = paths.pages()
    pages.mkdir(parents=True, exist_ok=True)
    tok      = cfg["sources"]["ss_consumer_token"]
    stamp    = _stamp()
    gen_at   = _now()

    active           = cfg["active_releases"]["include"]
    near_set         = set(cfg["active_releases"]["near_term"])
    display_overrides = cfg["active_releases"].get("display_name_overrides", {})

    # Load shared CSVs
    rn_rows  = _csv(paths.ss("ss_ipp_release_readiness"))
    mn_rows  = _csv(paths.ss("ss_ipp_release_momentum"))
    ql_rows  = _csv(paths.cs("cross_source_qualification"))
    pr_rows  = _csv(paths.cs("cs_jira_release_pressure"))
    ms_rows  = _csv(paths.cs("gap_review_milestones"))

    cache, cache_path = _load_cache(pages)
    db_path = _find_db(paths.root)
    if db_path:
        print(f"  [db] Found reporting DB: {db_path}")

    # Load meeting notes (rolling 14 days) — optional, enriches AI narrative
    all_meeting_notes = _load_meeting_notes(paths)
    if all_meeting_notes:
        print(f"  [notes] Loaded {len(all_meeting_notes)} meetings from rolling_14days.json")

    # Load release sentinel warnings (optional — generated by release_sentinel.py)
    sentinel_warnings = _load_sentinel_warnings(pages)
    if sentinel_warnings:
        crit = sum(1 for w in sentinel_warnings if w.get("severity") == "critical")
        warn = sum(1 for w in sentinel_warnings if w.get("severity") == "warning")
        if crit or warn:
            print(f"  [sentinel] ⚠ {crit} critical / {warn} warning(s) loaded — will surface in hub")

    all_rd = []
    for rel in active:
        print(f"  {rel}")
        rn = _get_readiness(rn_rows, rel)
        mn = _get_momentum(mn_rows,  rel)
        ql = _get_qual(ql_rows,      rel)
        pr = _get_pressure(pr_rows,  rel)
        ms = _get_milestones(ms_rows, rel)
        # Overdue-first, then soonest-due — capped for drawer render performance.
        ms_detail = sorted(ms, key=lambda x: (0 if x["overdue"] else 1, x["end_date"]))[:30]

        ipp_pct = mn["pct"] if mn["pct"] > 0 else rn["pct"]
        mn_merged = {**mn, "pct": ipp_pct}
        hl, hc = _health(ql["signal"], ipp_pct, mn["trend"],
                          rn["overdue"], pr["raid_esc"], pr["bugs_crit"])

        # Deterministic update as baseline
        upd = _build_update(rel, ms, {"pct":ipp_pct}, mn_merged, ql, pr)

        rel_sentinel = _sentinel_for_release(sentinel_warnings, rel)

        rd = dict(
            release=rel,                                       # IPP key (Smartsheet name)
            display=display_overrides.get(rel, rel),           # human-facing label (may differ after JIRA renames)
            near_term=(rel in near_set),
            health_label=hl, health_color=hc,
            ipp=mn_merged, gap=ql, pr=pr, rn=rn, update=upd,
            wtm="", wtm_src="disabled",
            sentinel=rel_sentinel,                             # list of drift warnings for this release
            milestones_detail=ms_detail,                       # real Activity Log rows (was a placeholder)
        )
        rd["why_status"] = why_status_map.get(rel, {})

        if args.narrative and not args.dry_run:
            # Load JIRA item names from DB for richer AI context
            db_ctx = _get_db_context(db_path, ql.get("fix_ver",""), limit=20)
            (acc, soon, risk, acts, wtm), src = _ai_update(
                rel, {"pct":ipp_pct}, mn_merged, ql, pr, upd, db_ctx, cfg, cache,
                mn_ctx=all_meeting_notes,
            )
            # AI output falls back to deterministic if AI failed
            if acc is not None:
                upd = dict(accomplished=acc, coming_soon=soon,
                           at_risk=risk, actions=acts)
                rd["update"] = upd
            rd["wtm"], rd["wtm_src"] = wtm or "", src
        elif not args.narrative:
            # Build a deterministic 2-sentence summary
            feat_word = f"{pr['feat_done']} of {pr['feat_total']}" if pr["feat_total"] else "—"
            vel_word = mn["trend"] if mn["trend"] != "flat" else "holding steady"
            sent1 = (
                f"{rel} milestone completion stands at {ipp_pct:.0f}% with "
                f"{feat_word} features closed to Done ({pr['feat_pct']:.0f}%); "
                f"delivery velocity is {vel_word}."
            )
            sent2 = upd["actions"][0] if upd["actions"] else "Maintain current execution cadence."
            rd["wtm"] = f"{sent1} {sent2}"
            rd["wtm_src"] = "deterministic"

        if args.dry_run:
            print(f"    {hl} | IPP {ipp_pct:.0f}% | JIRA {ql['jira_pct']:.0f}% | done={len(upd['accomplished'])} risk={len(upd['at_risk'])}")
        else:
            all_rd.append(rd)

    if args.dry_run:
        print("  Dry run complete.")
        return 0

    _save_cache(cache, cache_path)

    html = _render_hub(all_rd, cfg, gen_at, args.narrative)
    for fname in (f"release_hub_{tok}_{stamp}.html", f"release_hub_{tok}_latest.html"):
        with open(pages / fname, "w", encoding="utf-8") as fh:
            fh.write(html)
    print(f"\n  -> {pages / f'release_hub_{tok}_latest.html'}")
    print(f"  {len(all_rd)} releases. {len(html)//1024}KB output.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
