"""program_ops_brief.py — Pipeline step: assemble Program Ops signal digests and generate AI narration.

Reads program_ops_config from DB. For each release in scope, assembles a delivery
signal digest (via program_ops_signals) and calls Claude for narration. Writes a
JSON payload and DB narration rows. Degrades gracefully to bullet-list narration
when ANTHROPIC_API_KEY is not set.

Usage:
    python program_ops_brief.py [--root <Reporting/>] [--dry-run]

Exit codes: 0 = success, 1 = error, 2 = degraded (fallback narration, no AI key)
"""

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_SCRIPT_DIR = Path(__file__).parent
_PO_ROOT = _SCRIPT_DIR.parent
_REPORTING_ROOT = _PO_ROOT.parent

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
sys.path.insert(0, str(_SCRIPT_DIR))

from program_ops_signals import assemble_program_digest  # noqa: E402

SCRIPT_NAME = "program_ops_brief"
_DB_REL = "shared/db/reporting.db"
_PAYLOAD_REL = "program_ops/outputs/program_ops_payload_latest.json"
_HTML_REL   = "program_ops/outputs/program_ops_brief_latest.html"
_MANIFEST_REL = "orchestrator/manifests/program_ops_brief_manifest.json"

_RELEASE_MODEL = "claude-haiku-4-5-20251001"
_PROGRAM_MODEL = "claude-sonnet-4-6"


def _check_ai() -> bool:
    try:
        import anthropic  # noqa: F401
        return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
    except ImportError:
        return False


_FALLBACK_LABELS = {
    "milestone_overdue": "Overdue Milestone",
    "milestone_near":    "Due Soon",
    "decision_overdue":  "Overdue Decision",
    "decision_open":     "Open Decision",
    "flat_velocity":     "No Velocity",
    "stalled":           "Stalled",
    "dependency_risk":   "Dependency Risk",
    "scope_change":      "Scope Change",
    "resource_gap":      "Resource Gap",
    "action_overdue":    "Overdue Action",
}

def _fallback_narration(signals: list) -> str:
    lines = [
        f"• {_FALLBACK_LABELS.get(s['signal_type'], s['signal_type'].replace('_', ' ').title())}: {s['headline']}"
        for s in signals[:8]
    ]
    return "\n".join(lines) if lines else "No high-priority signals detected for this period."


def _call_release_narration(release_name: str, ctx: str, window: int) -> str:
    from ai_client import call as _ai_call  # noqa: F401
    system_prompt = (
        f"You are a program operations advisor briefing a delivery team. "
        f"Summarize what the team needs to know about this release for the next "
        f"{window} business days. Focus exclusively on delivery posture, RAID and CR risk, "
        f"defect status, and milestone proximity. Be direct and specific — reference issue "
        f"keys and summaries by name. Do not discuss data quality, reporting hygiene, or "
        f"IPP alignment gaps. Return 2-3 sentences only — no bullets, no labels."
    )
    result = _ai_call(
        task="program_ops_release",
        messages=[{"role": "user", "content": ctx}],
        system=system_prompt,
    )
    return result.content


def _call_program_narration(ctx: str, window: int) -> str:
    from ai_client import call as _ai_call  # noqa: F401
    system_prompt = (
        f"You are a program operations advisor. Summarize what the delivery team needs to "
        f"act on or decide in the next {window} business days across all active releases. "
        f"Prioritize cross-release risks, owner bottlenecks, and items requiring a decision "
        f"at this meeting. Reference specific issues and releases by name. Do not discuss "
        f"data quality or reporting hygiene. Return 3-4 sentences only."
    )
    result = _ai_call(
        task="program_ops_program",
        messages=[{"role": "user", "content": ctx}],
        system=system_prompt,
    )
    return result.content


