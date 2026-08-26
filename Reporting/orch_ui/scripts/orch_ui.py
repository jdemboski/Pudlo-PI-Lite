"""orch_ui.py — Orchestrator web UI generator.

Reads run log JSON files from orchestrator/logs/ and produces a
self-contained HTML dashboard showing step statuses, durations, error
messages, and a history of recent runs.

No server required — data is embedded as JSON in the HTML at generation time.
Refresh by re-running this script (or letting the orchestrator run it
automatically as the final pipeline step).

Features
--------
- Run history sidebar — click any run to see its step breakdown
- Step cards with status stripe, duration bar, and inline error text
- Overall run badge (OK / FAILED / DRY-RUN)
- "Copy Command" panel with ready-to-paste PowerShell commands
- Empty-state demo data when no real logs exist yet
- Light/dark theme-aware

CLI
---
    python orch_ui.py --root <Reporting/>
    python orch_ui.py --root <Reporting/> --output <path.html>
    python orch_ui.py --root <Reporting/> --limit 10
    python orch_ui.py --root <Reporting/> --demo   # force demo mode
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from datetime import datetime, timezone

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

# Token-alias shim: maps orch_ui legacy CSS vars to --pi-* tokens.
# Referenced via __CSS_SHARED__ in the HTML template.
_CSS_PI_SHIM = """
:root {
  --bg:            var(--pi-bg);
  --surface:       var(--pi-surface);
  --surface2:      var(--pi-surface-2);
  --border:        var(--pi-border);
  --text:          var(--pi-text);
  --text-muted:    var(--pi-text-muted);
  --accent:        var(--pi-accent);
  --header-bg:     var(--pi-chrome-bg);
  --header-text:   var(--pi-chrome-text);
  --sidebar-bg:    var(--pi-surface-2);
  --ok-bg:         var(--pi-success-dim);  --ok-text:   var(--pi-success-text);  --ok-stripe:   var(--pi-success);
  --fail-bg:       var(--pi-danger-dim);   --fail-text: var(--pi-danger-text);   --fail-stripe: var(--pi-danger);
  --skip-bg:       var(--pi-surface-2);    --skip-text: var(--pi-text-muted);    --skip-stripe: var(--pi-border-strong);
  --dry-bg:        var(--pi-accent-dim);   --dry-text:  var(--pi-accent-text);   --dry-stripe:  var(--pi-accent);
  --bar-max:       var(--pi-accent);
  --badge-ok-bg:   var(--pi-success-dim);  --badge-ok-text:   var(--pi-success-text);
  --badge-fail-bg: var(--pi-danger-dim);   --badge-fail-text: var(--pi-danger-text);
  --badge-skip-bg: var(--pi-surface-2);    --badge-skip-text: var(--pi-text-muted);
  --badge-dry-bg:  var(--pi-accent-dim);   --badge-dry-text:  var(--pi-accent-text);
  --cmd-bg:        var(--pi-chrome-bg);    --cmd-text:        oklch(0.65 0.12 220);
}
"""


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_LOG_DIR_NAME    = os.path.join("orchestrator", "logs")
_CONFIG_PATH     = os.path.join("orchestrator", "config", "orchestrator_config.json")
_RUN_PIPELINE_PS = "run_pipeline.ps1"

_STATUS_OK      = "OK"
_STATUS_FAILED  = "FAILED"
_STATUS_SKIPPED = "SKIPPED"
_STATUS_DRYRUN  = "DRY-RUN"


# ---------------------------------------------------------------------------
# Demo fixture — shown when no real logs exist
# ---------------------------------------------------------------------------

_DEMO_STEPS_OK = [
    {"id": "jira",             "label": "JIRA Pipeline",              "status": "OK",      "exit_code": 0,    "duration_s": 14.2, "command": "python JIRA/scripts/jira_pipeline.py",         "message": ""},
    {"id": "ss_extract",       "label": "Smartsheet API Extract",     "status": "OK",      "exit_code": 0,    "duration_s": 8.7,  "command": "python Smartsheet/scripts/ss_api_extract.py",   "message": ""},
    {"id": "ss_pipeline",      "label": "Smartsheet Pipeline",        "status": "OK",      "exit_code": 0,    "duration_s": 5.1,  "command": "python Smartsheet/scripts/ss_pipeline.py",      "message": ""},
    {"id": "cs_jira_enrichment","label": "JIRA Cross-Source Enrichment","status": "OK",   "exit_code": 0,    "duration_s": 3.4,  "command": "python cross_source/scripts/cs_jira_enrichment.py","message": ""},
    {"id": "ss_momentum",      "label": "Release Momentum Tracking",  "status": "OK",      "exit_code": 0,    "duration_s": 2.9,  "command": "python Smartsheet/scripts/ss_momentum.py",      "message": ""},
    {"id": "ss_owner_risk",    "label": "Owner Workload & Risk",      "status": "OK",      "exit_code": 0,    "duration_s": 2.1,  "command": "python Smartsheet/scripts/ss_owner_risk.py",    "message": ""},
    {"id": "qualify",          "label": "Cross-Source Qualification", "status": "OK",      "exit_code": 0,    "duration_s": 6.8,  "command": "python cross_source/scripts/qualify_progress.py","message": ""},
    {"id": "ss_implicit_risk", "label": "Implicit Risk Detection",    "status": "OK",      "exit_code": 0,    "duration_s": 3.2,  "command": "python Smartsheet/scripts/ss_implicit_risk.py", "message": ""},
    {"id": "ss_brief",         "label": "Pre-Call Delivery Brief",    "status": "OK",      "exit_code": 0,    "duration_s": 4.5,  "command": "python Smartsheet/scripts/ss_brief.py",         "message": ""},
    {"id": "sentinel",         "label": "Release Sentinel",           "status": "OK",      "exit_code": 0,    "duration_s": 1.8,  "command": "python exec_report/scripts/release_sentinel.py","message": ""},
    {"id": "exec_report",      "label": "Executive Intelligence Report","status": "OK",    "exit_code": 0,    "duration_s": 22.4, "command": "python exec_report/scripts/exec_report.py",    "message": ""},
    {"id": "release_report",   "label": "Per-Release Status Pages",   "status": "OK",      "exit_code": 0,    "duration_s": 18.1, "command": "python exec_report/scripts/release_report.py", "message": ""},
    {"id": "release_hub",      "label": "Release Hub",                "status": "OK",      "exit_code": 0,    "duration_s": 9.3,  "command": "python exec_report/scripts/release_hub.py",    "message": ""},
    {"id": "excel_workbook",   "label": "Unified Stakeholder Workbook","status": "OK",    "exit_code": 0,    "duration_s": 5.6,  "command": "python excel_workbook/scripts/excel_workbook.py","message": ""},
    {"id": "release_dashboard","label": "Release Health Dashboard",   "status": "OK",      "exit_code": 0,    "duration_s": 1.4,  "command": "python release_dashboard/scripts/release_dashboard.py","message": ""},
    {"id": "orch_ui",          "label": "Orchestrator Web UI",        "status": "OK",      "exit_code": 0,    "duration_s": 0.9,  "command": "python orch_ui/scripts/orch_ui.py",             "message": ""},
]

_DEMO_STEPS_FAILED = _DEMO_STEPS_OK[:10] + [
    {**_DEMO_STEPS_OK[10], "status": "FAILED", "exit_code": 1,
     "message": "Exit code 1. API rate limit exceeded — retry after 60s."},
    {**_DEMO_STEPS_OK[11], "status": "SKIPPED", "message": "Skipped: exec_report dep FAILED."},
    {**_DEMO_STEPS_OK[12], "status": "SKIPPED", "message": "Skipped: release_report dep FAILED."},
    {**_DEMO_STEPS_OK[13], "status": "SKIPPED", "message": "Skipped: exec_report dep FAILED."},
    {**_DEMO_STEPS_OK[14], "status": "SKIPPED", "message": "Skipped: excel_workbook dep FAILED."},
    {**_DEMO_STEPS_OK[15], "status": "SKIPPED", "message": "Skipped: release_dashboard dep FAILED."},
]

_DEMO_RUNS = [
    {
        "run_ts":         "2026-08-17 06:00:12 UTC",
        "dry_run":        False,
        "reporting_root": "C:\\Reporting",
        "steps":          _DEMO_STEPS_OK,
        "_demo":          True,
    },
    {
        "run_ts":         "2026-08-16 06:00:08 UTC",
        "dry_run":        False,
        "reporting_root": "C:\\Reporting",
        "steps":          _DEMO_STEPS_FAILED,
        "_demo":          True,
    },
    {
        "run_ts":         "2026-08-15 06:01:00 UTC",
        "dry_run":        True,
        "reporting_root": "C:\\Reporting",
        "steps":          [{**s, "status": "DRY-RUN", "duration_s": 0.0, "message": "Dry run — not executed."}
                           for s in _DEMO_STEPS_OK],
        "_demo":          True,
    },
]


# ---------------------------------------------------------------------------
# Log file readers
# ---------------------------------------------------------------------------

def find_run_logs(reporting_root: str, limit: int = 20) -> list[dict]:
    """Return up to *limit* most recent run log dicts, newest first.

    Returns an empty list when no logs are found.
    """
    log_dir  = os.path.join(reporting_root, _LOG_DIR_NAME)
    patterns = [
        os.path.join(log_dir, "run_*.json"),
        os.path.join(log_dir, "dryrun_*.json"),
    ]
    paths = []
    for pat in patterns:
        paths.extend(glob.glob(pat))
    paths.sort(key=os.path.getmtime, reverse=True)
    paths = paths[:limit]

    runs = []
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            data["_file"] = os.path.basename(path)
            runs.append(data)
        except (OSError, json.JSONDecodeError):
            pass
    return runs


# ---------------------------------------------------------------------------
# Run summariser
# ---------------------------------------------------------------------------

def summarise_run(run: dict) -> dict:
    """Add computed summary fields to a run dict (mutates in place).

    Adds:
      ``ok_count``, ``failed_count``, ``skipped_count``, ``dryrun_count``,
      ``total_duration_s``, ``step_count``, ``overall_status``.
    """
    steps = run.get("steps", [])
    ok      = sum(1 for s in steps if s.get("status") == _STATUS_OK)
    failed  = sum(1 for s in steps if s.get("status") == _STATUS_FAILED)
    skipped = sum(1 for s in steps if s.get("status") == _STATUS_SKIPPED)
    dryrun  = sum(1 for s in steps if s.get("status") == _STATUS_DRYRUN)
    total_s = round(sum(s.get("duration_s", 0) for s in steps), 1)

    if run.get("dry_run"):
        overall = "DRY-RUN"
    elif failed:
        overall = "FAILED"
    else:
        overall = "OK"

    run["ok_count"]        = ok
    run["failed_count"]    = failed
    run["skipped_count"]   = skipped
    run["dryrun_count"]    = dryrun
    run["step_count"]      = len(steps)
    run["total_duration_s"]= total_s
    run["overall_status"]  = overall
    return run


def load_config_version(reporting_root: str) -> str:
    """Return the config version string from orchestrator_config.json, or ''."""
    path = os.path.join(reporting_root, _CONFIG_PATH)
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        return cfg.get("version", "")
    except (OSError, json.JSONDecodeError):
        return ""


# ---------------------------------------------------------------------------
# HTML template
# ---------------------------------------------------------------------------

_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
__GOOGLE_FONTS__
<title>Orchestrator Dashboard</title>
<style>
__CSS_SHARED__
body {
  font-size: 13px;
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}

/* ── Header ─── */
.site-header {
  background: var(--header-bg);
  color: var(--header-text);
  padding: 14px 20px;
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}
.site-header h1 { font-size: 1rem; font-weight: 700; letter-spacing: -.01em; }
.site-header .meta { font-size: 0.75rem; opacity: .6; margin-left: auto; }

/* ── Layout ─── */
.layout {
  display: flex;
  flex: 1;
  overflow: hidden;
}
.sidebar {
  width: 220px;
  min-width: 180px;
  flex-shrink: 0;
  background: var(--sidebar-bg);
  border-right: 1px solid var(--border);
  overflow-y: auto;
  padding: 12px 0;
}
.main {
  flex: 1;
  overflow-y: auto;
  padding: 16px 20px;
}

/* ── Sidebar ─── */
.sidebar-section { padding: 0 12px 8px; }
.sidebar-label {
  font-size: 0.68rem;
  text-transform: uppercase;
  letter-spacing: .06em;
  color: var(--text-muted);
  margin-bottom: 6px;
  padding: 0 4px;
}
.run-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  border-radius: 6px;
  cursor: pointer;
  margin-bottom: 2px;
  border: 1px solid transparent;
}
.run-item:hover { background: var(--surface); }
.run-item.active { background: var(--surface); border-color: var(--border); }
.run-item .run-dot {
  width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0;
}
.run-item .run-ts { font-size: 0.75rem; font-weight: 500; }
.run-item .run-dur { font-size: 0.7rem; color: var(--text-muted); margin-left: auto; }
.dot-ok   { background: #22c55e; }
.dot-fail { background: #ef4444; }
.dot-dry  { background: #60a5fa; }
.demo-note {
  font-size: 0.68rem;
  color: var(--text-muted);
  padding: 6px 14px;
  font-style: italic;
}

/* ── Run command panel ─── */
.cmd-panel { margin-top: 16px; padding: 0 12px; }
.cmd-panel h4 { font-size: 0.68rem; text-transform: uppercase; letter-spacing:.06em; color: var(--text-muted); margin-bottom: 8px; }
.cmd-block {
  background: var(--cmd-bg);
  border-radius: 6px;
  padding: 8px 10px;
  margin-bottom: 6px;
}
.cmd-label { font-size: 0.65rem; color: #475569; margin-bottom: 3px; }
.cmd-text { font-family: "Consolas","Courier New",monospace; font-size: 0.72rem; color: var(--cmd-text); word-break: break-all; }
.copy-btn {
  display: block;
  width: 100%;
  text-align: center;
  background: transparent;
  border: 1px solid var(--border);
  color: var(--text-muted);
  border-radius: 4px;
  padding: 4px;
  font-size: 0.7rem;
  cursor: pointer;
  margin-top: 4px;
}
.copy-btn:hover { background: var(--surface); }
.copy-btn.copied { color: #22c55e; border-color: #22c55e; }

/* ── Run header (main area) ─── */
.run-header {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 14px 16px;
  margin-bottom: 14px;
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}
.run-header .rh-ts { font-size: 0.9rem; font-weight: 700; }
.run-header .rh-meta { font-size: 0.75rem; color: var(--text-muted); }
.run-header .rh-stats { margin-left: auto; display: flex; gap: 12px; }
.stat-chip { display: flex; flex-direction: column; align-items: center; gap: 1px; }
.stat-chip .sc-val { font-size: 1.2rem; font-weight: 700; line-height: 1; }
.stat-chip .sc-lbl { font-size: 0.65rem; text-transform: uppercase; letter-spacing:.05em; color: var(--text-muted); }
.sc-ok   { color: #16a34a; }
.sc-fail { color: #dc2626; }
.sc-skip { color: #9ca3af; }
.sc-dry  { color: #3b82f6; }

/* ── Badge ─── */
.badge {
  font-size: 0.72rem; font-weight: 700;
  padding: 3px 10px; border-radius: 12px;
  white-space: nowrap;
}
.badge-ok   { background: var(--badge-ok-bg);   color: var(--badge-ok-text); }
.badge-fail { background: var(--badge-fail-bg);  color: var(--badge-fail-text); }
.badge-skip { background: var(--badge-skip-bg);  color: var(--badge-skip-text); }
.badge-dry  { background: var(--badge-dry-bg);   color: var(--badge-dry-text); }

/* ── Step cards ─── */
.steps-list { display: flex; flex-direction: column; gap: 4px; }
.step-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  display: flex;
  align-items: stretch;
  overflow: hidden;
  transition: box-shadow 80ms;
}
.step-card:hover { box-shadow: 0 1px 4px rgba(0,0,0,.08); }
.step-stripe { width: 4px; flex-shrink: 0; }
.stripe-ok   { background: var(--ok-stripe); }
.stripe-fail { background: var(--fail-stripe); }
.stripe-skip { background: var(--skip-stripe); }
.stripe-dry  { background: var(--dry-stripe); }
.step-body { flex: 1; padding: 8px 12px; }
.step-top { display: flex; align-items: center; gap: 10px; }
.step-label { font-weight: 600; font-size: 0.82rem; flex: 1; }
.step-dur { font-size: 0.72rem; color: var(--text-muted); white-space: nowrap;
  font-variant-numeric: tabular-nums; }
.step-bar-wrap { margin-top: 4px; height: 3px; background: var(--border); border-radius: 2px; overflow: hidden; }
.step-bar { height: 100%; border-radius: 2px; transition: width .4s ease; }
.step-bar-ok   { background: var(--ok-stripe); }
.step-bar-fail { background: var(--fail-stripe); }
.step-bar-dry  { background: var(--dry-stripe); }
.step-err { margin-top: 5px; font-size: 0.74rem; color: var(--fail-text);
  background: var(--fail-bg); border-radius: 4px; padding: 4px 8px; }
.step-msg { margin-top: 5px; font-size: 0.72rem; color: var(--text-muted); }
.step-icon { font-size: 0.85rem; width: 18px; text-align: center; }

/* ── Empty state ─── */
.empty { text-align: center; padding: 48px 24px; color: var(--text-muted); }
.empty h2 { font-size: 1rem; margin-bottom: 8px; }
.empty p  { font-size: 0.82rem; }
</style>
</head>
<body>
<header class="site-header">
  <h1>⚙ Orchestrator Dashboard</h1>
  <span id="header-badge"></span>
  <span class="meta" id="header-meta">Loading…</span>
</header>
<div class="layout">
  <aside class="sidebar" id="sidebar">
    <div class="sidebar-section">
      <div class="sidebar-label">Run History</div>
      <div id="run-list"></div>
    </div>
    <div id="demo-note"></div>
    <div class="cmd-panel">
      <h4>Run Commands</h4>
      <div class="cmd-block">
        <div class="cmd-label">Standard run</div>
        <div class="cmd-text" id="cmd-std">.\run_pipeline.ps1</div>
      </div>
      <div class="cmd-block">
        <div class="cmd-label">Skip JIRA (use cached data)</div>
        <div class="cmd-text">.\run_pipeline.ps1 -Skip jira</div>
      </div>
      <div class="cmd-block">
        <div class="cmd-label">No confirmation gates</div>
        <div class="cmd-text">.\run_pipeline.ps1 -NoGate</div>
      </div>
      <div class="cmd-block">
        <div class="cmd-label">Dry run (preview only)</div>
        <div class="cmd-text">.\run_pipeline.ps1 -DryRun</div>
      </div>
      <button class="copy-btn" onclick="copyCmd()" id="copy-btn">⎘ Copy standard command</button>
    </div>
  </aside>
  <main class="main" id="main"></main>
</div>
<script>
// ── Injected data ──────────────────────────────────────────────────────────
const RUNS = __RUNS_DATA__;
const META = __META_DATA__;

// ── State ──────────────────────────────────────────────────────────────────
let currentIdx = 0;

// ── Init ───────────────────────────────────────────────────────────────────
document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("header-meta").textContent =
    `Generated ${META.generated_ts} · Config v${META.config_version}`;

  if (!RUNS.length) {
    renderEmpty();
    return;
  }

  renderSidebar();
  selectRun(0);
  document.getElementById("cmd-std").textContent =
    `.\\run_pipeline.ps1`;
});

// ── Sidebar ────────────────────────────────────────────────────────────────
function renderSidebar() {
  const list = document.getElementById("run-list");
  list.innerHTML = RUNS.map((r, i) => {
    const dotCls = r.dry_run ? "dot-dry" : r.failed_count > 0 ? "dot-fail" : "dot-ok";
    const ts = r.run_ts.slice(0, 16);
    const dur = r.total_duration_s ? `${r.total_duration_s.toFixed(0)}s` : "";
    return `<div class="run-item${i === 0 ? " active" : ""}" onclick="selectRun(${i})" id="run-item-${i}">
      <span class="run-dot ${dotCls}"></span>
      <span class="run-ts">${esc(ts)}</span>
      <span class="run-dur">${dur}</span>
    </div>`;
  }).join("");

  if (META.is_demo) {
    document.getElementById("demo-note").innerHTML =
      '<p class="demo-note">⚡ Demo data — no real run logs found yet. Run the pipeline to populate.</p>';
  }
}

function selectRun(idx) {
  currentIdx = idx;
  document.querySelectorAll(".run-item").forEach((el, i) =>
    el.classList.toggle("active", i === idx));
  renderMain(RUNS[idx]);

  const overall = RUNS[idx].dry_run ? "DRY-RUN" : RUNS[idx].failed_count > 0 ? "FAILED" : "OK";
  const badge = document.getElementById("header-badge");
  badge.innerHTML = badgeHtml(overall);
}

// ── Main panel ─────────────────────────────────────────────────────────────
function renderMain(run) {
  const main = document.getElementById("main");
  const maxDur = Math.max(...run.steps.map(s => s.duration_s || 0), 1);

  const statsHtml = `
    <div class="run-header">
      <div>
        <div class="rh-ts">${esc(run.run_ts)}</div>
        <div class="rh-meta">${run.step_count} steps · ${run.total_duration_s.toFixed(1)}s total${run._demo ? " · demo data" : ""}</div>
      </div>
      <div>${badgeHtml(run.overall_status)}</div>
      <div class="rh-stats">
        <div class="stat-chip"><span class="sc-val sc-ok">${run.ok_count}</span><span class="sc-lbl">OK</span></div>
        <div class="stat-chip"><span class="sc-val sc-fail">${run.failed_count}</span><span class="sc-lbl">Failed</span></div>
        <div class="stat-chip"><span class="sc-val sc-skip">${run.skipped_count}</span><span class="sc-lbl">Skipped</span></div>
      </div>
    </div>`;

  const stepsHtml = run.steps.map(s => stepCard(s, maxDur)).join("");

  main.innerHTML = statsHtml + `<div class="steps-list">${stepsHtml}</div>`;
}

function stepCard(step, maxDur) {
  const st = step.status;
  const stripeMap = { "OK": "ok", "FAILED": "fail", "SKIPPED": "skip", "DRY-RUN": "dry" };
  const cls = stripeMap[st] || "skip";

  const icon = { OK: "✓", FAILED: "✗", SKIPPED: "—", "DRY-RUN": "○" }[st] || "?";
  const durPct = maxDur > 0 ? Math.min(100, (step.duration_s / maxDur) * 100) : 0;
  const durStr = step.duration_s > 0 ? `${step.duration_s.toFixed(1)}s` : "";

  const barHtml = st !== "SKIPPED" && step.duration_s > 0
    ? `<div class="step-bar-wrap"><div class="step-bar step-bar-${cls}" style="width:${durPct}%"></div></div>` : "";

  const msgHtml = step.status === "FAILED" && step.message
    ? `<div class="step-err">${esc(step.message)}</div>` : "";
  const skipHtml = step.status === "SKIPPED" && step.message
    ? `<div class="step-msg">${esc(step.message)}</div>` : "";

  return `<div class="step-card">
    <div class="step-stripe stripe-${cls}"></div>
    <div class="step-body">
      <div class="step-top">
        <span class="step-icon">${icon}</span>
        <span class="step-label">${esc(step.label)}</span>
        <span class="badge badge-${cls === "dry" ? "dry" : cls}">${esc(st)}</span>
        <span class="step-dur">${durStr}</span>
      </div>
      ${barHtml}${msgHtml}${skipHtml}
    </div>
  </div>`;
}

function badgeHtml(status) {
  const cls = { OK: "ok", FAILED: "fail", SKIPPED: "skip", "DRY-RUN": "dry" }[status] || "skip";
  return `<span class="badge badge-${cls}">${esc(status)}</span>`;
}

function renderEmpty() {
  document.getElementById("main").innerHTML = `
    <div class="empty">
      <h2>No runs recorded yet</h2>
      <p>Run the pipeline to see step statuses and history here.<br><br>
      <code style="font-size:.85rem;color:var(--cmd-text)">cd Reporting\\</code><br>
      <code style="font-size:.85rem;color:var(--cmd-text)">.\\run_pipeline.ps1</code></p>
    </div>`;
}

// ── Utilities ─────────────────────────────────────────────────────────────
function esc(s) {
  return String(s ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
}
function copyCmd() {
  const txt = `.\\run_pipeline.ps1`;
  navigator.clipboard.writeText(txt).then(() => {
    const btn = document.getElementById("copy-btn");
    btn.textContent = "✓ Copied!";
    btn.classList.add("copied");
    setTimeout(() => { btn.textContent = "⎘ Copy standard command"; btn.classList.remove("copied"); }, 2000);
  }).catch(() => {});
}
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# HTML builder
# ---------------------------------------------------------------------------

def generate_html(
    runs:             list[dict],
    reporting_root:   str,
    config_version:   str = "",
    use_demo:         bool = False,
) -> str:
    """Return a complete self-contained HTML dashboard string."""
    if use_demo or not runs:
        display_runs = [summarise_run(dict(r)) for r in _DEMO_RUNS]
        is_demo = True
    else:
        display_runs = [summarise_run(dict(r)) for r in runs]
        is_demo = False

    meta = {
        "generated_ts":   datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "config_version": config_version,
        "is_demo":        is_demo,
        "reporting_root": reporting_root,
    }

    html = _HTML
    html = html.replace("__GOOGLE_FONTS__", _FONTS_LINK)
    html = html.replace("__CSS_SHARED__",   _CSS_BASE + _CSS_COMPONENTS + _CSS_PI_SHIM)
    html = html.replace("__RUNS_DATA__", json.dumps(display_runs, ensure_ascii=False, default=str))
    html = html.replace("__META_DATA__", json.dumps(meta,          ensure_ascii=False))
    return html


# ---------------------------------------------------------------------------
# Output path
# ---------------------------------------------------------------------------

def default_output_path(reporting_root: str) -> str:
    return os.path.normpath(
        os.path.join(reporting_root, "orch_ui", "outputs", "orch_ui.html")
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="PI Enablement Lite — orchestrator web UI generator.",
    )
    p.add_argument("--root",    required=True, help="Path to Reporting/ root.")
    p.add_argument("--output",  default="",    help="Output HTML path.")
    p.add_argument("--limit",   type=int, default=20, help="Max recent logs to embed.")
    p.add_argument("--demo",    action="store_true",  help="Force demo mode (ignore real logs).")
    p.add_argument("--dry-run", action="store_true",  help="Print what would be generated without writing.")
    args = p.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[orch_ui] ERROR: root not found: {root}", file=sys.stderr)
        return 1

    runs           = [] if args.demo else find_run_logs(root, args.limit)
    config_version = load_config_version(root)
    use_demo       = args.demo or not runs

    output_path = os.path.normpath(args.output) if args.output else default_output_path(root)

    if args.dry_run:
        print(f"\nDry run — reporting root: {root}")
        print(f"  Real run logs found : {len(runs)}")
        print(f"  Demo mode           : {use_demo}")
        print(f"  Config version      : {config_version}")
        print(f"  Output would be     : {output_path}")
        return 0

    html = generate_html(runs, root, config_version=config_version, use_demo=use_demo)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as fh:
        fh.write(html)

    mode = "demo" if use_demo else f"{len(runs)} run(s)"
    print(f"[orch_ui] Dashboard written → {output_path}  ({mode})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
