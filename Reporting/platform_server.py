"""
PI Enablement Platform — Local Intelligence Server
===================================================
FastAPI application that replaces the static platform_hub.html with a live
SPA interface.  One browser window stays open; no target=_blank sprawl.

Usage
-----
    python platform_server.py                     # auto-detects Reporting/ root
    python platform_server.py --root .            # explicit root
    python platform_server.py --port 8421 --no-browser

Requirements
------------
    pip install fastapi uvicorn
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
import webbrowser
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

_SHARED_SCRIPTS_DIR = str(Path(__file__).resolve().parent / "shared" / "scripts")
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)

from env_loader import load_env_vars

# ── Load .env for API keys (ANTHROPIC_API_KEY etc.) ──────────────────────────

def _load_env_file() -> None:
    load_env_vars(Path(__file__).resolve().parent, overwrite=False)

_load_env_file()

# ── Dependency guard ──────────────────────────────────────────────────────────

try:
    import uvicorn
    from fastapi import FastAPI, Request
    from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
    from fastapi.staticfiles import StaticFiles
except ImportError:
    print()
    print("[platform_server] ERROR: FastAPI or uvicorn is not installed.")
    print()
    print("  Install both with:")
    print("    pip install fastapi uvicorn")
    print()
    sys.exit(1)

# ── Shared platform library (release drift/sentinel helpers) ──────────────────

_SCRIPT_DIR  = Path(__file__).parent
_SHARED_SCRIPTS = _SCRIPT_DIR / "shared" / "scripts"
if str(_SHARED_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SHARED_SCRIPTS))
try:
    from ai_client import AIUnavailableError
    from ai_client import call as _ai_call
except ImportError:
    _ai_call = None  # type: ignore[assignment]
    class AIUnavailableError(Exception):
        pass

try:
    from defect_analytics import (
        get_release_defects,
        get_defect_distributions,
        get_extended_summary,
        get_defect_timeline,
        get_defect_forecast,
        get_defect_density,
        get_feature_impact,
        get_unversioned_uat_bugs,
    )
except ImportError:
    get_release_defects = None  # type: ignore[assignment]
    get_defect_distributions = None  # type: ignore[assignment]
    get_extended_summary = None  # type: ignore[assignment]
    get_defect_timeline = None  # type: ignore[assignment]
    get_defect_forecast = None  # type: ignore[assignment]
    get_defect_density = None  # type: ignore[assignment]
    get_feature_impact = None  # type: ignore[assignment]
    get_unversioned_uat_bugs = None  # type: ignore[assignment]

# Public alias used by routes and patched in tests
ai_call = _ai_call
try:
    from release_context import (
        load_sentinel_warnings as _load_sentinel_warnings,
    )
    from release_context import (
        sentinel_by_release as _sentinel_by_release,
    )
except ImportError:
    def _load_sentinel_warnings(pages_dir): return []  # type: ignore[misc]
    def _sentinel_by_release(warnings): return {}  # type: ignore[misc]

# RAID Hygiene Console's data-freshness signal reuses JIRA/scripts/raid_hygiene.py's
# own compute_data_freshness() so the "is the source fresh" definition never
# drifts from the deterministic core (see _compute_raid_hygiene_freshness below).
_JIRA_SCRIPTS = _SCRIPT_DIR / "JIRA" / "scripts"
if str(_JIRA_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_JIRA_SCRIPTS))
try:
    from business_calendar import BusinessCalendar as _RaidBusinessCalendar
    import raid_hygiene as _raid_hygiene_mod
except ImportError:
    _RaidBusinessCalendar = None  # type: ignore[assignment]
    _raid_hygiene_mod = None  # type: ignore[assignment]

# ── Path constants ────────────────────────────────────────────────────────────

_APP_HTML    = _SCRIPT_DIR / "platform_server" / "app.html"
_PO_PRESENT_HTML = _SCRIPT_DIR / "platform_server" / "program_ops_present.html"

_PAYLOAD_DIR       = "exec_report/outputs/payloads"
_REPORTS_DIR       = "exec_report/outputs/reports"
_RELEASE_PAGES_DIR = "exec_report/outputs/release_pages"
_DASHBOARD_DIR     = "release_dashboard/outputs"
_CCB_RUNS_DIR      = "JIRA/outputs/insight/runs"
_ORCH_LOGS_DIR     = "orchestrator/logs"
_ORCH_UI_REL       = "orch_ui/outputs/orch_ui.html"
_DB_REL            = "shared/db/reporting.db"
_INTELLIGENCE_REL  = "exec_report/outputs/payloads/intelligence_latest.json"
_PROGRAM_OPS_PAYLOAD = "program_ops/outputs/program_ops_payload_latest.json"
_CCB_RUN_SUFFIXES  = ("_cr_review", "_raid_review")
_CCB_EXCEPTION_FILE = "exception_issues.json"
_CCB_EXCLUSION_FILE = "excluded_issues.json"
_CCB_EXCEPTION_LABEL = "Additional item for review"
_CCB_EXCEPTION_NOTE = (
    "Included by session request as an additional item for review alongside the standard CCB scope."
)
_EXEC_CFG_REL      = "exec_report/config/exec_report_config.json"
_ORCH_CFG_REL      = "orchestrator/config/orchestrator_config.json"

_EXEC_HTML  = "exec_report_sw_bios_bios_ipp_latest.html"
_HUB_HTML   = "release_hub_sw_bios_bios_ipp_latest.html"

_PORT = 8421
_HOST = "127.0.0.1"

# Per-request intelligence cache. Key: md5(focus+signals+intel_mtime).
# Invalidated automatically when intelligence_latest.json is updated.
_intel_cache: dict = {}

# Per-request cache for testing intelligence. Key: md5(context).
_testing_intel_cache: dict = {}

# ── Pipeline command registry ─────────────────────────────────────────────────
# Commands are built at request-time using the resolved root path.

_CMD_LABELS: dict[str, str] = {
    "full":      "Full end-to-end run",
    "refresh":   "Refresh reports  (skip API pulls)",
    "html-only": "Regenerate HTML outputs only",
    "ccb":       "CCB CR Brief pipeline",
    "ccb-raid":  "CCB RAID Brief pipeline",
    "snapshot":  "Trend snapshot + drift detection",
    "qualify":   "Qualification engine only",
}


def _make_pipeline_cmd(root: Path, key: str) -> Optional[list[str]]:
    """Return the PowerShell argv list for a known pipeline command key."""
    ps_run = str(root / "run_pipeline.ps1")
    ps_ccb = str(root / "run_ccb.ps1")
    table: dict[str, list[str]] = {
        "full":      ["powershell.exe", "-NoProfile", "-File", ps_run],
        "refresh":   ["powershell.exe", "-NoProfile", "-File", ps_run,
                      "-Skip", "ss_extract,jira"],
        "html-only": ["powershell.exe", "-NoProfile", "-File", ps_run,
                      "-Run", "exec_report,release_report,release_hub,release_dashboard,orch_ui"],
        "ccb":       ["powershell.exe", "-NoProfile", "-File", ps_ccb, "-Mode", "cr"],
        "ccb-raid":  ["powershell.exe", "-NoProfile", "-File", ps_ccb, "-Mode", "raid"],
        "snapshot":  ["powershell.exe", "-NoProfile", "-File", ps_run,
                      "-Run", "snapshot_history,signal_drift"],
        "qualify":   ["powershell.exe", "-NoProfile", "-File", ps_run,
                      "-Run", "qualify"],
    }
    return table.get(key)

# ── Helpers ───────────────────────────────────────────────────────────────────

def _find_root(start: str = ".") -> Path:
    """Walk up from start looking for run_pipeline.ps1 as the root marker."""
    p = Path(start).resolve()
    for candidate in [p, *p.parents]:
        if (candidate / "run_pipeline.ps1").exists():
            return candidate
    return p


def _glob_latest(directory: Path, pattern: str) -> Optional[Path]:
    if not directory.exists():
        return None
    hits = sorted(directory.glob(pattern), key=lambda f: f.stat().st_mtime, reverse=True)
    return hits[0] if hits else None


def _href(root: Path, path: Optional[Path]) -> Optional[str]:
    """Convert an absolute path to a /outputs/ URL the SPA can use in iframes."""
    if path is None:
        return None
    try:
        return "/outputs/" + path.relative_to(root).as_posix()
    except ValueError:
        return None

# ── Data loaders ──────────────────────────────────────────────────────────────

def _load_payload(root: Path) -> dict:
    payload_dir = root / _PAYLOAD_DIR
    if not payload_dir.exists():
        return {}
    files = sorted(payload_dir.glob("exec_report_payload_*.json"), reverse=True)
    if not files:
        return {}
    try:
        return json.loads(files[0].read_text(encoding="utf-8"))
    except Exception:
        return {}


def _load_orch(root: Path) -> dict:
    out: dict = {"last_run": None, "overall": None, "step_count": 0, "failed": 0}
    log_dir = root / _ORCH_LOGS_DIR
    if not log_dir.exists():
        return out
    logs = sorted(log_dir.glob("run_*.json"), reverse=True)
    if not logs:
        return out
    try:
        data = json.loads(logs[0].read_text(encoding="utf-8"))
        out["last_run"] = data.get("started_at") or data.get("timestamp")
        steps = data.get("steps", [])
        out["step_count"] = len(steps)
        out["failed"] = sum(1 for s in steps if s.get("status") == "FAILED")
        out["overall"] = "FAILED" if out["failed"] else "OK"
    except Exception:
        pass
    return out


def _load_ccb_runs(root: Path) -> list:
    runs_dir = root / _CCB_RUNS_DIR
    if not runs_dir.exists():
        return []
    result = []
    for run_dir in sorted(runs_dir.iterdir(), reverse=True)[:12]:
        if not run_dir.is_dir():
            continue
        if not any(run_dir.name.endswith(s) for s in _CCB_RUN_SUFFIXES):
            continue
        # Extract date from name: e.g. SW_BIOS_20260813T123919Z_cr_review -> 2026-08-13
        import re as _re
        _dm = _re.search(r"(\d{4})(\d{2})(\d{2})T", run_dir.name)
        display_date = f"{_dm.group(1)}-{_dm.group(2)}-{_dm.group(3)}" if _dm else run_dir.name[:10]
        entry: dict = {
            "name":           run_dir.name,
            "display_date":   display_date,
            "brief_href":     None,
            "cr_href":        None,
            "raid_href":      None,
            "response_count": 0,
        }
        briefs = sorted(run_dir.glob("CCB_Readiness_Briefing_*.html"), reverse=True)
        if briefs:
            entry["brief_href"] = _href(root, briefs[0])
        cr = run_dir / "ccb_readiness_report.html"
        if cr.exists():
            entry["cr_href"] = _href(root, cr)
        raid = run_dir / "raid_readiness_report.html"
        if raid.exists():
            entry["raid_href"] = _href(root, raid)
        resp = run_dir / "responses"
        if resp.exists():
            entry["response_count"] = len(list(resp.glob("*_brief.md")))
        result.append(entry)
    return result


def _load_releases(root: Path, payload: dict) -> list:
    raw = payload.get("release_health", {}).get("releases", [])
    pages_dir = root / _RELEASE_PAGES_DIR
    result = []
    for r in raw:
        name = r.get("release", "")
        slug = name.lower().replace(" ", "_").replace(".", "_")
        href = None
        if pages_dir.exists():
            hits = sorted(pages_dir.glob(f"release_sw_bios_bios_ipp_{slug}*_latest.html"),
                          reverse=True)
            if hits:
                href = _href(root, hits[0])
        yr = next((int(t) for t in name.split() if t.isdigit() and len(t) == 4), 0)
        # For no_ipp_data releases, fall back to JIRA done% so the sidebar
        # shows meaningful progress instead of 0% for completed releases.
        raw_pct = r.get("completion_pct", 0) or 0
        if raw_pct == 0 and r.get("gap_signal") == "no_ipp_data":
            raw_pct = r.get("jira_done_pct", 0) or 0
        result.append({
            "release":        name,
            "health":         r.get("health", "grey"),
            "completion_pct": round(raw_pct, 1),
            "overdue_count":  r.get("overdue_count", 0),
            "near_term":      r.get("near_term", False),
            "release_year":   yr,
            "href":           href,
        })
    return result

# ── Config read/write helpers ─────────────────────────────────────────────────

def _read_exec_cfg(root: Path) -> dict:
    path = root / _EXEC_CFG_REL
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)

def _get_active_releases(root: Path) -> list:
    """Return the active_releases.include list from exec_report_config.json."""
    cfg = _read_exec_cfg(root)
    return cfg.get("active_releases", {}).get("include", [])

def _write_exec_cfg(root: Path, cfg: dict) -> None:
    path = root / _EXEC_CFG_REL
    tmp  = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)

# ── DB helpers ────────────────────────────────────────────────────────────────

def _db_conn(root: Path) -> Optional[sqlite3.Connection]:
    db = root / _DB_REL
    if not db.exists():
        return None
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


def _meeting_action_session_join() -> str:
    return (
        " FROM meeting_action_item ai "
        "JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id "
        "JOIN meeting_session ms ON ms.id = mais.session_id "
    )


def _load_intelligence(root: Path) -> dict:
    p = root / _INTELLIGENCE_REL
    if not p.exists():
        return {}
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return _sanitize_intelligence_payload(root, payload)


def _strip_markdown_code_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text, count=1)
        text = re.sub(r"\s*```$", "", text, count=1).strip()
    return text


def _parse_json_text(raw: str):
    text = _strip_markdown_code_fences(raw)
    if not text:
        return None
    return json.loads(text)


def _read_release_narratives_file(root: Path) -> dict:
    import glob as _glob

    pattern = str(root / _RELEASE_PAGES_DIR / "release_narratives_*_latest.json")
    matches = _glob.glob(pattern)
    if not matches:
        return {}
    path = max(matches, key=os.path.getmtime)
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _normalize_release_token(value: str) -> str:
    return (value or "").lower().replace(" ", "_").replace("-", "_")


def _preferred_intelligence_headline(payload: dict, release_narratives: dict) -> Optional[str]:
    embedded_narratives = payload.get("release_narratives")
    if isinstance(embedded_narratives, dict):
        merged_narratives = dict(embedded_narratives)
        merged_narratives.update(release_narratives)
    else:
        merged_narratives = dict(release_narratives)
    scope = [part.strip() for part in str(payload.get("verdict_scope") or "").split(",") if part.strip()]
    for release in scope:
        headline = str((merged_narratives.get(release) or {}).get("headline") or "").strip()
        if headline:
            return headline
    for narrative in merged_narratives.values():
        headline = str((narrative or {}).get("headline") or "").strip()
        if headline:
            return headline
    return None


def _sanitize_intelligence_payload(root: Path, payload: dict) -> dict:
    if not isinstance(payload, dict) or not payload:
        return {}

    sanitized = dict(payload)
    release_narratives = _read_release_narratives_file(root)

    headline = str(sanitized.get("headline") or "").strip()
    if headline:
        headline_lower = headline.lower()
        if any(term in headline_lower for term in ("board action", "ipp/jira gap", "hygiene", "integrity gap")):
            preferred = _preferred_intelligence_headline(sanitized, release_narratives)
            if preferred:
                sanitized["headline"] = preferred

    raw_ktk = sanitized.get("key_things_to_know") or []
    if isinstance(raw_ktk, list):
        filtered_ktk = []
        for item in raw_ktk:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            text_lower = text.lower()
            if not text:
                continue
            if any(
                term in text_lower
                for term in (
                    "hygiene",
                    "integrity gap",
                    "plan-vs-delivery visibility",
                    "lack plan-vs-delivery visibility",
                    "signals unknown",
                    "missing approvals",
                    "stale records",
                )
            ):
                continue
            filtered_ktk.append(item)
        sanitized["key_things_to_know"] = filtered_ktk

    kpi_context = sanitized.get("kpi_context")
    if isinstance(kpi_context, dict):
        kpi_copy = dict(kpi_context)
        if kpi_copy.get("integrity_gaps"):
            kpi_copy["integrity_gaps"] = (
                "Delivery Overview highlights releases where milestone progress and work completion are moving at different speeds"
            )
        sanitized["kpi_context"] = kpi_copy

    return sanitized


def _load_qual_data(root: Path) -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        rows = conn.execute("""
            SELECT ipp_release, jira_fix_version, signal,
                   ipp_completion_pct, jira_done_pct, delta_pct,
                   ipp_total_milestones, ipp_at_risk, ipp_in_progress,
                   ipp_not_started, jira_total_issues, jira_done_issues,
                   jira_in_progress_issues, jira_backlog_issues
            FROM cross_source_qualification
            WHERE run_ts = (SELECT MAX(run_ts) FROM cross_source_qualification)
            ORDER BY COALESCE(ipp_completion_pct, -1) DESC
        """).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def _load_pressure_data(root: Path) -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        rows = conn.execute("""
            SELECT ipp_release, features_total, features_done, features_done_pct,
                   features_late_stage, features_mid_stage, features_early_stage,
                   features_backlog, bugs_open, bugs_critical_open,
                   cr_open, raid_open, raid_escalated, total_open_pressure
            FROM cs_jira_release_pressure
            WHERE run_ts = (SELECT MAX(run_ts) FROM cs_jira_release_pressure)
            ORDER BY total_open_pressure DESC
        """).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def _extract_jira_option(extras: dict, *fields: str) -> str | None:
    """Extract the .value from a double-encoded JIRA option object in extras_json."""
    import json as _json
    for field in fields:
        raw = extras.get(field)
        if not raw:
            continue
        try:
            obj = _json.loads(raw) if isinstance(raw, str) else raw
            val = obj.get("value", "") if isinstance(obj, dict) else ""
            if val:
                return val.strip()
        except Exception:
            continue
    return None


def _load_release_features(root: Path, release: str) -> list:
    import json as _json
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        rows = conn.execute("""
            SELECT
                ifv.issue_key,
                ic.summary,
                ifv.status,
                ifv.status_class,
                ic.priority,
                ic.extras_json
            FROM issue_fix_version ifv
            JOIN issue_current ic ON ic.issue_key = ifv.issue_key
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE ifv.issue_type = 'Feature'
              AND rm.ipp_release = ?
              AND ic.active_flag = 1
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ifv.client = 'SW'
              AND ifv.account = 'BIOS'
            ORDER BY ic.priority
        """, [release]).fetchall()

        _stage_order = {"done": 5, "uat": 4, "sit": 3, "in_progress": 2, "backlog": 1}
        result = []
        for r in rows:
            row = dict(r)
            extras = _json.loads(row.pop("extras_json", None) or "{}")
            # Prefer jira_field::Product, fall back to Product Group, then Product Line
            row["product"] = _extract_jira_option(
                extras,
                "jira_field::Product",
                "jira_field::Product Group",
                "jira_field::Product Line",
            )
            row["stage"] = _FUNNEL_STAGE_MAP.get(row["status"], "backlog")
            result.append(row)

        result.sort(key=lambda x: -_stage_order.get(x["stage"], 0))
        return result
    except Exception:
        return []
    finally:
        conn.close()


def _load_release_milestones(root: Path, release: str) -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        rows = conn.execute("""
            SELECT
                row_id, project_milestone, activity, depth_level,
                status, start_date, end_date,
                team_responsible, activity_owner, flags,
                percent_complete, jira_issue_keys_json
            FROM ss_ipp_row_current
            WHERE depth_level = 2
              AND release = ?
              AND (archive IS NULL OR archive != 'Yes')
              AND client = 'sw_bios'
              AND account = 'bios_ipp'
            ORDER BY end_date ASC
        """, [release]).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


_PHASE_PROD = {"production", "prod"}
_PHASE_UAT  = {"uat", "user acceptance testing"}
_PHASE_SIT  = {"sit", "system integration testing"}

_DEFECT_CRITICAL_PRIORITIES = {"critical", "blocker", "highest"}
_DEFECT_OPEN_CLASSES = {"active", "backlog"}


def _week_ends(n: int = 8) -> "list[str]":
    """Return n past ISO week-end timestamps (Sunday 23:59:59 UTC), ascending."""
    today = datetime.now(timezone.utc).replace(tzinfo=None)
    days_since_sunday = (today.weekday() + 1) % 7
    last_sunday = today - timedelta(days=days_since_sunday)
    result = []
    for i in range(n - 1, -1, -1):
        w = last_sunday - timedelta(weeks=i)
        result.append(w.strftime("%Y-%m-%dT23:59:59"))
    return result


def _compute_trend_direction(totals: "list[int]") -> "tuple[str, int]":
    """Compare last week's open count to three weeks prior.
    Returns (direction, delta). Requires >= 4 data points to compute a meaningful trend.
    """
    if len(totals) < 4:
        return "stable", 0
    delta = totals[-1] - totals[-4]
    if delta <= -1:
        return "improving", delta
    if delta > 1:
        return "worsening", delta
    return "stable", delta


def _normalize_phase(env: "str | None") -> str:
    if not env:
        return "Unknown"
    v = env.strip().lower()
    if v in _PHASE_PROD:
        return "Prod"
    if v in _PHASE_UAT:
        return "UAT"
    if v in _PHASE_SIT:
        return "SIT"
    return "Unknown"


def _load_release_defects(root: Path, release: str) -> dict:
    _empty_summary = {
        "total": 0, "open": 0, "critical_open": 0,
        "by_phase": {"Prod": 0, "UAT": 0, "SIT": 0, "Unknown": 0},
        "multi_release": 0, "late_breaking": 0,
        "oldest_critical_key": None, "oldest_critical_age_days": None,
        "criticals_resolved": 0, "criticals_total": 0,
    }
    conn = _db_conn(root)
    if not conn:
        return {"defects": [], "summary": _empty_summary}
    try:
        rows = conn.execute("""
            SELECT
                ic.issue_key, ic.priority, ic.status, ifv.status_class,
                ic.summary, ic.assignee, ic.resolved_at, ifv.is_multi_release,
                json_extract(ic.extras_json, '$."jira_field::Environments"') AS environment,
                MIN(ih.valid_from_utc) AS first_seen_utc
            FROM issue_current ic
            JOIN issue_fix_version ifv
                ON ifv.issue_key = ic.issue_key
                AND ifv.client = ic.client AND ifv.account = ic.account
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            LEFT JOIN issue_history ih
                ON ih.issue_key = ic.issue_key
                AND ih.client = ic.client AND ih.account = ic.account
                AND ih.client = 'SW' AND ih.account = 'BIOS'
            WHERE rm.ipp_release = ?
              AND ifv.route_bucket = 'defect'
              AND ic.client = 'SW' AND ic.account = 'BIOS'
            GROUP BY ic.issue_key
            ORDER BY
                CASE UPPER(COALESCE(json_extract(ic.extras_json,
                        '$."jira_field::Environments"'), ''))
                    WHEN 'PRODUCTION' THEN 1 WHEN 'PROD' THEN 1
                    WHEN 'UAT'        THEN 2
                    WHEN 'SIT'        THEN 3
                    ELSE 4
                END,
                CASE UPPER(COALESCE(ic.priority, ''))
                    WHEN 'CRITICAL' THEN 1 WHEN 'BLOCKER' THEN 1 WHEN 'HIGHEST' THEN 1
                    WHEN 'HIGH'     THEN 2
                    WHEN 'MEDIUM'   THEN 3
                    ELSE 4
                END,
                ic.status
        """, [release]).fetchall()
    except Exception:
        return {"defects": [], "summary": _empty_summary}
    finally:
        conn.close()

    today = datetime.now(timezone.utc).replace(tzinfo=None)

    defects = []
    for r in rows:
        d = dict(r)
        phase_label = _normalize_phase(d.get("environment"))
        first_seen = d.get("first_seen_utc")
        age_days = None
        if first_seen:
            try:
                fs = datetime.fromisoformat(first_seen[:19])
                age_days = (today - fs).days
            except ValueError:
                pass
        d["phase_label"] = phase_label
        d["age_days"] = age_days
        defects.append(d)

    # Summary computation in Python (no second query)
    open_defects = [d for d in defects if d.get("status_class") in _DEFECT_OPEN_CLASSES]
    criticals = [d for d in defects if (d.get("priority") or "").lower() in _DEFECT_CRITICAL_PRIORITIES]
    critical_open = [d for d in criticals if d.get("status_class") in _DEFECT_OPEN_CLASSES]

    by_phase: dict[str, int] = {"Prod": 0, "UAT": 0, "SIT": 0, "Unknown": 0}
    for d in open_defects:
        by_phase[d["phase_label"]] = by_phase.get(d["phase_label"], 0) + 1

    late_breaking = sum(
        1 for d in open_defects if d.get("age_days") is not None and d["age_days"] <= 7
    )
    oldest_crit = sorted(critical_open, key=lambda d: d.get("first_seen_utc") or "")
    oldest = oldest_crit[0] if oldest_crit else None

    summary = {
        "total": len(defects),
        "open": len(open_defects),
        "critical_open": len(critical_open),
        "by_phase": by_phase,
        "multi_release": sum(1 for d in defects if d.get("is_multi_release")),
        "late_breaking": late_breaking,
        "oldest_critical_key": oldest["issue_key"] if oldest else None,
        "oldest_critical_age_days": oldest.get("age_days") if oldest else None,
        "criticals_resolved": len(criticals) - len(critical_open),
        "criticals_total": len(criticals),
    }
    return {"defects": defects, "summary": summary}


def _load_release_defect_trend(root: Path, release: str) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"weeks": [], "trend_direction": "stable", "trend_delta": 0}
    try:
        weeks_data = []
        week_totals = []
        for week_end in _week_ends(8):
            try:
                rows = conn.execute("""
                    SELECT
                        json_extract(ic.extras_json,
                            '$."jira_field::Environments"') AS environment,
                        COUNT(*) AS open_count
                    FROM issue_history ih
                    JOIN issue_current ic
                        ON ic.issue_key = ih.issue_key
                        AND ic.client = ih.client AND ic.account = ih.account
                    JOIN issue_fix_version ifv
                        ON ifv.issue_key = ih.issue_key
                        AND ifv.client = ih.client AND ifv.account = ih.account
                    JOIN release_mapping rm
                        ON rm.jira_fix_version = ifv.fix_version_name
                    WHERE rm.ipp_release = ?
                      AND ifv.route_bucket = 'defect'
                      AND ih.valid_from_utc <= ?
                      AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
                      AND ih.active_flag = 1
                      AND ih.client = 'SW'
                      AND ih.account = 'BIOS'
                    GROUP BY environment
                """, [release, week_end, week_end]).fetchall()
            except Exception:
                rows = []
            by_phase: "dict[str, int]" = {"Prod": 0, "UAT": 0, "SIT": 0, "Unknown": 0}
            for r in rows:
                label = _normalize_phase(r["environment"])
                by_phase[label] = by_phase.get(label, 0) + r["open_count"]
            open_total = sum(by_phase.values())
            week_totals.append(open_total)
            try:
                dt = datetime.fromisoformat(week_end[:10])
                week_label = dt.strftime("%b %d").replace(" 0", " ").strip()
            except Exception:
                week_label = week_end[:10]
            weeks_data.append({
                "week_label": week_label,
                "week_end_utc": week_end,
                "open_total": open_total,
                "by_phase": by_phase,
            })
        direction, delta = _compute_trend_direction(week_totals)
        return {"weeks": weeks_data, "trend_direction": direction, "trend_delta": delta}
    except Exception:
        return {"weeks": [], "trend_direction": "stable", "trend_delta": 0}
    finally:
        conn.close()


def _load_defect_trend_summary(root: Path, releases_csv: str) -> dict:
    releases = [r.strip() for r in releases_csv.split(",") if r.strip()]
    if not releases:
        return {"aggregate_weeks": [], "trend_direction": "stable", "per_release": []}
    conn = _db_conn(root)
    if not conn:
        return {"aggregate_weeks": [], "trend_direction": "stable", "per_release": []}
    try:
        placeholders = ",".join("?" for _ in releases)

        # ── Weekly aggregate series ───────────────────────────────────────────
        aggregate_weeks = []
        aggregate_totals = []
        for week_end in _week_ends(8):
            try:
                rows = conn.execute(f"""
                    SELECT
                        json_extract(ic.extras_json,
                            '$."jira_field::Environments"') AS environment,
                        COUNT(*) AS open_count
                    FROM issue_history ih
                    JOIN issue_current ic
                        ON ic.issue_key = ih.issue_key
                        AND ic.client = ih.client AND ic.account = ih.account
                    JOIN issue_fix_version ifv
                        ON ifv.issue_key = ih.issue_key
                        AND ifv.client = ih.client AND ifv.account = ih.account
                    JOIN release_mapping rm
                        ON rm.jira_fix_version = ifv.fix_version_name
                    WHERE rm.ipp_release IN ({placeholders})
                      AND ifv.route_bucket = 'defect'
                      AND ih.valid_from_utc <= ?
                      AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
                      AND ih.active_flag = 1
                      AND ih.client = 'SW'
                      AND ih.account = 'BIOS'
                    GROUP BY environment
                """, releases + [week_end, week_end]).fetchall()
            except Exception:
                rows = []
            by_phase: "dict[str, int]" = {"Prod": 0, "UAT": 0, "SIT": 0, "Unknown": 0}
            for r in rows:
                label = _normalize_phase(r["environment"])
                by_phase[label] = by_phase.get(label, 0) + r["open_count"]
            open_total = sum(by_phase.values())
            aggregate_totals.append(open_total)
            try:
                dt = datetime.fromisoformat(week_end[:10])
                week_label = dt.strftime("%b %d").replace(" 0", " ").strip()
            except Exception:
                week_label = week_end[:10]
            aggregate_weeks.append({
                "week_label": week_label,
                "open_total": open_total,
                "by_phase": by_phase,
            })

        # ── Per-release summary rows ──────────────────────────────────────────
        per_release = []
        today = datetime.now(timezone.utc).replace(tzinfo=None)
        for rel in releases:
            try:
                rows = conn.execute("""
                    SELECT
                        ic.issue_key, ic.priority, ifv.status_class,
                        ifv.is_multi_release,
                        MIN(ih.valid_from_utc) AS first_seen_utc
                    FROM issue_current ic
                    JOIN issue_fix_version ifv
                        ON ifv.issue_key = ic.issue_key
                        AND ifv.client = ic.client AND ifv.account = ic.account
                    JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                    LEFT JOIN issue_history ih
                        ON ih.issue_key = ic.issue_key
                        AND ih.client = ic.client AND ih.account = ic.account
                    WHERE rm.ipp_release = ?
                      AND ifv.route_bucket = 'defect'
                      AND ic.client = 'SW'
                      AND ic.account = 'BIOS'
                    GROUP BY ic.issue_key
                """, [rel]).fetchall()
            except Exception:
                rows = []

            all_defects = [dict(r) for r in rows]
            open_d = [d for d in all_defects if d.get("status_class") in _DEFECT_OPEN_CLASSES]
            criticals = [d for d in all_defects
                         if (d.get("priority") or "").lower() in _DEFECT_CRITICAL_PRIORITIES]
            crit_open = [d for d in criticals if d.get("status_class") in _DEFECT_OPEN_CLASSES]
            late_b = 0
            oldest_age = None
            oldest_key = None
            for d in crit_open:
                fs = d.get("first_seen_utc")
                if fs:
                    try:
                        age = (today - datetime.fromisoformat(fs[:19])).days
                        if oldest_age is None or age > oldest_age:
                            oldest_age = age
                            oldest_key = d["issue_key"]
                    except ValueError:
                        pass
            for d in open_d:
                fs = d.get("first_seen_utc")
                if fs:
                    try:
                        if (today - datetime.fromisoformat(fs[:19])).days <= 7:
                            late_b += 1
                    except ValueError:
                        pass

            # Trend: run single-release trend query using last 4 snapshots
            rel_totals = []
            for week_end in _week_ends(4):
                try:
                    cnt = conn.execute("""
                        SELECT COUNT(*) FROM issue_history ih
                        JOIN issue_fix_version ifv
                            ON ifv.issue_key = ih.issue_key
                            AND ifv.client = ih.client AND ifv.account = ih.account
                        JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
                        WHERE rm.ipp_release = ?
                          AND ifv.route_bucket = 'defect'
                          AND ih.valid_from_utc <= ?
                          AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)
                          AND ih.active_flag = 1
                          AND ifv.status_class IN ('active', 'backlog')
                          AND ih.client = 'SW'
                          AND ih.account = 'BIOS'
                    """, [rel, week_end, week_end]).fetchone()[0]
                    rel_totals.append(cnt)
                except Exception:
                    rel_totals.append(0)
            trend_dir, _ = _compute_trend_direction(rel_totals)

            per_release.append({
                "release": rel,
                "bugs_open": len(open_d),
                "bugs_critical_open": len(crit_open),
                "trend_direction": trend_dir,
                "multi_release": sum(1 for d in all_defects if d.get("is_multi_release")),
                "late_breaking": late_b,
                "oldest_critical_age_days": oldest_age,
                "oldest_critical_key": oldest_key,
                "criticals_resolved": len(criticals) - len(crit_open),
                "criticals_total": len(criticals),
            })

        direction, delta = _compute_trend_direction(aggregate_totals)
        return {
            "aggregate_weeks": aggregate_weeks,
            "trend_direction": direction,
            "per_release": per_release,
        }
    except Exception:
        return {"aggregate_weeks": [], "trend_direction": "stable", "per_release": []}
    finally:
        conn.close()


def _load_release_raid(root: Path, release: str) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"raid": [], "crs": []}
    try:
        raid_rows = conn.execute("""
            SELECT
                ic.issue_key, ic.issue_type, ic.summary, ic.status,
                ic.priority, ic.active_flag, ic.resolved_at,
                hf.pov_text
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            LEFT JOIN raid_hygiene_finding hf
              ON hf.issue_key = ic.issue_key
              AND hf.client = 'SW' AND hf.account = 'BIOS'
            WHERE ic.route_bucket = 'raid'
              AND rm.ipp_release = ?
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND (
                ic.active_flag = 1
                OR (ic.active_flag = 0 AND ic.resolved_at >= date('now', '-30 days'))
              )
            ORDER BY ic.active_flag DESC, ic.priority
        """, [release]).fetchall()

        cr_rows = conn.execute("""
            SELECT
                ic.issue_key, ic.issue_type, ic.summary, ic.status,
                ic.priority, ic.active_flag, ic.resolved_at
            FROM issue_current ic
            JOIN issue_fix_version ifv ON ifv.issue_key = ic.issue_key
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE ic.route_bucket = 'change'
              AND rm.ipp_release = ?
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND (
                ic.active_flag = 1
                OR (ic.active_flag = 0 AND ic.resolved_at >= date('now', '-30 days'))
              )
            ORDER BY ic.active_flag DESC, ic.priority
        """, [release]).fetchall()

        return {
            "raid": [dict(r) for r in raid_rows],
            "crs": [dict(r) for r in cr_rows],
        }
    except Exception:
        return {"raid": [], "crs": []}
    finally:
        conn.close()


def _load_release_watch(root: Path) -> dict:
    """Per-release 'what changed / what's drifting' data for the Releases card
    grid — previously only visible one click deeper on the Dashboard/Hub, or
    not visible in this app at all.

    Combines three sources, all optional (return {} gracefully when absent):
      - qualification_trend_*.csv  (TR-01 snapshot_history.py)  -> Δ IPP pts since earliest snapshot
      - signal_drift_*.csv         (TR-03 signal_drift.py)      -> signal changed since prior run
      - release_drift_warnings.json (release_sentinel.py)       -> fix-version mapping drift/rename
    """
    import csv as _csv
    import glob as _glob

    def _latest(pattern: str) -> Optional[str]:
        matches = _glob.glob(str(root / pattern))
        return max(matches, key=os.path.getmtime) if matches else None

    result: dict[str, dict] = {}

    trend_path = _latest("cross_source/outputs/consumer/qualification_trend_*.csv")
    if trend_path:
        with open(trend_path, newline="", encoding="utf-8-sig") as fh:
            for r in _csv.DictReader(fh):
                rel = (r.get("ipp_release") or "").strip()
                if not rel:
                    continue
                result.setdefault(rel, {})["trend_pts"] = (r.get("change_pts") or "").strip()

    drift_path = _latest("cross_source/outputs/consumer/signal_drift_*.csv")
    if drift_path:
        with open(drift_path, newline="", encoding="utf-8-sig") as fh:
            for r in _csv.DictReader(fh):
                rel = (r.get("ipp_release") or "").strip()
                if not rel or "drift_severity" in result.get(rel, {}):
                    continue  # CSV is CRITICAL -> WARNING -> INFO ordered; keep most severe
                result.setdefault(rel, {})["drift_severity"] = (r.get("severity") or "").strip()
                result[rel]["drift_type"] = (r.get("drift_type") or "").strip()

    sentinel_warnings = _load_sentinel_warnings(root / _RELEASE_PAGES_DIR)
    for rel, warnings in _sentinel_by_release(sentinel_warnings).items():
        result.setdefault(rel, {})["sentinel"] = [
            {"severity": w.get("severity", "warning"), "message": w.get("message", "")}
            for w in warnings
        ]

    return result


def _load_release_narratives(root: Path) -> dict:
    """Load per-release narrative data from both pipeline outputs and merge them.

    release_narratives_*_latest.json  (release_hub.py)      → key_ask, wtm, at_risk_bullets, accomplished_bullets
    intelligence_latest.json          (generate_structural_findings.py) → headline, business_value_bullets, release_summary_bullets

    Both files are merged so the frontend receives the full field set.
    """
    hub_data  = _read_release_narratives_file(root)
    intel     = _load_intelligence(root)
    intel_nar = intel.get("release_narratives", {})

    if not hub_data and not intel_nar:
        return {}

    # Union of all release keys
    all_releases = set(hub_data) | set(intel_nar)
    merged: dict = {}
    for rel in all_releases:
        entry: dict = {}
        entry.update(hub_data.get(rel, {}))
        # Intelligence fields win for headline/bullets (richer AI output)
        for k, v in (intel_nar.get(rel) or {}).items():
            if v and (k not in entry or not entry[k]):
                entry[k] = v
        merged[rel] = entry
    return merged


_FUNNEL_STAGE_MAP = {
    "Backlog": "backlog", "New": "backlog", "To Do": "backlog",
    "Refinement": "backlog", "Analysis": "backlog", "Plan": "backlog",
    "In Progress": "in_progress", "Ready for Development": "in_progress",
    "Assessment": "in_progress", "Review": "in_progress",
    "Workstream Review": "in_progress", "Endorser Review": "in_progress",
    "Ready for SIT": "sit", "SIT Testing": "sit",
    "UAT Testing": "uat", "Test": "uat",
    "Done": "done", "Done / Change Implemented": "done",
}


def _load_funnel_data(root: Path, releases: Optional[list] = None) -> list:
    """Real JIRA-status-based pipeline funnel per release, for Feature issues only.

    Unlike cs_jira_release_pressure (which buckets by a generic dev-progress
    heuristic), this groups by actual JIRA workflow status so the funnel
    matches what a release manager would see filtering Issues by status.
    """
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        params: list = []
        rel_filter = ""
        if releases:
            placeholders = ",".join("?" for _ in releases)
            rel_filter = f"AND rm.ipp_release IN ({placeholders})"
            params = list(releases)
        rows = conn.execute(f"""
            SELECT rm.ipp_release AS release_name, ifv.status, COUNT(*) AS n
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE ifv.issue_type = 'Feature'
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              {rel_filter}
            GROUP BY rm.ipp_release, ifv.status
        """, params).fetchall()
    except Exception:
        return []
    finally:
        conn.close()

    by_release: dict = {}
    for r in rows:
        rel = r["release_name"]
        bucket = _FUNNEL_STAGE_MAP.get(r["status"], "other")
        d = by_release.setdefault(rel, {
            "release": rel, "backlog": 0, "in_progress": 0,
            "sit": 0, "uat": 0, "done": 0, "other": 0, "total": 0,
        })
        d[bucket] += r["n"]
        d["total"] += r["n"]
    return sorted(by_release.values(), key=lambda d: -d["total"])


def _load_owner_risk(root: Path, releases: Optional[list] = None, limit: int = 8) -> list:
    """Top assignees by count of Feature issues currently sitting in SIT/UAT
    for the given releases — surfaces test-throughput concentration risk
    (verified against issue_current.assignee, not a derived/heuristic field).
    """
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        params: list = []
        rel_filter = ""
        if releases:
            placeholders = ",".join("?" for _ in releases)
            rel_filter = f"AND rm.ipp_release IN ({placeholders})"
            params = list(releases)
        rows = conn.execute(f"""
            SELECT ic.assignee AS assignee, COUNT(*) AS n
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic ON ic.issue_key = ifv.issue_key
                AND ic.client = ifv.client AND ic.account = ifv.account
            WHERE ifv.issue_type = 'Feature'
              AND ifv.status IN ('SIT Testing', 'Ready for SIT', 'UAT Testing')
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND ic.assignee IS NOT NULL AND ic.assignee != ''
              {rel_filter}
            GROUP BY ic.assignee
            ORDER BY n DESC
            LIMIT ?
        """, params + [limit]).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def _load_escalations(root: Path) -> list:
    """Load ESCALATE_TO_CCB items from the exec payload (pre-computed)."""
    payload = _load_payload(root)
    er = payload.get("escalation_radar", {})
    items = er.get("escalate_to_ccb", []) + er.get("ccb_awareness", [])
    return items


def _load_decisions(root: Path) -> list:
    payload = _load_payload(root)
    dn = payload.get("decisions_needed", {})
    return dn.get("open_decisions", [])


def _search_issues(root: Path, q: str, issue_type: str = "", status: str = "",
                   fix_version: str = "", priority: str = "",
                   route_bucket: str = "", limit: int = 100) -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    q = q.strip()
    try:
        conditions = ["ic.client='SW'", "ic.account='BIOS'", "ic.active_flag=1"]
        params: list = []
        if q:
            conditions.append("(ic.issue_key LIKE ? OR ic.summary LIKE ? OR ic.assignee LIKE ?)")
            pat = f"%{q}%"
            params += [pat, pat, pat]
        if issue_type:
            conditions.append("ic.issue_type = ?")
            params.append(issue_type)
        if status:
            conditions.append("ic.status = ?")
            params.append(status)
        if fix_version:
            conditions.append("""ic.issue_key IN (
                SELECT issue_key FROM issue_fix_version
                WHERE fix_version_name LIKE ?
            )""")
            params.append(f"%{fix_version}%")
        if priority:
            conditions.append("ic.priority = ?")
            params.append(priority)
        if route_bucket:
            conditions.append("ic.route_bucket = ?")
            params.append(route_bucket)
        where = " AND ".join(conditions)
        rows = conn.execute(f"""
            SELECT ic.issue_key, ic.issue_type, ic.status, ic.priority,
                   ic.summary, ic.assignee, ic.updated_at, ic.route_bucket
            FROM issue_current ic
            WHERE {where}
            ORDER BY ic.updated_at DESC
            LIMIT ?
        """, params + [limit]).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        return [{"error": str(exc)}]
    finally:
        conn.close()


_CHAT_CFG_REL = "platform_server/config/chat_config.json"
_CHAT_FALLBACK_MESSAGE = (
    "AI chat is temporarily unavailable because the model was not reachable. "
    "Please retry once the configured provider is online."
)
_CHAT_SESSION_LOCK = threading.Lock()
_CHAT_SESSIONS: dict[str, list[dict]] = {}
_CHAT_DOMAIN_LOADERS = {
    "issues": _search_issues,
    "escalations": _load_escalations,
    "decisions": _load_decisions,
    "releases": _load_qual_data,
    "intelligence": _load_intelligence,
}


def _load_issue_types_statuses(root: Path) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {}
    try:
        types = [r[0] for r in conn.execute(
            "SELECT DISTINCT issue_type FROM issue_current WHERE client='SW' ORDER BY issue_type"
        ).fetchall()]
        statuses = [r[0] for r in conn.execute(
            "SELECT DISTINCT status FROM issue_current WHERE client='SW' ORDER BY status"
        ).fetchall()]
        return {"types": types, "statuses": statuses,
                "jira_base_url": "https://shw-agile.atlassian.net/browse"}
    except Exception:
        return {}
    finally:
        conn.close()


def _load_owners(root: Path) -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        rows = conn.execute("""
            SELECT activity_owner, release, COUNT(*) as active_count
            FROM ss_ipp_row_current
            WHERE status NOT IN ('Complete','Cancelled','Done')
              AND activity_owner IS NOT NULL AND activity_owner != ''
            GROUP BY activity_owner, release
            HAVING active_count >= 2
            ORDER BY active_count DESC
            LIMIT 60
        """).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def _load_ccb_candidates(root: Path, run_name: str) -> list:
    """Load ccb_readiness_report.csv from a run folder as a list of dicts."""
    import csv
    run_dir = root / _CCB_RUNS_DIR / run_name
    csv_path = run_dir / "ccb_readiness_report.csv"
    if not csv_path.exists():
        # fall back to cr_review_candidates.csv
        csv_path = run_dir / "cr_review_candidates.csv"
    if not csv_path.exists():
        return []
    try:
        rows = []
        with open(csv_path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                rows.append(dict(row))
        return rows
    except Exception:
        return []


def _normalize_ccb_issue_key(value: str) -> str:
    return re.sub(r"\s+", "", (value or "").strip().upper())


def _ccb_exception_file(run_dir: Path) -> Path:
    return run_dir / _CCB_EXCEPTION_FILE


def _ccb_exclusion_file(run_dir: Path) -> Path:
    return run_dir / _CCB_EXCLUSION_FILE


def _load_ccb_exception_items(run_dir: Path) -> dict[str, dict]:
    path = _ccb_exception_file(run_dir)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    items = payload if isinstance(payload, list) else payload.get("items", []) if isinstance(payload, dict) else []
    result: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        key = _normalize_ccb_issue_key(str(item.get("issue_key") or item.get("key") or ""))
        if not key:
            continue
        result[key] = {
            "issue_key": key,
            "label": str(item.get("label") or _CCB_EXCEPTION_LABEL),
            "note": str(item.get("note") or _CCB_EXCEPTION_NOTE),
            "source": str(item.get("source") or "explicit_session_request"),
            "added_at_utc": str(item.get("added_at_utc") or ""),
        }
    return result


def _save_ccb_exception_items(run_dir: Path, issue_keys: list[str]) -> dict[str, dict]:
    existing = _load_ccb_exception_items(run_dir)
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    for raw_key in issue_keys:
        key = _normalize_ccb_issue_key(raw_key)
        if not key:
            continue
        existing[key] = {
            "issue_key": key,
            "label": _CCB_EXCEPTION_LABEL,
            "note": _CCB_EXCEPTION_NOTE,
            "source": "explicit_session_request",
            "added_at_utc": existing.get(key, {}).get("added_at_utc") or timestamp,
        }
    payload = {
        "items": sorted(existing.values(), key=lambda item: item["issue_key"]),
        "updated_at_utc": timestamp,
    }
    path = _ccb_exception_file(run_dir)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return existing


def _set_ccb_exception_items(run_dir: Path, issue_keys: list[str]) -> dict[str, dict]:
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    items: dict[str, dict] = {}
    for raw_key in issue_keys:
        key = _normalize_ccb_issue_key(raw_key)
        if not key:
            continue
        items[key] = {
            "issue_key": key,
            "label": _CCB_EXCEPTION_LABEL,
            "note": _CCB_EXCEPTION_NOTE,
            "source": "explicit_session_request",
            "added_at_utc": timestamp,
        }
    payload = {
        "items": sorted(items.values(), key=lambda item: item["issue_key"]),
        "updated_at_utc": timestamp,
    }
    path = _ccb_exception_file(run_dir)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return items


def _load_ccb_excluded_items(run_dir: Path) -> dict[str, dict]:
    path = _ccb_exclusion_file(run_dir)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    items = payload if isinstance(payload, list) else payload.get("items", []) if isinstance(payload, dict) else []
    result: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        key = _normalize_ccb_issue_key(str(item.get("issue_key") or item.get("key") or ""))
        if not key:
            continue
        result[key] = {
            "issue_key": key,
            "reason": str(item.get("reason") or "Removed from this session"),
            "removed_at_utc": str(item.get("removed_at_utc") or ""),
        }
    return result


def _save_ccb_excluded_items(run_dir: Path, issue_keys: list[str]) -> dict[str, dict]:
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    items: dict[str, dict] = {}
    for raw_key in issue_keys:
        key = _normalize_ccb_issue_key(raw_key)
        if not key:
            continue
        items[key] = {
            "issue_key": key,
            "reason": "Removed from this session",
            "removed_at_utc": timestamp,
        }
    payload = {
        "items": sorted(items.values(), key=lambda item: item["issue_key"]),
        "updated_at_utc": timestamp,
    }
    path = _ccb_exclusion_file(run_dir)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return items


def _lookup_ccb_issue(root: Path, issue_key: str) -> Optional[dict]:
    key = _normalize_ccb_issue_key(issue_key)
    if not key:
        return None
    conn = _db_conn(root)
    if not conn:
        return None
    try:
        row = conn.execute(
            """
            SELECT ic.issue_key, ic.summary, ic.priority, ic.status, ic.assignee, ic.due_date, ic.issue_type,
                   GROUP_CONCAT(DISTINCT ifv.fix_version_name) AS fix_versions
            FROM issue_current ic
            LEFT JOIN issue_fix_version ifv
                   ON ifv.issue_key = ic.issue_key
                  AND ifv.client = ic.client AND ifv.account = ic.account
            WHERE ic.client='SW' AND ic.account='BIOS' AND ic.issue_key=?
            GROUP BY ic.issue_key, ic.summary, ic.priority, ic.status, ic.assignee, ic.due_date, ic.issue_type
            """,
            (key,),
        ).fetchone()
    except Exception:
        return None
    finally:
        conn.close()
    if not row:
        return None
    return {
        "key": row["issue_key"],
        "summary": row["summary"] or "",
        "priority": row["priority"] or "",
        "status": row["status"] or "",
        "assignee": row["assignee"] or "",
        "due_date": row["due_date"] or "",
        "fix_versions": row["fix_versions"] or "",
        "issue_type": row["issue_type"] or "",
    }


def _load_ccb_responses(root: Path, run_name: str) -> list:
    """List individual brief files in the responses/ folder of a run."""
    run_dir = root / _CCB_RUNS_DIR / run_name
    resp_dir = run_dir / "responses"
    if not resp_dir.exists():
        return []
    excluded_map = _load_ccb_excluded_items(run_dir)
    import json as _json
    result = []
    for md_file in sorted(resp_dir.glob("*_brief.md")):
        key = md_file.stem.replace("_brief", "")
        if _normalize_ccb_issue_key(key) in excluded_map:
            continue
        record = {}
        json_path = md_file.with_name(md_file.stem.replace("_brief", "_record") + ".json")
        if json_path.exists():
            try:
                rec = _json.loads(json_path.read_text(encoding="utf-8"))
                if "record" in rec and isinstance(rec["record"], dict):
                    rec = rec["record"]
                record = rec
            except Exception:
                pass
        decision = (record.get("recommended_decision")
                    or record.get("recommended_posture")
                    or "")
        intent   = (record.get("change_intent")
                    or record.get("situation_summary", ""))[:80]
        raid_type = record.get("raid_type", "")
        inclusion = record.get("inclusion") if isinstance(record.get("inclusion"), dict) else {}
        result.append({
            "key":      key,
            "decision": decision,
            "intent":   intent,
            "raid":     bool(raid_type),
            "exception_item": inclusion.get("mode") == "exception",
            "inclusion_label": inclusion.get("label") or "",
            "inclusion_note": inclusion.get("note") or "",
            "mtime":    md_file.stat().st_mtime,
        })
    result.sort(key=lambda x: x["key"])
    return result


_PRECEDENT_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being", "this",
    "that", "these", "those", "and", "or", "but", "not", "no", "to", "of", "in",
    "on", "at", "for", "with", "by", "from", "as", "it", "its", "they", "them",
    "their", "will", "would", "can", "could", "has", "have", "had", "than",
    "then", "so", "if", "any", "all", "which", "who", "what", "when", "where",
}


def _precedent_tokens(text: str) -> set:
    words = re.findall(r"[a-zA-Z]{3,}", (text or "").lower())
    return {w for w in words if w not in _PRECEDENT_STOPWORDS}


def _load_all_cr_records(root: Path) -> dict:
    """Scan every *_cr_review run's responses/*_record.json across all of
    history, deduped by issue_key (keeping the most recent by file mtime).
    79 files across 11 runs as of writing — cheap to scan live, no caching
    needed at this scale."""
    runs_dir = root / _CCB_RUNS_DIR
    if not runs_dir.exists():
        return {}
    out: dict = {}
    for run_dir in sorted(runs_dir.iterdir()):
        if not run_dir.is_dir() or not run_dir.name.endswith("_cr_review"):
            continue
        resp_dir = run_dir / "responses"
        if not resp_dir.exists():
            continue
        for f in resp_dir.glob("*_record.json"):
            key = f.stem.replace("_record", "")
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
                record = raw.get("record") if isinstance(raw.get("record"), dict) else raw
            except Exception:
                continue
            mtime = f.stat().st_mtime
            existing = out.get(key)
            if not existing or mtime > existing["mtime"]:
                out[key] = {"record": record, "run_stamp": run_dir.name, "mtime": mtime}
    return out


def _find_precedents(root: Path, current_key: str, current_record: dict, limit: int = 5) -> list:
    """Keyword + type overlap against every other CR/RAID item ever reviewed —
    NOT semantic/embedding search (nothing like that exists in this codebase).
    Labeled honestly in the UI as keyword+type matching. Self-improving over
    time: as ccb_human_decision accumulates real board outcomes, precedent
    results surface what the board actually decided, not just what the AI
    recommended."""
    all_records = _load_all_cr_records(root)
    current_text = " ".join([
        current_record.get("change_intent") or current_record.get("situation_summary") or "",
        current_record.get("blocking_fact") or "",
    ])
    current_tokens = _precedent_tokens(current_text)
    current_type = current_record.get("raid_type") or "CR"

    scored = []
    for key, entry in all_records.items():
        if key == current_key or not current_tokens:
            continue
        rec = entry["record"]
        cand_text = " ".join([
            rec.get("change_intent") or rec.get("situation_summary") or "",
            rec.get("blocking_fact") or "",
        ])
        cand_tokens = _precedent_tokens(cand_text)
        if not cand_tokens:
            continue
        union = current_tokens | cand_tokens
        overlap = len(current_tokens & cand_tokens) / len(union) if union else 0
        type_bonus = 0.15 if (rec.get("raid_type") or "CR") == current_type else 0
        score = overlap + type_bonus
        if score < 0.08:
            continue
        scored.append({
            "issue_key": key,
            "score": round(score, 3),
            "summary": (rec.get("change_intent") or rec.get("situation_summary") or "")[:180],
            "ai_recommendation": rec.get("recommended_decision") or rec.get("recommended_posture") or "",
            "run_stamp": entry["run_stamp"],
            "human_decision": None,
            "human_rationale": None,
        })
    scored.sort(key=lambda x: -x["score"])
    top = scored[:limit]

    conn = _db_conn(root)
    if conn:
        try:
            _ensure_ccb_decision_table(conn)
            for item in top:
                row = conn.execute("""
                    SELECT decision, rationale FROM ccb_human_decision
                    WHERE client='SW' AND account='BIOS' AND issue_key=?
                    ORDER BY decided_at_utc DESC LIMIT 1
                """, (item["issue_key"],)).fetchone()
                if row:
                    item["human_decision"] = row["decision"]
                    item["human_rationale"] = row["rationale"]
        except Exception:
            pass
        finally:
            conn.close()
    return top


def _load_cr_detail(root: Path, run_name: str, issue_key: str) -> Optional[dict]:
    """Full record.json content for one CR — the richer fields (decision_points,
    linked_issues with relevance flags, blocking_fact, items_in_scope) that
    exist on disk but aren't exposed by /api/ccb/responses, which only reads
    a thin summary. Used by the CCB Session facilitation view."""
    run_dir = root / _CCB_RUNS_DIR / run_name
    json_path = run_dir / "responses" / f"{issue_key}_record.json"
    if not json_path.exists():
        return None
    try:
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        record = raw.get("record") if isinstance(raw.get("record"), dict) else raw
        return record
    except Exception:
        return None


_CCB_DECISION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ccb_human_decision (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    client             TEXT NOT NULL,
    account            TEXT NOT NULL,
    run_stamp          TEXT NOT NULL,
    issue_key          TEXT NOT NULL,
    decision           TEXT,
    rationale          TEXT,
    action_items_json  TEXT,
    decided_by         TEXT,
    decided_at_utc     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(client, account, run_stamp, issue_key)
);
CREATE INDEX IF NOT EXISTS idx_chd_run ON ccb_human_decision (client, account, run_stamp);
"""