def _render_html(payload: dict, root: Path) -> str:
    try:
        import sys as _sys
        _shared = str(root / "shared" / "scripts")
        if _shared not in _sys.path:
            _sys.path.insert(0, _shared)
        import shared_design as _sd
        fonts = _sd.GOOGLE_FONTS_LINK
        css_base = _sd.CSS_BASE
        css_comp = _sd.CSS_COMPONENTS
    except Exception:
        fonts = ""
        css_base = css_comp = ""

    prog    = payload.get("program", {})
    releases = payload.get("releases", [])
    gen_at  = payload.get("generated_at", "")[:19].replace("T", " ")
    degraded = payload.get("degraded", False)

    kpi      = prog.get("kpi", {})
    feats_if = kpi.get("features_in_flight", 0)
    open_ai  = kpi.get("open_actions", 0)

    narration_html = ""
    if prog.get("narration"):
        import re as _re
        text = prog["narration"]
        # Bold markdown **text** → <strong>
        text = _re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
        narration_html = f'<div class="po-narration">{text}</div>'

    kpi_html = f"""
<div class="po-kpi-row">
  <div class="po-kpi"><div class="po-kpi-val">{feats_if}</div><div class="po-kpi-lbl">Features in Flight</div></div>
  <div class="po-kpi"><div class="po-kpi-val">{open_ai}</div><div class="po-kpi-lbl">Open Action Items</div></div>
  {'<div class="po-kpi po-kpi-warn"><div class="po-kpi-val">⚠</div><div class="po-kpi-lbl">Degraded · No AI Key</div></div>' if degraded else ""}
</div>"""

    _health_colors = {"Red": "#C8102E", "Amber": "#B45309", "Green": "#15803D", "Grey": "var(--pi-text-muted)"}

    release_cards = ""
    for rel in releases:
        health   = rel.get("health", "Grey")
        color    = _health_colors.get(health, "var(--pi-text-muted)")
        nar_text = rel.get("narration") or rel.get("narration_context") or ""
        import re as _re2
        nar_text = _re2.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", nar_text)
        kpi_r    = rel.get("kpi") or {}
        if isinstance(kpi_r, str):
            kpi_r = {}
        feat_total = kpi_r.get("features_total", "—")
        feat_done  = kpi_r.get("features_done", "—")
        p1_open    = kpi_r.get("bugs_p1_open", 0)
        p1_chip    = f'<span class="po-chip po-chip-red">P1 bugs: {p1_open}</span>' if p1_open else ""

        sig_items = ""
        for s in (rel.get("signals") or []):
            if isinstance(s, dict):
                sev   = s.get("severity", "medium")
                color_s = {"critical": "#C8102E", "high": "#B45309"}.get(sev, "var(--pi-text-muted)")
                sig_items += f'<li style="color:{color_s}">{s.get("headline","")}</li>'

        release_cards += f"""
<div class="po-card" style="border-left-color:{color}">
  <div class="po-card-header">
    <span class="po-card-title">{rel.get("release","")}</span>
    <span class="po-chip" style="background:{color};color:#fff">{health}</span>
    <span class="po-chip po-chip-muted">{rel.get("velocity_arrow","→")} {feat_done}/{feat_total} done</span>
    {p1_chip}
  </div>
  <div class="po-card-narration">{nar_text}</div>
  {'<ul class="po-signals">' + sig_items + '</ul>' if sig_items else ""}
</div>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Program Ops Brief</title>
{fonts}
<style>
{css_base}
{css_comp}
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:var(--pi-font-sans,"DM Sans",sans-serif);background:var(--pi-bg,#f5f6fa);color:var(--pi-text,#1a1d23);font-size:13px;line-height:1.5}}
.po-header{{background:var(--pi-chrome-bg,#0d1b2e);color:#fff;padding:20px 32px}}
.po-header-title{{font-size:22px;font-weight:800;letter-spacing:-.01em}}
.po-header-sub{{font-size:10px;color:rgba(255,255,255,.5);margin-top:4px;text-transform:uppercase;letter-spacing:.08em}}
.po-body{{max-width:900px;margin:0 auto;padding:24px 20px 48px}}
.po-section-title{{font-size:10px;font-weight:800;text-transform:uppercase;letter-spacing:.1em;color:var(--pi-text-muted,#6b7280);margin-bottom:10px}}
.po-narration{{font-size:13px;line-height:1.65;color:var(--pi-text,#1a1d23);background:var(--pi-card-bg,#fff);border:1px solid var(--pi-border,#e5e7eb);border-left:4px solid var(--pi-accent,#3b5fc0);padding:16px 18px;border-radius:0 6px 6px 0;margin-bottom:20px}}
.po-kpi-row{{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:20px}}
.po-kpi{{background:var(--pi-card-bg,#fff);border:1px solid var(--pi-border,#e5e7eb);border-radius:8px;padding:14px 18px;flex:1;min-width:120px;text-align:center}}
.po-kpi-warn{{border-color:#B45309}}
.po-kpi-val{{font-size:28px;font-weight:800;font-variant-numeric:tabular-nums}}
.po-kpi-lbl{{font-size:10px;color:var(--pi-text-muted,#6b7280);text-transform:uppercase;letter-spacing:.05em;margin-top:4px}}
.po-card{{background:var(--pi-card-bg,#fff);border:1px solid var(--pi-border,#e5e7eb);border-left:4px solid #6b7280;border-radius:0 8px 8px 0;padding:16px 18px;margin-bottom:14px}}
.po-card-header{{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px}}
.po-card-title{{font-size:14px;font-weight:700;flex:1}}
.po-card-narration{{font-size:12.5px;line-height:1.6;color:var(--pi-text,#1a1d23)}}
.po-chip{{display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:10px;font-weight:700;white-space:nowrap}}
.po-chip-muted{{background:var(--pi-muted-bg,#f3f4f6);color:var(--pi-text-muted,#6b7280)}}
.po-chip-red{{background:#FEE2E2;color:#991B1B}}
.po-signals{{margin-top:10px;padding-left:16px;font-size:11px;list-style:disc;color:var(--pi-text-muted,#6b7280)}}
.po-signals li{{margin-bottom:3px}}
.po-footer{{border-top:1px solid var(--pi-border,#e5e7eb);padding:12px 32px;font-size:9px;color:var(--pi-text-muted,#6b7280);display:flex;justify-content:space-between}}
</style>
</head>
<body>
<div class="po-header">
  <div class="po-header-title">Program Ops Brief</div>
  <div class="po-header-sub">Delivery readiness digest &middot; Generated {gen_at} UTC</div>
</div>
<div class="po-body">
  <div class="po-section-title">Program Summary</div>
  {kpi_html}
  {narration_html}
  <div class="po-section-title">Release Status</div>
  {release_cards or '<div style="color:var(--pi-text-muted)">No releases in scope.</div>'}
</div>
<div class="po-footer">
  <span>PI Enablement Lite &mdash; Program Ops Brief</span>
  <span>Generated {gen_at} UTC</span>
</div>
</body>
</html>"""


