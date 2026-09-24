"""platform_hub.py — PI Enablement Platform Hub

Generates a single self-contained HTML cockpit page (platform_hub.html) that:
  - Surfaces KPIs from the latest exec_report payload
  - Links to ALL HTML outputs: exec report, release hub, release pages,
    release dashboard, orch UI, and every CCB brief run
  - Provides ready-to-paste PowerShell commands for common operations
    (full run, CCB CR, CCB RAID, gap review, specific step re-runs)
  - Is regenerated as the final orchestrator step so it's always current

Design: shared_design.py — Enterprise Intelligence / SaaS Minimalist
  - DM Sans (body) + DM Mono (code/data)
  - OKLCH token system; --pi-brand-hue: 222 (deep indigo-blue)
  - Dark chrome sidebar, light/dark content area
  - CSS-only entrance animation (staggered fade-up)

CLI
---
    python platform_hub.py --root <Reporting/>
    python platform_hub.py --root <Reporting/> --output platform_hub.html
    python platform_hub.py --root <Reporting/> --no-kpi   # skip payload parse
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Shared libs — graceful fallback when run standalone
# ---------------------------------------------------------------------------
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_SHARED_DIR = os.path.normpath(os.path.join(_SCRIPT_DIR, "..", "..", "shared", "scripts"))
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)

try:
    from shared_lib import load_json_config  # type: ignore[import]
except ImportError:
    def load_json_config(path):  # type: ignore[misc]
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

try:
    from shared_design import (  # type: ignore[import]
        CSS_BASE,
        CSS_COMPONENTS,
        GOOGLE_FONTS_LINK,
        JS_COPY_CMD,
    )
    from shared_design import (
        cmd_block as _design_cmd_block,
    )
    from shared_design import (
        health_dot as _design_health_dot,
    )
    _HAS_DESIGN = True
except ImportError:
    _HAS_DESIGN = False
    GOOGLE_FONTS_LINK = ""
    CSS_BASE = CSS_COMPONENTS = JS_COPY_CMD = ""
    def _design_cmd_block(cmd, label=""): return f"<code>{cmd}</code>"   # type: ignore[misc]
    def _design_health_dot(h): return ""                                  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_DEFAULT_OUTPUT  = "platform_hub.html"   # written at Reporting root
_EXEC_CFG_REL    = os.path.join("exec_report", "config", "exec_report_config.json")
_PAYLOAD_DIR     = os.path.join("exec_report", "outputs", "payloads")
_REPORTS_DIR     = os.path.join("exec_report", "outputs", "reports")
_PAGES_DIR       = os.path.join("exec_report", "outputs", "release_pages")
_DASHBOARD_DIR   = os.path.join("release_dashboard", "outputs")
_ORCH_UI_PATH    = os.path.join("orch_ui", "outputs", "orch_ui.html")
_CCB_RUNS_DIR    = os.path.join("JIRA", "outputs", "insight", "runs")
_ORCH_LOGS_DIR   = os.path.join("orchestrator", "logs")
_CCB_RUN_SUFFIXES = ("_cr_review", "_raid_review")


# ---------------------------------------------------------------------------
# Path / formatting helpers
# ---------------------------------------------------------------------------

def _find_root(explicit: Optional[str]) -> Path:
    if explicit:
        return Path(explicit).resolve()
    p = Path(_SCRIPT_DIR).resolve()
    while p != p.parent:
        if (p / "orchestrator").exists():
            return p
        p = p.parent
    return Path(_SCRIPT_DIR).resolve().parent.parent


def _rel(target: Path, base: Path) -> str:
    try:
        return os.path.relpath(target, base).replace("\\", "/")
    except ValueError:
        return str(target).replace("\\", "/")


def _esc(s: str) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _ts_display(ts: str) -> str:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.strftime("%b %d, %Y %H:%M UTC")
    except Exception:
        return ts


def _payload_age_hours(ts: str) -> float | None:
    """Return hours since the payload was generated, or None if unparseable."""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    except Exception:
        return None


def _scan_health_reports(root: Path) -> dict | None:
    """Return metadata for the most recent health report HTML, or None."""
    hr_dir = root / "health_report" / "outputs" / "latest"
    if not hr_dir.exists():
        return None
    html_files = sorted(hr_dir.glob("health_report_*.html"), reverse=True)
    if not html_files:
        return None
    f = html_files[0]
    try:
        age_days = (datetime.now(timezone.utc).timestamp() - f.stat().st_mtime) / 86400
        return {"path": f, "age_days": round(age_days, 1)}
    except Exception:
        return {"path": f, "age_days": None}


def _folder_date(name: str) -> str:
    m = re.search(r"(\d{8})T(\d{6})Z", name)
    if not m:
        return name
    try:
        d, t = m.group(1), m.group(2)
        dt = datetime(int(d[:4]), int(d[4:6]), int(d[6:8]),
                      int(t[:2]), int(t[2:4]), int(t[4:6]), tzinfo=timezone.utc)
        return dt.strftime("%b %d, %Y %H:%M UTC")
    except Exception:
        return name


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def _load_exec_payload(root: Path) -> dict:
    payload_dir = root / _PAYLOAD_DIR
    if not payload_dir.exists():
        return {}
    payloads = sorted(payload_dir.glob("exec_report_payload_*.json"), reverse=True)
    if not payloads:
        return {}
    try:
        with open(payloads[0], encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _load_exec_config(root: Path) -> dict:
    cfg_path = root / _EXEC_CFG_REL
    if not cfg_path.exists():
        return {}
    try:
        return load_json_config(str(cfg_path))
    except Exception:
        return {}


def _load_ai_summary(root: Path) -> dict:
    """Load latest ai_cost_summary.json; return empty dict if absent."""
    path = root / "shared" / "outputs" / "ai_cost_summary.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _scan_ccb_runs(root: Path) -> list:
    runs_dir = root / _CCB_RUNS_DIR
    if not runs_dir.exists():
        return []
    runs = []
    for run_dir in sorted(runs_dir.iterdir(), reverse=True):
        if not run_dir.is_dir():
            continue
        name = run_dir.name
        if not any(name.endswith(sfx) for sfx in _CCB_RUN_SUFFIXES):
            continue
        entry: dict = {
            "name":           name,
            "display_date":   _folder_date(name),
            "path":           run_dir,
            "ccb_brief":      None,
            "ccb_readiness":  None,
            "raid_readiness": None,
            "slide_html":     None,
            "slide_pptx":     None,
            "response_count": 0,
        }
        briefs = sorted(run_dir.glob("CCB_Readiness_Briefing_*.html"), reverse=True)
        if briefs:
            entry["ccb_brief"] = briefs[0]
            try:
                mtime = briefs[0].stat().st_mtime
                entry["brief_mtime_dt"] = datetime.fromtimestamp(mtime, tz=timezone.utc)
            except Exception:
                entry["brief_mtime_dt"] = None
        else:
            entry["brief_mtime_dt"] = None
        cr_rep  = run_dir / "ccb_readiness_report.html"
        if cr_rep.exists():
            entry["ccb_readiness"] = cr_rep
        raid_rep = run_dir / "raid_readiness_report.html"
        if raid_rep.exists():
            entry["raid_readiness"] = raid_rep
        slide_htmls = sorted(run_dir.glob("CCB_Slide_Input_*.html"), reverse=True)
        if slide_htmls:
            entry["slide_html"] = slide_htmls[0]
        slide_pptxs = sorted(run_dir.glob("CCB_Slide_Input_*.pptx"), reverse=True)
        if slide_pptxs:
            entry["slide_pptx"] = slide_pptxs[0]
        resp_dir = run_dir / "responses"
        if resp_dir.exists():
            entry["response_count"] = len(list(resp_dir.glob("*_brief.md")))
        runs.append(entry)
    return runs


def _scan_release_pages(root: Path) -> list:
    pages_dir = root / _PAGES_DIR
    if not pages_dir.exists():
        return []
    pages = []
    seen: set = set()
    for html in sorted(pages_dir.glob("release_sw_bios_bios_ipp_*_latest.html")):
        m = re.match(r"release_sw_bios_bios_ipp_(.+)_latest\.html", html.name)
        if not m:
            continue
        slug = m.group(1)
        if slug in seen:
            continue
        seen.add(slug)
        label = slug.replace("_", " ").title()
        pages.append({"slug": slug, "label": label, "path": html})
    return pages


def _get_orch_status(root: Path) -> dict:
    log_dir = root / _ORCH_LOGS_DIR
    status: dict = {"last_run": None, "overall": None, "step_count": 0, "failed": 0}
    if not log_dir.exists():
        return status
    logs = sorted(log_dir.glob("run_*.json"), reverse=True)
    if not logs:
        return status
    try:
        with open(logs[0], encoding="utf-8") as fh:
            data = json.load(fh)
        status["last_run"] = data.get("started_at") or data.get("timestamp")
        steps = data.get("steps", [])
        status["step_count"] = len(steps)
        status["failed"] = sum(1 for s in steps if s.get("status") == "FAILED")
        status["overall"] = "OK" if status["failed"] == 0 else "FAILED"
    except Exception:
        pass
    return status


# Signal color helpers
# ---------------------------------------------------------------------------

def _verdict_oklch(color: str) -> str:
    return {
        "green": "oklch(0.600 0.175 142)",
        "amber": "oklch(0.680 0.165  68)",
        "red":   "oklch(0.560 0.220  22)",
    }.get(color, "oklch(0.660 0.016 222)")


# ---------------------------------------------------------------------------
# HTML sub-section builders
# ---------------------------------------------------------------------------

def _ccb_staleness_chip(brief_mtime_dt, exec_generated_at_str: str) -> str:
    """Return an HTML chip if the CCB brief is stale relative to the exec payload."""
    if not brief_mtime_dt:
        return ""
    ref_dt = None
    if exec_generated_at_str:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
            try:
                ref_dt = datetime.strptime(exec_generated_at_str[:19], fmt[:len(exec_generated_at_str[:19])].rstrip("Z"))
                ref_dt = ref_dt.replace(tzinfo=timezone.utc)
                break
            except ValueError:
                continue
    if not ref_dt:
        ref_dt = datetime.now(tz=timezone.utc)
    age_h = (ref_dt - brief_mtime_dt).total_seconds() / 3600
    if age_h > 72:
        return (f'<span class="pi-badge" style="background:oklch(0.93 0.08 22);color:oklch(0.35 0.15 22);'
                f'font-weight:700" title="CCB brief is {age_h:.0f}h older than latest exec data">'
                f'⚠ Stale {age_h:.0f}h</span>')
    if age_h > 24:
        return (f'<span class="pi-badge" style="background:oklch(0.96 0.06 68);color:oklch(0.45 0.15 68);'
                f'font-weight:700" title="CCB brief is {age_h:.0f}h older than latest exec data">'
                f'↻ Refresh {age_h:.0f}h</span>')
    return ""


def _build_ccb_table(runs: list, hub_dir: Path, exec_generated_at: str = "") -> str:
    if not runs:
        return '<p class="pi-text-muted">No CCB run folders found. Run <code>.\\ run_ccb.ps1</code> to generate briefs.</p>'

    rows = []
    for run in runs:
        date = _esc(run["display_date"])
        name = _esc(run["name"])
        n    = run["response_count"]
        brief_badge = (
            f'<span class="pi-badge pi-badge-success">{n} brief{"s" if n!=1 else ""}</span>'
            if n else ""
        )
        stale_chip = _ccb_staleness_chip(run.get("brief_mtime_dt"), exec_generated_at)
        links = []
        if run["ccb_brief"]:
            links.append(f'<a href="{_rel(run["ccb_brief"], hub_dir)}" target="_blank" '
                         f'class="pi-btn pi-btn-ghost pi-btn-sm">CCB Briefing →</a>')
        if run["ccb_readiness"]:
            links.append(f'<a href="{_rel(run["ccb_readiness"], hub_dir)}" target="_blank" '
                         f'class="pi-btn pi-btn-secondary pi-btn-sm">CR Readiness</a>')
        if run["raid_readiness"]:
            links.append(f'<a href="{_rel(run["raid_readiness"], hub_dir)}" target="_blank" '
                         f'class="pi-btn pi-btn-secondary pi-btn-sm">RAID</a>')
        if run.get("slide_html"):
            links.append(f'<a href="{_rel(run["slide_html"], hub_dir)}" target="_blank" '
                         f'class="pi-btn pi-btn-ghost pi-btn-sm">Slide Input →</a>')
        if run.get("slide_pptx"):
            links.append(f'<a href="{_rel(run["slide_pptx"], hub_dir)}" '
                         f'class="pi-btn pi-btn-secondary pi-btn-sm" download>⬇ PPTX</a>')
        if not links:
            links = ['<span class="pi-badge pi-badge-neutral">No HTML yet</span>']
        rows.append(f"""
        <tr>
          <td style="color:var(--pi-text-muted);font-size:var(--pi-text-xs);font-family:var(--pi-font-mono)">{date}</td>
          <td><code style="font-size:var(--pi-text-2xs)">{name}</code></td>
          <td style="display:flex;gap:var(--sp-1);align-items:center">{brief_badge}{stale_chip}</td>
          <td style="display:flex;gap:var(--sp-2);flex-wrap:wrap;align-items:center">{''.join(links)}</td>
        </tr>""")

    return f"""
    <table class="pi-table">
      <thead><tr>
        <th>Run date</th><th>Run ID</th><th>Briefs</th><th>Documents</th>
      </tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>"""


def _build_release_chips(pages: list, hub_dir: Path, releases: list) -> str:
    """Chips with completion % derived from payload releases list."""
    pct_map = {r.get("release", ""): r.get("completion_pct", 0) for r in releases}
    health_map = {r.get("release", ""): r.get("health", "grey") for r in releases}

    if not pages:
        return '<span class="pi-text-muted">Run the pipeline to generate release pages.</span>'

    chips = []
    for p in pages:
        href  = _rel(p["path"], hub_dir)
        label = _esc(p["label"])
        # Match label to release name (approximate)
        pct   = next((v for k, v in pct_map.items() if label.lower() in k.lower() or k.lower() in label.lower()), None)
        health = next((v for k, v in health_map.items() if label.lower() in k.lower() or k.lower() in label.lower()), "grey")
        dot = _design_health_dot(health)
        pct_txt = f" &middot; {pct:.0f}%" if pct is not None else ""
        chips.append(f'<a href="{href}" target="_blank" class="pi-chip">{dot}{label}{pct_txt}</a>')
    return "\n".join(chips)


def _build_kpi_bar(payload: dict, cfg: dict) -> str:
    meta = payload.get("_meta", {})
    es   = payload.get("executive_summary", {})
    rh   = payload.get("release_health", {})
    dn   = payload.get("decisions_needed", {})
    er   = payload.get("escalation_radar", {})

    verdict   = es.get("verdict", "unknown").upper()
    vcolor    = _verdict_oklch(es.get("verdict_color", "grey"))
    gen_at    = _ts_display(meta.get("generated_at", ""))
    prog_name = _esc(cfg.get("engagement", {}).get("program_name", "BIOS Program"))
    eng_label = _esc(cfg.get("engagement", {}).get("engagement_label", "SW / BIOS"))

    n_releases  = len(rh.get("releases", []))
    n_decisions = dn.get("open_decisions_count", 0) if isinstance(dn, dict) else 0
    n_ccb_esc   = er.get("escalate_count", 0)       if isinstance(er, dict) else 0

    def kpi(val: str, label: str, color: str) -> str:
        return f"""<div class="pi-kpi">
          <span class="pi-kpi-val" style="color:{color}">{_esc(val)}</span>
          <span class="pi-kpi-label">{_esc(label)}</span>
        </div>"""

    kpis_html = (
        kpi(verdict, "Status", vcolor)
        + kpi(str(n_releases), "Releases", "oklch(0.680 0.170 222)")
        + kpi(str(n_ccb_esc) if n_ccb_esc else "—", "CCB Escalations",
              "oklch(0.560 0.220 22)" if n_ccb_esc else "oklch(0.660 0.016 222)")
        + kpi(str(n_decisions) if n_decisions else "—", "Open Decisions",
              "oklch(0.680 0.165 68)" if n_decisions else "oklch(0.660 0.016 222)")
    )
    age_hours = _payload_age_hours(meta.get("generated_at", ""))
    if gen_at and age_hours is not None and age_hours > 24:
        gen_html = (
            f'<span class="pi-header-meta" style="color:oklch(0.680 0.165 68)" '
            f'title="Payload is {age_hours:.0f}h old — exec_report may not have run this cycle">'
            f'⚠ Data as of {_esc(gen_at)}</span>'
        )
    elif gen_at:
        gen_html = f'<span class="pi-header-meta">Data as of {_esc(gen_at)}</span>'
    else:
        gen_html = ""

    return f"""
    <div class="pi-header-left">
      <span class="pi-header-title">PI Enablement Platform</span>
      <span class="pi-header-eng">{eng_label} · {prog_name}</span>
    </div>
    <div class="pi-header-kpis">
      {kpis_html}
      {gen_html}
    </div>"""


def _build_sidebar(payload: dict, hub_dir: Path, root: Path,
                   exec_href: str, hub_href: str, dash_href: str,
                   orch_href: str, ccb_runs: list, meeting_href: str = "") -> str:
    releases = payload.get("release_health", {}).get("releases", [])
    release_items = ""
    for r in releases:
        label  = _esc(r.get("release", "Unknown"))
        pct    = r.get("completion_pct", 0)
        health = r.get("health", "grey")
        dot    = _design_health_dot(health)
        slug   = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
        page   = root / _PAGES_DIR / f"release_sw_bios_bios_ipp_{slug}_latest.html"
        if page.exists():
            href = _rel(page, hub_dir)
            release_items += (
                f'<a href="{href}" target="_blank" class="pi-nav-item">'
                f'{dot}{label}<span class="pi-nav-pct">{pct:.0f}%</span></a>\n'
            )
        else:
            release_items += (
                f'<span class="pi-nav-item">{dot}{label}'
                f'<span class="pi-nav-pct">{pct:.0f}%</span></span>\n'
            )

    ccb_items = ""
    for run in ccb_runs[:3]:
        date = _esc(run["display_date"])
        if run["ccb_brief"]:
            href = _rel(run["ccb_brief"], hub_dir)
            ccb_items += f'<a href="{href}" target="_blank" class="pi-nav-item">📋 {date}</a>\n'
        elif run["ccb_readiness"]:
            href = _rel(run["ccb_readiness"], hub_dir)
            ccb_items += f'<a href="{href}" target="_blank" class="pi-nav-item">📄 {date}</a>\n'

    meeting_item = (
        f'<a href="{meeting_href}" target="_blank" class="pi-nav-item">🗒️ Program Ops Brief</a>'
        if meeting_href else
        '<span class="pi-nav-item" style="color:var(--pi-chrome-muted)">No output yet</span>'
    )

    return f"""
    <div class="pi-nav-section">Reports</div>
    <a href="{exec_href}"  target="_blank" class="pi-nav-item">📋 Executive Report</a>
    <a href="{hub_href}"   target="_blank" class="pi-nav-item">🚀 Release Hub</a>
    <a href="{dash_href}"  target="_blank" class="pi-nav-item">📊 Release Dashboard</a>
    <div class="pi-nav-divider"></div>
    <div class="pi-nav-section">Releases</div>
    {release_items or '<span class="pi-nav-item" style="color:var(--pi-chrome-muted)">No data yet</span>'}
    <div class="pi-nav-divider"></div>
    <div class="pi-nav-section">Operations</div>
    <a href="{orch_href}" target="_blank" class="pi-nav-item">⚙️ Orchestrator UI</a>
    <div class="pi-nav-divider"></div>
    <div class="pi-nav-section">Program Ops</div>
    {meeting_item}
    <div class="pi-nav-divider"></div>
    <div class="pi-nav-section">CCB Briefs</div>
    {ccb_items or '<span class="pi-nav-item" style="color:var(--pi-chrome-muted)">No CCB runs yet</span>'}"""


# ---------------------------------------------------------------------------
# Full HTML render
# ---------------------------------------------------------------------------

def _render_html(payload: dict, cfg: dict, ccb_runs: list,
                 release_pages: list, orch: dict,
                 root: Path, hub_out: Path, ai: dict | None = None,
                 health_report: dict | None = None) -> str:

    if ai is None:
        ai = {}
    if health_report is None:
        health_report = {}

    hub_dir = hub_out.parent

    # Locate latest outputs
    exec_latest = root / _REPORTS_DIR / "exec_report_sw_bios_bios_ipp_latest.html"
    hub_latest  = root / _PAGES_DIR   / "release_hub_sw_bios_bios_ipp_latest.html"
    orch_ui     = root / _ORCH_UI_PATH
    dash_files  = sorted((root / _DASHBOARD_DIR).glob("release_dashboard_*.html"), reverse=True) \
                  if (root / _DASHBOARD_DIR).exists() else []
    dash_latest = dash_files[0] if dash_files else None

    def _href(p: Optional[Path]) -> str:
        return _rel(p, hub_dir) if p and p.exists() else "#"

    exec_href    = _href(exec_latest)
    hub_href     = _href(hub_latest)
    dash_href    = _href(dash_latest)
    orch_href    = _href(orch_ui)
    program_ops_html = root / "program_ops" / "outputs" / "program_ops_brief_latest.html"
    meeting_href = _rel(program_ops_html, hub_dir) if program_ops_html.exists() else ""

    releases = payload.get("release_health", {}).get("releases", [])

    # Narrative excerpt
    es = payload.get("executive_summary", {})
    narrative_html = ""
    paras = es.get("narrative_paragraphs", [])
    if paras:
        p = _esc(paras[0])
        p = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", p)
        narrative_html = f'<p class="pi-narrative pi-animate pi-animate-2">{p}</p>'

    # Orch status card content
    if orch["last_run"]:
        status_badge = (
            '<span class="pi-badge pi-badge-success">OK</span>'
            if orch["overall"] == "OK" else
            '<span class="pi-badge pi-badge-danger">FAILED</span>'
        )
        orch_detail = (
            f'<div style="margin-top:var(--sp-2)">{status_badge} '
            f'<span class="pi-badge pi-badge-neutral">{orch["step_count"]} steps</span></div>'
            f'<p style="font-size:var(--pi-text-xs);color:var(--pi-text-muted);margin-top:var(--sp-2)">'
            f'Last run: {_esc(_ts_display(orch["last_run"]))}</p>'
        )
    else:
        orch_detail = ('<span class="pi-badge pi-badge-neutral">No logs yet</span>'
                       '<p style="font-size:var(--pi-text-xs);color:var(--pi-text-muted);margin-top:var(--sp-2)">'
                       'Run the pipeline to populate run history.</p>')

    orch_ui_link = (
        f'<a href="{orch_href}" target="_blank" class="pi-btn pi-btn-ghost pi-btn-sm">Open Orch UI →</a>'
        if orch_ui.exists() else ""
    )

    # Commands
    cmds_pipeline = (
        _design_cmd_block(".\\run_pipeline.ps1",
                          "Full end-to-end pipeline run")
        + _design_cmd_block(".\\run_pipeline.ps1 -Skip ss_extract,jira",
                            "Refresh reports only — skip live API pulls")
        + _design_cmd_block(".\\run_pipeline.ps1 -Run exec_report,release_report,release_hub,platform_hub",
                            "Regenerate HTML outputs only")
        + _design_cmd_block(".\\run_pipeline.ps1 -DryRun",
                            "Preview what would run — no changes made")
    )
    cmds_ccb = (
        _design_cmd_block(".\\run_ccb.ps1",
                          "CR brief pipeline — auto-detects latest run folder, max 5 issues")
        + _design_cmd_block(".\\run_ccb.ps1 -Mode raid",
                            "RAID brief pipeline")
        + _design_cmd_block(".\\run_ccb.ps1 -Max 10 -Open",
                            "Increase max issues and open result in browser")
    )
    cmds_ondemand = (
        _design_cmd_block(".\\run_pipeline.ps1 -Run gap_review",
                          "Gap Confirmation Packet (disabled by default)")
        + _design_cmd_block(".\\run_pipeline.ps1 -Run insights",
                            "Claude Insights bullet-list (disabled by default)")
        + _design_cmd_block(".\\run_pipeline.ps1 -Run snapshot_history,signal_drift",
                            "Re-run trend snapshot and drift detection")
    )

    meeting_ops_link = (
        f'<a href="{meeting_href}" target="_blank" class="pi-btn pi-btn-ghost">🗒️ Program Ops Brief &rarr;</a>'
        if meeting_href else
        '<span class="pi-badge pi-badge-neutral">Run pipeline to generate</span>'
    )

    # Hot Topics last-issued badge
    import re as _re
    _ht_outputs = root / "hot_topics" / "outputs"
    _ht_archives = sorted(
        [p for p in _ht_outputs.glob("hot_topics_20*.html")
         if _re.match(r"hot_topics_\d{4}-\d{2}-\d{2}\.html$", p.name)],
        key=lambda p: p.name, reverse=True
    ) if _ht_outputs.exists() else []
    ht_last_issued = (
        _ht_archives[0].name.replace("hot_topics_", "").replace(".html", "")
        if _ht_archives else None
    )
    if ht_last_issued:
        ht_link = (
            f'<span class="pi-badge pi-badge-neutral" style="color:var(--pi-success);">Last issued: {ht_last_issued}</span>'
        )
    else:
        ht_link = '<span class="pi-badge pi-badge-neutral">No issue on record</span>'

    # Health report chip — shows age and links to the latest report
    if health_report:
        hr_href = _rel(health_report["path"], hub_dir) if health_report["path"].exists() else "#"
        age_d   = health_report.get("age_days")
        if age_d is not None and age_d > 16:
            hr_color  = "oklch(0.680 0.165 68)"   # amber — past expected biweekly window
            hr_age_lbl = f"⚠ {age_d:.0f}d old — next cycle may be due"
        elif age_d is not None:
            hr_color  = "var(--pi-success)"
            hr_age_lbl = f"Generated {age_d:.0f}d ago"
        else:
            hr_color  = "var(--pi-text-muted)"
            hr_age_lbl = "Age unknown"
        health_report_link = (
            f'<a href="{hr_href}" target="_blank" class="pi-btn pi-btn-ghost">'
            f'📋 Health Report &rarr;</a>'
            f'<span style="font-size:var(--pi-text-xs);color:{hr_color};margin-left:var(--sp-1)">'
            f'{hr_age_lbl}</span>'
        )
    else:
        health_report_link = '<span class="pi-badge pi-badge-neutral">Health report not yet generated</span>'

    # AI Health chip
    fallback_count = ai.get("last_run", {}).get("fallback_count", 0)
    if not ai:
        chip_color = "var(--pi-text-muted)"
        chip_label = "AI: no data"
    elif fallback_count:
        chip_color = "var(--pi-warning)"
        chip_label = f"AI: CLI fallback ({fallback_count} step{'s' if fallback_count > 1 else ''})"
    else:
        chip_color = "var(--pi-success)"
        chip_label = "AI: SDK ✓"
    ai_chip_html = (
        f'<span style="color:{chip_color};font-size:0.75rem;font-weight:600;'
        f'padding:2px 8px;border:1px solid {chip_color};border-radius:4px;">'
        f'{chip_label}</span>'
    )

    # AI Cost tile
    projected = ai.get("projected_monthly_usd", 0)
    ceiling = ai.get("ceiling_usd", 75)
    status = ai.get("ceiling_status", "green")
    status_color = {"green": "var(--pi-success)", "amber": "var(--pi-warning)", "red": "var(--pi-danger)"}.get(status, "var(--pi-success)")
    cache_pct = f"{ai.get('cache_hit_rate', 0):.0%}"
    last_run_cost = ai.get("last_run", {}).get("total_cost", 0)
    pct_of_ceiling = min(projected / ceiling, 1.0) if ceiling else 0
    bar_width = f"{pct_of_ceiling * 100:.0f}%"
    ai_cost_tile = f"""
    <div class="pi-card pi-animate pi-animate-3">
      <div class="pi-card-title"><span class="icon">\U0001f4b0</span>AI Spend</div>
      <div class="pi-card__value" style="color:{status_color};font-size:var(--pi-text-2xl);font-weight:800">${projected:.2f}<span style="font-size:0.6em;font-weight:400">/mo est.</span></div>
      <div style="background:var(--pi-surface-2);border-radius:3px;height:4px;margin:6px 0">
        <div style="width:{bar_width};background:{status_color};height:4px;border-radius:3px"></div>
      </div>
      <div style="font-size:var(--pi-text-xs);color:var(--pi-text-muted);margin-top:var(--sp-1)">ceiling ${ceiling} &middot; cache {cache_pct} &middot; last run ${last_run_cost:.6f}</div>
      <div style="margin-top:var(--sp-3)"><a href="shared/outputs/ai_cost_summary.html" style="font-size:0.7rem">Full report &rarr;</a></div>
    </div>"""
    kpi_bar_html = _build_kpi_bar(payload, cfg) if payload else _build_kpi_bar({}, cfg)
    sidebar_html = _build_sidebar(payload, hub_dir, root,
                                  exec_href, hub_href, dash_href, orch_href, ccb_runs,
                                  meeting_href)
    exec_gen_at  = payload.get("_meta", {}).get("generated_at", "") if payload else ""
    ccb_table    = _build_ccb_table(ccb_runs, hub_dir, exec_gen_at)
    release_chips = _build_release_chips(release_pages, hub_dir, releases)

    now_ts = datetime.now(timezone.utc).strftime("%b %d, %Y %H:%M UTC")

    # Page-specific CSS (layout only — all color/type from shared_design)
    page_css = """