def _ensure_ccb_decision_table(conn: sqlite3.Connection) -> None:
    # Defensive create — platform_server.py runs standalone and isn't
    # guaranteed to run after migration 0005 has been applied by the pipeline.
    conn.executescript(_CCB_DECISION_TABLE_SQL)
    conn.commit()


def _load_human_decisions(root: Path, run_name: str) -> dict:
    """issue_key -> {decision, rationale, action_items, decided_by, decided_at_utc}."""
    conn = _db_conn(root)
    if not conn:
        return {}
    try:
        _ensure_ccb_decision_table(conn)
        rows = conn.execute("""
            SELECT issue_key, decision, rationale, action_items_json, decided_by, decided_at_utc
            FROM ccb_human_decision
            WHERE client='SW' AND account='BIOS' AND run_stamp=?
        """, (run_name,)).fetchall()
        out = {}
        for r in rows:
            action_items = []
            if r["action_items_json"]:
                try:
                    action_items = json.loads(r["action_items_json"])
                except Exception:
                    action_items = []
            out[r["issue_key"]] = {
                "decision": r["decision"],
                "rationale": r["rationale"],
                "action_items": action_items,
                "decided_by": r["decided_by"],
                "decided_at_utc": r["decided_at_utc"],
            }
        return out
    except Exception:
        return {}
    finally:
        conn.close()


def _save_human_decision(root: Path, run_name: str, issue_key: str, decision: str,
                          rationale: str, action_items: list, decided_by: str = "") -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"ok": False, "error": "DB not available"}
    try:
        _ensure_ccb_decision_table(conn)
        conn.execute("""
            INSERT INTO ccb_human_decision
                (client, account, run_stamp, issue_key, decision, rationale, action_items_json, decided_by, decided_at_utc)
            VALUES ('SW', 'BIOS', ?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(client, account, run_stamp, issue_key) DO UPDATE SET
                decision = excluded.decision,
                rationale = excluded.rationale,
                action_items_json = excluded.action_items_json,
                decided_by = excluded.decided_by,
                decided_at_utc = excluded.decided_at_utc
        """, (run_name, issue_key, decision, rationale, json.dumps(action_items), decided_by))
        conn.commit()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        conn.close()


# ── IPP Hygiene (OPS-1) ──────────────────────────────────────────────────────
# Detection (ipp_hygiene_finding) is objective/batch, written by
# Smartsheet/scripts/ss_hygiene.py + ss_hygiene_pov.py via migration
# 0006_ipp_hygiene.sql. Whether a finding is ready to route to its row owner
# is a PMO judgment call, so it's tracked here exactly like ccb_human_decision
# above: a small table, a defensive CREATE TABLE IF NOT EXISTS, and load/save
# helpers wired to REST endpoints. Nothing is ever auto-sent — "approved" only
# marks an item ready to route; the actual send/copy stays a manual, human
# action in the SPA.