def _write_manifest(root: Path, status: str, duration_s: float):
    manifest = {
        "step_id": SCRIPT_NAME,
        "label": "Program Ops Narration",
        "run_ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "status": status,
        "duration_s": round(duration_s, 2),
    }
    manifest_path = root / _MANIFEST_REL
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Program Ops narration pipeline step")
    parser.add_argument("--root", help="Path to Reporting/ directory")
    parser.add_argument("--dry-run", action="store_true", help="Assemble signals but do not write files")
    args = parser.parse_args(argv)

    reporting_root = Path(args.root) if args.root else _REPORTING_ROOT
    t0 = time.time()
    conn = None

    try:
        db_path = reporting_root / _DB_REL
        if not db_path.exists():
            print(f"[{SCRIPT_NAME}] ERROR: DB not found at {db_path}", flush=True)
            return 1

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row

        # Load config
        config_row = conn.execute(
            "SELECT * FROM program_ops_config ORDER BY id LIMIT 1"
        ).fetchone()

        if not config_row:
            print(f"[{SCRIPT_NAME}] No config found — skipping", flush=True)
            return 0

        config = dict(config_row)
        config["scope_releases"] = json.loads(config.get("scope_releases") or "[]")

        if not config["active"]:
            print(f"[{SCRIPT_NAME}] Meeting inactive — skipping", flush=True)
            return 0

        scope = config["scope_releases"]
        if not scope:
            print(f"[{SCRIPT_NAME}] No releases in scope — skipping", flush=True)
            return 0

        print(f"[{SCRIPT_NAME}] Assembling digests for {len(scope)} releases...", flush=True)

        ss_consumer_dir = reporting_root / "Smartsheet" / "outputs" / "consumer"
        digest = assemble_program_digest(conn, config, ss_consumer_dir)

        ai_available = _check_ai()
        degraded = not ai_available
        window = config.get("hot_topic_window_days", 10)
        run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")

        # Per-release narration
        for rd in digest["releases"]:
            release_name = rd["release"]
            if ai_available:
                try:
                    text = _call_release_narration(release_name, rd["narration_context"], window)
                    model = _RELEASE_MODEL
                    print(f"[{SCRIPT_NAME}]   {release_name}: AI narration OK", flush=True)
                except Exception as e:
                    print(f"[{SCRIPT_NAME}]   {release_name}: AI error ({e}) — fallback", flush=True)
                    text = _fallback_narration(rd["signals"])
                    model = "fallback"
                    degraded = True
            else:
                text = _fallback_narration(rd["signals"])
                model = "fallback"
            rd["narration"] = text
            if not args.dry_run:
                conn.execute(
                    "INSERT INTO program_ops_narration "
                    "(run_stamp, scope, narration_text, signals_used, model_used, generated_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        run_stamp, release_name, text,
                        json.dumps([s["signal_key"] for s in rd["signals"]]),
                        model,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
                conn.commit()

        # Program-level narration
        if ai_available:
            try:
                program_text = _call_program_narration(digest["narration_context"], window)
                program_model = _PROGRAM_MODEL
                print(f"[{SCRIPT_NAME}] Program banner: AI narration OK", flush=True)
            except Exception as e:
                print(f"[{SCRIPT_NAME}] Program banner: AI error ({e}) — fallback", flush=True)
                program_text = _fallback_narration(digest["signals"])
                program_model = "fallback"
                degraded = True
        else:
            program_text = _fallback_narration(digest["signals"])
            program_model = "fallback"

        if not args.dry_run:
            conn.execute(
                "INSERT INTO program_ops_narration "
                "(run_stamp, scope, narration_text, signals_used, model_used, generated_at) "
                "VALUES (?,?,?,?,?,?)",
                (
                    run_stamp, "program", program_text,
                    json.dumps([s["signal_key"] for s in digest["signals"]]),
                    program_model,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()

        # Write payload JSON
        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "run_stamp": run_stamp,
            "degraded": degraded,
            "program": {
                "narration": program_text,
                "kpi": digest["kpi"],
                "signals": digest["signals"],
            },
            "releases": digest["releases"],
        }

        if not args.dry_run:
            out_path = reporting_root / _PAYLOAD_REL
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2, default=str))
            print(f"[{SCRIPT_NAME}] Payload written to {out_path}", flush=True)

            html_path = reporting_root / _HTML_REL
            html_path.write_text(_render_html(payload, reporting_root), encoding="utf-8")
            print(f"[{SCRIPT_NAME}] HTML written to {html_path}", flush=True)

        duration = time.time() - t0
        status = "DEGRADED" if degraded else "OK"
        print(f"[{SCRIPT_NAME}] Done ({status}) in {duration:.1f}s", flush=True)

        if not args.dry_run:
            _write_manifest(reporting_root, status, duration)

        if args.dry_run:
            return 0
        return 2 if degraded else 0

    except Exception as e:
        print(f"[{SCRIPT_NAME}] ERROR: {e}", flush=True)
        if not args.dry_run:
            _write_manifest(reporting_root, "FAILED", time.time() - t0)
        return 1
    finally:
        if conn:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