/* ── Platform Hub layout ─────────────────────────────────────────────── */
body { display:flex; flex-direction:column; height:100vh; overflow:hidden; }

.pi-site-header {
  background:    var(--pi-chrome-bg);
  color:         var(--pi-chrome-text);
  display:       flex;
  align-items:   center;
  justify-content:space-between;
  padding:       0 var(--sp-5);
  height:        52px;
  flex-shrink:   0;
  border-bottom: 1px solid var(--pi-chrome-border);
  gap:           var(--sp-4);
}
.pi-header-left  { display:flex; flex-direction:column; line-height:1.2; flex-shrink:0; }
.pi-header-title { font-size:var(--pi-text-lg); font-weight:800; letter-spacing:-0.02em; color:var(--pi-chrome-text); }
.pi-header-eng   { font-size:var(--pi-text-2xs); color:var(--pi-chrome-muted); }
.pi-header-kpis  { display:flex; align-items:center; gap:var(--sp-3); flex-wrap:wrap; }
.pi-header-meta  { font-size:var(--pi-text-2xs); color:var(--pi-chrome-muted); margin-left:var(--sp-2); }

.pi-app-body { display:flex; flex:1; overflow:hidden; }

.pi-sidebar {
  width:220px; flex-shrink:0;
  background:var(--pi-chrome-bg);
  color:var(--pi-chrome-text);
  border-right:1px solid var(--pi-chrome-border);
  display:flex; flex-direction:column;
  overflow:hidden;
  transition:width 350ms ease;
}
.pi-sidebar-toggle {
  display:flex; align-items:center; justify-content:flex-end;
  padding:var(--sp-2) var(--sp-3);
  border-bottom:1px solid var(--pi-chrome-border);
  flex-shrink:0;
}
.pi-sidebar-toggle-btn {
  background:none; border:none; cursor:pointer;
  color:var(--pi-chrome-muted); padding:2px var(--sp-2);
  border-radius:var(--pi-r-sm); font-size:16px; line-height:1;
  font-family:var(--pi-font-mono);
  transition:color var(--pi-duration-fast), background var(--pi-duration-fast);
}
.pi-sidebar-toggle-btn:hover { color:#fff; background:var(--pi-chrome-hover); }
.pi-sidebar-content { overflow-y:auto; flex:1; }
.pi-sidebar--collapsed { width:36px !important; min-width:36px; }
.pi-sidebar--collapsed .pi-sidebar-content { display:none; }
.pi-sidebar--collapsed .pi-sidebar-toggle { justify-content:center; padding:var(--sp-2) 0; border-bottom-color:transparent; }
.pi-nav-divider { border-top:1px solid var(--pi-chrome-border); margin:var(--sp-2) 0; }

.pi-main { flex:1; overflow-y:auto; padding:var(--sp-5); display:flex; flex-direction:column; gap:var(--sp-5); }

.pi-card-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(240px,1fr)); gap:var(--sp-4); }