_IPP_HYGIENE_ROUTING_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ipp_hygiene_routing_decision (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    client             TEXT NOT NULL,
    account            TEXT NOT NULL,
    row_id             TEXT NOT NULL,
    check_type         TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending',
    reviewed_by        TEXT,
    reviewed_at_utc    TEXT,
    notes              TEXT,
    UNIQUE(client, account, row_id, check_type)
);
CREATE INDEX IF NOT EXISTS idx_ihrd_status ON ipp_hygiene_routing_decision (client, account, status);
"""


def _ensure_hygiene_routing_table(conn: sqlite3.Connection) -> None:
    # Defensive create — platform_server.py runs standalone and isn't
    # guaranteed to run after migration 0006 has been applied by the pipeline.
    conn.executescript(_IPP_HYGIENE_ROUTING_TABLE_SQL)
    conn.commit()


def _load_hygiene_findings(root: Path, theme: str = "", owner: str = "", status: str = "") -> list:
    """Open findings joined with routing status (default 'pending' when no decision recorded yet)."""
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        _ensure_hygiene_routing_table(conn)
        # NOTE: the Smartsheet/IPP engagement uses client='sw_bios', account='bios_ipp'
        # (from ss_engagement_config.json) — a DIFFERENT namespace than the JIRA-side
        # 'SW'/'BIOS' used for ccb_human_decision above. ipp_hygiene_finding is written
        # by ss_hygiene.py using the Smartsheet tokens, so queries here must match.
        clauses = ["f.client = 'sw_bios'", "f.account = 'bios_ipp'"]
        params: list = []
        if theme:
            clauses.append("f.theme = ?")
            params.append(theme)
        if owner:
            clauses.append("f.activity_owner = ?")
            params.append(owner)
        sql = f"""
            SELECT f.row_id, f.check_type, f.theme, f.severity, f.release,
                   f.project_milestone, f.activity, f.activity_owner, f.team_responsible,
                   f.description, f.first_detected_date, f.last_seen_date,
                   f.pov_text, f.pov_generated_at,
                   COALESCE(d.status, 'pending') AS routing_status,
                   d.reviewed_by, d.reviewed_at_utc, d.notes
            FROM ipp_hygiene_finding f
            LEFT JOIN ipp_hygiene_routing_decision d
                ON d.client = f.client AND d.account = f.account
               AND d.row_id = f.row_id AND d.check_type = f.check_type
            WHERE {' AND '.join(clauses)}
            ORDER BY CASE f.severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' THEN 1 ELSE 2 END,
                     f.first_detected_date ASC
        """
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        if status:
            rows = [r for r in rows if r["routing_status"] == status]
        return rows
    except Exception:
        return []
    finally:
        conn.close()


# ── /api/provenance helpers ────────────────────────────────────────────────

def _load_ss_engagement(root: Path) -> tuple:
    """Return (client, account) from Smartsheet engagement config."""
    cfg_path = root / "Smartsheet" / "config" / "ss_engagement_config.json"
    if not cfg_path.exists():
        return ("", "")
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        return cfg.get("client", ""), cfg.get("account", "")
    except Exception:
        return ("", "")


def _load_provenance_events(root: Path) -> dict:
    """Load change ledger events for the Data Provenance Panel."""
    conn = _db_conn(root)
    if not conn:
        return {"events": [], "pending_ack": False, "has_data": False}
    client, account = _load_ss_engagement(root)
    try:
        # Verify table exists
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "ss_change_ledger" not in tables:
            return {"events": [], "pending_ack": False, "has_data": False}

        where = ""
        params: list = []
        if client and account:
            where  = "WHERE client = ? AND account = ?"
            params = [client, account]

        rows = conn.execute(
            f"""
            SELECT ledger_id, batch_id, detected_at, change_type, impact_class,
                   confidence_score, old_value, new_value, plain_language_text,
                   affected_reports_json, status, acknowledged_by, acknowledged_at,
                   resolution_notes, details_json
            FROM ss_change_ledger
            {where}
            ORDER BY detected_at DESC
            LIMIT 50
            """,
            params,
        ).fetchall()

        cols = [
            "ledger_id", "batch_id", "detected_at", "change_type", "impact_class",
            "confidence_score", "old_value", "new_value", "plain_language_text",
            "affected_reports_json", "status", "acknowledged_by", "acknowledged_at",
            "resolution_notes", "details_json",
        ]
        events = []
        for r in rows:
            d = dict(zip(cols, r))
            d["affected_reports"] = json.loads(d.pop("affected_reports_json") or "[]")
            d["details"]          = json.loads(d.pop("details_json") or "{}")
            events.append(d)

        pending_ack = any(
            e["status"] in ("pending_ack", "escalated") for e in events
        )
        return {"events": events, "pending_ack": pending_ack, "has_data": True}
    except Exception:
        return {"events": [], "pending_ack": False, "has_data": False}
    finally:
        conn.close()


def _acknowledge_provenance_event(
    root: Path,
    ledger_id: int,
    action: str,
    acknowledged_by: str,
    notes: str,
) -> dict:
    """Update a change ledger entry status.

    action: 'acknowledge' | 'escalate' | 'dismiss'
    """
    status_map = {
        "acknowledge": "acknowledged",
        "escalate":    "escalated",
        "dismiss":     "dismissed",
    }
    new_status = status_map.get(action)
    if not new_status:
        return {"error": f"Unknown action: {action}"}

    conn = _db_conn(root)
    if not conn:
        return {"error": "DB unavailable"}
    try:
        now = datetime.now(timezone.utc).isoformat()
        client, account = _load_ss_engagement(root)
        conn.execute(
            "UPDATE ss_change_ledger "
            "SET status = ?, acknowledged_by = ?, acknowledged_at = ?, "
            "    resolution_notes = ? "
            "WHERE ledger_id = ?"
            + (" AND client = ? AND account = ?" if client and account else ""),
            (new_status, acknowledged_by or "unknown", now, notes or "", ledger_id)
            + ((client, account) if client and account else ()),
        )
        conn.commit()
        return {"success": True, "ledger_id": ledger_id, "new_status": new_status}
    except Exception as exc:
        return {"error": str(exc)}
    finally:
        conn.close()


def _load_hygiene_summary(root: Path) -> dict:
    """Theme/severity counts + owner/age rollups for the KPI strip and theme cards."""
    findings = _load_hygiene_findings(root)
    by_theme: dict = {}
    owners: set = set()
    high_count = 0
    oldest_days = 0
    today = datetime.now(timezone.utc)
    for f in findings:
        if f["severity"] == "HIGH":
            high_count += 1
        owner = (f.get("activity_owner") or "").strip()
        if owner:
            owners.add(owner)
        try:
            d = datetime.strptime(f["first_detected_date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            oldest_days = max(oldest_days, (today - d).days)
        except (ValueError, TypeError, KeyError):
            pass
        t = by_theme.setdefault(f["theme"], {"theme": f["theme"], "count": 0,
                                              "high_count": 0, "medium_count": 0, "low_count": 0})
        t["count"] += 1
        t[f'{f["severity"].lower()}_count'] += 1
    return {
        "total_open":      len(findings),
        "high_count":      high_count,
        "theme_count":     len(by_theme),
        "owners_affected": len(owners),
        "oldest_days_open": oldest_days,
        "themes":          sorted(by_theme.values(), key=lambda t: -t["high_count"]),
    }


def _save_hygiene_decision(root: Path, row_id: str, check_type: str, status: str,
                            reviewed_by: str = "", notes: str = "") -> dict:
    if status not in ("pending", "approved", "rejected", "routed"):
        return {"ok": False, "error": f"Invalid status: {status}"}
    conn = _db_conn(root)
    if not conn:
        return {"ok": False, "error": "DB not available"}
    try:
        _ensure_hygiene_routing_table(conn)
        conn.execute("""
            INSERT INTO ipp_hygiene_routing_decision
                (client, account, row_id, check_type, status, reviewed_by, reviewed_at_utc, notes)
            VALUES ('sw_bios', 'bios_ipp', ?, ?, ?, ?, datetime('now'), ?)
            ON CONFLICT(client, account, row_id, check_type) DO UPDATE SET
                status          = excluded.status,
                reviewed_by     = excluded.reviewed_by,
                reviewed_at_utc = excluded.reviewed_at_utc,
                notes           = excluded.notes
        """, (row_id, check_type, status, reviewed_by, notes))
        conn.commit()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        conn.close()


def _build_hygiene_package(root: Path, owner: str) -> dict:
    """Assemble approved findings for one owner into a copy-ready text block,
    grouped by theme, each with its cached POV. Pure server-side templating —
    no AI call here; POV text is already cached on the finding."""
    findings = [f for f in _load_hygiene_findings(root, owner=owner) if f["routing_status"] == "approved"]
    by_theme: dict = {}
    for f in findings:
        by_theme.setdefault(f["theme"], []).append(f)

    lines = [f"IPP Hygiene — items for {owner or '(unassigned)'}", ""]
    for theme in sorted(by_theme.keys()):
        lines.append(f"## {theme}")
        for f in by_theme[theme]:
            label = f["project_milestone"] or f["activity"] or f["row_id"]
            lines.append(f"- [{f['release'] or 'n/a'}] {label}")
            lines.append(f"  Issue: {f['description']}")
            if f.get("pov_text"):
                lines.append(f"  POV (please validate): {f['pov_text']}")
        lines.append("")

    return {
        "owner":         owner,
        "item_count":    len(findings),
        "theme_count":   len(by_theme),
        "package_text":  "\n".join(lines).strip(),
    }


# ── RAID Hygiene Console ──────────────────────────────────────────────────────
# Detection (raid_hygiene_finding / raid_hygiene_item_snapshot) is objective/
# batch, written by JIRA/scripts/raid_hygiene.py + raid_hygiene_pov.py via
# migration 0014_raid_hygiene.sql, over the same JIRA canonical issue tables
# (client='SW', account='BIOS') used elsewhere in this file. Whether a finding
# is ready to route, acknowledged, or held as a deliberate PMO exception is a
# human judgment call, tracked exactly like ipp_hygiene_routing_decision above:
# a small table, a defensive CREATE TABLE IF NOT EXISTS, and load/save helpers
# wired to REST endpoints. Nothing is ever auto-sent or routed to Jira —
# /package only assembles a copy-ready text block; the actual send stays a
# manual, human action in the SPA.

_RAID_HYGIENE_ROUTING_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS raid_hygiene_routing_decision (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    client                      TEXT NOT NULL,
    account                     TEXT NOT NULL,
    issue_key                   TEXT NOT NULL,
    check_type                  TEXT NOT NULL,
    status                      TEXT NOT NULL DEFAULT 'pending',
    queue                       TEXT,
    reviewed_by                 TEXT,
    reviewed_at_utc             TEXT,
    notes                       TEXT,
    exception_reason            TEXT,
    exception_reserved_by       TEXT,
    exception_reserved_at_utc   TEXT,
    exception_expires_date      TEXT,
    UNIQUE(client, account, issue_key, check_type)
);
CREATE INDEX IF NOT EXISTS idx_rhrd_status ON raid_hygiene_routing_decision (client, account, status);
"""

_RAID_HYGIENE_STALE_BUSINESS_DAYS = 14
_RAID_HYGIENE_ALLOWED_DECISION_STATUSES = (
    "pending", "acknowledged", "exception_reserved", "routed", "resolved",
)


def _ensure_raid_hygiene_routing_table(conn: sqlite3.Connection) -> None:
    # Defensive create — platform_server.py runs standalone and isn't
    # guaranteed to run after migration 0014 has been applied by the pipeline.
    conn.executescript(_RAID_HYGIENE_ROUTING_TABLE_SQL)
    conn.commit()


def _load_raid_hygiene_config(root: Path) -> dict:
    cfg_path = root / "JIRA" / "config" / "profiles" / "raid_hygiene_config_sw_bios.json"
    if not cfg_path.exists():
        return {}
    with open(cfg_path, encoding="utf-8") as fh:
        return json.load(fh)


def _compute_raid_hygiene_freshness(root: Path, conn: sqlite3.Connection) -> dict:
    """Run-level source-freshness signal, computed with raid_hygiene.py's own
    compute_data_freshness() so this never drifts from the deterministic
    core's definition of "fresh". Returns an explicit "unavailable" status
    (never silently omitted) when the config or module can't be loaded."""
    if not _raid_hygiene_mod or not _RaidBusinessCalendar:
        return {"status": "unavailable", "limitation": "raid_hygiene module is not importable."}
    config = _load_raid_hygiene_config(root)
    if not config:
        return {"status": "unavailable", "limitation": "RAID hygiene config not found."}
    try:
        calendar = _RaidBusinessCalendar.from_config(config)
        max_days = int((config.get("data_freshness") or {}).get("max_source_age_business_days", 1))
        as_of = datetime.now(timezone.utc).date()
        return _raid_hygiene_mod.compute_data_freshness(conn, "SW", "BIOS", calendar, as_of, max_days)
    except Exception as exc:
        return {"status": "unavailable", "limitation": f"Freshness computation failed: {exc}"}


def _load_raid_hygiene_findings(root: Path, queue: str = "", assignee: str = "", cohort: str = "",
                                 action_priority: str = "", status: str = "", theme: str = "") -> list:
    """Open findings joined with routing status (default 'pending' when no
    decision recorded yet) and the finding's own cached AI POV."""
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        _ensure_raid_hygiene_routing_table(conn)
        clauses = ["f.client = 'SW'", "f.account = 'BIOS'"]
        params: list = []
        if theme:
            clauses.append("f.theme = ?")
            params.append(theme)
        if queue:
            clauses.append("f.queue = ?")
            params.append(queue)
        if assignee:
            clauses.append("f.assignee = ?")
            params.append(assignee)
        if cohort:
            clauses.append("f.cohort = ?")
            params.append(cohort)
        if action_priority:
            clauses.append("f.action_priority = ?")
            params.append(action_priority)
        sql = f"""
            SELECT f.issue_key, f.check_type, f.theme, f.severity, f.queue, f.cohort,
                   f.action_priority, f.issue_type, f.route_bucket, f.status, f.priority,
                   f.assignee, f.reporter, f.product_line,
                   f.summary, f.created_at, f.due_date, f.age_business_days,
                   f.staleness_business_days, f.last_meaningful_update_date,
                   f.overdue_flag, f.overdue_business_days, f.sla_breach,
                   f.response_sla_business_days, f.response_due_date,
                   f.clean_compliance_eligible, f.description,
                   f.first_detected_date, f.last_seen_date,
                   f.pov_text, f.pov_fingerprint, f.pov_generated_at_utc,
                   COALESCE(d.status, 'pending') AS routing_status,
                   d.reviewed_by, d.reviewed_at_utc, d.notes,
                   d.exception_reason, d.exception_reserved_by,
                   d.exception_reserved_at_utc, d.exception_expires_date
            FROM raid_hygiene_finding f
            LEFT JOIN raid_hygiene_routing_decision d
                ON d.client = f.client AND d.account = f.account
               AND d.issue_key = f.issue_key AND d.check_type = f.check_type
            WHERE {' AND '.join(clauses)}
            ORDER BY CASE f.action_priority
                         WHEN 'CRITICAL' THEN 0 WHEN 'HIGH' THEN 1
                         WHEN 'MEDIUM' THEN 2 ELSE 3 END,
                     f.first_detected_date ASC
        """
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        if status:
            rows = [r for r in rows if r["routing_status"] == status]
        return rows
    finally:
        conn.close()


def _load_raid_hygiene_summary(root: Path) -> dict:
    """Population/compliance/priority/freshness rollup for the KPI strip.

    active_population / clean_eligible_count / clean_compliant_count are
    derived from the latest raid_hygiene_item_snapshot date (which covers
    every in-scope issue, active AND closed — see migration 0014's docstring)
    filtered to is_closed=0, so the population count doesn't depend on a
    findings table that only tracks currently-open findings. Everything else
    (Action Priority mix, overdue/stale/missing-data counts) comes from the
    current findings themselves.
    """
    findings = _load_raid_hygiene_findings(root)
    action_queue = [f for f in findings if f["theme"] == "Action Queue"]
    data_hygiene_issue_keys: set = {
        f["issue_key"] for f in findings if f["theme"] == "Data Hygiene"
    }

    action_priority_counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "ROUTINE": 0}
    overdue_count = 0
    stale_count = 0
    for f in action_queue:
        ap = f.get("action_priority") or ""
        if ap in action_priority_counts:
            action_priority_counts[ap] += 1
        if f.get("overdue_flag"):
            overdue_count += 1
        sbd = f.get("staleness_business_days")
        if sbd is not None and sbd > _RAID_HYGIENE_STALE_BUSINESS_DAYS:
            stale_count += 1

    missing_data_count = len({
        f["issue_key"] for f in findings if f["check_type"] == "missing_required_fields"
    })

    active_population = len(action_queue)
    clean_eligible_count = 0
    clean_compliant_count = 0
    latest_snapshot_date = None
    freshness = {"status": "unavailable", "limitation": "Database unavailable."}

    conn = _db_conn(root)
    if conn:
        try:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "raid_hygiene_item_snapshot" in tables:
                row = conn.execute(
                    "SELECT MAX(snapshot_date) FROM raid_hygiene_item_snapshot "
                    "WHERE client = 'SW' AND account = 'BIOS'"
                ).fetchone()
                latest_snapshot_date = row[0] if row else None
                if latest_snapshot_date:
                    snap_rows = conn.execute(
                        "SELECT issue_key, clean_compliance_eligible FROM raid_hygiene_item_snapshot "
                        "WHERE client = 'SW' AND account = 'BIOS' AND snapshot_date = ? AND is_closed = 0",
                        (latest_snapshot_date,),
                    ).fetchall()
                    active_population = len(snap_rows)
                    clean_eligible_count = sum(1 for r in snap_rows if r[1])
                    clean_compliant_count = sum(
                        1 for r in snap_rows if r[1] and r[0] not in data_hygiene_issue_keys
                    )
            freshness = _compute_raid_hygiene_freshness(root, conn)
        finally:
            conn.close()

    return {
        "active_population":      active_population,
        "clean_eligible_count":   clean_eligible_count,
        "clean_compliant_count":  clean_compliant_count,
        "action_priority_counts": action_priority_counts,
        "overdue_count":          overdue_count,
        "stale_count":            stale_count,
        "missing_data_count":     missing_data_count,
        "data_freshness":         freshness,
        "latest_snapshot_date":   latest_snapshot_date,
    }


def _load_raid_hygiene_trends(root: Path, days: int = 30) -> dict:
    """Compare consecutive daily raid_hygiene_item_snapshot rows to derive
    inflow/closures/reopened/newly-overdue/newly-stale/cohort-movement,
    returning a bounded recent daily series (see migration 0014's docstring
    on why snapshots cover ALL issues, including closed, for exactly this
    purpose)."""
    n_days = max(1, min(int(days or 30), 180))
    conn = _db_conn(root)
    if not conn:
        return {"as_of": None, "days": []}
    try:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "raid_hygiene_item_snapshot" not in tables:
            return {"as_of": None, "days": []}

        all_dates = [r[0] for r in conn.execute(
            "SELECT DISTINCT snapshot_date FROM raid_hygiene_item_snapshot "
            "WHERE client = 'SW' AND account = 'BIOS' ORDER BY snapshot_date ASC"
        ).fetchall()]
        if not all_dates:
            return {"as_of": None, "days": []}

        # +1 day of lookback so the oldest day in the bounded series can still
        # compute a diff against its predecessor.
        bounded_dates = all_dates[-(n_days + 1):]

        by_date: dict = {}
        for d in bounded_dates:
            rows = conn.execute(
                "SELECT issue_key, is_closed, cohort, overdue_flag, staleness_business_days "
                "FROM raid_hygiene_item_snapshot "
                "WHERE client = 'SW' AND account = 'BIOS' AND snapshot_date = ?",
                (d,),
            ).fetchall()
            by_date[d] = {
                r[0]: {
                    "is_closed": bool(r[1]),
                    "cohort": r[2],
                    "overdue_flag": bool(r[3]),
                    "staleness_business_days": r[4],
                }
                for r in rows
            }

        series = []
        for i in range(1, len(bounded_dates)):
            prev_date, cur_date = bounded_dates[i - 1], bounded_dates[i]
            prev, cur = by_date[prev_date], by_date[cur_date]

            inflow = sum(1 for k in cur if k not in prev)
            closures = sum(
                1 for k in cur if k in prev and not prev[k]["is_closed"] and cur[k]["is_closed"]
            )
            reopened = sum(
                1 for k in cur if k in prev and prev[k]["is_closed"] and not cur[k]["is_closed"]
            )
            newly_overdue = sum(
                1 for k in cur
                if k in prev and not cur[k]["is_closed"]
                and not prev[k]["overdue_flag"] and cur[k]["overdue_flag"]
            )
            newly_stale = sum(
                1 for k in cur
                if k in prev and not cur[k]["is_closed"]
                and (prev[k]["staleness_business_days"] or 0) <= _RAID_HYGIENE_STALE_BUSINESS_DAYS
                and (cur[k]["staleness_business_days"] or 0) > _RAID_HYGIENE_STALE_BUSINESS_DAYS
            )
            cohort_movement = sum(
                1 for k in cur
                if k in prev and not cur[k]["is_closed"] and not prev[k]["is_closed"]
                and prev[k]["cohort"] != cur[k]["cohort"]
            )
            active_count = sum(1 for v in cur.values() if not v["is_closed"])
            prev_active_count = sum(1 for v in prev.values() if not v["is_closed"])

            series.append({
                "date":                cur_date,
                "active_count":        active_count,
                "inflow":              inflow,
                "closures":            closures,
                "reopened":            reopened,
                "newly_overdue":       newly_overdue,
                "newly_stale":         newly_stale,
                "cohort_movement":     cohort_movement,
                "net_backlog_change":  active_count - prev_active_count,
            })

        return {"as_of": bounded_dates[-1], "days": series}
    finally:
        conn.close()


def _save_raid_hygiene_decision(root: Path, issue_key: str, check_type: str, status: str,
                                 reviewed_by: str = "", notes: str = "",
                                 exception_reason: str = "", exception_reserved_by: str = "",
                                 exception_expires_date: str = "") -> dict:
    if status not in _RAID_HYGIENE_ALLOWED_DECISION_STATUSES:
        return {"ok": False, "error": f"Invalid status: {status}"}
    conn = _db_conn(root)
    if not conn:
        return {"ok": False, "error": "DB not available"}
    try:
        _ensure_raid_hygiene_routing_table(conn)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        exception_reserved_at_utc = now if status == "exception_reserved" else None
        conn.execute("""
            INSERT INTO raid_hygiene_routing_decision
                (client, account, issue_key, check_type, status, reviewed_by, reviewed_at_utc,
                 notes, exception_reason, exception_reserved_by, exception_reserved_at_utc,
                 exception_expires_date)
            VALUES ('SW', 'BIOS', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(client, account, issue_key, check_type) DO UPDATE SET
                status                    = excluded.status,
                reviewed_by               = excluded.reviewed_by,
                reviewed_at_utc           = excluded.reviewed_at_utc,
                notes                     = excluded.notes,
                exception_reason          = excluded.exception_reason,
                exception_reserved_by     = excluded.exception_reserved_by,
                exception_reserved_at_utc = excluded.exception_reserved_at_utc,
                exception_expires_date    = excluded.exception_expires_date
        """, (issue_key, check_type, status, reviewed_by, now, notes,
              exception_reason, exception_reserved_by, exception_reserved_at_utc,
              exception_expires_date))
        conn.commit()
        return {"ok": True}
    except sqlite3.Error as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        conn.close()


def _build_raid_hygiene_package(root: Path, queue: str = "") -> dict:
    """Assemble actionable (pending/acknowledged) findings into a copy-ready
    text block, grouped by operating queue then assignee, each with its
    deterministic detection reason (the finding's own `description`) and
    optional cached AI POV. Pure server-side templating — no AI call here
    and nothing is ever sent; POV text is already cached on the finding."""
    findings = [
        f for f in _load_raid_hygiene_findings(root, theme="Action Queue", queue=queue)
        if f["routing_status"] in ("pending", "acknowledged")
    ]

    by_queue: dict = {}
    for f in findings:
        q = by_queue.setdefault(f["queue"] or "unassigned_queue", {})
        a = q.setdefault((f["assignee"] or "").strip() or "(unassigned)", [])
        a.append(f)

    lines = ["RAID Hygiene Package", ""]
    groups = []
    for queue_name in sorted(by_queue.keys()):
        assignees = by_queue[queue_name]
        lines.append(f"## Queue: {queue_name}")
        assignee_groups = []
        queue_item_count = 0
        for assignee_name in sorted(assignees.keys()):
            items = assignees[assignee_name]
            lines.append(f"### {assignee_name}")
            item_payload = []
            for f in items:
                lines.append(f"- {f['issue_key']} [{f['action_priority'] or 'n/a'}]: {f['description']}")
                if f.get("pov_text"):
                    lines.append(f"  POV (please validate): {f['pov_text']}")
                item_payload.append({
                    "issue_key":       f["issue_key"],
                    "summary":         f["summary"],
                    "cohort":          f["cohort"],
                    "action_priority": f["action_priority"],
                    "reason":          f["description"],
                    "pov_text":        f.get("pov_text") or None,
                    "routing_status":  f["routing_status"],
                })
            assignee_groups.append({
                "assignee":   assignee_name,
                "item_count": len(items),
                "items":      item_payload,
            })
            queue_item_count += len(items)
        groups.append({
            "queue":          queue_name,
            "item_count":     queue_item_count,
            "assignee_count": len(assignee_groups),
            "assignees":      assignee_groups,
        })
        lines.append("")

    return {
        "queue_filter":  queue or None,
        "item_count":    len(findings),
        "queue_count":   len(groups),
        "groups":        groups,
        "package_text":  "\n".join(lines).strip(),
    }


def _load_minutes_summary(root: Path) -> dict:
    mm_config_path = root / "meeting_minutes" / "config" / "meeting_minutes_config.json"
    mm_cfg = json.loads(mm_config_path.read_text(encoding="utf-8")) if mm_config_path.exists() else {}
    jira_base_url = mm_cfg.get("jira_base_url", "")

    conn = _db_conn(root)
    if not conn:
        return {"session_count": 0, "open_actions": 0, "high_patterns": 0, "top_theme": None,
                "jira_base_url": jira_base_url}
    try:
        session_count = (conn.execute("SELECT COUNT(*) FROM meeting_session").fetchone() or [0])[0]
        open_actions = (conn.execute(
            """SELECT COUNT(*) FROM meeting_action_item
               WHERE status = 'open'
                 AND (validity IS NULL OR validity = 'yes')"""
        ).fetchone() or [0])[0]
        high_patterns = (conn.execute(
            "SELECT COUNT(*) FROM meeting_pattern WHERE severity IN ('HIGH', 'MEDIUM')"
        ).fetchone() or [0])[0]
        theme_counts: dict[str, int] = {}
        top_theme = None
        top_theme_count = 0
        for row in conn.execute("SELECT ai_themes FROM meeting_session WHERE ai_themes IS NOT NULL").fetchall():
            for theme in _normalize_minutes_themes(_safe_json(row["ai_themes"])):
                theme_counts[theme] = theme_counts.get(theme, 0) + 1
        if theme_counts:
            top_theme, top_theme_count = sorted(theme_counts.items(), key=lambda item: (-item[1], item[0]))[0]
        return {
            "session_count": session_count,
            "open_actions": open_actions,
            "high_patterns": high_patterns,
            "top_theme": _sanitize_minutes_text(top_theme or ""),
            "top_theme_count": top_theme_count,
            "jira_base_url": jira_base_url,
        }
    except sqlite3.OperationalError:
        return {"session_count": 0, "open_actions": 0, "high_patterns": 0, "top_theme": None,
                "jira_base_url": jira_base_url}
    finally:
        conn.close()


_MM_FULL_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b")
_MM_SHORT_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?![/-]\d)\b")
_MM_MOJIBAKE_REPLACEMENTS = {
    "â": "—",
    "â": "–",
    "â": "'",
    "â": "'",
    "â": '"',
    "â": '"',
    "â€¦": "...",
    "Â ": " ",
    "Â": "",
}


def _collapse_minutes_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip())


def _sanitize_minutes_text(value: str, *, collapse: bool = True) -> str:
    text = str(value or "")
    for bad, good in _MM_MOJIBAKE_REPLACEMENTS.items():
        text = text.replace(bad, good)
    text = text.replace("\ufeff", "")
    text = text.replace("\u00a0", " ")
    text = text.replace("\u200b", "")
    text = text.replace("\ufffd", "—")
    if collapse:
        return _collapse_minutes_whitespace(text)
    return text.strip()


def _sanitize_minutes_list(values) -> list[str]:
    if not isinstance(values, list):
        return []
    result: list[str] = []
    for value in values:
        cleaned = _sanitize_minutes_text(str(value or ""))
        if cleaned:
            result.append(cleaned)
    return result


def _normalize_minutes_theme(theme: str) -> str:
    normalized = " ".join(str(theme or "").strip().lower().split())
    if not normalized:
        return ""
    theme_map = [
        (("testing", "uat", "sit", "validation", "sign-off"), "Testing and business readiness"),
        (("deployment", "cutover", "hypercare", "go-live"), "Deployment and cutover readiness"),
        (("timeline", "schedule", "deadline", "timing", "date shift"), "Timeline and milestone pressure"),
        (("resource", "capacity", "staffing", "hiring"), "Staffing and capacity constraints"),
        (("dependency", "blocker"), "Cross-team dependencies and blockers"),
        (("scope", "feature", "backlog", "prioritization", "change request"), "Scope changes and prioritization"),
        (("cross-team", "cross team", "cross-functional", "coordination", "alignment"), "Cross-team coordination and alignment"),
        (("meeting", "communication", "operating rhythm", "cadence"), "Operating rhythm and communication"),
        (("cost", "budget", "funding"), "Cost and funding pressure"),
    ]
    for needles, label in theme_map:
        if any(needle in normalized for needle in needles):
            return label
    return normalized


def _normalize_minutes_themes(values) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for value in _sanitize_minutes_list(values):
        canonical = _normalize_minutes_theme(value)
        if canonical and canonical not in seen:
            seen.add(canonical)
            normalized.append(canonical)
    return normalized


def _year_from_reference(*values: str) -> int:
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        match = re.search(r"(20\d{2})", text)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                pass
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).year
        except ValueError:
            continue
    return datetime.now(timezone.utc).year


