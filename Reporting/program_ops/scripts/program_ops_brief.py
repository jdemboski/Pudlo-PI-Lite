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