/* Quick launch button strip */
.pi-launch-strip { display:flex; gap:var(--sp-3); flex-wrap:wrap; margin-bottom:var(--sp-4); }

.pi-narrative {
  font-size:var(--pi-text-sm);
  line-height:1.65;
  background:var(--pi-accent-dim);
  border-left:3px solid var(--pi-accent);
  padding:var(--sp-3) var(--sp-4);
  border-radius:0 var(--pi-r-sm) var(--pi-r-sm) 0;
  color:var(--pi-text);
}
.pi-text-muted { color:var(--pi-text-muted); font-size:var(--pi-text-sm); }

.pi-footer { font-size:var(--pi-text-2xs); color:var(--pi-text-subtle); text-align:right; margin-top:var(--sp-4); }
"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PI Enablement Platform</title>
{GOOGLE_FONTS_LINK}
<style>
{CSS_BASE}
{CSS_COMPONENTS}
{page_css}
</style>
</head>
<body>

<!-- ── Header ─────────────────────────────────────────────────────── -->
<header class="pi-site-header">
  {kpi_bar_html}
  <div style="display:flex;align-items:center;gap:var(--sp-2);flex-shrink:0">
    {ai_chip_html}
  </div>
</header>

<div class="pi-app-body">

<!-- ── Sidebar ────────────────────────────────────────────────────── -->
<nav class="pi-sidebar">
  <div class="pi-sidebar-toggle">
    <button class="pi-sidebar-toggle-btn" id="pi-sidebar-btn" onclick="piToggleSidebar()" title="Collapse sidebar" aria-label="Collapse sidebar">&#x2039;</button>
  </div>
  <div class="pi-sidebar-content">
    {sidebar_html}
  </div>