def _coerce_minutes_date(raw_date: str, session_title: str = "", source_ref: str = "",
                         ingested_at: str = "", extracted_at: str = "") -> Optional[str]:
    text = str(raw_date or "").strip()
    if text:
        match = re.match(r"^\d{4}-\d{2}-\d{2}", text)
        if match:
            return match.group(0)
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
    year = _year_from_reference(ingested_at, extracted_at)
    for source in (session_title, source_ref):
        src = str(source or "")
        full_match = _MM_FULL_DATE_RE.search(src)
        if full_match:
            month, day, year_token = full_match.groups()
            if len(year_token) == 2:
                year_token = f"20{year_token}"
            try:
                return datetime(int(year_token), int(month), int(day)).date().isoformat()
            except ValueError:
                continue
        short_match = _MM_SHORT_DATE_RE.search(src)
        if short_match:
            month, day = short_match.groups()
            try:
                return datetime(year, int(month), int(day)).date().isoformat()
            except ValueError:
                continue
    for fallback in (extracted_at, ingested_at):
        try:
            return datetime.fromisoformat(str(fallback or "").replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            continue
    return None


def _format_minutes_action_preview(action: dict) -> str:
    owner = _sanitize_minutes_text(str(action.get("owner") or ""))
    description = _sanitize_minutes_text(str(action.get("description") or ""))
    if not description:
        return ""
    return f"{owner}: {description}" if owner else description


def _derive_takeaways_from_brief(brief_text: str, limit: int = 3) -> list[str]:
    cleaned = _sanitize_minutes_text(brief_text or "", collapse=False)
    if not cleaned:
        return []
    normalized = _collapse_minutes_whitespace(cleaned.replace("\n", " "))
    sentences = re.split(r"(?<=[.!?])\s+", normalized)
    takeaways: list[str] = []
    for sentence in sentences:
        candidate = _sanitize_minutes_text(sentence)
        if len(candidate) < 24:
            continue
        takeaways.append(candidate)
        if len(takeaways) >= limit:
            break
    return takeaways


# Matches calendar-week / planner subheaders that aren't meeting records,
# e.g. "9-8 Week Sep 7 to 11" or "Week of Aug 26" or "Week 8-31 - 9-4".
# Deliberately excludes meeting names like "Week Kick-off" or "Program Ops - Week Review".
_NON_MEETING_TITLE_RE = re.compile(
    r"(?:^\d{1,2}[-/]\d{1,2}\s+)?Week\s+(?:"
    r"of\s+"
    r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d"
    r"|\d"
    r")",
    re.IGNORECASE,
)


def _is_non_meeting_session(session_title: str) -> bool:
    return bool(_NON_MEETING_TITLE_RE.search(session_title or ""))


# Attendee role-note patterns ingested as action items — pipe-delimited where the
# second segment starts with a past-tense verb describing what someone did.
_ATTENDEE_NOTE_VERBS_RE = re.compile(
    r"^(led|provided|participated|raised|identified|confirmed|attended|presented|"
    r"facilitated|referenced|noted|reviewed|discussed|shared|served|managed|"
    r"joined|summarized|reported|walked|described|highlighted|introduced)\b",
    re.IGNORECASE,
)

# Sentinel strings set by the AI pipeline when input data was insufficient
_BRIEF_SENTINELS: frozenset[str] = frozenset({
    "ipp_detail_insufficient",
    "`ipp_detail_insufficient`",
})


def _is_noise_action(description: str, owner: str = "") -> bool:
    """Return True for table-header rows, attendee role-notes, and non-action statements."""
    desc = (description or "").strip()
    if not desc:
        return True
    # Standalone "Action Item", "Item", or very short single words with no context
    if re.match(r"^action\s*items?$", desc, re.IGNORECASE):
        return True
    if re.match(r"^items?$", desc, re.IGNORECASE):
        return True
    # Single-word description that looks like a bare name (all alpha, short)
    if re.match(r"^[A-Za-z]{2,20}$", desc) and not re.search(r"[^a-zA-Z]", desc):
        return True
    # "No further/additional action items identified..." — not an action
    if re.match(r"^no\s+(further|additional|other|formal|new)\s+(action\s*items?|actions?)", desc, re.IGNORECASE):
        return True
    if re.match(r"^no\s+action\s*items?\s+(identified|raised|noted|recorded|captured)", desc, re.IGNORECASE):
        return True
    if re.match(r"^none\s+(identified|raised|noted|at\s+this\s+time)", desc, re.IGNORECASE):
        return True
    # Table header: "Action Item | Assigned To | Target Date"
    if re.match(r"^action\s*item\s*[|:]", desc, re.IGNORECASE):
        return True
    # Higbee is a room AV system, not a person
    if re.search(r"\bhigbee\b", (owner or ""), re.IGNORECASE):
        return True
    if re.search(r"\bhigbee\b", desc, re.IGNORECASE):
        return True
    if " | " in desc:
        parts = desc.split(" | ", 1)
        first, second = parts[0].strip(), parts[1].strip()
        # First segment flags an attendee reference: "Sindi (Referenced) | ..."
        if re.search(r"\(referenced", first, re.IGNORECASE):
            return True
        # First segment is a room/building/AV system location entry
        if re.search(r"\b(building|room|floor|facilitator|presenter|higbee)\b", first, re.IGNORECASE):
            return True
        # Second segment starts with a past-tense activity verb
        if _ATTENDEE_NOTE_VERBS_RE.match(second):
            return True
        # Second segment is a role description, not an action
        if re.match(r"^(point of contact|assigned responsibility|responsible for)\b", second, re.IGNORECASE):
            return True
    return False


def _is_valid_brief(text: str) -> bool:
    """Return True if brief_text is substantive (not a sentinel or empty)."""
    t = (text or "").strip().lower().strip("`")
    return bool(t) and t not in _BRIEF_SENTINELS and not t.startswith("ipp_")


# Maps known series keys → canonical meeting_type for sessions still labelled "Ad Hoc".
# Exact match is tried first; then _SERIES_SUBSTR_TO_TYPE is checked via containment.
_SERIES_TO_TYPE: dict[str, str] = {
    "BIOS Solution Leads Meeting": "Delivery Sync",
    "BIOS Business Readiness Connect": "Stakeholder Sync",
    "BIOS Burndown Report Review": "Delivery Sync",
    "BIOS Leadership Meeting": "Stakeholder Sync",
    "BIOS Program Management Sync": "Program Operations",
    "BIOS Program Management Sync - Working Group": "Program Operations",
    "BIOS Program Operations": "Program Operations",
    "Weekly BIOS PjM Standup Meeting": "Delivery Sync",
    "Daily BIOS Support Team Leadership Sync": "Stakeholder Sync",
    "Escalated RAID Input Alignment": "Stakeholder Sync",
    "BIOS Escalated RAID": "Stakeholder Sync",
    "BIOS Roadmap Workshop": "Delivery Sync",
    "Monthly Release Schedule": "Delivery Sync",
}

# Substring-based fallback: checked when no exact series_key match exists.
# Ordered from most-specific to least-specific.
_SERIES_SUBSTR_TO_TYPE: list[tuple[str, str]] = [
    ("ccb intake", "Program Operations"),
    ("ccb", "Program Operations"),
    ("pmo operations", "Program Operations"),
    ("program ops", "Program Operations"),
    ("program operations", "Program Operations"),
    ("management sync", "Program Operations"),
    ("testing operations", "Delivery Sync"),
    ("burndown", "Delivery Sync"),
    ("solution leads", "Delivery Sync"),
    ("business readiness", "Stakeholder Sync"),
    ("leadership meeting", "Stakeholder Sync"),
    ("leadership sync", "Stakeholder Sync"),
    ("health report", "Delivery Sync"),
    ("release process", "Program Operations"),
    ("uat", "Delivery Sync"),
    ("cross-entity", "Stakeholder Sync"),
    ("change request", "Program Operations"),
    ("risk discussion", "Program Operations"),
]


def _derive_type_from_series(series_key: str) -> str | None:
    """Return a meeting_type derived from series_key, or None if unknown."""
    if not series_key:
        return None
    exact = _SERIES_TO_TYPE.get(series_key)
    if exact:
        return exact
    lower = series_key.lower()
    for substr, mtype in _SERIES_SUBSTR_TO_TYPE:
        if substr in lower:
            return mtype
    return None

# Strips leading date+number prefix from OneNote-exported titles:
# "9-9 98 BIOS Solution Leads Meeting" → "BIOS Solution Leads Meeting"
# "8-31 831 BIOS Program Ops Week Kick-off" → "BIOS Program Ops Week Kick-off"
_TITLE_DATE_PREFIX_RE = re.compile(r"^\s*\d{1,2}[-/]\d{1,2}\s+\d*\s*")


def _clean_display_title(title: str) -> str:
    if not title:
        return title
    cleaned = _TITLE_DATE_PREFIX_RE.sub("", title).strip()
    return cleaned or title


_MINUTES_RECAP_RANGES = {
    "today": "Today",
    "yesterday": "Yesterday",
    "this_week": "This Week",
    "last_7_days": "Last 7 Days",
    "last_30_days": "Last 30 Days",
    "all": "All Available Sessions",
}


def _minutes_recap_window(range_key: str, now: Optional[datetime] = None) -> dict:
    normalized = str(range_key or "this_week").strip().lower()
    if normalized not in _MINUTES_RECAP_RANGES:
        raise ValueError(f"Unsupported recap range '{range_key}'")
    current = (now or datetime.now(timezone.utc)).date()
    if normalized == "today":
        start_date = current
    elif normalized == "yesterday":
        start_date = current - timedelta(days=1)
        current = start_date
    elif normalized == "this_week":
        start_date = current - timedelta(days=current.weekday())
    elif normalized == "last_7_days":
        start_date = current - timedelta(days=6)
    elif normalized == "last_30_days":
        start_date = current - timedelta(days=29)
    else:
        start_date = None
    return {
        "key": normalized,
        "label": _MINUTES_RECAP_RANGES[normalized],
        "start_date": start_date.isoformat() if start_date else None,
        "end_date": current.isoformat(),
    }


def _load_minutes_recap_context(root: Path, range_key: str, now: Optional[datetime] = None) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {}
    window = _minutes_recap_window(range_key, now=now)
    try:
        rows = conn.execute(
            """
            SELECT id, source_ref, session_title, session_date, meeting_type, recurring_cadence,
                   series_key, attendees_normalized, takeaways, decisions, risks, ai_themes,
                   brief_text, ingested_at, extracted_at
            FROM meeting_session
            ORDER BY COALESCE(session_date, ingested_at) DESC, ingested_at DESC
            """
        ).fetchall()
        sessions: list[dict] = []
        session_ids: list[str] = []
        theme_counts: dict[str, int] = {}
        type_counts: dict[str, int] = {}
        recurring_series: dict[str, int] = {}
        for row in rows:
            session_date = _coerce_minutes_date(
                row["session_date"],
                session_title=row["session_title"] or "",
                source_ref=row["source_ref"] or "",
                ingested_at=row["ingested_at"] or "",
                extracted_at=row["extracted_at"] or "",
            )
            if not session_date:
                continue
            if window["start_date"] and (session_date < window["start_date"] or session_date > window["end_date"]):
                continue
            takeaways = _sanitize_minutes_list(_safe_json(row["takeaways"]))
            if not takeaways:
                takeaways = _derive_takeaways_from_brief(row["brief_text"] or "", limit=4)
            decisions = _sanitize_minutes_list(_safe_json(row["decisions"]))
            risks = _sanitize_minutes_list(_safe_json(row["risks"]))
            themes = _normalize_minutes_themes(_safe_json(row["ai_themes"]))
            session = {
                "id": row["id"],
                "session_date": session_date,
                "session_title": _sanitize_minutes_text(row["session_title"] or ""),
                "meeting_type": _sanitize_minutes_text(row["meeting_type"] or ""),
                "recurring_cadence": _sanitize_minutes_text(row["recurring_cadence"] or ""),
                "series_key": _sanitize_minutes_text(row["series_key"] or ""),
                "takeaways": takeaways[:4],
                "decisions": decisions[:3],
                "risks": risks[:3],
                "ai_themes": themes,
                "brief_text": _sanitize_minutes_text(row["brief_text"] or "", collapse=False),
            }
            sessions.append(session)
            session_ids.append(row["id"])
            if session["meeting_type"]:
                type_counts[session["meeting_type"]] = type_counts.get(session["meeting_type"], 0) + 1
            if session["series_key"]:
                recurring_series[session["series_key"]] = recurring_series.get(session["series_key"], 0) + 1
            for theme in themes:
                theme_counts[theme] = theme_counts.get(theme, 0) + 1

        actions_by_session: dict[str, list[dict]] = {}
        all_actions: list[dict] = []
        if session_ids:
            placeholders = ",".join("?" * len(session_ids))
            action_rows = conn.execute(
                f"""
                SELECT mais.session_id, ai.owner, ai.description, ai.status, ai.inferred_priority,
                       ai.recurrence_count, ai.linked_jira_key, ai.due_date
                FROM meeting_action_item ai
                JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
                WHERE mais.session_id IN ({placeholders})
                  AND (ai.validity IS NULL OR ai.validity = 'yes')
                ORDER BY
                    CASE ai.inferred_priority WHEN 'High' THEN 0 WHEN 'Medium' THEN 1 WHEN 'Low' THEN 2 ELSE 3 END,
                    ai.recurrence_count DESC,
                    COALESCE(ai.due_date, ''),
                    ai.description
                """,
                session_ids,
            ).fetchall()
            for row in action_rows:
                action = {
                    "session_id": row["session_id"],
                    "owner": _sanitize_minutes_text(row["owner"] or ""),
                    "description": _sanitize_minutes_text(row["description"] or "", collapse=False),
                    "status": _sanitize_minutes_text(row["status"] or ""),
                    "inferred_priority": _sanitize_minutes_text(row["inferred_priority"] or ""),
                    "recurrence_count": row["recurrence_count"] or 0,
                    "linked_jira_key": _sanitize_minutes_text(row["linked_jira_key"] or ""),
                    "due_date": _sanitize_minutes_text(row["due_date"] or ""),
                }
                actions_by_session.setdefault(row["session_id"], []).append(action)
                all_actions.append(action)

        for session in sessions:
            linked_actions = actions_by_session.get(session["id"], [])
            session["action_count"] = len(linked_actions)
            session["open_action_count"] = sum(1 for item in linked_actions if item["status"] != "closed")
            session["top_actions"] = linked_actions[:3]

        session_id_set = set(session_ids)
        patterns: list[dict] = []
        if session_id_set:
            pattern_rows = conn.execute(
                """
                SELECT pattern_type, pattern_label, occurrence_count, affected_sessions, severity, summary_text
                FROM meeting_pattern
                ORDER BY
                    CASE severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' THEN 1 ELSE 2 END,
                    occurrence_count DESC
                """
            ).fetchall()
            for row in pattern_rows:
                affected_sessions = _safe_json(row["affected_sessions"])
                overlap_count = sum(1 for session_id in affected_sessions if session_id in session_id_set)
                if overlap_count <= 0:
                    continue
                patterns.append({
                    "pattern_type": _sanitize_minutes_text(row["pattern_type"] or ""),
                    "pattern_label": _sanitize_minutes_text(row["pattern_label"] or ""),
                    "occurrence_count": row["occurrence_count"] or overlap_count,
                    "severity": _sanitize_minutes_text(row["severity"] or ""),
                    "summary_text": _sanitize_minutes_text(row["summary_text"] or ""),
                    "overlap_session_count": overlap_count,
                })

        recurring_meetings = [
            {"series_key": key, "session_count": count}
            for key, count in sorted(recurring_series.items(), key=lambda item: (-item[1], item[0]))
            if count >= 2
        ]
        top_themes = [
            {"theme": key, "session_count": count}
            for key, count in sorted(theme_counts.items(), key=lambda item: (-item[1], item[0]))[:8]
        ]
        meeting_mix = [
            {"meeting_type": key, "session_count": count}
            for key, count in sorted(type_counts.items(), key=lambda item: (-item[1], item[0]))
        ]
        pending_actions = [
            action for action in all_actions
            if action["status"] != "closed"
        ][:10]
        return {
            "window": window,
            "session_count": len(sessions),
            "open_action_count": sum(1 for action in all_actions if action["status"] != "closed"),
            "high_priority_action_count": sum(1 for action in all_actions if action["status"] != "closed" and action["inferred_priority"] == "High"),
            "decision_session_count": sum(1 for session in sessions if session["decisions"]),
            "risk_session_count": sum(1 for session in sessions if session["risks"]),
            "sessions_with_actions": sum(1 for session in sessions if session["action_count"]),
            "sessions": sessions[:20],
            "pending_actions": pending_actions,
            "patterns": patterns[:10],
            "top_themes": top_themes,
            "meeting_mix": meeting_mix,
            "recurring_meetings": recurring_meetings[:10],
        }
    finally:
        conn.close()


def _generate_minutes_recap(root: Path, range_key: str) -> dict:
    context = _load_minutes_recap_context(root, range_key)
    if not context:
        return {"error": "Minutes data is unavailable."}
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if context["session_count"] == 0:
        return {
            "range_key": context["window"]["key"],
            "range_label": context["window"]["label"],
            "generated_at": generated_at,
            "session_count": 0,
            "open_action_count": 0,
            "high_priority_action_count": 0,
            "title": f"{context['window']['label']} Executive Recap",
            "overview": "No meeting sessions were captured in this time window.",
            "impact": "There was no meeting activity available to assess for delivery impact during this period.",
            "pending_items": [],
            "conversation_effectiveness": "No facilitated conversations were available to evaluate for this period.",
            "notable_meetings": [],
            "recurring_meetings": [],
        }
    if ai_call is None:
        raise AIUnavailableError("Executive recaps require ANTHROPIC_API_KEY and an available AI client.")
    prompt = (
        "You are preparing an executive recap of recent meeting activity.\n"
        "Return ONLY valid JSON with this exact structure:\n"
        "{\n"
        '  "title": "string",\n'
        '  "overview": "2-4 sentence executive overview of what happened across the meetings.",\n'
        '  "impact": "2-3 sentence business and delivery impact assessment.",\n'
        '  "pending_items": ["bullet", "..."],\n'
        '  "conversation_effectiveness": "2-3 sentence point of view on whether the meetings were effective and where follow-through is strong or weak.",\n'
        '  "notable_meetings": ["short meeting-specific highlight", "..."]\n'
        "}\n"
        "Rules:\n"
        "- Be factual and concise.\n"
        "- Focus on delivery posture, pending decisions/actions, cross-team risks, and usefulness of the meetings.\n"
        "- pending_items must contain only the highest-signal unresolved items.\n"
        "- notable_meetings should call out the most consequential conversations, not every session.\n"
        "- Do not mention missing data, JSON, or the prompt.\n\n"
        f"Structured context:\n{json.dumps(context, ensure_ascii=True)}"
    )
    result = ai_call(
        task="meeting_minutes_recap",
        messages=[{"role": "user", "content": prompt}],
    )
    parsed = _parse_json_text(getattr(result, "content", ""))
    if not isinstance(parsed, dict):
        raise RuntimeError("AI recap response was not a JSON object.")
    pending_items = _sanitize_minutes_list(parsed.get("pending_items"))
    notable_meetings = _sanitize_minutes_list(parsed.get("notable_meetings"))
    return {
        "range_key": context["window"]["key"],
        "range_label": context["window"]["label"],
        "generated_at": generated_at,
        "session_count": context["session_count"],
        "open_action_count": context["open_action_count"],
        "high_priority_action_count": context["high_priority_action_count"],
        "recurring_meetings": context["recurring_meetings"],
        "title": f"{context['window']['label']} Executive Recap",
        "overview": _sanitize_minutes_text(parsed.get("overview") or ""),
        "impact": _sanitize_minutes_text(parsed.get("impact") or ""),
        "pending_items": pending_items[:6],
        "conversation_effectiveness": _sanitize_minutes_text(parsed.get("conversation_effectiveness") or ""),
        "notable_meetings": notable_meetings[:6],
    }


def _load_minutes_sessions(root: Path, meeting_type: str = "") -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        sql = """
            SELECT ms.id, ms.source_ref, ms.session_date, ms.meeting_type, ms.session_title,
                   ms.series_key,
                   ms.brief_text, ms.takeaways, ms.ingested_at, ms.extracted_at,
                   (
                       SELECT COUNT(*)
                       FROM meeting_action_item_session mais
                       WHERE mais.session_id = ms.id
                   ) AS action_count,
                   ms.attendees_normalized, ms.ai_themes, ms.ingested_at
            FROM meeting_session ms
        """
        params = []
        if meeting_type:
            sql += " WHERE ms.meeting_type = ?"
            params.append(meeting_type)
        sql += " ORDER BY ms.session_date DESC, ms.ingested_at DESC"
        rows = conn.execute(sql, params).fetchall()
        series_counts: dict[str, int] = {}
        for row in conn.execute(
            """
            SELECT series_key, COUNT(*) AS cnt
            FROM meeting_session
            WHERE series_key IS NOT NULL AND TRIM(series_key) != ''
            GROUP BY series_key
            """
        ).fetchall():
            series_counts[row["series_key"]] = row["cnt"]
        session_ids = [r["id"] for r in rows]
        action_map: dict[str, list[str]] = {}
        if session_ids:
            ph = ",".join("?" * len(session_ids))
            action_rows = conn.execute(
                f"""SELECT mais.session_id, ai.owner, ai.description
                    FROM meeting_action_item ai
                    JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
                    WHERE mais.session_id IN ({ph})
                      AND (ai.validity IS NULL OR ai.validity = 'yes')
                    ORDER BY ai.recurrence_count DESC, ai.inferred_priority, ai.description""",
                session_ids,
            ).fetchall()
            for action_row in action_rows:
                session_id = action_row["session_id"]
                action_map.setdefault(session_id, [])
                if len(action_map[session_id]) >= 2:
                    continue
                preview = _format_minutes_action_preview(dict(action_row))
                if preview:
                    action_map[session_id].append(preview)
        # Bare-date or single-word titles that indicate broken OneNote pages
        _BARE_TITLE_RE = re.compile(r"^\d{1,2}[-/]\d{1,2}$|^[A-Z]{2,6}$")

        result = []
        for r in rows:
            raw_title = r["session_title"] or ""
            # Skip OneNote calendar subheaders
            if _is_non_meeting_session(raw_title):
                continue
            display_title = _clean_display_title(raw_title)
            # Skip bare-date or single-token titles that have no real content
            if _BARE_TITLE_RE.match(display_title.strip()) or len(display_title.strip()) <= 4:
                continue
            brief_raw = r["brief_text"] or ""
            brief = _sanitize_minutes_text(brief_raw) if _is_valid_brief(brief_raw) else ""
            # First sentence as excerpt; suppress if brief is a sentinel
            excerpt = (brief.split(".")[0].strip() + "." if "." in brief else brief[:120]) if brief else ""
            takeaways = _sanitize_minutes_list(_safe_json(r["takeaways"]))
            # Strip sentinel values from takeaway list; do NOT derive from brief here —
            # derived sentences are just brief prose and mislead when shown as "Takeaway:" bullets.
            takeaways = [t for t in takeaways if _is_valid_brief(t)]
            session_date = _coerce_minutes_date(
                r["session_date"],
                session_title=raw_title,
                source_ref=r["source_ref"] or "",
                ingested_at=r["ingested_at"] or "",
                extracted_at=r["extracted_at"] or "",
            )
            try:
                attendee_count = len(json.loads(r["attendees_normalized"] or "[]"))
            except (json.JSONDecodeError, TypeError):
                attendee_count = 0
            series_key = _sanitize_minutes_text(r["series_key"] or "")
            normalized_themes = _normalize_minutes_themes(_safe_json(r["ai_themes"]))
            # Derive meeting_type from series_key when ingest left it as Ad Hoc
            stored_type = _sanitize_minutes_text(r["meeting_type"] or "")
            meeting_type = stored_type
            if (not meeting_type or meeting_type == "Ad Hoc") and series_key:
                meeting_type = _derive_type_from_series(series_key) or meeting_type
            result.append({
                "id": r["id"],
                "session_date": session_date,
                "meeting_type": meeting_type,
                "session_title": _sanitize_minutes_text(raw_title),
                "display_title": _sanitize_minutes_text(display_title),
                "series_key": series_key,
                "series_count": series_counts.get(r["series_key"], 0) if r["series_key"] else 0,
                "brief_excerpt": excerpt,
                "attendee_count": attendee_count,
                "action_count": r["action_count"],
                "ai_themes": normalized_themes,
                "takeaway_preview": takeaways[:2],
                "action_preview": action_map.get(r["id"], []),
            })
        return result
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _safe_json(value):
    if not value:
        return []
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return []


def _load_minutes_session(root: Path, session_id: str) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {}
    try:
        row = conn.execute(
            "SELECT * FROM meeting_session WHERE id = ?", (session_id,)
        ).fetchone()
        if not row:
            return {}
        series_count = 0
        if row["series_key"]:
            series_count = (
                conn.execute(
                    "SELECT COUNT(*) FROM meeting_session WHERE series_key = ?",
                    (row["series_key"],),
                ).fetchone()
                or [0]
            )[0]
        actions = conn.execute(
            """SELECT ai.id, ai.owner, ai.description, ai.due_date, ai.status, ai.inferred_priority,
                      ai.confidence, ai.recurrence_count, ai.first_seen_date, ai.last_seen_date,
                      ai.linked_jira_key, ai.linked_ss_row_id
               FROM meeting_action_item ai
               JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
               WHERE mais.session_id = ?
                 AND (ai.validity IS NULL OR ai.validity = 'yes')
               ORDER BY ai.recurrence_count DESC, ai.inferred_priority""",
            (session_id,)
        ).fetchall()
        session_date = _coerce_minutes_date(
            row["session_date"],
            session_title=row["session_title"] or "",
            source_ref=row["source_ref"] or "",
            ingested_at=row["ingested_at"] or "",
            extracted_at=row["extracted_at"] or "",
        )
        raw_title = row["session_title"] or ""
        series_key = _sanitize_minutes_text(row["series_key"] or "")
        stored_type = _sanitize_minutes_text(row["meeting_type"] or "")
        meeting_type = stored_type
        if (not meeting_type or meeting_type == "Ad Hoc") and series_key:
            meeting_type = _derive_type_from_series(series_key) or meeting_type
        raw_brief = row["brief_text"] or ""
        brief_text = _sanitize_minutes_text(raw_brief, collapse=False) if _is_valid_brief(raw_brief) else ""
        raw_takeaways = _sanitize_minutes_list(_safe_json(row["takeaways"]))
        real_takeaways = [t for t in raw_takeaways if _is_valid_brief(t)]
        # Only fall back to brief-derived sentences when there are truly no extracted notes.
        # Mark the source so the frontend can distinguish real notes from AI prose.
        if real_takeaways:
            takeaways = real_takeaways
            takeaways_source = "extracted"
        elif brief_text:
            takeaways = _derive_takeaways_from_brief(brief_text)
            takeaways_source = "derived_brief"
        else:
            takeaways = []
            takeaways_source = "none"
        return {
            "id": row["id"],
            "source_ref": row["source_ref"],
            "session_title": _sanitize_minutes_text(raw_title),
            "display_title": _sanitize_minutes_text(_clean_display_title(raw_title)),
            "session_date": session_date,
            "meeting_type": meeting_type,
            "recurring_cadence": row["recurring_cadence"],
            "series_key": series_key,
            "series_count": series_count,
            "attendees_normalized": _sanitize_minutes_list(_safe_json(row["attendees_normalized"])),
            "takeaways": takeaways,
            "takeaways_source": takeaways_source,
            "brief_text": brief_text,
            "decisions": _sanitize_minutes_list(_safe_json(row["decisions"])),
            "risks": _sanitize_minutes_list(_safe_json(row["risks"])),
            "ai_themes": _normalize_minutes_themes(_safe_json(row["ai_themes"])),
            "ingested_at": row["ingested_at"],
            "extracted_at": row["extracted_at"],
            "action_items": [
               {
                   **dict(a),
                   "owner": _sanitize_minutes_text(a["owner"] or ""),
                   "description": _sanitize_minutes_text(a["description"] or "", collapse=False),
                   "linked_jira_key": _sanitize_minutes_text(a["linked_jira_key"] or ""),
               }
               for a in actions
               if not _is_noise_action(a["description"] or "", a["owner"] or "")
            ],
        }
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def _load_minutes_actions(root: Path, owner: str = "", status: str = "") -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        sql = """
            SELECT ai.id, ai.owner, ai.description, ai.due_date, ai.status,
                   ai.inferred_priority, ai.recurrence_count,
                   ai.first_seen_date, ai.last_seen_date,
                   ai.linked_jira_key, ai.linked_ss_row_id,
                   ai.closed_by, ai.closed_signal, ai.closed_date, ai.manual_override,
                   ai.validity,
                   MIN(ms.id) AS session_id,
                   MIN(ms.session_title) AS session_title,
                   MIN(ms.session_date) AS session_date,
                   MIN(ms.source_ref) AS source_ref,
                   MIN(ms.ingested_at) AS ingested_at,
                   MIN(ms.extracted_at) AS extracted_at
            FROM meeting_action_item ai
            JOIN meeting_action_item_session mais ON mais.action_item_id = ai.id
            JOIN meeting_session ms ON ms.id = mais.session_id
            WHERE (ai.validity IS NULL OR ai.validity = 'yes')
        """
        params = []
        if owner:
            sql += " AND ai.owner = ?"
            params.append(owner)
        if status:
            sql += " AND ai.status = ?"
            params.append(status)
        sql += """
            GROUP BY ai.id, ai.owner, ai.description, ai.due_date, ai.status,
                     ai.inferred_priority, ai.recurrence_count, ai.first_seen_date,
                     ai.last_seen_date, ai.linked_jira_key, ai.linked_ss_row_id,
                     ai.closed_by, ai.closed_signal, ai.closed_date, ai.manual_override,
                     ai.validity
            ORDER BY ai.recurrence_count DESC, ai.first_seen_date ASC
        """
        rows = conn.execute(sql, params).fetchall()
        result = []
        for r in rows:
            desc = r["description"] or ""
            owner_val = r["owner"] or ""
            if _is_noise_action(desc, owner_val):
                continue
            session_date = _coerce_minutes_date(
                r["session_date"],
                session_title=r["session_title"] or "",
                source_ref=r["source_ref"] or "",
                ingested_at=r["ingested_at"] or r["first_seen_date"] or "",
                extracted_at=r["extracted_at"] or r["last_seen_date"] or "",
            )
            raw_title = r["session_title"] or ""
            result.append({
                **dict(r),
                "owner": _sanitize_minutes_text(owner_val),
                "description": _sanitize_minutes_text(desc, collapse=False),
                "session_id": r["session_id"] or "",
                "session_title": _sanitize_minutes_text(raw_title),
                "display_session_title": _sanitize_minutes_text(_clean_display_title(raw_title)),
                "session_date": session_date,
                "linked_jira_key": _sanitize_minutes_text(r["linked_jira_key"] or ""),
            })
        return result
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _load_minutes_patterns(root: Path) -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        session_rows = conn.execute(
            "SELECT id, session_title, session_date, source_ref, ingested_at, extracted_at FROM meeting_session"
        ).fetchall()
        session_map = {}
        for session_row in session_rows:
            session_map[session_row["id"]] = {
                "id": session_row["id"],
                "session_title": _sanitize_minutes_text(session_row["session_title"] or ""),
                "session_date": _coerce_minutes_date(
                    session_row["session_date"],
                    session_title=session_row["session_title"] or "",
                    source_ref=session_row["source_ref"] or "",
                    ingested_at=session_row["ingested_at"] or "",
                    extracted_at=session_row["extracted_at"] or "",
                ),
            }
        rows = conn.execute("""
            SELECT id, pattern_type, pattern_label, occurrence_count,
                   affected_sessions, affected_owners, severity,
                   detected_at, summary_text
            FROM meeting_pattern
            ORDER BY
                CASE severity WHEN 'HIGH' THEN 0 WHEN 'MEDIUM' THEN 1 ELSE 2 END,
                occurrence_count DESC
        """).fetchall()
        result = []
        for r in rows:
            affected_sessions = _safe_json(r["affected_sessions"])
            session_details = [
                session_map[sid]
                for sid in affected_sessions
                if sid in session_map
            ]
            affected_owners = _sanitize_minutes_list(_safe_json(r["affected_owners"]))
            result.append({
                "id": r["id"],
                "pattern_type": _sanitize_minutes_text(r["pattern_type"] or ""),
                "pattern_label": _sanitize_minutes_text(r["pattern_label"] or ""),
                "occurrence_count": r["occurrence_count"],
                "affected_sessions": affected_sessions,
                "affected_session_details": session_details[:4],
                "affected_owners": affected_owners,
                "severity": _sanitize_minutes_text(r["severity"] or ""),
                "detected_at": r["detected_at"],
                "summary_text": _sanitize_minutes_text(r["summary_text"] or ""),
            })
        return result
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _load_brief_md(root: Path, run_name: str) -> Optional[str]:
    """Return the markdown source of the assembled CCB brief for a run."""
    run_dir = root / _CCB_RUNS_DIR / run_name
    mds = sorted(run_dir.glob("CCB_Readiness_Briefing_*.md"),
                 key=lambda f: f.stat().st_mtime, reverse=True)
    if not mds:
        return None
    try:
        return mds[0].read_text(encoding="utf-8")
    except Exception:
        return None


def _save_brief_and_render(root: Path, run_name: str, markdown_text: str) -> dict:
    """Write edited markdown to the run folder and re-render to HTML via build_ccb_pdf.py."""
    import subprocess as _sp
    run_dir = root / _CCB_RUNS_DIR / run_name

    # Determine the target .md path (reuse existing filename or create new)
    mds = sorted(run_dir.glob("CCB_Readiness_Briefing_*.md"),
                 key=lambda f: f.stat().st_mtime, reverse=True)
    if mds:
        md_path = mds[0]
    else:
        from datetime import date
        md_path = run_dir / f"CCB_Readiness_Briefing_{date.today().strftime('%Y%m%d')}.md"

    # Write updated markdown
    md_path.write_text(markdown_text, encoding="utf-8")

    # Run build_ccb_pdf.py --html-only to regenerate the HTML
    build_script = root / "JIRA" / "scripts" / "build_ccb_pdf.py"
    if not build_script.exists():
        return {"ok": False, "error": "build_ccb_pdf.py not found", "brief_href": None}

    # HTML is always written to {stem}.html next to the .md file
    out_html = md_path.with_suffix(".html")
    try:
        result = _sp.run(
            ["python", str(build_script), "--input", str(md_path), "--html-only"],
            capture_output=True, text=True, timeout=30,
            cwd=str(root), env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr or result.stdout, "brief_href": None}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "brief_href": None}

    href = _href(root, out_html)
    return {"ok": True, "error": None, "brief_href": href}


def _load_agenda(root: Path, run_name: str) -> dict:
    """Unified CCB session agenda: merges candidates CSV + responses/ into one structure."""
    import csv as _csv
    import re as _re

    run_dir  = root / _CCB_RUNS_DIR / run_name
    resp_dir = run_dir / "responses"
    exception_map = _load_ccb_exception_items(run_dir)
    excluded_map = _load_ccb_excluded_items(run_dir)

    # ── Load candidates from readiness CSV ───────────────────────────────────
    cand_map: dict = {}
    for csv_name in ("ccb_readiness_report.csv", "cr_review_candidates.csv"):
        csv_path = run_dir / csv_name
        if csv_path.exists():
            try:
                with open(csv_path, encoding="utf-8") as f:
                    for row in _csv.DictReader(f):
                        key = (row.get("issue_key") or row.get("key") or "").strip()
                        if key:
                            cand_map[key] = dict(row)
            except Exception:
                pass
            break

    # ── Load responses from responses/ folder ─────────────────────────────
    resp_map: dict = {}
    if resp_dir.exists():
        for md_file in sorted(resp_dir.glob("*_brief.md")):
            key = md_file.stem.replace("_brief", "")
            if _normalize_ccb_issue_key(key) in excluded_map:
                continue
            record: dict = {}
            json_path = resp_dir / f"{key}_record.json"
            if json_path.exists():
                try:
                    rec = json.loads(json_path.read_text(encoding="utf-8"))
                    if "record" in rec and isinstance(rec["record"], dict):
                        rec = rec["record"]
                    record = rec
                except Exception:
                    pass
            decision = (record.get("recommended_decision")
                        or record.get("recommended_posture") or "")
            intent   = (record.get("change_intent")
                        or record.get("situation_summary", ""))[:120]
            inclusion = record.get("inclusion") if isinstance(record.get("inclusion"), dict) else {}
            resp_map[key] = {
                "decision": decision,
                "intent":   intent,
                "raid":     bool(record.get("raid_type")),
                "exception_item": inclusion.get("mode") == "exception" or key in exception_map,
                "inclusion_label": inclusion.get("label") or exception_map.get(key, {}).get("label", ""),
                "inclusion_note": inclusion.get("note") or exception_map.get(key, {}).get("note", ""),
            }

    # ── Brief status ──────────────────────────────────────────────────────
    html_briefs = sorted(run_dir.glob("CCB_Readiness_Briefing_*.html"),
                         key=lambda f: f.stat().st_mtime, reverse=True)
    brief_href  = _href(root, html_briefs[0]) if html_briefs else None

    md_briefs = sorted(run_dir.glob("CCB_Readiness_Briefing_*.md"),
                       key=lambda f: f.stat().st_mtime, reverse=True)
    brief_date: Optional[str] = None
    for src in (md_briefs, html_briefs):
        if src:
            m2 = _re.search(r"(\d{8})", src[0].stem)
            brief_date = m2.group(1) if m2 else None
            break

    # ── Hold reason lookup ────────────────────────────────────────────────
    _hold_reasons: dict = {
        "HOLD_NOT_READY_FOR_CCB": "Not yet at Ready for CCB status",
        "HOLD_APPROVED":          "Previously approved — no board action needed",
        "HOLD_STALE":             "No recent activity — update required",
        "HOLD":                   "Did not meet data quality threshold",
    }

    # ── Build unified item list ───────────────────────────────────────────
    all_keys = sorted(set(cand_map) | set(resp_map) | set(excluded_map))
    in_scope: list  = []
    out_scope: list = []

    for key in all_keys:
        cand = cand_map.get(key, {})
        resp = resp_map.get(key, {})
        excluded_meta = excluded_map.get(_normalize_ccb_issue_key(key), {})
        ai_elig_raw = (cand.get("ai_eligible") or "").strip().lower()
        exception_item = bool(resp.get("exception_item") or key in exception_map)
        # An item is in scope if it passed pre-validation OR has a generated brief
        eligible = (
            (ai_elig_raw in ("true", "1", "yes"))
            or exception_item
            or (key in resp_map and not cand)
        )
        if excluded_meta:
            eligible = False
        verdict  = cand.get("verdict", "")
        item = {
            "key":        key,
            "summary":    (cand.get("summary") or resp.get("intent") or "")[:120],
            "priority":   cand.get("priority", ""),
            "status":     cand.get("status", ""),
            "verdict":    verdict,
            "warn_count": int(cand.get("warn_count", 0) or 0),
            "fail_count": int(cand.get("fail_count", 0) or 0),
            "eligible":   eligible,
            "has_brief":  key in resp_map,
            "decision":   resp.get("decision", ""),
            "intent":     resp.get("intent", ""),
            "raid":       resp.get("raid", False),
            "exception_item": exception_item,
            "excluded": bool(excluded_meta),
            "inclusion_label": resp.get("inclusion_label") or exception_map.get(key, {}).get("label", ""),
            "inclusion_note": resp.get("inclusion_note") or exception_map.get(key, {}).get("note", ""),
            "hold_reason": excluded_meta.get("reason") or _hold_reasons.get(verdict, "Not included in this session"),
        }
        (in_scope if eligible else out_scope).append(item)

    # ── Session date ──────────────────────────────────────────────────────
    dm = _re.search(r"(\d{4})(\d{2})(\d{2})T", run_name)
    session_date = (f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"
                    if dm else run_name[:10])

    cr_count   = sum(1 for i in in_scope if not i["raid"])
    raid_count = sum(1 for i in in_scope if i["raid"])
    missing    = sum(1 for i in in_scope if not i["has_brief"])

    return {
        "session": {
            "run_name":     run_name,
            "session_date": session_date,
            "assembled":    brief_href is not None,
            "brief_href":   brief_href,
            "brief_date":   brief_date,
        },
        "document": {
            "assembled":  brief_href is not None,
            "brief_href": brief_href,
            "brief_date": brief_date,
            "cr_count":   cr_count,
            "raid_count": raid_count,
        },
        "in_scope":       in_scope,
        "out_of_scope":   out_scope,
        "missing_briefs": missing,
        "total_in_scope": len(in_scope),
    }


# ── Program Ops helpers ────────────────────────────────────────────────────────

def _po_load_payload(root: Path) -> dict:
    """Load cached program ops payload JSON. Returns {} on any error."""
    try:
        p = root / _PROGRAM_OPS_PAYLOAD
        if p.exists():
            return json.loads(p.read_text())
    except Exception:
        pass
    return {}


def _po_get_config(root: Path) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"status": "no_config"}
    try:
        row = conn.execute(
            "SELECT * FROM program_ops_config ORDER BY id LIMIT 1"
        ).fetchone()
        if not row:
            return {"status": "no_config"}
        d = dict(row)
        d["scope_releases"] = json.loads(d.get("scope_releases") or "[]")
        return d
    except Exception:
        return {"status": "no_config"}
    finally:
        conn.close()


def _po_summary(root: Path) -> dict:
    config = _po_get_config(root)
    if config.get("status") == "no_config":
        return {"status": "no_config"}
    scope = config.get("scope_releases", [])
    payload = _po_load_payload(root)
    program_narration = (payload.get("program") or {}).get("narration")

    conn = _db_conn(root)
    kpi = {
        "features_in_flight": 0, "bugs_p1p2_open": 0,
        "cr_open": 0, "raid_open": 0,
        "overdue_milestones": 0, "open_actions": 0,
    }
    if conn:
        try:
            if scope:
                ph = ",".join("?" * len(scope))
                # features use ipp_release naming (cs_jira_release_pressure)
                r = conn.execute(
                    f"SELECT COALESCE(SUM(features_total - features_done),0) FROM cs_jira_release_pressure "
                    f"WHERE ipp_release IN ({ph}) AND run_ts IN "
                    f"(SELECT MAX(run_ts) FROM cs_jira_release_pressure WHERE ipp_release IN ({ph}))",
                    scope + scope,
                ).fetchone()
                kpi["features_in_flight"] = int(r[0] or 0)
                # bugs/CRs/RAIDs use JIRA fix_version_name — translate via release_mapping
                jv_rows = conn.execute(
                    f"SELECT jira_fix_version FROM release_mapping "
                    f"WHERE ipp_release IN ({ph}) AND jira_fix_version IS NOT NULL",
                    scope,
                ).fetchall()
                jira_versions = [r[0] for r in jv_rows if r[0]]
                if jira_versions:
                    jph = ",".join("?" * len(jira_versions))
                    r = conn.execute(
                        f"SELECT COUNT(DISTINCT ic.issue_key) FROM issue_current ic "
                        f"JOIN issue_fix_version ifv ON ic.issue_key=ifv.issue_key "
                        f"WHERE ifv.fix_version_name IN ({jph}) AND ic.issue_type='Bug' "
                        f"AND ic.priority IN ('P1 Critical','P2 High') "
                        f"AND ic.status NOT IN ('Done','Closed','Resolved')",
                        jira_versions,
                    ).fetchone()
                    kpi["bugs_p1p2_open"] = int(r[0] or 0)
                    r = conn.execute(
                        f"SELECT COUNT(DISTINCT ic.issue_key) FROM issue_current ic "
                        f"JOIN issue_fix_version ifv ON ic.issue_key=ifv.issue_key "
                        f"WHERE ifv.fix_version_name IN ({jph}) AND ic.issue_type='Change Request' "
                        f"AND ic.status NOT IN ('Done','Closed','Resolved')",
                        jira_versions,
                    ).fetchone()
                    kpi["cr_open"] = int(r[0] or 0)
                    r = conn.execute(
                        f"SELECT COUNT(DISTINCT ic.issue_key) FROM issue_current ic "
                        f"JOIN issue_fix_version ifv ON ic.issue_key=ifv.issue_key "
                        f"WHERE ifv.fix_version_name IN ({jph}) AND ic.issue_type LIKE 'RAID:%' "
                        f"AND ic.status NOT IN ('Done','Closed','Resolved')",
                        jira_versions,
                    ).fetchone()
                    kpi["raid_open"] = int(r[0] or 0)
                r = conn.execute(
                    "SELECT COUNT(DISTINCT ai.id) "
                    + _meeting_action_session_join()
                    + "WHERE ms.meeting_type='Program Operations' AND ai.status!='done' "
                    "AND (ai.validity IS NULL OR ai.validity = 'yes')"
                ).fetchone()
                kpi["open_actions"] = int(r[0] or 0)
                # overdue milestones — count milestone_overdue signals from payload
                prog_signals = (payload.get("program") or {}).get("signals", [])
                kpi["overdue_milestones"] = sum(
                    1 for s in prog_signals
                    if s.get("signal_type") == "milestone_overdue"
                )
        except Exception:
            pass
        finally:
            conn.close()
    return {"kpi": kpi, "narration": program_narration, "config": config}


def _po_releases(root: Path) -> list:
    payload = _po_load_payload(root)
    if payload.get("releases"):
        return payload["releases"]
    # Payload not yet generated — build minimal cards live from DB
    config = _po_get_config(root)
    if config.get("status") == "no_config":
        return []
    scope = config.get("scope_releases", [])
    if not scope:
        return []
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        ph = ",".join("?" * len(scope))
        # IPP → JIRA fix version mapping
        mapping = {
            r[0]: r[1] for r in conn.execute(
                f"SELECT ipp_release, jira_fix_version FROM release_mapping "
                f"WHERE ipp_release IN ({ph}) AND jira_fix_version IS NOT NULL",
                scope,
            ).fetchall()
        }
        results = []
        for ipp_release in scope:
            jira_fv = mapping.get(ipp_release)
            done_pct = 0.0
            if jira_fv:
                q = conn.execute(
                    "SELECT jira_done_pct FROM cross_source_qualification "
                    "WHERE jira_fix_version=? ORDER BY run_ts DESC LIMIT 1",
                    (jira_fv,),
                ).fetchone()
                if q:
                    done_pct = float(q[0] or 0)
            p = conn.execute(
                "SELECT bugs_open, cr_open, raid_open, features_total, features_done "
                "FROM cs_jira_release_pressure WHERE ipp_release=? ORDER BY run_ts DESC LIMIT 1",
                (ipp_release,),
            ).fetchone()
            bugs = int(p[0] or 0) if p else 0
            crs  = int(p[1] or 0) if p else 0
            raids= int(p[2] or 0) if p else 0
            ft   = int(p[3] or 0) if p else 0
            fd   = int(p[4] or 0) if p else 0
            health = "Green" if done_pct >= 90 and bugs == 0 else \
                     "Red"   if done_pct < 50 or bugs > 5 else "Amber"
            results.append({
                "release": ipp_release,
                "jira_done_pct": round(done_pct, 1),
                "velocity_arrow": "→",
                "health": health,
                "kpi": {"bugs_p1_open": bugs, "raid_open": raids, "cr_open": crs,
                        "features_total": ft, "features_done": fd},
                "narration": None,
                "signals": [],
            })
        return results
    except Exception:
        return []
    finally:
        conn.close()


def _po_hot_topics(root: Path) -> dict:
    payload = _po_load_payload(root)
    program = payload.get("program") or {}
    signals = program.get("signals") or []
    narration = program.get("narration") or ""
    conn = _db_conn(root)
    pinned = []
    if conn:
        try:
            rows = conn.execute(
                "SELECT * FROM program_ops_pinned_topic ORDER BY display_order, id"
            ).fetchall()
            pinned = [dict(r) for r in rows]
        except Exception:
            pass
        finally:
            conn.close()
    return {"narration": narration, "signals": signals, "pinned": pinned}


def _po_actions(root: Path, owner: str = "", status: str = "", overdue_only: bool = False) -> list:
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        query = (
            "SELECT ai.id, ai.owner, ai.description, ai.due_date, ai.status, "
            "ai.recurrence_count, MAX(ms.session_date) AS session_date, "
            "MIN(ms.session_title) AS session_title "
            + _meeting_action_session_join()
            + "WHERE ms.meeting_type='Program Operations' "
            "AND (ai.validity IS NULL OR ai.validity = 'yes')"
        )
        params = []
        if owner:
            query += " AND ai.owner=?"
            params.append(owner)
        if status:
            query += " AND ai.status=?"
            params.append(status)
        if overdue_only:
            query += " AND ai.due_date < date('now') AND ai.status!='done'"
        query += """
            GROUP BY ai.id, ai.owner, ai.description, ai.due_date, ai.status, ai.recurrence_count
            ORDER BY ai.due_date ASC NULLS LAST, ai.owner
        """
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def _po_update_config(root: Path, data: dict) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"status": "error", "message": "DB unavailable"}
    try:
        scope = data.get("scope_releases", [])
        conn.execute(
            "UPDATE program_ops_config SET meeting_name=?, cadence=?, active=?, "
            "scope_releases=?, facilitator=?, next_session_date=?, "
            "hot_topic_window_days=?, stale_p1_days=?, stale_defect_days=?, "
            "updated_at=datetime('now') WHERE id=(SELECT id FROM program_ops_config LIMIT 1)",
            (
                data.get("meeting_name", "Program Operations"),
                data.get("cadence", "weekly"),
                int(data.get("active", 1)),
                json.dumps(scope),
                data.get("facilitator"),
                data.get("next_session_date"),
                int(data.get("hot_topic_window_days", 10)),
                int(data.get("stale_p1_days", 7)),
                int(data.get("stale_defect_days", 14)),
            ),
        )
        conn.commit()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        conn.close()


def _po_pin_topic(root: Path, data: dict) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"status": "error"}
    try:
        conn.execute(
            "INSERT INTO program_ops_pinned_topic "
            "(label, body, source_signal_key, must_discuss, display_order, created_at) "
            "VALUES (?,?,?,?,?,datetime('now'))",
            (
                data.get("label", ""),
                data.get("body"),
                data.get("source_signal_key"),
                int(data.get("must_discuss", 1)),
                int(data.get("display_order", 0)),
            ),
        )
        conn.commit()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        conn.close()


def _po_delete_pin(root: Path, pin_id: int) -> dict:
    conn = _db_conn(root)
    if not conn:
        return {"status": "error"}
    try:
        conn.execute("DELETE FROM program_ops_pinned_topic WHERE id=?", (pin_id,))
        conn.commit()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        conn.close()


# ── Health Report helpers ─────────────────────────────────────────────────────

def _hr_get_config(root: Path) -> dict:
    """Read health_report_config.json. Returns {} if not found."""
    cfg_path = root / "health_report" / "config" / "health_report_config.json"
    if not cfg_path.exists():
        return {}
    try:
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _hr_update_config(root: Path, updates: dict) -> dict:
    """Merge updates into health_report_config.json.

    Only allows updating supported top-level health-report config keys.
    Ignores unknown keys. Returns updated config.
    """
    cfg_path = root / "health_report" / "config" / "health_report_config.json"
    if not cfg_path.exists():
        return {"error": "config not found"}
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        allowed_keys = {
            "cadence",
            "sections",
            "raid_filter",
            "generation",
            "areas_requiring_update",
            "resolution",
            "windows",
            "field_map",
            "delivery_filter",
        }
        for key in allowed_keys:
            if key in updates:
                cfg[key] = updates[key]
        cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return cfg
    except Exception as exc:
        return {"error": str(exc)}