</nav>

<!-- ── Main ───────────────────────────────────────────────────────── -->
<main class="pi-main">

  <!-- Quick Launch -->
  <div class="pi-card pi-animate pi-animate-1">
    <div class="pi-card-title"><span class="icon">⚡</span>Quick Launch</div>
    <div class="pi-launch-strip">
      <a href="{exec_href}"  target="_blank" class="pi-btn pi-btn-primary">📋 Exec Report</a>
      <a href="{hub_href}"   target="_blank" class="pi-btn pi-btn-secondary">🚀 Release Hub</a>
      <a href="{dash_href}"  target="_blank" class="pi-btn pi-btn-secondary">📊 Dashboard</a>
      <a href="{orch_href}"  target="_blank" class="pi-btn pi-btn-secondary">⚙️ Orch UI</a>
      <a href="#ccb-section" class="pi-btn pi-btn-secondary">📝 CCB Briefs</a>
    </div>
    {narrative_html}
  </div>

  <!-- Report cards -->
  <div class="pi-card-grid">

    <div class="pi-card pi-animate pi-animate-2">
      <div class="pi-card-title"><span class="icon">📋</span>Executive Intelligence</div>
      <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">7-section program health report — verdict, release radar, RAID/CCB escalations, decisions, data integrity, operational pulse.</p>
      <a href="{exec_href}" target="_blank" class="pi-btn pi-btn-ghost">Open →</a>
    </div>

    <div class="pi-card pi-animate pi-animate-2">
      <div class="pi-card-title"><span class="icon">🚀</span>Release Hub</div>
      <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">Sidebar-navigation hub linking all per-release status pages with health indicators and velocity signals.</p>
      <a href="{hub_href}" target="_blank" class="pi-btn pi-btn-ghost">Open &rarr;</a>
    </div>

    <div class="pi-card pi-animate pi-animate-3">
      <div class="pi-card-title"><span class="icon">📊</span>Release Dashboard</div>
      <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">Sortable table with Δ trend column, drift alert banner, signal badges, IPP/JIRA progress bars.</p>
      <a href="{dash_href}" target="_blank" class="pi-btn pi-btn-ghost">Open →</a>
    </div>

    <div class="pi-card pi-animate pi-animate-3">
      <div class="pi-card-title"><span class="icon">⚙️</span>Orchestrator UI</div>
      <p class="pi-text-muted" style="margin-bottom:var(--sp-3)">Run history sidebar, step status cards, duration bars.</p>
      {orch_detail}
      <div style="margin-top:var(--sp-3)">{orch_ui_link}</div>
    </div>

    {ai_cost_tile}

  </div>

  <!-- Program Ops -->
  <div class="pi-card pi-animate pi-animate-3" id="program-ops-section">
    <div class="pi-card-title"><span class="icon">🗒️</span>Program Ops</div>
    <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">Meeting facilitation and program operations tooling — session intelligence, action tracking, pattern detection.</p>
    <div style="display:flex;gap:var(--sp-2);flex-wrap:wrap;align-items:center">
      {meeting_ops_link}
      {health_report_link}
    </div>
  </div>

  <!-- Hot Topics -->
  <div class="pi-card pi-animate pi-animate-3" id="hot-topics-section">
    <div class="pi-card-title"><span class="icon">📋</span>Hot Topics</div>
    <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">BIOS Weekly Update — on-demand Opus-generated HTML email digest with automated QC and governed archival.</p>
    <div style="display:flex;gap:var(--sp-2);flex-wrap:wrap;align-items:center">
      {ht_link}
    </div>
  </div>

  <!-- Release pages -->
  <div class="pi-card pi-animate pi-animate-4">
    <div class="pi-card-title"><span class="icon">🗓️</span>Per-Release Status Pages</div>
    <div style="display:flex;flex-wrap:wrap;gap:var(--sp-2);margin-top:var(--sp-2)">
      {release_chips}
    </div>
  </div>

  <!-- CCB table -->
  <div class="pi-card pi-animate pi-animate-4" id="ccb-section">
    <div class="pi-card-title"><span class="icon">📝</span>CCB Brief Pipeline</div>
    <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">AI-generated Change Request and RAID briefing documents. Run via <code>.\\run_ccb.ps1</code> or copy a command below.</p>
    {ccb_table}
  </div>

  <!-- Pipeline commands -->
  <div class="pi-card pi-animate pi-animate-5" id="pipeline-cmds">
    <div class="pi-card-title"><span class="icon">🔧</span>Pipeline Commands</div>
    <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">Run from <code>Reporting/</code> in PowerShell.</p>
    {cmds_pipeline}
  </div>

  <!-- CCB commands -->
  <div class="pi-card pi-animate pi-animate-5" id="ccb-cmds">
    <div class="pi-card-title"><span class="icon">📋</span>CCB Pipeline Commands</div>
    <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">Requires <code>ANTHROPIC_API_KEY</code> in env or <code>.env</code> file.</p>
    {cmds_ccb}
  </div>

  <!-- On-demand tools -->
  <div class="pi-card pi-animate pi-animate-5">
    <div class="pi-card-title"><span class="icon">🔍</span>On-Demand Tools</div>
    <p class="pi-text-muted" style="margin-bottom:var(--sp-4)">Steps disabled by default — run individually as needed.</p>
    {cmds_ondemand}
  </div>

  <div class="pi-footer">Platform Hub · generated {_esc(now_ts)}</div>