def _hr_list_cycles(root: Path) -> list:
    """Return list of past health report cycles from DB, newest first."""
    conn = _db_conn(root)
    if not conn:
        return []
    try:
        rows = conn.execute(
            "SELECT cycle_id, generated_utc, window_start, window_end, status FROM health_report_cycle "
            "ORDER BY cycle_id DESC LIMIT 50"
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        conn.close()


def _hr_get_cycle_payload(root: Path, cycle_id: str) -> dict:
    """Return the JSON payload for a specific cycle from the file system."""
    payload_path = root / "health_report" / "outputs" / "cycles" / cycle_id / f"health_report_{cycle_id}_payload.json"
    if not payload_path.exists():
        return {}
    try:
        return json.loads(payload_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _hr_get_latest(root: Path) -> dict:
    """Return the JSON payload for the most recent cycle."""
    latest_path = root / "health_report" / "outputs" / "latest" / "health_report_latest.json"
    if not latest_path.exists():
        return {}
    try:
        return json.loads(latest_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _hr_save_review(root: Path, cycle_id: str, section_id: str, decision: dict) -> dict:
    """Save a human review decision for a section."""
    conn = _db_conn(root)
    if not conn:
        return {"error": "db unavailable"}
    try:
        approved = bool(decision.get("approved"))
        notes = str(decision.get("notes") or "")
        status = "approved" if approved else "revised"
        conn.execute(
            """UPDATE health_report_section
               SET review_status = ?, review_notes = ?
               WHERE cycle_id = ? AND section_id = ?""",
            [status, notes, cycle_id, section_id]
        )
        conn.commit()
        return {"status": status, "cycle_id": cycle_id, "section_id": section_id}
    except Exception as exc:
        return {"error": str(exc)}
    finally:
        conn.close()


def _hr_manifest_dir(root: Path) -> Path:
    return root / "health_report" / "manifests"


def _hr_manifest_path(root: Path, manifest_id: str) -> Path:
    safe_id = "".join(ch for ch in str(manifest_id or "") if ch.isalnum() or ch in ("_", "-")).strip("._-")
    if not safe_id:
        raise ValueError("invalid manifest id")
    return _hr_manifest_dir(root) / f"{safe_id}.json"


def _hr_read_manifest(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["manifest_id"] = path.stem
    return payload


def _hr_list_manifests(root: Path) -> list:
    manifest_dir = _hr_manifest_dir(root)
    if not manifest_dir.is_dir():
        return []

    manifests = []
    for path in sorted(manifest_dir.glob("*.json")):
        payload = _hr_read_manifest(path)
        manifests.append(
            {
                "manifest_id": path.stem,
                "anchor": payload.get("anchor", path.stem),
                "status": payload.get("status", "pending"),
                "review_queue_count": len(payload.get("review_queue") or []),
                "review_queue": payload.get("review_queue") or [],
                "updated_at": payload.get("updated_at", ""),
            }
        )
    return manifests


def _hr_get_manifest(root: Path, manifest_id: str) -> dict:
    try:
        path = _hr_manifest_path(root, manifest_id)
    except ValueError as exc:
        return {"error": str(exc)}
    if not path.exists():
        return {}
    return _hr_read_manifest(path)


def _hr_update_manifest(root: Path, manifest_id: str, updates: dict) -> dict:
    try:
        path = _hr_manifest_path(root, manifest_id)
    except ValueError as exc:
        return {"error": str(exc)}
    if not path.exists():
        return {"error": "manifest not found"}

    current = _hr_read_manifest(path)
    allowed_keys = {"anchor", "status", "resolved", "review_queue", "field_map", "source_state"}
    for key in allowed_keys:
        if key in updates:
            current[key] = updates[key]
    current["manifest_id"] = path.stem
    path.write_text(json.dumps({k: v for k, v in current.items() if k != "manifest_id"}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return current


def _hr_nl_interpret(root: Path, payload: dict) -> dict:
    """
    Interpret a plain-English scope description into filter parameters.

    Reads available fix_versions and teams from DB to ground the AI.
    Calls hr_author.interpret_nl_scope().
    Returns the resolved filter dict.
    """
    nl_text = str(payload.get("nl_description") or "")
    if not nl_text.strip():
        return {"error": "nl_description is required"}

    # Gather available filters from DB
    conn = _db_conn(root)
    available = {"fix_versions": [], "teams": [], "issue_types": []}
    if conn:
        try:
            rows = conn.execute("SELECT DISTINCT jira_fix_version FROM release_mapping WHERE jira_fix_version IS NOT NULL").fetchall()
            available["fix_versions"] = [r[0] for r in rows]
            rows = conn.execute("SELECT DISTINCT team_responsible FROM ss_ipp_row_current WHERE team_responsible IS NOT NULL AND team_responsible != ''").fetchall()
            available["teams"] = [r[0] for r in rows]
            available["issue_types"] = ["Feature", "Bug", "Change Request", "RAID: Risk", "RAID: Issue", "RAID: Decision", "RAID: Action Item"]
        except Exception:
            pass
        finally:
            conn.close()

    # Call hr_author (import lazily to avoid hard dependency at server start)
    try:
        sys.path.insert(0, str(root / "health_report" / "scripts"))
        import importlib
        hr_author = importlib.import_module("hr_author")
        return hr_author.interpret_nl_scope(nl_text, available)
    except Exception as exc:
        return {"error": str(exc), "nl_description": nl_text}


# ── Releases intelligence helpers ────────────────────────────────────────────

_ACTION_SYSTEM = (
    "You are a program intelligence assistant for a technology program executive. "
    "Return ONLY valid JSON in this exact shape:\n"
    "{\n"
    '  "action_items": [{"severity": "critical|high|medium", "text": "...", "owner": "...", "deadline": "..."}],\n'
    '  "notable_changes": [{"text": "...", "impact": "high|medium|low"}],\n'
    '  "visualizations": {\n'
    '    "Release Name": {"type": "...", "caption": "...", "data": {...}}\n'
    "  }\n"
    "}\n\n"
    "Rules for action_items (max 3): each must name a specific person or decision with a "
    "consequence if unaddressed; if nothing requires executive action return empty array — "
    "do not invent urgency.\n\n"
    "Rules for notable_changes (max 4): plain business language only — no tool names, "
    "signal codes, or batch numbers; each answers what changed and why it matters.\n\n"
    "Rules for visualizations — choose up to THREE releases total, prioritizing the "
    "highest-risk or most time-sensitive releases in the context. It is acceptable to "
    "omit visualizations for lower-priority releases. Infer health from presence of "
    "'Risks:' lines — many risks = AT RISK, none = ON TRACK:\n"
    "- 'milestone_strip': AT RISK or many risk signals with near-term deadline. "
    "data: {days_to_go:int, milestones:[{label:str(max 10 chars), days_remaining:int, status:'red'|'amber'|'green'|'grey'}]} max 4 milestones.\n"
    "- 'risk_heat_bar': CAUTION release with multiple signal categories. "
    "data: {segments:[{label:str(max 8 chars), weight:int, severity:'red'|'amber'|'green'}]} weights sum to 100, max 4 segments.\n"
    "- 'velocity_trend': ON TRACK release or positive velocity. "
    "data: {points:[float x5], current_pct:float} use the velocity history from context if available.\n"
    "- 'dependency_flow': release with CCB escalation or hard blocker. "
    "data: {nodes:[{id:str, label:str(max 12 chars), status:'red'|'amber'|'green'|'blocked'|'grey'}], "
    "edges:[[fromId,toId]]} max 5 nodes.\n"
    "caption: one plain-English sentence answering 'what does this show?'"
)


def _build_testing_intel_context(db, active_releases: list) -> str:
    """Build a plain-text context string for the AI testing intelligence prompt."""
    if active_releases:
        ph = ",".join("?" * len(active_releases))
        releases_rows = db.execute(
            f"""SELECT DISTINCT rm.ipp_release FROM release_mapping rm
               JOIN issue_fix_version ifv ON ifv.fix_version_name = rm.jira_fix_version
               WHERE ifv.client='SW' AND ifv.account='BIOS'
                 AND ifv.route_bucket='defect' AND rm.jira_fix_version IS NOT NULL
                 AND rm.ipp_release IN ({ph})""",
            active_releases,
        ).fetchall()
    else:
        releases_rows = db.execute(
            """SELECT DISTINCT rm.ipp_release FROM release_mapping rm
               JOIN issue_fix_version ifv ON ifv.fix_version_name = rm.jira_fix_version
               WHERE ifv.client='SW' AND ifv.account='BIOS'
                 AND ifv.route_bucket='defect' AND rm.jira_fix_version IS NOT NULL"""
        ).fetchall()
    release_names = [r[0] for r in releases_rows]

    lines = ["=== DEFECT INTELLIGENCE CONTEXT ===\n"]
    for rel in release_names:
        defects = get_release_defects(db, rel, include_closed=False)
        if not defects:
            continue
        summary = get_extended_summary(defects)
        impact = get_feature_impact(db, defects)
        dist = get_defect_distributions(defects)
        density = get_defect_density(db, rel)

        lines.append(f"\nRELEASE: {rel}")
        lines.append(f"  Open: {summary['open']} | Critical: {summary['critical_open']} | New (7d): {summary['new_7d']}")
        lines.append(f"  By phase: UAT={summary['by_phase']['UAT']} SIT={summary['by_phase']['SIT']} Prod={summary['by_phase']['Prod']}")
        lines.append(f"  Defect density: {density['density_ratio']} defects/feature ({density['signal']} risk)")

        top_groups = dist["by_product_group"][:3]
        if top_groups:
            lines.append("  Top product groups: " + ", ".join(f"{g['label']}({g['count']})" for g in top_groups))

        if impact:
            lines.append(f"  Features blocked by defects ({len(impact)}):")
            for fi in impact[:5]:
                lines.append(f"    {fi['feature_key']}: {fi['feature_summary'][:60]} — {fi['blocking_defect_count']} blocking defects [{fi['highest_priority']}]")

        if summary["oldest_critical_key"]:
            lines.append(f"  Oldest critical: {summary['oldest_critical_key']} ({summary['oldest_critical_age_days']}d open)")

    return "\n".join(lines)


def _testing_intel_fallback(db, active_releases: list) -> dict:
    """Rule-based testing intelligence when AI is unavailable."""
    if active_releases:
        ph = ",".join("?" * len(active_releases))
        releases_rows = db.execute(
            f"""SELECT DISTINCT rm.ipp_release FROM release_mapping rm
               JOIN issue_fix_version ifv ON ifv.fix_version_name = rm.jira_fix_version
               WHERE ifv.client='SW' AND ifv.account='BIOS'
                 AND ifv.route_bucket='defect' AND rm.jira_fix_version IS NOT NULL
                 AND rm.ipp_release IN ({ph})""",
            active_releases,
        ).fetchall()
    else:
        releases_rows = db.execute(
            """SELECT DISTINCT rm.ipp_release FROM release_mapping rm
               JOIN issue_fix_version ifv ON ifv.fix_version_name = rm.jira_fix_version
               WHERE ifv.client='SW' AND ifv.account='BIOS'
                 AND ifv.route_bucket='defect' AND rm.jira_fix_version IS NOT NULL"""
        ).fetchall()
    findings = []
    for r in releases_rows:
        rel = r[0]
        defects = get_release_defects(db, rel, include_closed=False)
        if not defects:
            continue
        summary = get_extended_summary(defects)
        impact = get_feature_impact(db, defects)
        if summary["critical_open"] > 0:
            findings.append({
                "id": f"crit-{rel}",
                "title": f"{rel}: {summary['critical_open']} critical defect(s) open",
                "evidence": f"Oldest critical open {summary['oldest_critical_age_days']}d",
                "severity": "critical",
            })
        if impact:
            findings.append({
                "id": f"impact-{rel}",
                "title": f"{rel}: {len(impact)} feature(s) blocked by open defects",
                "evidence": ", ".join(fi["feature_key"] for fi in impact[:3]),
                "severity": "warning",
            })
    return {
        "brief": "Testing intelligence summary not available — AI offline. Rule-based signals shown.",
        "findings": findings,
        "actions": [],
        "is_fallback": True,
    }


def _intel_cache_key(focus: list, signals: list, root: Path) -> str:
    import glob as _glob

    intel_path = root / _INTELLIGENCE_REL
    hub_path = root / _RELEASE_PAGES_DIR / ".hub_cache.json"
    narrative_paths = _glob.glob(str(root / _RELEASE_PAGES_DIR / "release_narratives_*_latest.json"))
    mtimes = [
        intel_path.stat().st_mtime if intel_path.exists() else 0.0,
        hub_path.stat().st_mtime if hub_path.exists() else 0.0,
        max((Path(path).stat().st_mtime for path in narrative_paths), default=0.0),
    ]
    raw = json.dumps({"f": sorted(focus), "s": sorted(signals), "m": mtimes})
    return hashlib.md5(raw.encode()).hexdigest()


def _severity_from_release_health(health_code: str) -> str:
    return "critical" if health_code == "R" else "high" if health_code == "Y" else "medium"


def _impact_from_release_health(health_code: str) -> str:
    return "high" if health_code == "R" else "medium" if health_code == "Y" else "low"


def _release_intelligence_fallback(root: Path, focus: list, signals: list) -> tuple[list, list, dict]:
    qual_rows = _load_qual_data(root)
    narratives = _load_release_narratives(root)
    focus_norm = {_normalize_release_token(name) for name in focus} if focus else set()
    signal_set = set(signals or [])

    selected_releases: list[str] = []
    health_by_release: dict[str, str] = {}
    for row in qual_rows:
        release = str(row.get("ipp_release") or "").strip()
        if not release:
            continue
        if focus_norm and _normalize_release_token(release) not in focus_norm:
            continue
        if signal_set and str(row.get("signal") or "") not in signal_set:
            continue
        selected_releases.append(release)
        signal = str(row.get("signal") or "")
        health_by_release[release] = "R" if signal == "significant_gap" else "Y" if signal in ("jira_ahead", "ipp_ahead", "partial_match", "no_match") else "G"

    if not selected_releases:
        selected_releases = [
            release for release in narratives.keys()
            if not focus_norm or _normalize_release_token(release) in focus_norm
        ]

    action_items: list[dict] = []
    notable_changes: list[dict] = []
    visualizations: dict[str, dict] = {}
    seen_action_text: set[str] = set()

    for release in selected_releases[:6]:
        narrative = narratives.get(release) or {}
        health_code = health_by_release.get(release, "Y")
        headline = str(narrative.get("headline") or "").strip()
        at_risk = narrative.get("at_risk_bullets") or []
        key_ask = str(narrative.get("key_ask") or "").strip()

        if key_ask and key_ask not in seen_action_text and len(action_items) < 3:
            action_items.append({
                "severity": _severity_from_release_health(health_code),
                "text": key_ask,
                "owner": "",
                "deadline": "",
            })
            seen_action_text.add(key_ask)

        notable_text = headline or (str(at_risk[0]).strip() if at_risk else "")
        if notable_text and len(notable_changes) < 4:
            notable_changes.append({
                "text": f"{release}: {notable_text}",
                "impact": _impact_from_release_health(health_code),
            })

        points = _read_velocity_history(root, release, n=5)
        if len(points) >= 2:
            direction = "rising" if points[-1] > points[0] else "holding steady" if points[-1] == points[0] else "slipping"
            visualizations[release] = {
                "type": "velocity_trend",
                "caption": f"{release} completion trend is {direction} across the most recent reporting runs.",
                "data": {"points": points, "current_pct": points[-1]},
            }

    return action_items, notable_changes, visualizations


def _read_velocity_history(root, release_name: str, n: int = 5) -> list[float]:
    """Return last n IPP completion percentages for a release from history CSVs.

    Aggregates across all qualification_history_*.csv files to build a trend.
    Returns empty list if no files found or release has insufficient data.
    """
    import csv as _csv
    import glob as _glob
    pattern = str(root / "cross_source" / "outputs" / "consumer" / "qualification_history_*.csv")
    files = sorted(_glob.glob(pattern))
    if not files:
        return []
    try:
        seen_dates = set()
        rows = []
        for filepath in files:
            with open(filepath, encoding="utf-8", newline="") as f:
                for row in _csv.DictReader(f):
                    if (row.get("ipp_release") == release_name
                            and row.get("ipp_completion_pct", "").strip()
                            and row.get("run_date") not in seen_dates):
                        seen_dates.add(row["run_date"])
                        rows.append(row)
        rows.sort(key=lambda r: r.get("run_date", ""))
        return [float(r["ipp_completion_pct"]) for r in rows[-n:]]
    except Exception:
        return []


def _parse_ai_json_content(raw: str) -> dict:
    cleaned = (raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```json?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```\s*$", "", cleaned, flags=re.MULTILINE)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        viz_idx = cleaned.find('"visualizations"')
        if viz_idx == -1:
            raise
        salvage = cleaned[:viz_idx].rstrip().rstrip(",") + "\n}"
        parsed = json.loads(salvage)
        parsed.setdefault("visualizations", {})
        return parsed


def _build_intel_context(root: Path, focus: list, signals: list) -> str:
    """Assembles Sonnet context from hub cache + intelligence files."""
    cache_path = root / "exec_report" / "outputs" / "release_pages" / ".hub_cache.json"
    if not cache_path.exists():
        return "No release data currently available."
    try:
        hub: dict = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return "Release data temporarily unavailable."

    today = datetime.now().date().isoformat()
    focus_norm = {f.lower().replace(" ", "_").replace("-", "_") for f in focus} if focus else set()
    signal_set = set(signals) if signals else set()

    lines = [f"Today: {today}", ""]
    included = 0

    for rd in hub.values():
        release = rd.get("release", "")
        if not release:
            continue
        if focus_norm:
            rel_norm = release.lower().replace(" ", "_").replace("-", "_")
            if rel_norm not in focus_norm:
                continue

        health_code = rd.get("health_code", "NS")
        # Flat-first: current cache stores fields directly on rd (no "update" nesting)
        _upd = rd.get("update", rd)
        at_risk: list = _upd.get("at_risk", [])
        raid_esc: int = rd.get("raid_esc", 0)
        key_ask: str | None = _upd.get("key_ask")

        if signal_set:
            keep = False
            if "at_risk" in signal_set and health_code in ("R", "Y"):
                keep = True
            if "overdue" in signal_set and rd.get("overdue_count", 0):
                keep = True
            if "scope_change" in signal_set and any("scope" in b.lower() for b in at_risk):
                keep = True
            if not keep:
                continue

        entry = [f"{release}: {rd.get('health_label', 'Unknown')}"]
        if at_risk:
            entry.append("  Risks: " + "; ".join(at_risk[:2]))
        if raid_esc:
            entry.append(f"  CCB escalations open: {raid_esc}")
        if key_ask:
            entry.append(f"  Key ask: {key_ask}")
        # Velocity history for velocity_trend viz selection
        vel = _read_velocity_history(root, release)
        if vel:
            entry.append("  Velocity (last %d runs): %s → %s" % (
                len(vel),
                ", ".join(f"{v:.0f}%" for v in vel),
                ("rising" if vel[-1] > vel[0] else "falling" if vel[-1] < vel[0] else "flat")
            ))
        lines.append("\n".join(entry))
        included += 1

    if included == 0:
        lines.append("No releases match current filters.")

    # Append sentinel warnings count (no internal codes)
    drift_path = root / "exec_report" / "outputs" / "release_pages" / "release_drift_warnings.json"
    if drift_path.exists():
        try:
            drift = json.loads(drift_path.read_text(encoding="utf-8"))
            w = drift.get("warnings", [])
            if w:
                lines.append(f"\nData mapping: {len(w)} release mapping issue(s) pending ops resolution.")
        except Exception:
            pass

    return "\n".join(lines)


def _chat_default_config() -> dict:
    return {
        "enabled": False,
        "allowed_data_domains": ["issues", "escalations", "decisions", "releases"],
        "response_style": "concise",
        "max_context_rows": 25,
        "max_turns": 4,
        "system_prompt_template": "",
        "freshness": {
            "enforce": True,
            "max_age_hours": 24,
            "block_on_parse_failure": True,
        },
    }


def _chat_validate_config(raw: dict) -> Optional[str]:
    if not isinstance(raw.get("enabled"), bool):
        return "enabled must be a boolean"
    domains = raw.get("allowed_data_domains")
    if (
        not isinstance(domains, list)
        or not domains
        or not all(isinstance(d, str) and d.strip() for d in domains)
    ):
        return "allowed_data_domains must be a non-empty array of strings"
    if not isinstance(raw.get("response_style"), str) or not raw.get("response_style", "").strip():
        return "response_style must be a non-empty string"
    for key in ("max_context_rows", "max_turns"):
        val = raw.get(key)
        if not isinstance(val, int) or val <= 0:
            return f"{key} must be a positive integer"
    if "system_prompt_template" in raw and raw.get("system_prompt_template") is not None:
        if not isinstance(raw.get("system_prompt_template"), str):
            return "system_prompt_template must be a string when present"
    freshness = raw.get("freshness")
    if freshness is not None:
        if not isinstance(freshness, dict):
            return "freshness must be an object"
        if "enforce" in freshness and not isinstance(freshness.get("enforce"), bool):
            return "freshness.enforce must be a boolean"
        if "max_age_hours" in freshness:
            age = freshness.get("max_age_hours")
            if not isinstance(age, (int, float)) or age <= 0:
                return "freshness.max_age_hours must be a positive number"
        if "block_on_parse_failure" in freshness and not isinstance(
            freshness.get("block_on_parse_failure"), bool
        ):
            return "freshness.block_on_parse_failure must be a boolean"
    return None


def _chat_read_config(root: Path) -> tuple[dict, bool, Optional[str]]:
    cfg = _chat_default_config()
    path = root / _CHAT_CFG_REL
    if not path.exists():
        return cfg, False, f"{_CHAT_CFG_REL} not found"
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return cfg, False, f"Invalid chat config JSON: {exc}"
    err = _chat_validate_config(loaded)
    if err:
        return cfg, False, err
    cfg.update(loaded)
    cfg["allowed_data_domains"] = [d for d in cfg["allowed_data_domains"] if d in _CHAT_DOMAIN_LOADERS]
    return cfg, True, None


def _chat_collect_context(
    root: Path,
    prompt: str,
    domains: list[str],
    release_filters: list[str],
    max_context_rows: int,
) -> tuple[dict, dict]:
    remaining = max(max_context_rows, 1)
    context: dict = {}
    source_counts: dict[str, int] = {}
    consulted: list[str] = []
    source_timestamps: dict[str, str] = {}
    payload_generated_at = str(_load_payload(root).get("_meta", {}).get("generated_at") or "")
    if not payload_generated_at:
        latest_payload = _glob_latest(root / _PAYLOAD_DIR, "exec_report_payload_*.json")
        if latest_payload is not None:
            payload_generated_at = datetime.fromtimestamp(
                latest_payload.stat().st_mtime, tz=timezone.utc
            ).isoformat()
    intelligence_generated_at = str(_load_intelligence(root).get("generated_at") or "")
    issue_updated_at = ""
    qual_run_ts = ""
    conn = _db_conn(root)
    if conn:
        try:
            row = conn.execute("""
                SELECT MAX(updated_at)
                FROM issue_current
                WHERE client='SW' AND account='BIOS' AND active_flag=1
            """).fetchone()
            issue_updated_at = str(row[0] or "") if row else ""
        except sqlite3.Error:
            issue_updated_at = ""
        try:
            row = conn.execute("SELECT MAX(run_ts) FROM cross_source_qualification").fetchone()
            qual_run_ts = str(row[0] or "") if row else ""
        except sqlite3.Error:
            qual_run_ts = ""
        conn.close()

    effective_domains = [d for d in domains if d in _CHAT_DOMAIN_LOADERS]
    for idx, domain in enumerate(effective_domains):
        if remaining <= 0:
            break
        domains_left = len(effective_domains) - idx
        domain_budget = max(1, remaining // max(domains_left, 1))
        domain_budget = min(domain_budget, remaining)

        if domain == "issues":
            rows: list[dict] = []
            if release_filters:
                dedupe: dict[str, dict] = {}
                per_release = max(1, domain_budget // max(len(release_filters), 1))
                for rel in release_filters:
                    for row in _search_issues(root, q=prompt, fix_version=rel, limit=per_release):
                        key = row.get("issue_key", "")
                        if isinstance(row, dict) and key and key not in dedupe and "error" not in row:
                            dedupe[key] = row
                if not dedupe:
                    for rel in release_filters:
                        for row in _search_issues(root, q="", fix_version=rel, limit=per_release):
                            key = row.get("issue_key", "")
                            if isinstance(row, dict) and key and key not in dedupe and "error" not in row:
                                dedupe[key] = row
                rows = list(dedupe.values())[:domain_budget]
            else:
                rows = [r for r in _search_issues(root, q=prompt, limit=domain_budget) if "error" not in r]
            context["issues"] = [
                {
                    "issue_key": r.get("issue_key"),
                    "issue_type": r.get("issue_type"),
                    "status": r.get("status"),
                    "priority": r.get("priority"),
                    "summary": r.get("summary"),
                    "assignee": r.get("assignee"),
                    "updated_at": r.get("updated_at"),
                    "route_bucket": r.get("route_bucket"),
                }
                for r in rows
            ]
            source_counts["issues"] = len(context["issues"])
            consulted.append("issues")
            remaining -= len(context["issues"])
            if issue_updated_at:
                source_timestamps["issues"] = issue_updated_at
            continue

        if domain == "escalations":
            rows = _load_escalations(root)[:domain_budget]
            context["escalations"] = rows
            source_counts["escalations"] = len(rows)
            consulted.append("escalations")
            remaining -= len(rows)
            if payload_generated_at:
                source_timestamps["escalations"] = payload_generated_at
            continue

        if domain == "decisions":
            rows = _load_decisions(root)[:domain_budget]
            context["decisions"] = rows
            source_counts["decisions"] = len(rows)
            consulted.append("decisions")
            remaining -= len(rows)
            if payload_generated_at:
                source_timestamps["decisions"] = payload_generated_at
            continue

        if domain == "releases":
            rows = _load_qual_data(root)
            if release_filters:
                selected = set(release_filters)
                rows = [r for r in rows if r.get("ipp_release") in selected]
            rows = rows[:domain_budget]
            context["releases"] = rows
            source_counts["releases"] = len(rows)
            consulted.append("releases")
            remaining -= len(rows)
            if qual_run_ts:
                source_timestamps["releases"] = qual_run_ts
            continue

        if domain == "intelligence":
            intel = _load_intelligence(root)
            snippets = {
                "headline": intel.get("headline"),
                "overall_verdict": intel.get("overall_verdict"),
                "key_findings": (intel.get("key_findings") or [])[: min(domain_budget, 5)],
                "recommended_actions": (intel.get("recommended_actions") or [])[: min(domain_budget, 5)],
            }
            context["intelligence"] = snippets
            count = len(snippets.get("key_findings", [])) + len(snippets.get("recommended_actions", []))
            source_counts["intelligence"] = count
            consulted.append("intelligence")
            remaining -= count
            if intelligence_generated_at:
                source_timestamps["intelligence"] = intelligence_generated_at

    provenance = {
        "domains_consulted": consulted,
        "source_counts": source_counts,
        "release_filters": release_filters,
        "source_timestamps": source_timestamps,
    }
    return context, provenance


def _parse_source_timestamp(value: str) -> Optional[datetime]:
    raw = str(value or "").strip()
    if not raw:
        return None
    candidate = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(candidate)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    fmts = (
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S.%f%z",
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%d",
    )
    for fmt in fmts:
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def _chat_freshness_check(provenance: dict, cfg: dict) -> dict:
    freshness_cfg = cfg.get("freshness") or {}
    enforce = bool(freshness_cfg.get("enforce", True))
    max_age_hours = float(freshness_cfg.get("max_age_hours", 24))
    block_on_parse_failure = bool(freshness_cfg.get("block_on_parse_failure", True))
    source_counts = provenance.get("source_counts", {})
    source_timestamps = provenance.get("source_timestamps", {})
    domains = provenance.get("domains_consulted", [])
    now_utc = datetime.now(timezone.utc)
    stale_domains: list[str] = []
    parse_fail_domains: list[str] = []
    age_hours_by_domain: dict[str, float] = {}

    for domain in domains:
        count = int(source_counts.get(domain, 0) or 0)
        if count <= 0:
            continue
        ts_raw = str(source_timestamps.get(domain, "") or "")
        dt = _parse_source_timestamp(ts_raw)
        if dt is None:
            parse_fail_domains.append(domain)
            continue
        age_hours = max((now_utc - dt).total_seconds() / 3600.0, 0.0)
        age_hours_by_domain[domain] = round(age_hours, 2)
        if age_hours > max_age_hours:
            stale_domains.append(domain)

    violations: list[str] = []
    if stale_domains:
        violations.append(
            f"stale domains older than {max_age_hours:g}h: {', '.join(stale_domains)}"
        )
    if parse_fail_domains and block_on_parse_failure:
        violations.append(
            f"domains with unparseable freshness timestamps: {', '.join(parse_fail_domains)}"
        )
    is_ok = (not violations) if enforce else True
    return {
        "ok": is_ok,
        "enforced": enforce,
        "max_age_hours": max_age_hours,
        "block_on_parse_failure": block_on_parse_failure,
        "stale_domains": stale_domains,
        "parse_fail_domains": parse_fail_domains,
        "age_hours_by_domain": age_hours_by_domain,
        "violations": violations,
    }


def _chat_get_session_messages(session_id: str, max_turns: int) -> list[dict]:
    with _CHAT_SESSION_LOCK:
        history = list(_CHAT_SESSIONS.get(session_id, []))
    max_messages = max(max_turns, 1) * 2
    return history[-max_messages:]


def _chat_store_session_messages(
    session_id: str,
    user_text: str,
    assistant_text: str,
    max_turns: int,
) -> int:
    with _CHAT_SESSION_LOCK:
        history = _CHAT_SESSIONS.get(session_id, [])
        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": assistant_text})
        max_messages = max(max_turns, 1) * 2
        _CHAT_SESSIONS[session_id] = history[-max_messages:]
        return len(_CHAT_SESSIONS[session_id]) // 2


def _chat_build_system_prompt(cfg: dict) -> str:
    style = str(cfg.get("response_style") or "concise").strip()
    custom = str(cfg.get("system_prompt_template") or "").strip()
    base = (
        "You are the PI Enablement Lite platform assistant. "
        "Use only provided context and clearly say when data is missing. "
        f"Response style: {style}."
    )
    return f"{base}\n\n{custom}" if custom else base


def _chat_query(root: Path, payload: dict) -> dict:
    cfg, cfg_ok, cfg_err = _chat_read_config(root)
    if not cfg_ok:
        return {"error": "chat_config_invalid", "message": cfg_err, "available": False}
    if not cfg.get("enabled", False):
        return {"error": "chat_disabled", "message": "AI chat is disabled in chat_config.json", "available": False}

    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        return {"error": "invalid_prompt", "message": "prompt is required", "available": False}

    raw_domains = payload.get("domains") or cfg.get("allowed_data_domains", [])
    if not isinstance(raw_domains, list):
        raw_domains = []
    allowed = set(cfg.get("allowed_data_domains", []))
    domains = [d for d in raw_domains if isinstance(d, str) and d in allowed and d in _CHAT_DOMAIN_LOADERS]
    if not domains:
        domains = [d for d in cfg.get("allowed_data_domains", []) if d in _CHAT_DOMAIN_LOADERS]

    raw_filters = payload.get("release_filters") or []
    release_filters = [x.strip() for x in raw_filters if isinstance(x, str) and x.strip()] if isinstance(raw_filters, list) else []
    max_rows = int(cfg.get("max_context_rows", 25))
    max_turns = int(cfg.get("max_turns", 4))
    session_id = str(payload.get("session_id") or "").strip()
    reset_session = bool(payload.get("reset_session", False))
    if reset_session or not session_id:
        session_id = uuid.uuid4().hex
    prior_messages = _chat_get_session_messages(session_id, max_turns)
    context, provenance = _chat_collect_context(root, prompt, domains, release_filters, max_rows)
    freshness = _chat_freshness_check(provenance, cfg)
    if not freshness.get("ok", True):
        return {
            "error": "stale_data",
            "message": "Chat blocked due to stale source data. Refresh pipeline data and try again.",
            "available": False,
            "provenance": provenance,
            "freshness": freshness,
            "session_id": session_id,
        }

    if _ai_call is None:
        return {
            "available": False,
            "response": _CHAT_FALLBACK_MESSAGE,
            "provenance": provenance,
            "freshness": freshness,
            "session_id": session_id,
        }

    user_message = {
        "role": "user",
        "content": (
            "User question:\n"
            f"{prompt}\n\n"
            "Grounding context (JSON):\n"
            f"{json.dumps(context, ensure_ascii=False)}"
        ),
    }
    messages = [*prior_messages, user_message]
    try:
        result = _ai_call(
            task="platform_chat",
            messages=messages,
            system=_chat_build_system_prompt(cfg),
        )
        response_text = str(result.content or "").strip()
        turn_count = _chat_store_session_messages(session_id, prompt, response_text, max_turns)
        return {
            "available": True,
            "response": response_text,
            "provenance": provenance,
            "freshness": freshness,
            "session_id": session_id,
            "turn_count": turn_count,
        }
    except AIUnavailableError:
        return {
            "available": False,
            "response": _CHAT_FALLBACK_MESSAGE,
            "provenance": provenance,
            "freshness": freshness,
            "session_id": session_id,
        }


# ── Application factory ───────────────────────────────────────────────────────

def create_app(root: Path) -> FastAPI:
    app = FastAPI(title="PI Platform", docs_url=None, redoc_url=None, openapi_url=None)

    # Serve the entire Reporting/ tree under /outputs/ so the SPA can
    # iframe any generated HTML without file:// protocol restrictions.
    app.mount("/outputs", StaticFiles(directory=str(root)), name="outputs")

    # ── SPA shell ─────────────────────────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse)
    async def spa_shell():
        if _APP_HTML.exists():
            return HTMLResponse(_APP_HTML.read_text(encoding="utf-8"))
        return HTMLResponse(
            f"<h1 style='font-family:sans-serif;padding:40px'>"
            f"app.html not found.<br><code>{_APP_HTML}</code><br><br>"
            f"Expected at: Reporting/platform_server/app.html</h1>",
            status_code=500,
        )

    # ── /api/status ───────────────────────────────────────────────────────────

    @app.get("/api/status")
    async def api_status():
        payload  = _load_payload(root)
        orch     = _load_orch(root)
        es       = payload.get("executive_summary", {})
        er       = payload.get("escalation_radar", {})
        dn       = payload.get("decisions_needed", {})
        rh       = payload.get("release_health", {})
        di       = payload.get("data_integrity", {})
        meta     = payload.get("_meta", {})

        exec_p  = (root / _REPORTS_DIR / _EXEC_HTML)
        hub_p   = (root / _RELEASE_PAGES_DIR / _HUB_HTML)
        orch_p  = (root / _ORCH_UI_REL)

        return {
            "ready":           bool(payload),
            "verdict":         es.get("verdict", "unknown"),
            "verdict_color":   es.get("verdict_color", "grey"),
            "active_releases": sum(1 for r in rh.get("releases", []) if r.get("health") != "grey"),
            "total_releases":  len(rh.get("releases", [])),
            "escalations":     er.get("escalate_count", 0),
            "awareness":       er.get("awareness_count", 0),
            "open_decisions":  dn.get("open_decisions_count", 0),
            "stuck_p1_p2":     dn.get("stuck_p1_p2_count", 0),
            "sig_gaps":        di.get("sig_gap_count", 0),
            "generated_at":    meta.get("generated_at", ""),
            "orch":            orch,
            "hrefs": {
                "exec": _href(root, exec_p)  if exec_p.exists()  else None,
                "hub":  _href(root, hub_p)   if hub_p.exists()   else None,
                "orch": _href(root, orch_p)  if orch_p.exists()  else None,
            },
            "cmds": _CMD_LABELS,
        }

    # ── /api/releases ─────────────────────────────────────────────────────────

    @app.get("/api/releases")
    async def api_releases():
        payload = _load_payload(root)
        return _load_releases(root, payload)

    # ── /api/config/program ───────────────────────────────────────────────────

    @app.get("/api/config/program")
    async def api_config_get():
        cfg      = _read_exec_cfg(root)
        orch_path = root / _ORCH_CFG_REL
        orch_cfg = json.loads(orch_path.read_text(encoding="utf-8")) if orch_path.exists() else {}
        payload  = _load_payload(root)

        active_names = set(cfg.get("active_releases", {}).get("include", []))
        near_set     = set(cfg.get("active_releases", {}).get("near_term", []))
        overrides    = cfg.get("active_releases", {}).get("display_name_overrides", {})

        # Start with payload releases (have health + completion)
        payload_rels = payload.get("release_health", {}).get("releases", [])
        known: dict = {r["release"]: r for r in payload_rels}

        # Add historical releases from DB not in payload
        conn = _db_conn(root)
        if conn:
            try:
                rows = conn.execute(
                    "SELECT DISTINCT ipp_release FROM cross_source_qualification"
                ).fetchall()
                for (name,) in rows:
                    if name not in known:
                        known[name] = {"release": name, "health": "grey", "completion_pct": 0}
            except Exception:
                pass
            finally:
                conn.close()

        all_releases = [
            {
                "name":           name,
                "health":         r.get("health", "grey"),
                "completion_pct": round(r.get("completion_pct", 0), 1),
                "is_active":      name in active_names,
                "is_near_term":   name in near_set,
                "display_name":   overrides.get(name, ""),
            }
            for name, r in sorted(
                known.items(),
                key=lambda x: (0 if x[0] in active_names else 1, x[0])
            )
        ]

        return {
            "config":       cfg,
            "all_releases": all_releases,
            "orch_steps":   orch_cfg.get("steps", []),
        }

    @app.post("/api/config/program")
    async def api_config_post(request: Request):
        body = await request.json()
        cfg  = _read_exec_cfg(root)

        # Release management
        if "active_releases" in body:
            ar = body["active_releases"]
            cfg.setdefault("active_releases", {})
            if "include" in ar:
                cfg["active_releases"]["include"] = ar["include"]
            if "near_term" in ar:
                cfg["active_releases"]["near_term"] = ar["near_term"]
            if "display_name_overrides" in ar:
                cfg["active_releases"]["display_name_overrides"] = ar["display_name_overrides"]

        # Thresholds (whitelist)
        for k in ("significant_gap_pct", "stalling_velocity_threshold", "overdue_concern_count",
                  "p1_p2_concern_count", "sla_breach_concern_count",
                  "decisions_open_concern_days", "hygiene_concern_pct"):
            if k in body:
                cfg[k] = body[k]

        # Engagement metadata
        if "program_name" in body:
            cfg.setdefault("engagement", {})["program_name"] = body["program_name"]
        if "engagement_label" in body:
            cfg.setdefault("engagement", {})["engagement_label"] = body["engagement_label"]

        # Report section toggles
        for k in ("executive_summary", "release_health", "escalation_radar",
                  "decisions_needed", "data_integrity", "operational_pulse", "next_period_focus"):
            if k in body.get("report_sections", {}):
                cfg[k] = body["report_sections"][k]

        # Narrative settings
        for k in ("narrative_enabled", "model", "max_tokens", "temperature"):
            if k in body.get("narrative", {}):
                cfg[k] = body["narrative"][k]

        # Write exec config atomically
        _write_exec_cfg(root, cfg)

        # Orchestrator step enables — separate config file
        if "orch_steps" in body:
            orch_path = root / _ORCH_CFG_REL
            if orch_path.exists():
                orch_cfg = json.loads(orch_path.read_text(encoding="utf-8"))
                step_map = {s["id"]: s for s in orch_cfg.get("steps", [])}
                for step_id, enabled in body["orch_steps"].items():
                    if step_id in step_map:
                        step_map[step_id]["enabled"] = bool(enabled)
                tmp = orch_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(orch_cfg, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, orch_path)

        return {"ok": True}

    # ── /api/ccb-runs ─────────────────────────────────────────────────────────

    @app.get("/api/ccb-runs")
    async def api_ccb_runs():
        return _load_ccb_runs(root)

    # ── /api/intelligence ─────────────────────────────────────────────────────

    @app.get("/api/intelligence")
    async def api_intelligence():
        return _load_intelligence(root)

    # ── /api/data/releases ────────────────────────────────────────────────────

    @app.get("/api/data/releases")
    async def api_data_releases():
        return _load_qual_data(root)

    # ── /api/data/pressure ────────────────────────────────────────────────────

    @app.get("/api/data/pressure")
    async def api_data_pressure():
        return _load_pressure_data(root)

    # ── /api/data/release-watch ────────────────────────────────────────────────
    # Δ trend, signal drift, and mapping-drift sentinel warnings per release —
    # surfaces on the Releases card grid what previously required drilling into
    # the Dashboard or Hub separately.

    @app.get("/api/data/release-watch")
    async def api_data_release_watch():
        return _load_release_watch(root)

    # ── /api/data/release-blurbs ───────────────────────────────────────────────

    @app.get("/api/data/release-blurbs")
    async def api_data_release_blurbs():
        return _load_intelligence(root).get("release_blurbs", {})

    # ── /api/data/release-narratives ───────────────────────────────────────────

    @app.get("/api/data/release-narratives")
    async def api_data_release_narratives():
        return _load_release_narratives(root)

    # ── /api/data/release-features ───────────────────────────────────────────

    @app.get("/api/data/release-features")
    async def api_data_release_features(release: str):
        return _load_release_features(root, release)

    # ── /api/data/milestones ─────────────────────────────────────────────────

    @app.get("/api/data/milestones")
    async def api_data_milestones(release: str):
        return _load_release_milestones(root, release)

    # ── /api/data/release-raid ───────────────────────────────────────────────

    @app.get("/api/data/release-raid")
    async def api_data_release_raid(release: str):
        return _load_release_raid(root, release)

    # ── /api/data/release-defects ────────────────────────────────────────────

    @app.get("/api/data/release-defects")
    async def api_data_release_defects(release: str):
        return _load_release_defects(root, release)

    # ── /api/data/release-defect-trend ───────────────────────────────────────────

    @app.get("/api/data/release-defect-trend")
    async def api_data_release_defect_trend(release: str):
        return _load_release_defect_trend(root, release)

    # ── /api/data/release-defects-v2 ────────────────────────────────────────────

    @app.get("/api/data/release-defects-v2")
    async def api_data_release_defects_v2(release: str):
        if get_release_defects is None:
            return JSONResponse({"error": "defect_analytics module not available"}, status_code=503)
        conn = _db_conn(root)
        if not conn:
            return JSONResponse({"error": "database not available"}, status_code=503)
        try:
            defects = get_release_defects(conn, release)
            timeline = get_defect_timeline(defects, days=90)
            return {
                "defects": defects,
                "summary": get_extended_summary(defects),
                "distributions": get_defect_distributions(defects),
                "feature_impact": get_feature_impact(conn, defects),
                "density": get_defect_density(conn, release),
                "forecast": get_defect_forecast(timeline),
                "timeline": timeline,
            }
        finally:
            conn.close()

    # ── /api/data/defect-timeline ────────────────────────────────────────────────

    @app.get("/api/data/defect-timeline")
    async def api_data_defect_timeline(release: str, days: int = 90):
        if get_release_defects is None:
            return JSONResponse({"error": "defect_analytics module not available"}, status_code=503)
        conn = _db_conn(root)
        if not conn:
            return JSONResponse({"error": "database not available"}, status_code=503)
        try:
            defects = get_release_defects(conn, release)
            timeline = get_defect_timeline(defects, days=min(days, 365))
            return {
                "timeline": timeline,
                "forecast": get_defect_forecast(timeline),
            }
        finally:
            conn.close()

    # ── /api/testing/overview ────────────────────────────────────────────────────

    @app.get("/api/testing/overview")
    async def api_testing_overview():
        """Cross-release defect aggregate for Testing Intelligence overview tab."""
        if get_release_defects is None:
            return JSONResponse({"error": "defect_analytics module not available"}, status_code=503)
        conn = _db_conn(root)
        if not conn:
            return JSONResponse({"error": "database not available"}, status_code=503)
        try:
            active_releases = _get_active_releases(root)
            if active_releases:
                ph = ",".join("?" * len(active_releases))
                releases_rows = conn.execute(
                    f"""SELECT DISTINCT rm.ipp_release FROM release_mapping rm
               JOIN issue_fix_version ifv ON ifv.fix_version_name = rm.jira_fix_version
               WHERE ifv.client='SW' AND ifv.account='BIOS'
                 AND ifv.route_bucket='defect' AND rm.jira_fix_version IS NOT NULL
                 AND rm.ipp_release IN ({ph})""",
                    active_releases,
                ).fetchall()
            else:
                releases_rows = conn.execute(
                    """SELECT DISTINCT rm.ipp_release FROM release_mapping rm
               JOIN issue_fix_version ifv ON ifv.fix_version_name = rm.jira_fix_version
               WHERE ifv.client='SW' AND ifv.account='BIOS'
                 AND ifv.route_bucket='defect' AND rm.jira_fix_version IS NOT NULL"""
                ).fetchall()
            release_names = [r[0] for r in releases_rows]

            per_release = []
            total_open = 0
            total_critical = 0
            total_new = 0
            worsening_count = 0

            for rel in release_names:
                defects = get_release_defects(conn, rel)
                if not defects:
                    continue
                summary = get_extended_summary(defects)
                timeline = get_defect_timeline(defects, days=21)
                # trend: compare last point vs point 14 days back
                if len(timeline) >= 21:
                    recent = timeline[-1]["open_total"]
                    older = timeline[-14]["open_total"]
                    if recent > older + 2:
                        trend = "worsening"
                        worsening_count += 1
                    elif recent < older - 2:
                        trend = "improving"
                    else:
                        trend = "stable"
                else:
                    trend = "stable"

                # Dominant phase = phase with most open defects
                by_phase = summary.get("by_phase") or {}
                dominant_phase = max(by_phase, key=lambda k: by_phase[k]) if by_phase else "Unknown"

                total_open += summary["open"]
                total_critical += summary["critical_open"]
                total_new += summary["new_7d"]

                per_release.append({
                    "release": rel,
                    "open": summary["open"],
                    "critical_open": summary["critical_open"],
                    "new_7d": summary["new_7d"],
                    "trend": trend,
                    "dominant_phase": dominant_phase,
                    "oldest_critical_age_days": summary["oldest_critical_age_days"],
                    "by_phase": summary.get("by_phase", {}),
                })

            cross_release_kpis = {
                "total_open": total_open,
                "total_critical": total_critical,
                "total_new_7d": total_new,
                "releases_worsening": worsening_count,
                "release_count": len(per_release),
            }

            trend_comparison = [
                {"release": r["release"], "open": r["open"], "trend": r["trend"]}
                for r in per_release
            ]

            return {
                "per_release": per_release,
                "cross_release_kpis": cross_release_kpis,
                "trend_comparison": trend_comparison,
            }
        finally:
            conn.close()

    # ── /api/testing/unversioned-uat ─────────────────────────────────────────────

    @app.get("/api/testing/unversioned-uat")
    async def api_testing_unversioned_uat(days: int = 30, limit: int = 50):
        """UAT bugs with no Affects Version and no Fix Version — 'trouble brewing' signal."""
        if get_unversioned_uat_bugs is None:
            return JSONResponse({"error": "defect_analytics module not available"}, status_code=503)
        conn = _db_conn(root)
        if not conn:
            return JSONResponse({"error": "database not available"}, status_code=503)
        try:
            bugs = get_unversioned_uat_bugs(conn, days=min(days, 90), limit=min(limit, 200))
            return {"bugs": bugs, "count": len(bugs), "days": days}
        finally:
            conn.close()

    # ── /api/testing/intelligence ────────────────────────────────────────────────

    @app.post("/api/testing/intelligence")
    async def api_testing_intelligence():
        """AI-powered testing intelligence across all active releases. Falls back to rule-based signals."""
        import json as _json

        if get_release_defects is None:
            return JSONResponse({"error": "defect_analytics module not available"}, status_code=503)
        conn = _db_conn(root)
        if not conn:
            return JSONResponse({"error": "database not available"}, status_code=503)
        try:
            active_releases = _get_active_releases(root)
            context = _build_testing_intel_context(conn, active_releases)
            cache_key = hashlib.md5(context.encode()).hexdigest()

            if cache_key in _testing_intel_cache:
                return _testing_intel_cache[cache_key]

            system_prompt = (
                "You are a software testing intelligence analyst. Given defect data across multiple releases, "
                "produce a JSON response with this exact shape:\n"
                '{\n'
                '  "brief": "<2-3 sentence executive summary of the overall testing health>",\n'
                '  "findings": [\n'
                '    {"id": "<slug>", "title": "<finding title>", "evidence": "<supporting data>", "severity": "critical|warning|info"}\n'
                '  ],\n'
                '  "actions": [\n'
                '    {"title": "<action>", "priority": "high|medium|low", "owner": "<role>", "deadline": "<timeframe>"}\n'
                '  ]\n'
                "}\n"
                "Focus on: features blocked by defects, phase concentrations (UAT/SIT/Prod), "
                "product groups with high defect density, and critical defects at risk of missing release. "
                "Return ONLY the JSON object."
            )

            result = None
            try:
                messages = [{"role": "user", "content": context}]
                ai_result = ai_call("testing_intelligence", messages, system=system_prompt)
                raw = ai_result.content
                cleaned = raw.strip()
                if cleaned.startswith("```"):
                    cleaned = "\n".join(cleaned.split("\n")[1:])
                    cleaned = cleaned.rsplit("```", 1)[0]
                parsed = _json.loads(cleaned)
                if isinstance(parsed, dict) and "brief" in parsed:
                    result = parsed
            except Exception as exc:
                print(f"[platform_server] testing_intelligence AI call failed: {exc}", flush=True)

            if result is None:
                result = _testing_intel_fallback(conn, active_releases)

            _testing_intel_cache[cache_key] = result
            return result
        finally:
            conn.close()

    # ── /api/data/defect-trend-summary ───────────────────────────────────────────

    @app.get("/api/data/defect-trend-summary")
    async def api_data_defect_trend_summary(releases: str):
        return _load_defect_trend_summary(root, releases)

    # ── /api/releases/intelligence ────────────────────────────────────────────

    @app.post("/api/releases/intelligence")
    async def releases_intelligence(body: dict):
        """Filter-aware Sonnet action items + notable changes. Chat-ready via 'question' field."""
        focus: list = body.get("focus") or []
        signals: list = body.get("signals") or []

        cache_key = _intel_cache_key(focus, signals, root)
        if cache_key in _intel_cache:
            cached = dict(_intel_cache[cache_key])
            cached["cached"] = True
            return cached

        context = _build_intel_context(root, focus, signals)
        messages = [{"role": "user", "content": context}]

        action_items: list = []
        notable_changes: list = []
        visualizations: dict = {}

        try:
            result = ai_call("release_intelligence", messages, system=_ACTION_SYSTEM)
            if getattr(result, "ok", True):
                parsed = _parse_ai_json_content(result.content)
                if isinstance(parsed, dict):
                    action_items = (parsed.get("action_items") or [])[:3]
                    notable_changes = (parsed.get("notable_changes") or [])[:4]
                    visualizations = parsed.get("visualizations") or {}
        except json.JSONDecodeError as exc:
            print(f"[platform_server] release_intelligence JSON parse failed: {exc}", flush=True)
        except Exception as exc:
            print(f"[platform_server] release_intelligence failed: {exc}", flush=True)

        if not action_items or not notable_changes or not visualizations:
            fallback_actions, fallback_notables, fallback_visualizations = _release_intelligence_fallback(
                root, focus, signals
            )
            if not action_items:
                action_items = fallback_actions[:3]
            if not notable_changes:
                notable_changes = fallback_notables[:4]
            if not visualizations:
                visualizations = fallback_visualizations

        response = {
            "action_items": action_items,
            "notable_changes": notable_changes,
            "visualizations": visualizations,
            "as_of": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "cached": False,
        }
        _intel_cache[cache_key] = response
        return response

    # ── /api/data/yesterday ────────────────────────────────────────────────────

    @app.get("/api/data/yesterday")
    async def api_data_yesterday():
        return _load_intelligence(root).get("key_changes_from_yesterday", [])

    # ── /api/data/ktk ──────────────────────────────────────────────────────────

    @app.get("/api/data/ktk")
    async def api_data_ktk():
        return _load_intelligence(root).get("key_things_to_know", [])

    # ── /api/data/funnel ───────────────────────────────────────────────────────

    @app.get("/api/data/funnel")
    async def api_data_funnel(releases: str = ""):
        rel_list = [r for r in releases.split(",") if r.strip()] if releases else None
        return _load_funnel_data(root, rel_list)

    # ── /api/data/owner-risk ───────────────────────────────────────────────────

    @app.get("/api/data/owner-risk")
    async def api_data_owner_risk(releases: str = "", limit: int = 8):
        rel_list = [r for r in releases.split(",") if r.strip()] if releases else None
        return _load_owner_risk(root, rel_list, limit)

    # ── /api/data/escalations ─────────────────────────────────────────────────

    @app.get("/api/data/escalations")
    async def api_data_escalations():
        return _load_escalations(root)

    # ── /api/data/decisions ───────────────────────────────────────────────────

    @app.get("/api/data/decisions")
    async def api_data_decisions():
        return _load_decisions(root)

    # ── /api/data/issues ──────────────────────────────────────────────────────

    @app.get("/api/data/issues")
    async def api_data_issues(q: str = "", type: str = "", status: str = "",
                               release: str = "", priority: str = "",
                               bucket: str = "", limit: int = 100):
        return _search_issues(root, q, issue_type=type, status=status,
                              fix_version=release, priority=priority,
                              route_bucket=bucket, limit=min(limit, 5000))

    # ── /api/data/issues/search/nl ────────────────────────────────────────────

    @app.get("/api/data/issues/search/nl")
    async def api_issues_nl_search(q: str = "", limit: int = 100):
        q = q.strip()
        if not q:
            return {"results": [], "explanation": None, "ai_active": False}
        api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not api_key:
            results = _search_issues(root, q, limit=min(limit, 500))
            return {"results": results, "explanation": None, "ai_active": False}
        try:
            import anthropic
            model = os.environ.get("AI_MODEL", "claude-haiku-4-5").strip() or "claude-haiku-4-5"
            client = anthropic.Anthropic(api_key=api_key)
            system_prompt = (
                "You are a query parser for a JIRA issue database. "
                "Parse the user's natural language query into structured filters. "
                "Available filter fields: "
                "issue_type (exact string, e.g. 'Story', 'Bug', 'Task', 'Epic'), "
                "status (exact string, e.g. 'In Progress', 'Done', 'To Do', 'Blocked'), "
                "priority (exact string: 'Critical', 'High', 'Medium', 'Low'), "
                "route_bucket (exact string: 'agile', 'raid', 'change', 'other'), "
                "fix_version (partial string match on release name), "
                "updated_days (integer: issues updated within this many days), "
                "contains (keyword to search in issue key/summary/assignee). "
                "Respond ONLY with valid JSON in this exact format: "
                '{"filters": {"issue_type": "", "status": "", "priority": "", '
                '"route_bucket": "", "fix_version": "", "updated_days": null, "contains": ""}, '
                '"explanation": "human-readable one-line summary of what was interpreted"}. '
                "Use empty string for unused string fields, null for unused numeric fields. "
                "Never include extra keys or text outside the JSON."
            )
            msg = client.messages.create(
                model=model, max_tokens=300,
                system=system_prompt,
                messages=[{"role": "user", "content": q}]
            )
            raw = msg.content[0].text.strip()
            # Strip markdown code fences if model wraps the JSON
            if raw.startswith("```"):
                raw = re.sub(r"^```[a-z]*\n?", "", raw)
                raw = re.sub(r"\n?```$", "", raw).strip()
            parsed = json.loads(raw)
            filters = parsed.get("filters", {})
            explanation = parsed.get("explanation", "")
        except Exception as _ai_err:
            print(f"[platform_server] AI NL search failed: {_ai_err}", flush=True)
            results = _search_issues(root, q, limit=min(limit, 500))
            return {"results": results, "explanation": None, "ai_active": False}

        # Build date condition from updated_days (outside AI try block so DB errors are separate)
        updated_days = filters.get("updated_days")
        date_condition = ""
        if updated_days and isinstance(updated_days, (int, float)) and updated_days > 0:
            from datetime import timedelta
            cutoff = (datetime.now(timezone.utc) - timedelta(days=int(updated_days))).strftime("%Y-%m-%d")
            date_condition = cutoff

        results = _search_issues(
            root,
            q=filters.get("contains", ""),
            issue_type=filters.get("issue_type", ""),
            status=filters.get("status", ""),
            fix_version=filters.get("fix_version", ""),
            priority=filters.get("priority", ""),
            route_bucket=filters.get("route_bucket", ""),
            limit=min(limit, 5000),
        )
        # Apply updated_days filter client-side if parsed
        if date_condition:
            results = [r for r in results if r.get("updated_at", "") >= date_condition]
        return {"results": results, "explanation": explanation, "ai_active": True}

    # ── /api/data/issues/{issue_key}/detail ───────────────────────────────────

    @app.get("/api/data/issues/{issue_key}/detail")
    async def api_issue_detail(issue_key: str):
        conn = _db_conn(root)
        if not conn:
            return {}
        try:
            row = conn.execute("""
                SELECT ic.issue_key, ic.issue_type, ic.status, ic.priority,
                       ic.summary, ic.assignee, ic.reporter, ic.updated_at,
                       ic.due_date, ic.resolved_at, ic.route_bucket
                FROM issue_current ic
                WHERE ic.client='SW' AND ic.account='BIOS' AND ic.issue_key = ?
            """, [issue_key]).fetchone()
            if not row:
                return {}
            detail = dict(row)
            fv_rows = conn.execute("""
                SELECT DISTINCT fix_version_name
                FROM issue_fix_version
                WHERE client='SW' AND account='BIOS' AND issue_key = ?
                ORDER BY fix_version_name
            """, [issue_key]).fetchall()
            detail["fix_versions"] = [r[0] for r in fv_rows]
            return detail
        except Exception as exc:
            return {"error": str(exc)}
        finally:
            conn.close()

    # ── /api/data/issues/{issue_key}/context ──────────────────────────────────

    @app.post("/api/data/issues/{issue_key}/context")
    async def api_issue_context(issue_key: str):
        api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not api_key:
            return {"blurb": None, "available": False}
        conn = _db_conn(root)
        if not conn:
            return {"blurb": None, "available": False}
        try:
            row = conn.execute("""
                SELECT ic.issue_key, ic.issue_type, ic.status, ic.priority,
                       ic.summary, ic.assignee, ic.route_bucket
                FROM issue_current ic
                WHERE ic.client='SW' AND ic.account='BIOS' AND ic.issue_key = ?
            """, [issue_key]).fetchone()
            if not row:
                return {"blurb": None, "available": False}
            issue = dict(row)
            fv_rows = conn.execute("""
                SELECT DISTINCT fix_version_name FROM issue_fix_version
                WHERE client='SW' AND account='BIOS' AND issue_key = ?
            """, [issue_key]).fetchall()
            fix_versions = ", ".join(r[0] for r in fv_rows) or "none"
        except Exception:
            return {"blurb": None, "available": False}
        finally:
            conn.close()
        try:
            import anthropic
            model = os.environ.get("AI_MODEL", "claude-haiku-4-5").strip() or "claude-haiku-4-5"
            client = anthropic.Anthropic(api_key=api_key)
            prompt = (
                f"You are a PI program analyst. Write a concise 2-3 sentence context summary "
                f"explaining this JIRA issue's significance in a large-scale SAP ERP program. "
                f"Focus on impact, urgency, and program relevance — not just restating the fields. "
                f"Issue Key: {issue['issue_key']} | "
                f"Type: {issue['issue_type']} | "
                f"Status: {issue['status']} | "
                f"Priority: {issue['priority']} | "
                f"Route: {issue['route_bucket']} | "
                f"Fix Versions: {fix_versions} | "
                f"Summary: {issue['summary']}"
            )
            msg = client.messages.create(
                model=model, max_tokens=200,
                messages=[{"role": "user", "content": prompt}]
            )
            blurb = msg.content[0].text.strip()
            return {"blurb": blurb, "available": True}
        except Exception:
            return {"blurb": None, "available": False}

    # ── /api/data/issue-meta ──────────────────────────────────────────────────

    @app.get("/api/data/issue-meta")
    async def api_issue_meta():
        return _load_issue_types_statuses(root)

    # ── /api/data/owners ──────────────────────────────────────────────────────

    @app.get("/api/data/owners")
    async def api_data_owners():
        return _load_owners(root)

    # ── /api/ccb/candidates ───────────────────────────────────────────────────

    @app.get("/api/ccb/candidates")
    async def api_ccb_candidates(run: str):
        return _load_ccb_candidates(root, run)

    # ── /api/ccb/responses ────────────────────────────────────────────────────

    @app.get("/api/ccb/responses")
    async def api_ccb_responses(run: str):
        return _load_ccb_responses(root, run)

    # ── /api/ccb/brief-md ─────────────────────────────────────────────────────

    @app.get("/api/ccb/brief-md")
    async def api_ccb_brief_md(run: str):
        md = _load_brief_md(root, run)
        if md is None:
            return JSONResponse({"error": "No assembled brief found"}, status_code=404)
        return JSONResponse({"markdown": md, "run": run})

    # ── /api/ccb/save-brief ───────────────────────────────────────────────────

    @app.post("/api/ccb/save-brief")
    async def api_ccb_save_brief(payload: dict):
        run  = payload.get("run", "")
        text = payload.get("markdown", "")
        if not run or not text:
            return JSONResponse({"ok": False, "error": "Missing run or markdown"}, 400)
        return _save_brief_and_render(root, run, text)

    # ── /api/ccb/candidates-rich ─────────────────────────────────────────────

    @app.get("/api/ccb/candidates-rich")
    async def api_ccb_candidates_rich(run: str):
        import csv as _csv
        run_dir = root / _CCB_RUNS_DIR / run
        exception_map = _load_ccb_exception_items(run_dir)
        excluded_map = _load_ccb_excluded_items(run_dir)
        raw: list = []
        for csv_name in ("ccb_readiness_report.csv", "cr_review_candidates.csv"):
            csv_path = run_dir / csv_name
            if csv_path.exists():
                try:
                    with open(csv_path, encoding="utf-8") as f:
                        for row in _csv.DictReader(f):
                            k = (row.get("issue_key") or row.get("key") or "").strip()
                            if k:
                                raw.append(dict(row))
                except Exception:
                    pass
                break

        raw_keys = {
            _normalize_ccb_issue_key(r.get("issue_key") or r.get("key") or "")
            for r in raw
        }
        for key, meta in exception_map.items():
            if key in raw_keys:
                continue
            snapshot = _lookup_ccb_issue(root, key)
            raw.append({
                "issue_key": key,
                "summary": snapshot.get("summary", "") if snapshot else "",
                "priority": snapshot.get("priority", "") if snapshot else "",
                "status": snapshot.get("status", "") if snapshot else "",
                "assignee": snapshot.get("assignee", "") if snapshot else "",
                "due_date": snapshot.get("due_date", "") if snapshot else "",
                "fix_versions": snapshot.get("fix_versions", "") if snapshot else "",
                "verdict": "EXCEPTION_INCLUDED",
                "warn_count": 0,
                "fail_count": 0,
                "ai_eligible": "false",
                "inclusion_label": meta.get("label") or _CCB_EXCEPTION_LABEL,
                "inclusion_note": meta.get("note") or _CCB_EXCEPTION_NOTE,
            })
            raw_keys.add(key)
        response_map = {item["key"]: item for item in _load_ccb_responses(root, run)}
        agenda = _load_agenda(root, run)
        scope_map = {item["key"]: item for item in (agenda.get("in_scope", []) + agenda.get("out_of_scope", []))}
        for key, resp in response_map.items():
            if key in raw_keys:
                continue
            snapshot = _lookup_ccb_issue(root, key)
            raw.append({
                "issue_key": key,
                "summary": snapshot.get("summary", "") if snapshot else resp.get("intent", ""),
                "priority": snapshot.get("priority", "") if snapshot else "",
                "status": snapshot.get("status", "") if snapshot else "",
                "assignee": snapshot.get("assignee", "") if snapshot else "",
                "due_date": snapshot.get("due_date", "") if snapshot else "",
                "fix_versions": snapshot.get("fix_versions", "") if snapshot else "",
                "verdict": "GENERATED_RESPONSE",
                "warn_count": 0,
                "fail_count": 0,
                "ai_eligible": "true",
            })
            raw_keys.add(key)
        for key, meta in excluded_map.items():
            if key in raw_keys or key in response_map:
                continue
            snapshot = _lookup_ccb_issue(root, key)
            raw.append({
                "issue_key": key,
                "summary": snapshot.get("summary", "") if snapshot else "",
                "priority": snapshot.get("priority", "") if snapshot else "",
                "status": snapshot.get("status", "") if snapshot else "",
                "assignee": snapshot.get("assignee", "") if snapshot else "",
                "due_date": snapshot.get("due_date", "") if snapshot else "",
                "fix_versions": snapshot.get("fix_versions", "") if snapshot else "",
                "verdict": "SESSION_EXCLUDED",
                "warn_count": 0,
                "fail_count": 0,
                "ai_eligible": "false",
                "hold_reason": meta.get("reason", "Removed from this session"),
            })
            raw_keys.add(key)
        if not raw:
            return []

        keys = [(r.get("issue_key") or r.get("key") or "") for r in raw]
        db_map: dict = {}
        conn = _db_conn(root)
        if conn:
            try:
                ph = ",".join("?" * len(keys))
                rows = conn.execute(
                    f"""SELECT ic.issue_key, ic.summary, ic.priority, ic.status,
                               ic.assignee, ic.due_date,
                               GROUP_CONCAT(DISTINCT ifv.fix_version_name) as fix_versions
                        FROM issue_current ic
                        LEFT JOIN issue_fix_version ifv
                               ON ifv.issue_key = ic.issue_key
                              AND ifv.client = ic.client AND ifv.account = ic.account
                        WHERE ic.client='SW' AND ic.account='BIOS'
                          AND ic.issue_key IN ({ph})
                        GROUP BY ic.issue_key""",
                    keys,
                ).fetchall()
                for (ik, summ, prio, stat, asgn, due, fv) in rows:
                    db_map[ik] = {
                        "db_summary":      summ or "",
                        "db_priority":     prio or "",
                        "db_status":       stat or "",
                        "db_assignee":     asgn or "",
                        "db_due_date":     due  or "",
                        "db_fix_versions": fv   or "",
                    }
            except Exception:
                pass
            finally:
                conn.close()

        _hold_reasons: dict = {
            "HOLD_NOT_READY_FOR_CCB": "Not yet at Ready for CCB status",
            "HOLD_APPROVED":          "Previously approved by the board",
            "HOLD_STALE":             "No recent activity — update required",
            "HOLD":                   "Did not meet data quality threshold",
        }
        result = []
        for cand in raw:
            key     = (cand.get("issue_key") or cand.get("key") or "").strip()
            db      = db_map.get(key, {})
            verdict = cand.get("verdict", "")
            ai_elig = (cand.get("ai_eligible") or "").strip().lower() in ("true","1","yes")
            exception_meta = exception_map.get(_normalize_ccb_issue_key(key), {})
            excluded_meta = excluded_map.get(_normalize_ccb_issue_key(key), {})
            response_meta = response_map.get(key, {})
            scope_meta = scope_map.get(key, {})
            result.append({
                "key":          key,
                "summary":      db.get("db_summary")      or cand.get("summary",""),
                "priority":     db.get("db_priority")     or cand.get("priority",""),
                "status":       db.get("db_status")       or cand.get("status",""),
                "assignee":     db.get("db_assignee")     or cand.get("assignee",""),
                "due_date":     db.get("db_due_date")     or cand.get("due_date",""),
                "fix_versions": db.get("db_fix_versions",""),
                "verdict":      verdict,
                "warn_count":   int(cand.get("warn_count",0) or 0),
                "fail_count":   int(cand.get("fail_count",0) or 0),
                "ai_eligible":  ai_elig,
                "raid":         bool(response_meta.get("raid") or scope_meta.get("raid")),
                "has_brief":    bool(response_meta),
                "excluded":     bool(excluded_meta),
                "exception_item": bool(exception_meta) or verdict == "EXCEPTION_INCLUDED",
                "inclusion_label": cand.get("inclusion_label") or exception_meta.get("label", ""),
                "inclusion_note": cand.get("inclusion_note") or exception_meta.get("note", ""),
                "hold_reason":  excluded_meta.get("reason") or cand.get("hold_reason") or _hold_reasons.get(verdict,""),
            })
        return result

    # ── /api/ccb/agenda ───────────────────────────────────────────────────────

    @app.get("/api/ccb/agenda")
    async def api_ccb_agenda(run: str):
        return _load_agenda(root, run)

    @app.get("/api/ccb/issue-lookup")
    async def api_ccb_issue_lookup(run: str, key: str):
        issue = _lookup_ccb_issue(root, key)
        if issue is None:
            return JSONResponse({"error": f"{key} was not found in the JIRA dataset"}, status_code=404)
        return {
            **issue,
            "verdict": "EXCEPTION_INCLUDED",
            "warn_count": 0,
            "fail_count": 0,
            "ai_eligible": False,
            "exception_item": True,
            "inclusion_label": _CCB_EXCEPTION_LABEL,
            "inclusion_note": _CCB_EXCEPTION_NOTE,
        }

    # ── /api/ccb/cr-detail ────────────────────────────────────────────────────

    @app.get("/api/ccb/cr-detail")
    async def api_ccb_cr_detail(run: str, key: str):
        detail = _load_cr_detail(root, run, key)
        if detail is None:
            return JSONResponse({"error": f"No record.json found for {key} in {run}"}, status_code=404)
        return detail

    # ── /api/ccb/precedent — keyword+type match, not semantic search ─────────

    @app.get("/api/ccb/precedent")
    async def api_ccb_precedent(run: str, key: str):
        detail = _load_cr_detail(root, run, key)
        if detail is None:
            return JSONResponse({"error": f"No record.json found for {key} in {run}"}, status_code=404)
        return _find_precedents(root, key, detail)

    # ── /api/ccb/decisions ────────────────────────────────────────────────────

    @app.get("/api/ccb/decisions")
    async def api_ccb_decisions(run: str):
        return _load_human_decisions(root, run)

    @app.post("/api/ccb/decision")
    async def api_ccb_save_decision(payload: dict):
        run = payload.get("run", "")
        key = payload.get("issue_key", "")
        if not run or not key:
            return JSONResponse({"ok": False, "error": "run and issue_key are required"}, status_code=400)
        result = _save_human_decision(
            root, run, key,
            decision=payload.get("decision", ""),
            rationale=payload.get("rationale", ""),
            action_items=payload.get("action_items", []),
            decided_by=payload.get("decided_by", ""),
        )
        if not result.get("ok"):
            return JSONResponse(result, status_code=500)
        return result

    # ── /api/provenance — Data Provenance Panel ────────────────────────────────

    @app.get("/api/provenance/events")
    async def api_provenance_events():
        return _load_provenance_events(root)

    @app.post("/api/provenance/acknowledge")
    async def api_provenance_acknowledge(payload: dict):
        ledger_id = payload.get("ledger_id")
        action    = payload.get("action", "acknowledge")
        by        = payload.get("acknowledged_by", "")
        notes     = payload.get("notes", "")
        if not ledger_id:
            return JSONResponse({"error": "ledger_id required"}, status_code=400)
        result = _acknowledge_provenance_event(root, int(ledger_id), action, by, notes)
        if "error" in result:
            return JSONResponse(result, status_code=500)
        return result

    @app.get("/api/provenance/pending")
    async def api_provenance_pending():
        data = _load_provenance_events(root)
        return {"pending_ack": data.get("pending_ack", False)}

    # ── /api/hygiene — OPS-1 IPP Hygiene Console ──────────────────────────────

    @app.get("/api/hygiene/summary")
    async def api_hygiene_summary():
        return _load_hygiene_summary(root)

    @app.get("/api/hygiene/findings")
    async def api_hygiene_findings(theme: str = "", owner: str = "", status: str = ""):
        return _load_hygiene_findings(root, theme=theme, owner=owner, status=status)

    @app.post("/api/hygiene/decision")
    async def api_hygiene_decision(payload: dict):
        row_id = payload.get("row_id", "")
        check_type = payload.get("check_type", "")
        status = payload.get("status", "")
        if not row_id or not check_type or not status:
            return JSONResponse(
                {"ok": False, "error": "row_id, check_type, and status are required"}, status_code=400
            )
        result = _save_hygiene_decision(
            root, row_id, check_type, status,
            reviewed_by=payload.get("reviewed_by", ""),
            notes=payload.get("notes", ""),
        )
        if not result.get("ok"):
            return JSONResponse(result, status_code=400 if "Invalid status" in result.get("error", "") else 500)
        return result

    @app.get("/api/hygiene/package")
    async def api_hygiene_package(owner: str):
        return _build_hygiene_package(root, owner)

    # ── /api/raid-hygiene — RAID Hygiene Console ──────────────────────────────

    @app.get("/api/raid-hygiene/summary")
    async def api_raid_hygiene_summary():
        return _load_raid_hygiene_summary(root)

    @app.get("/api/raid-hygiene/findings")
    async def api_raid_hygiene_findings(queue: str = "", assignee: str = "", cohort: str = "",
                                         action_priority: str = "", status: str = "", theme: str = ""):
        return _load_raid_hygiene_findings(
            root, queue=queue, assignee=assignee, cohort=cohort,
            action_priority=action_priority, status=status, theme=theme,
        )

    @app.get("/api/raid-hygiene/trends")
    async def api_raid_hygiene_trends(days: int = 30):
        return _load_raid_hygiene_trends(root, days=days)

    @app.get("/api/raid-hygiene/package")
    async def api_raid_hygiene_package(queue: str = ""):
        return _build_raid_hygiene_package(root, queue=queue)

    @app.post("/api/raid-hygiene/decision")
    async def api_raid_hygiene_decision(payload: dict):
        issue_key = payload.get("issue_key", "")
        check_type = payload.get("check_type", "")
        status = payload.get("status", "")
        if not issue_key or not check_type or not status:
            return JSONResponse(
                {"ok": False, "error": "issue_key, check_type, and status are required"}, status_code=400
            )
        result = _save_raid_hygiene_decision(
            root, issue_key, check_type, status,
            reviewed_by=payload.get("reviewed_by", ""),
            notes=payload.get("notes", ""),
            exception_reason=payload.get("exception_reason", ""),
            exception_reserved_by=payload.get("exception_reserved_by", ""),
            exception_expires_date=payload.get("exception_expires_date", ""),
        )
        if not result.get("ok"):
            return JSONResponse(result, status_code=400 if "Invalid status" in result.get("error", "") else 500)
        return result

    # ── /api/minutes — Meeting Minutes Intelligence ────────────────────────────

    @app.get("/api/minutes/summary")
    async def api_minutes_summary():
        return _load_minutes_summary(root)

    @app.get("/api/minutes/sessions")
    async def api_minutes_sessions(type: str = ""):
        return _load_minutes_sessions(root, meeting_type=type)

    @app.get("/api/minutes/session/{session_id}")
    async def api_minutes_session(session_id: str):
        result = _load_minutes_session(root, session_id)
        if not result:
            return JSONResponse({"error": "Session not found"}, status_code=404)
        return result

    @app.get("/api/minutes/actions")
    async def api_minutes_actions(owner: str = "", status: str = ""):
        return _load_minutes_actions(root, owner=owner, status=status)

    @app.get("/api/minutes/patterns")
    async def api_minutes_patterns():
        return _load_minutes_patterns(root)

    @app.get("/api/minutes/recap")
    async def api_minutes_recap(range: str = "this_week"):
        try:
            result = _generate_minutes_recap(root, range)
            if result.get("error"):
                return JSONResponse(result, status_code=500)
            return result
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except AIUnavailableError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    # ── /api/minutes/actions/{item_id}/status ────────────────────────────────

    @app.patch("/api/meeting-minutes/action-items/{item_id}/status")
    async def api_mm_action_item_status(request: Request):
        """Mark a meeting action item closed (manual) or re-open it.
        Sets manual_override=1 so the pipeline never touches this item again.
        """
        try:
            item_id = int(request.path_params["item_id"])
        except (KeyError, ValueError):
            return JSONResponse({"ok": False, "error": "invalid item_id"}, status_code=400)

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)
        new_status = body.get("status")
        if new_status not in ("open", "closed"):
            return JSONResponse(
                {"ok": False, "error": "status must be 'open' or 'closed'"},
                status_code=400,
            )

        db_path = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row

        row = conn.execute(
            "SELECT id FROM meeting_action_item WHERE id=?", (item_id,)
        ).fetchone()
        if not row:
            conn.close()
            return JSONResponse({"ok": False, "error": "action item not found"}, status_code=404)

        today = date.today().isoformat()
        if new_status == "closed":
            conn.execute(
                """
                UPDATE meeting_action_item
                   SET status='closed', closed_by='manual',
                       closed_signal='manual', closed_date=?,
                       manual_override=1
                 WHERE id=?
                """,
                (today, item_id),
            )
        else:  # re-open
            conn.execute(
                """
                UPDATE meeting_action_item
                   SET status='open', closed_by=NULL,
                       closed_signal=NULL, closed_date=NULL,
                       manual_override=1
                 WHERE id=?
                """,
                (item_id,),
            )

        conn.commit()
        conn.close()
        return JSONResponse({"ok": True, "id": item_id, "status": new_status})

    @app.patch("/api/meeting-minutes/action-items/{item_id}/validity")
    async def api_mm_action_item_validity(request: Request):
        """Accept, reject, or restore a meeting action item's validity classification.

        accept  (validity='yes')       — moves item to main tracker; sets manual_override=1
        reject  (validity='no')        — hides item everywhere; sets manual_override=1
        restore (validity='uncertain') — returns item to Review queue; clears manual_override
        """
        try:
            item_id = request.path_params["item_id"]
            if not item_id:
                raise ValueError("empty")
        except (KeyError, ValueError):
            return JSONResponse({"ok": False, "error": "invalid item_id"}, status_code=400)

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)

        new_validity = body.get("validity")
        if new_validity not in ("yes", "uncertain", "no"):
            return JSONResponse(
                {"ok": False, "error": "validity must be 'yes', 'uncertain', or 'no'"},
                status_code=400,
            )

        db_path = root / "shared" / "db" / "reporting.db"
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id FROM meeting_action_item WHERE id = ?", (item_id,)
            ).fetchone()
            if not row:
                return JSONResponse({"ok": False, "error": "action item not found"}, status_code=404)

            # Accept/reject sets manual_override=1 (human decision, pipeline skips permanently)
            # Restore sets manual_override=0 (returns control to pipeline)
            new_override = 0 if new_validity == "uncertain" else 1

            conn.execute(
                "UPDATE meeting_action_item SET validity = ?, manual_override = ? WHERE id = ?",
                (new_validity, new_override, item_id),
            )
            conn.commit()
            return JSONResponse({"ok": True, "id": item_id, "validity": new_validity})
        finally:
            conn.close()

    # ── /api/ccb/brief-item ───────────────────────────────────────────────────

    @app.get("/api/ccb/brief-item")
    async def api_ccb_brief_item(run: str, key: str):
        run_dir  = root / _CCB_RUNS_DIR / run
        resp_dir = run_dir / "responses"
        md_file  = resp_dir / f"{key}_brief.md"
        if not md_file.exists():
            return JSONResponse({"error": f"No brief found for {key}"}, status_code=404)
        try:
            return JSONResponse({"markdown": md_file.read_text(encoding="utf-8"), "key": key})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    # ── /api/ccb/run-session — SSE-streamed in-place generation ──────────────

    @app.post("/api/ccb/run-session")
    async def api_ccb_run_session(payload: dict):
        run   = payload.get("run", "")
        mode  = payload.get("mode", "cr")
        keys  = payload.get("keys", [])   # optional list of issue keys to pass to --issues
        cr_keys = payload.get("cr_keys", [])
        raid_keys = payload.get("raid_keys", [])
        exception_keys = payload.get("exception_keys", [])
        excluded_keys = payload.get("excluded_keys", [])

        run_dir   = root / _CCB_RUNS_DIR / run
        jira_root = root / "JIRA"
        runner    = jira_root / "scripts" / "ccb_api_runner.py"
        assembler = jira_root / "scripts" / "assemble_ccb_brief.py"
        pdf_build = jira_root / "scripts" / "build_ccb_pdf.py"

        if not run or not run_dir.exists():
            return JSONResponse({"error": "Run directory not found"}, status_code=404)

        safe_keys = []
        if keys and isinstance(keys, list):
            safe_keys = [k for k in keys if k and isinstance(k, str)]
        safe_cr_keys = []
        if cr_keys and isinstance(cr_keys, list):
            safe_cr_keys = [_normalize_ccb_issue_key(k) for k in cr_keys if k and isinstance(k, str)]
            safe_cr_keys = [k for k in safe_cr_keys if k]
        safe_raid_keys = []
        if raid_keys and isinstance(raid_keys, list):
            safe_raid_keys = [_normalize_ccb_issue_key(k) for k in raid_keys if k and isinstance(k, str)]
            safe_raid_keys = [k for k in safe_raid_keys if k]
        safe_exception_keys = []
        if exception_keys and isinstance(exception_keys, list):
            safe_exception_keys = [
                _normalize_ccb_issue_key(k) for k in exception_keys if k and isinstance(k, str)
            ]
            safe_exception_keys = [k for k in safe_exception_keys if k]
        safe_excluded_keys = []
        if excluded_keys and isinstance(excluded_keys, list):
            safe_excluded_keys = [
                _normalize_ccb_issue_key(k) for k in excluded_keys if k and isinstance(k, str)
            ]
            safe_excluded_keys = [k for k in safe_excluded_keys if k]
        if not safe_cr_keys and safe_keys:
            safe_cr_keys = [_normalize_ccb_issue_key(k) for k in safe_keys if k and isinstance(k, str)]
            safe_cr_keys = [k for k in safe_cr_keys if k]
        if safe_exception_keys:
            missing = [k for k in safe_exception_keys if _lookup_ccb_issue(root, k) is None]
            if missing:
                return JSONResponse(
                    {"error": f"Exception issue(s) not found in JIRA dataset: {', '.join(missing)}"},
                    status_code=400,
                )
        _set_ccb_exception_items(run_dir, safe_exception_keys)
        selected_keys = set(safe_cr_keys) | set(safe_raid_keys) | set(safe_exception_keys)
        safe_excluded_keys = [k for k in safe_excluded_keys if k not in selected_keys]
        _save_ccb_excluded_items(run_dir, safe_excluded_keys)

        async def event_stream():
            label_modes = []
            if safe_cr_keys or safe_exception_keys:
                label_modes.append("CR")
            if safe_raid_keys:
                label_modes.append("RAID")
            if not label_modes:
                label_modes.append(mode.upper())
            yield f'data: {{"type":"start","label":"Generating CCB briefs ({"/".join(label_modes)})"}}\n\n'
            try:
                code = 0
                run_specs = []
                if safe_cr_keys or safe_exception_keys:
                    run_specs.append({
                        "mode": "cr",
                        "keys": list(dict.fromkeys(safe_cr_keys + safe_exception_keys)),
                        "exception_keys": safe_exception_keys,
                    })
                if safe_raid_keys:
                    run_specs.append({
                        "mode": "raid",
                        "keys": list(dict.fromkeys(safe_raid_keys)),
                        "exception_keys": [],
                    })
                if not run_specs:
                    yield 'data: {"type":"line","text":"[ccb] No items selected for regeneration; rebuilding assembled brief only."}\n\n'
                for spec in run_specs:
                    argv = [
                        "python", str(runner),
                        "--root", str(jira_root),
                        "--run-dir", str(run_dir),
                        "--mode", spec["mode"],
                        "--use-claude-cli",
                    ]
                    if spec["keys"]:
                        argv += ["--issues", ",".join(spec["keys"])]
                    if spec["exception_keys"]:
                        argv += ["--exception-issues", ",".join(spec["exception_keys"])]
                    proc = await asyncio.create_subprocess_exec(
                        *argv,
                        cwd=str(root),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                    )
                    async for raw in proc.stdout:
                        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                        safe = line.replace("\\", "\\\\").replace('"', '\\"')
                        yield f'data: {{"type":"line","text":"{safe}"}}\n\n'
                    code = await proc.wait()
                    if code != 0:
                        break

                if code == 0 and assembler.exists():
                    yield 'data: {"type":"line","text":"[ccb] Assembling final brief..."}\n\n'
                    asm = await asyncio.create_subprocess_exec(
                        "python", str(assembler),
                        "--root",    str(jira_root),
                        "--run-dir", str(run_dir),
                        "--use-claude-cli",
                        cwd=str(root),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                    )
                    async for raw in asm.stdout:
                        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                        safe = line.replace("\\", "\\\\").replace('"', '\\"')
                        yield f'data: {{"type":"line","text":"{safe}"}}\n\n'
                    code = await asm.wait()

                    if code == 0 and pdf_build.exists():
                        mds = sorted(run_dir.glob("CCB_Readiness_Briefing_*.md"), reverse=True)
                        if mds:
                            yield 'data: {"type":"line","text":"[ccb] Building HTML output..."}\n\n'
                            pdf = await asyncio.create_subprocess_exec(
                                "python", str(pdf_build),
                                "--input", str(mds[0]),
                                "--html-only",
                                cwd=str(root),
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.STDOUT,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                            )
                            await pdf.communicate()

                yield f'data: {{"type":"done","exit":{code}}}\n\n'
            except Exception as exc:
                msg = str(exc).replace('"', '\\"').replace("\\", "\\\\")
                yield f'data: {{"type":"error","text":"{msg}"}}\n\n'

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── /api/run/{cmd} — SSE-streamed pipeline execution ─────────────────────

    @app.post("/api/run/{cmd}")
    async def api_run(cmd: str):
        argv = _make_pipeline_cmd(root, cmd)
        if argv is None:
            return JSONResponse(
                {"error": f"Unknown command '{cmd}'. Valid: {list(_CMD_LABELS)}"}, 400
            )

        async def event_stream():
            label = _CMD_LABELS.get(cmd, cmd).replace('"', '\\"')
            yield f'data: {{"type":"start","cmd":"{cmd}","label":"{label}"}}\n\n'
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=str(root),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
                async for raw_line in proc.stdout:
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    safe = line.replace("\\", "\\\\").replace('"', '\\"')
                    yield f'data: {{"type":"line","text":"{safe}"}}\n\n'
                code = await proc.wait()
                yield f'data: {{"type":"done","exit":{code}}}\n\n'
            except Exception as exc:
                msg = str(exc).replace('"', '\\"').replace("\\", "\\\\")
                yield f'data: {{"type":"error","text":"{msg}"}}\n\n'

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── /api/program-ops ────────────────────────────────────────────────────────

    @app.get("/api/program-ops/config")
    async def api_po_config():
        return _po_get_config(root)

    @app.put("/api/program-ops/config")
    async def api_po_update_config(payload: dict):
        return _po_update_config(root, payload)

    @app.get("/api/program-ops/summary")
    async def api_po_summary():
        return _po_summary(root)

    @app.get("/api/program-ops/releases")
    async def api_po_releases():
        return _po_releases(root)

    @app.get("/api/program-ops/hot-topics")
    async def api_po_hot_topics():
        return _po_hot_topics(root)

    @app.post("/api/program-ops/hot-topics/pin")
    async def api_po_pin(payload: dict):
        return _po_pin_topic(root, payload)

    @app.delete("/api/program-ops/hot-topics/pin/{pin_id}")
    async def api_po_delete_pin(pin_id: int):
        return _po_delete_pin(root, pin_id)

    @app.get("/api/program-ops/actions")
    async def api_po_actions(owner: str = "", status: str = "", overdue: bool = False):
        return _po_actions(root, owner, status, overdue)

    @app.post("/api/program-ops/refresh")
    async def api_po_refresh():
        script = root / "program_ops" / "scripts" / "program_ops_brief.py"
        if not script.exists():
            return {"status": "error", "message": "program_ops_brief.py not found"}
        import subprocess
        result = subprocess.run(
            [sys.executable, str(script), "--root", str(root)],
            capture_output=True, text=True, timeout=120
        )
        return {
            "status": "ok" if result.returncode == 0 else
                      "degraded" if result.returncode == 2 else "error",
            "returncode": result.returncode,
            "stdout": result.stdout[-2000:],
        }

    @app.get("/program-ops/present")
    async def po_present():
        content = _PO_PRESENT_HTML.read_text(encoding="utf-8") if _PO_PRESENT_HTML.exists() else "<h1>Presenter page not found — create program_ops_present.html first.</h1>"
        return HTMLResponse(content=content)

    # ── /api/hot-topics ────────────────────────────────────────────────────────

    _HT_SCRIPTS = root / "hot_topics" / "scripts"
    _HT_OUTPUTS = root / "hot_topics" / "outputs"

    @app.post("/api/hot-topics/generate")
    async def api_ht_generate():
        assemble = _HT_SCRIPTS / "hot_topics_assemble.py"
        synthesize = _HT_SCRIPTS / "hot_topics_synthesize.py"
        for script in (assemble, synthesize):
            if not script.exists():
                return {"status": "error", "message": f"{script.name} not found"}
        import subprocess
        r1 = subprocess.run(
            [sys.executable, str(assemble), "--root", str(root)],
            capture_output=True, text=True, timeout=60,
        )
        if r1.returncode != 0:
            return {"status": "error", "stage": "assemble",
                    "message": r1.stdout[-2000:] + r1.stderr[-500:]}
        r2 = subprocess.run(
            [sys.executable, str(synthesize), "--root", str(root)],
            capture_output=True, text=True, timeout=300,
        )
        qc, excluded = {}, []
        qc_path = _HT_OUTPUTS / "hot_topics_qc.json"
        exc_path = _HT_OUTPUTS / "hot_topics_excluded.json"
        if qc_path.exists():
            qc = json.loads(qc_path.read_text())
        if exc_path.exists():
            excluded = json.loads(exc_path.read_text())
        return {"status": "ok" if r2.returncode == 0 else "error",
                "returncode": r2.returncode,
                "stdout": r2.stdout[-2000:],
                "qc": qc, "excluded": excluded}

    @app.post("/api/hot-topics/refine")
    async def api_ht_refine(request: Request):
        body = await request.json()
        feedback = body.get("feedback", "").strip()
        if not feedback:
            return {"status": "error", "message": "feedback is required"}
        synthesize = _HT_SCRIPTS / "hot_topics_synthesize.py"
        if not synthesize.exists():
            return {"status": "error", "message": "hot_topics_synthesize.py not found"}
        ctx_path = _HT_OUTPUTS / "hot_topics_context.json"
        if not ctx_path.exists():
            return {"status": "error", "message": "No context found - run generate first"}
        import subprocess
        r = subprocess.run(
            [sys.executable, str(synthesize), "--root", str(root), "--feedback", feedback],
            capture_output=True, text=True, timeout=300,
        )
        qc, excluded = {}, []
        qc_path = _HT_OUTPUTS / "hot_topics_qc.json"
        exc_path = _HT_OUTPUTS / "hot_topics_excluded.json"
        if qc_path.exists():
            qc = json.loads(qc_path.read_text())
        if exc_path.exists():
            excluded = json.loads(exc_path.read_text())
        return {"status": "ok" if r.returncode == 0 else "error",
                "returncode": r.returncode, "stdout": r.stdout[-2000:],
                "qc": qc, "excluded": excluded}

    @app.post("/api/hot-topics/issue")
    async def api_ht_issue(request: Request):
        body = await request.json()
        issue_date = body.get("issue_date", "").strip()
        if not issue_date:
            from datetime import date as _date
            issue_date = _date.today().isoformat()
        qc_path = _HT_OUTPUTS / "hot_topics_qc.json"
        if qc_path.exists():
            qc = json.loads(qc_path.read_text())
            hard_fail_ids = {
                "item_count", "section_order", "august_conditional", "feb27_in_pulse",
                "no_relative_time", "amber_symbol_only", "footer_verbatim",
                "inline_styles_only", "no_div_in_td", "no_border_radius",
            }
            failed = [c["id"] for c in qc.get("checks", [])
                      if c["result"] == "fail" and c["id"] in hard_fail_ids]
            if failed:
                return JSONResponse(
                    status_code=409,
                    content={"status": "qc_blocked", "failed_checks": failed}
                )
        latest = _HT_OUTPUTS / "hot_topics_latest.html"
        if not latest.exists():
            return {"status": "error", "message": "No draft to issue - run generate first"}
        archive = _HT_OUTPUTS / f"hot_topics_{issue_date}.html"
        archive.write_bytes(latest.read_bytes())
        return {"status": "ok", "archived_as": archive.name, "issue_date": issue_date}

    @app.get("/api/hot-topics/latest")
    async def api_ht_latest():
        latest = _HT_OUTPUTS / "hot_topics_latest.html"
        qc_path = _HT_OUTPUTS / "hot_topics_qc.json"
        exc_path = _HT_OUTPUTS / "hot_topics_excluded.json"
        import re as _re
        archives = sorted(
            [p.name for p in _HT_OUTPUTS.glob("hot_topics_20*.html")
             if _re.match(r"hot_topics_\d{4}-\d{2}-\d{2}\.html$", p.name)],
            reverse=True
        )
        return {
            "has_draft": latest.exists(),
            "qc": json.loads(qc_path.read_text()) if qc_path.exists() else None,
            "excluded": json.loads(exc_path.read_text()) if exc_path.exists() else [],
            "last_issued": archives[0].replace("hot_topics_", "").replace(".html", "")
                           if archives else None,
            "archives": archives[:10],
        }

    @app.get("/api/hot-topics/preview")
    async def api_ht_preview():
        latest = _HT_OUTPUTS / "hot_topics_latest.html"
        if not latest.exists():
            return HTMLResponse("<p style='font-family:sans-serif;padding:20px'>No draft generated yet. Click Generate to create the first issue.</p>")
        return HTMLResponse(latest.read_text(encoding="utf-8"))

    # ── /api/health-report ─────────────────────────────────────────────────────

    @app.get("/api/health-report/config")
    async def api_hr_config():
        return _hr_get_config(root)

    @app.put("/api/health-report/config")
    async def api_hr_update_config(payload: dict):
        return _hr_update_config(root, payload)

    @app.post("/api/health-report/config/nl-interpret")
    async def api_hr_nl_interpret(payload: dict):
        return _hr_nl_interpret(root, payload)

    @app.get("/api/health-report/cycles")
    async def api_hr_cycles():
        return _hr_list_cycles(root)

    @app.get("/api/health-report/latest")
    async def api_hr_latest():
        return _hr_get_latest(root)

    @app.get("/api/health-report/manifests")
    async def api_hr_manifests():
        return _hr_list_manifests(root)

    @app.get("/api/health-report/manifest/{manifest_id}")
    async def api_hr_manifest(manifest_id: str):
        return _hr_get_manifest(root, manifest_id)

    @app.put("/api/health-report/manifest/{manifest_id}")
    async def api_hr_update_manifest(manifest_id: str, payload: dict):
        return _hr_update_manifest(root, manifest_id, payload)

    @app.get("/api/health-report/cycle/{cycle_id}")
    async def api_hr_cycle(cycle_id: str):
        return _hr_get_cycle_payload(root, cycle_id)

    @app.post("/api/health-report/generate")
    async def api_hr_generate():
        """SSE-streamed health report generation. Mirrors the /api/run/{cmd} pattern."""
        script = root / "health_report" / "scripts" / "health_report.py"
        if not script.exists():
            return JSONResponse({"error": "health_report.py not found"}, 404)

        async def event_stream():
            yield 'data: {"type":"start","cmd":"health_report","label":"Program Health Report"}\n\n'
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, str(script), "--root", str(root), "--generate",
                    cwd=str(root),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
                async for raw_line in proc.stdout:
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    safe = line.replace("\\", "\\\\").replace('"', '\\"')
                    yield f'data: {{"type":"line","text":"{safe}"}}\n\n'
                code = await proc.wait()
                yield f'data: {{"type":"done","exit":{code}}}\n\n'
            except Exception as exc:
                msg = str(exc).replace('"', '\\"').replace("\\", "\\\\")
                yield f'data: {{"type":"error","text":"{msg}"}}\n\n'

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/health-report/cycle/{cycle_id}/section/{section_id}/review")
    async def api_hr_review(cycle_id: str, section_id: str, payload: dict):
        return _hr_save_review(root, cycle_id, section_id, payload)

    # ── /api/chat ────────────────────────────────────────────────────────────────

    @app.get("/api/chat/config")
    async def api_chat_config():
        cfg, ok, err = _chat_read_config(root)
        return {"ok": ok, "config": cfg, "error": err}

    @app.post("/api/chat/query")
    async def api_chat_query(payload: dict):
        return _chat_query(root, payload)

    # ── BIOS Executive Update ─────────────────────────────────────────────────

    @app.get("/api/exec-slides/status")
    async def api_exec_slides_status():
        """Return metadata about the latest generated slide + its content."""
        import json as _json
        prior = root / "exec_slides" / "outputs" / "prior_week_slide.json"
        out_dir = root / "exec_slides" / "outputs"
        # Find latest PPTX
        pptx_files = sorted(out_dir.glob("bios_exec_update_*.pptx"),
                            key=lambda f: f.stat().st_mtime, reverse=True) if out_dir.exists() else []
        has_pptx = bool(pptx_files)
        generated_at = None
        if pptx_files:
            import datetime as _dt
            ts = pptx_files[0].stat().st_mtime
            generated_at = _dt.datetime.fromtimestamp(ts).strftime("%b %d, %Y at %I:%M %p")
        slide = None
        if prior.exists():
            try:
                data = _json.loads(prior.read_text(encoding="utf-8"))
                slides = data.get("slides") or []
                slide = slides[0] if slides else None
            except Exception:
                pass
        return {"slide": slide, "generated_at": generated_at, "has_pptx": has_pptx}

    @app.get("/api/exec-slides/download")
    async def api_exec_slides_download():
        """Serve the latest PPTX for download."""
        from fastapi.responses import FileResponse
        out_dir = root / "exec_slides" / "outputs"
        pptx_files = sorted(out_dir.glob("bios_exec_update_*.pptx"),
                            key=lambda f: f.stat().st_mtime, reverse=True) if out_dir.exists() else []
        if not pptx_files:
            return JSONResponse({"error": "No PPTX generated yet"}, status_code=404)
        return FileResponse(
            str(pptx_files[0]),
            media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
            filename=pptx_files[0].name,
        )

    @app.post("/api/exec-slides/generate")
    async def api_exec_slides_generate(payload: dict = None):
        """Run the exec slides generator with SSE progress streaming.
        Accepts optional { themes: str } in the request body.
        """
        import asyncio, subprocess as _sp, sys as _sys
        from fastapi.responses import StreamingResponse

        themes = ((payload or {}).get("themes") or "").strip()

        async def _stream():
            script = root / "exec_slides" / "scripts" / "generate_exec_slides.py"
            if not script.exists():
                yield 'data: {"line":"[exec_slides] Script not found","done":false}\n\n'
                yield 'data: {"done":true,"error":"script not found"}\n\n'
                return
            # Resolve API key from .env
            env = dict(__import__("os").environ)
            try:
                _sys.path.insert(0, str(root / "shared" / "scripts"))
                from env_loader import find_env_value
                from pathlib import Path as _P
                key = find_env_value("ANTHROPIC_API_KEY", _P(str(root)))
                if key:
                    env["ANTHROPIC_API_KEY"] = key
            except Exception:
                pass
            cmd = [_sys.executable, str(script), "--force"]
            if themes:
                cmd += ["--themes", themes]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=_sp.PIPE, stderr=_sp.STDOUT,
                env=env,
            )
            async for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip()
                yield f'data: {{"line":{__import__("json").dumps(line)},"done":false}}\n\n'
            await proc.wait()
            ok = proc.returncode == 0
            yield f'data: {{"done":true,"ok":{str(ok).lower()}}}\n\n'

        return StreamingResponse(_stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ── /api/ccb/slide-items — checklist of items available for slide gen ─────

    @app.get("/api/ccb/slide-items")
    async def api_ccb_slide_items(run: str = ""):
        if not run:
            return JSONResponse({"error": "run parameter required"}, status_code=400)
        run_dir   = root / _CCB_RUNS_DIR / run
        resp_dir  = run_dir / "responses"
        if not run_dir.exists():
            return JSONResponse({"error": "Run not found"}, status_code=404)
        items = []
        if resp_dir.exists():
            for f in sorted(resp_dir.iterdir()):
                if not f.name.endswith("_record.json"):
                    continue
                key = f.name.replace("_record.json", "")
                title = ""
                mode = "cr"
                suggested_category = "decision_required"
                try:
                    rec = json.loads(f.read_text(encoding="utf-8"))
                    inner = rec.get("record", rec)
                    mode = "raid" if (inner.get("raid_type") or inner.get("recommended_posture")) else "cr"
                    posture = (inner.get("recommended_posture") or "").lower()
                    decision = (inner.get("recommended_decision") or "").lower()
                    if posture in ("information_only", "monitor_only") or decision in ("approve", "information_only"):
                        suggested_category = "for_awareness"
                    title = (inner.get("change_intent") or inner.get("situation_summary") or "")[:60]
                except Exception:
                    pass
                slide_f = resp_dir / f"{key}_slide.json"
                if slide_f.exists():
                    try:
                        sd = json.loads(slide_f.read_text(encoding="utf-8"))
                        slide_inner = sd.get("slide", sd)
                        title = slide_inner.get("title", "") or title
                        suggested_category = slide_inner.get("ccb_category", suggested_category)
                    except Exception:
                        pass
                items.append({
                    "issue_key": key,
                    "title": title,
                    "mode": mode,
                    "suggested_category": suggested_category,
                    "has_slide": slide_f.exists(),
                    "checked": True,
                })
        return items

    # ── /api/ccb/slides/generate — SSE-streamed slide generation ─────────────

    @app.post("/api/ccb/slides/generate")
    async def api_ccb_slides_generate(payload: dict):
        run            = payload.get("run", "")
        included_keys  = [_normalize_ccb_issue_key(k) for k in (payload.get("included_keys") or []) if k]
        exception_keys = [_normalize_ccb_issue_key(k) for k in (payload.get("exception_keys") or []) if k]

        run_dir      = root / _CCB_RUNS_DIR / run
        jira_root    = root / "JIRA"
        slide_runner = jira_root / "scripts" / "ccb_slide_runner.py"
        assembler    = jira_root / "scripts" / "assemble_slide_input.py"

        if not run or not run_dir.exists():
            return JSONResponse({"error": "Run directory not found"}, status_code=404)
        if not slide_runner.exists():
            return JSONResponse({"error": "ccb_slide_runner.py not found"}, status_code=500)

        # Write selection so the runner can filter
        selection_path = run_dir / "slide_selection.json"
        try:
            selection_path.write_text(json.dumps({
                "included_keys": included_keys,
                "exception_keys": exception_keys,
                "generated_utc": __import__("datetime").datetime.utcnow().isoformat(),
            }), encoding="utf-8")
        except Exception:
            pass

        # Delete existing slide JSONs for items being regenerated so runner doesn't skip them
        resp_dir = run_dir / "responses"
        regen_keys = set(included_keys + exception_keys)
        if resp_dir.exists() and regen_keys:
            for key in regen_keys:
                slide_f = resp_dir / f"{key}_slide.json"
                if slide_f.exists():
                    try:
                        slide_f.unlink()
                    except Exception:
                        pass

        async def event_stream():
            yield f'data: {{"type":"start","label":"Generating slide content"}}\n\n'
            try:
                # Step 1: slide runner — only for selected/exception keys
                all_keys = list(dict.fromkeys(included_keys + exception_keys))
                max_items = max(len(all_keys), 1)
                argv = [
                    "python", str(slide_runner),
                    "--root", str(jira_root),
                    "--run-dir", str(run_dir),
                    "--max", str(max_items),
                ]
                if all_keys:
                    # Pass --issues to limit processing to selected items only
                    # (slide_runner reads from _record.json files; we pre-deleted the ones to regen)
                    pass  # runner skips items with existing slide.json; we already deleted those above
                proc = await asyncio.create_subprocess_exec(
                    *argv, cwd=str(root),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
                async for raw in proc.stdout:
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    safe = line.replace("\\", "\\\\").replace('"', '\\"')
                    yield f'data: {{"type":"line","text":"{safe}"}}\n\n'
                code = await proc.wait()

                # Step 2: assembler (always regenerates from current slide JSONs)
                if code == 0 and assembler.exists():
                    yield 'data: {"type":"line","text":"[slides] Assembling document (HTML + PPTX)…"}\n\n'
                    asm = await asyncio.create_subprocess_exec(
                        "python", str(assembler),
                        "--root", str(jira_root),
                        "--run-dir", str(run_dir),
                        cwd=str(root),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                    )
                    async for raw in asm.stdout:
                        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                        safe = line.replace("\\", "\\\\").replace('"', '\\"')
                        yield f'data: {{"type":"line","text":"{safe}"}}\n\n'
                    code = await asm.wait()

                # Resolve output paths for the done event
                html_path = ""
                pptx_path = ""
                htmls = sorted(run_dir.glob("CCB_Slide_Input_*.html"), reverse=True)
                pptxs = sorted(run_dir.glob("CCB_Slide_Input_*.pptx"), reverse=True)
                if htmls:
                    html_path = _href(root, htmls[0])
                if pptxs:
                    pptx_path = _href(root, pptxs[0])

                yield (f'data: {{"type":"done","exit":{code},'
                       f'"html_path":"{html_path}","pptx_path":"{pptx_path}"}}\n\n')
            except Exception as exc:
                msg = str(exc).replace('"', '\\"').replace("\\", "\\\\")
                yield f'data: {{"type":"error","text":"{msg}"}}\n\n'

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── /api/ccb/slides/outputs — check for slide HTML + PPTX ────────────────

    @app.get("/api/ccb/slides/outputs")
    async def api_ccb_slides_outputs(run: str = ""):
        if not run:
            return JSONResponse({"error": "run parameter required"}, status_code=400)
        run_dir = root / _CCB_RUNS_DIR / run
        if not run_dir.exists():
            return JSONResponse({"error": "Run not found"}, status_code=404)
        htmls = sorted(run_dir.glob("CCB_Slide_Input_*.html"), reverse=True)
        pptxs = sorted(run_dir.glob("CCB_Slide_Input_*.pptx"), reverse=True)
        return {
            "html_path": _href(root, htmls[0]) if htmls else None,
            "pptx_path": _href(root, pptxs[0]) if pptxs else None,
            "html_name": htmls[0].name if htmls else None,
            "pptx_name": pptxs[0].name if pptxs else None,
        }

    return app

# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="PI Enablement Platform Server")
    ap.add_argument("--root",       default=".", help="Reporting/ root (default: auto-detect)")
    ap.add_argument("--port",       type=int, default=_PORT, help=f"Port (default {_PORT})")
    ap.add_argument("--no-browser", action="store_true", help="Don't auto-open browser on start")
    args = ap.parse_args()

    root = _find_root(args.root)
    url  = f"http://{_HOST}:{args.port}"

    print(f"[platform_server] root       : {root}", flush=True)
    print(f"[platform_server] listening  : {url}", flush=True)
    print(f"[platform_server] app.html   : {_APP_HTML}", flush=True)
    print(f"[platform_server] outputs    : {root} -> /outputs/", flush=True)

    if not _APP_HTML.exists():
        print(f"[platform_server] WARNING: app.html not found at {_APP_HTML}", flush=True)
        print("[platform_server] Expected: Reporting/platform_server/app.html", flush=True)

    app = create_app(root)

    if not args.no_browser:
        def _open_browser():
            time.sleep(1.2)
            webbrowser.open(url)
        threading.Thread(target=_open_browser, daemon=True).start()

    uvicorn.run(app, host=_HOST, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