</main>
</div>

<script>
function piToggleSidebar() {{
  const sb = document.querySelector('.pi-sidebar');
  const btn = document.getElementById('pi-sidebar-btn');
  const collapsed = sb.classList.toggle('pi-sidebar--collapsed');
  btn.textContent = collapsed ? '›' : '‹';
  btn.title = collapsed ? 'Expand sidebar' : 'Collapse sidebar';
  btn.setAttribute('aria-label', collapsed ? 'Expand sidebar' : 'Collapse sidebar');
}}
{JS_COPY_CMD}
</script>

</body>
</html>"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="PI Enablement Platform Hub generator")
    ap.add_argument("--root",   default=None, help="Reporting/ root directory")
    ap.add_argument("--output", default=None, help="Output HTML path (default: <root>/platform_hub.html)")
    ap.add_argument("--no-kpi", action="store_true", help="Skip exec payload KPI parse")
    args = ap.parse_args()

    root = _find_root(args.root)
    print(f"[platform_hub] root: {root}", flush=True)

    payload       = {} if args.no_kpi else _load_exec_payload(root)
    cfg           = _load_exec_config(root)
    ccb_runs      = _scan_ccb_runs(root)
    release_pages = _scan_release_pages(root)
    orch          = _get_orch_status(root)
    ai            = _load_ai_summary(root)
    health_report = _scan_health_reports(root)

    # Log exec payload freshness
    if payload:
        gen_ts = payload.get("_meta", {}).get("generated_at", "")
        age_h  = _payload_age_hours(gen_ts)
        if age_h is not None and age_h > 24:
            print(
                f"[platform_hub] WARNING: exec payload is {age_h:.0f}h old ({gen_ts[:10]}) "
                "— exec_report may not have run this cycle",
                flush=True,
            )
    if health_report and health_report.get("age_days") is not None:
        age_d = health_report["age_days"]
        if age_d > 16:
            print(
                f"[platform_hub] NOTE: health report is {age_d:.0f} day(s) old — "
                "next cycle may be due",
                flush=True,
            )

    print(f"[platform_hub] exec payload: {'loaded' if payload else 'not found'}", flush=True)
    print(f"[platform_hub] CCB runs: {len(ccb_runs)}", flush=True)
    print(f"[platform_hub] release pages: {len(release_pages)}", flush=True)
    print(f"[platform_hub] ai_cost_summary: {'loaded' if ai else 'not found'}", flush=True)

    out_path = Path(args.output).resolve() if args.output else root / _DEFAULT_OUTPUT
    out_path.parent.mkdir(parents=True, exist_ok=True)

    html = _render_html(payload, cfg, ccb_runs, release_pages, orch, root, out_path,
                        ai=ai, health_report=health_report)
    out_path.write_text(html, encoding="utf-8")
    print(f"[platform_hub] written -> {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
