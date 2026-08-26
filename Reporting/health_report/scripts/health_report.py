"""health_report.py — Main entry point for the Program Health Report.

Wires hr_data, hr_author, hr_render, and hr_section_mapper into a single
generation pipeline.  Called by the orchestrator or directly by a user.

CLI
---
    python health_report.py --root <Reporting/> [--generate | --cycle-check | --map-sections] [--dry-run]

Exit codes:
    0 — success / no-op
    1 — error
    2 — signal: gated fields require human review before publish
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# sys.path bootstrap — must happen before any local imports
# ---------------------------------------------------------------------------

_SCRIPTS_DIR = Path(__file__).resolve().parent
_SHARED_DIR = str(_SCRIPTS_DIR.parents[1] / "shared" / "scripts")
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)

# ---------------------------------------------------------------------------
# Local module imports (after sys.path is set)
# ---------------------------------------------------------------------------
import hr_section_mapper  # noqa: E402
import shared_lib  # noqa: E402
from hr_author import author_exec_summary, author_section  # noqa: E402
from hr_data import gather_section_data, save_milestone_snapshot  # noqa: E402
from hr_render import render_report  # noqa: E402

_SCRIPT_NAME = "health_report"


# ===========================================================================
# Config loading
# ===========================================================================

def _load_config(root: Path) -> dict:
    """Load health_report_config.json — single source of truth."""
    cfg_path = root / "health_report" / "config" / "health_report_config.json"
    if not cfg_path.is_file():
        raise FileNotFoundError(
            f"Config not found at {cfg_path}. "
            "Run hr_section_mapper.py --root <Reporting/> to generate it."
        )
    return json.loads(cfg_path.read_text(encoding="utf-8"))


# ===========================================================================
# Cycle window computation
# ===========================================================================

def _compute_window(cfg: dict) -> tuple[str, str, str]:
    """Return (cycle_id, window_start, window_end) as ISO date strings.

    cycle_id  = window_end (stable unique identifier for this cycle)
    window_end  = today
    window_start = today - timedelta(days=cfg["cadence"]["window_days"])
    """
    window_days: int = cfg.get("cadence", {}).get("window_days", 14)
    today = date.today()
    window_end = today.isoformat()
    window_start = (today - timedelta(days=window_days)).isoformat()
    cycle_id = window_end
    return cycle_id, window_start, window_end


# ===========================================================================
# Cadence gate
# ===========================================================================

def _is_cycle_due(cfg: dict) -> bool:
    """Return True if a new cycle should be generated based on cadence config.

    Logic:
    - If last_cycle_date is None → True (first run)
    - biweekly: due if (today - last_cycle_date).days >= 14
    - weekly:   due if (today - last_cycle_date).days >= 7
    - monthly:  due if month or year has changed
    """
    cadence = cfg.get("cadence", {})
    last_cycle_raw = cadence.get("last_cycle_date")

    if last_cycle_raw is None:
        return True

    try:
        last_cycle = date.fromisoformat(str(last_cycle_raw))
    except (ValueError, TypeError):
        return True  # unparseable → treat as first run

    today = date.today()
    frequency = cadence.get("frequency", "biweekly")

    if frequency == "biweekly":
        return (today - last_cycle).days >= 14
    elif frequency == "weekly":
        return (today - last_cycle).days >= 7
    elif frequency == "monthly":
        return today.month != last_cycle.month or today.year != last_cycle.year
    else:
        # Unknown frequency — always generate
        return True


# ===========================================================================
# Gated fields collection
# ===========================================================================

def collect_gated_fields(sections: list, exec_summary: dict) -> list:
    """Aggregate all gated/review flags across sections and exec summary.

    Returns a sorted list of flag strings.
    """
    flags: set = set()
    for s in sections:
        if "red_rag_change" in (s.get("data_flags") or []):
            flags.add(f"red_rag_change:{s['section_id']}")
    flags.update(exec_summary.get("gated_fields") or [])
    return sorted(flags)


# ===========================================================================
# Generation pipeline
# ===========================================================================

def generate(root: Path, cfg: dict, dry_run: bool = False) -> int:
    """Run the full generation pipeline.

    Returns:
        0 — success, no gated fields
        1 — error during generation
        2 — success, but gated fields require human review
    """
    print(f"[{_SCRIPT_NAME}] starting generation (dry_run={dry_run})", flush=True)

    # ------------------------------------------------------------------
    # Step 1: DB connection
    # ------------------------------------------------------------------
    # get_db_path() expects a source-module subdirectory of Reporting/ so it
    # can derive the Reporting/ root via dirname().  Pass health_report/ as the
    # source module root so the DB resolves to Reporting/shared/db/reporting.db.
    db_path = shared_lib.get_db_path(str(root / "health_report"))
    try:
        conn = shared_lib.open_db_with_migrations(db_path, str(root))
    except Exception as exc:
        print(f"[{_SCRIPT_NAME}] ERROR: DB migration failed: {exc}", flush=True)
        return 1

    try:
        # --------------------------------------------------------------
        # Step 2: Compute cycle window
        # --------------------------------------------------------------
        cycle_id, window_start, window_end = _compute_window(cfg)
        generated_utc = shared_lib.utc_now().isoformat()
        print(
            f"[{_SCRIPT_NAME}] cycle_id={cycle_id!r} "
            f"window={window_start}..{window_end}",
            flush=True,
        )

        # --------------------------------------------------------------
        # Step 3: Per-section data gather + author + milestone snapshot
        # --------------------------------------------------------------
        enabled_sections = [s for s in (cfg.get("sections") or []) if s.get("enabled", True)]
        print(
            f"[{_SCRIPT_NAME}] {len(enabled_sections)} enabled section(s)",
            flush=True,
        )

        # Load prior authored sections for delta framing
        prior_authored = {}
        try:
            rows = conn.execute(
                "SELECT section_id, section_payload FROM health_report_section "
                "WHERE cycle_id = (SELECT MAX(cycle_id) FROM health_report_section WHERE cycle_id < ?) ",
                [cycle_id]
            ).fetchall()
            for section_id_row, payload_str in rows:
                try:
                    prior_authored[section_id_row] = json.loads(payload_str) if payload_str else None
                except Exception:
                    pass
        except Exception:
            pass

        raid_cfg = cfg.get("raid_filter", {})

        authored_sections: list = []
        for section in enabled_sections:
            # 3a. Inject top-level raid_filter into section config
            section_with_raid = {
                **section,
                "min_priority": raid_cfg.get("minimum_priority", "High"),
                "max_raids": raid_cfg.get("max_per_section", 5),
            }

            # 3b. Gather data
            section_data = gather_section_data(conn, section_with_raid, window_start, window_end)

            # 3c. Author section (AI or fallback)
            prior = prior_authored.get(section_with_raid.get("id"))
            authored = author_section(section_data, prior_section_data=prior, run_id=cycle_id)

            # 3d. Save milestone snapshot
            milestones = section_data.get("milestones") or []
            if not dry_run:
                save_milestone_snapshot(conn, cycle_id, section_with_raid["id"], milestones)

            authored_sections.append(authored)

        # --------------------------------------------------------------
        # Step 4: Author executive summary
        # --------------------------------------------------------------
        exec_summary = author_exec_summary(authored_sections, run_id=cycle_id)

        # --------------------------------------------------------------
        # Step 5: Build payload
        # --------------------------------------------------------------
        gated_fields = collect_gated_fields(authored_sections, exec_summary)
        payload = {
            "program_name": cfg.get("program", {}).get("name", ""),
            "cycle_id": cycle_id,
            "window_start": window_start,
            "window_end": window_end,
            "generated_utc": generated_utc,
            "sections": authored_sections,
            "exec_summary": exec_summary,
            "gated_fields": gated_fields,
            "config_snapshot": cfg,
        }

        # --------------------------------------------------------------
        # Step 6–9: Write files
        # --------------------------------------------------------------
        cycles_dir = root / "health_report" / "outputs" / "cycles" / cycle_id
        latest_dir = root / "health_report" / "outputs" / "latest"

        payload_filename = f"health_report_{cycle_id}_payload.json"
        html_filename = f"health_report_{cycle_id}.html"

        payload_path = cycles_dir / payload_filename
        html_path = cycles_dir / html_filename
        latest_payload_path = latest_dir / "health_report_latest.json"
        latest_html_path = latest_dir / "health_report_latest.html"

        if dry_run:
            print(
                f"[{_SCRIPT_NAME}] [dry-run] would write:\n"
                f"  payload → {payload_path}\n"
                f"  html    → {html_path}\n"
                f"  latest  → {latest_payload_path}, {latest_html_path}",
                flush=True,
            )
        else:
            # Step 6: cycles/ payload JSON
            cycles_dir.mkdir(parents=True, exist_ok=True)
            payload_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            print(f"[{_SCRIPT_NAME}] payload written → {payload_path}", flush=True)

            # Step 7: latest/ payload JSON
            latest_dir.mkdir(parents=True, exist_ok=True)
            latest_payload_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

            # Step 8: render HTML to cycles/
            render_report(payload, output_path=str(html_path))

            # Step 9: copy HTML to latest/
            shutil.copy2(str(html_path), str(latest_html_path))
            print(f"[{_SCRIPT_NAME}] latest updated → {latest_html_path}", flush=True)

        # --------------------------------------------------------------
        # Step 10–11: DB upserts (skipped in dry-run)
        # --------------------------------------------------------------
        if not dry_run:
            conn.execute(
                """
                INSERT OR REPLACE INTO health_report_cycle
                    (cycle_id, generated_utc, window_start, window_end,
                     payload_path, html_path, status, config_snapshot)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    cycle_id,
                    generated_utc,
                    window_start,
                    window_end,
                    str(payload_path),
                    str(html_path),
                    "draft",
                    json.dumps(cfg),
                ],
            )

            for section in authored_sections:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO health_report_section
                        (cycle_id, section_id, section_label, section_payload,
                         generated_utc, review_status)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        cycle_id,
                        section["section_id"],
                        section["section_label"],
                        json.dumps(section),
                        generated_utc,
                        "pending",
                    ],
                )

            conn.commit()
            print(f"[{_SCRIPT_NAME}] DB upserts committed", flush=True)

        # --------------------------------------------------------------
        # Step 12: Update last_cycle_date in config JSON
        # --------------------------------------------------------------
        if not dry_run:
            cfg["cadence"]["last_cycle_date"] = cycle_id
            cfg_path = root / "health_report" / "config" / "health_report_config.json"
            cfg_path.write_text(
                json.dumps(cfg, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            print(
                f"[{_SCRIPT_NAME}] config updated: last_cycle_date={cycle_id!r}",
                flush=True,
            )

        # --------------------------------------------------------------
        # Step 13: Determine exit code
        # --------------------------------------------------------------
        if gated_fields:
            print(
                f"[{_SCRIPT_NAME}] gated fields present — exit 2: {gated_fields}",
                flush=True,
            )
            return 2

        print(f"[{_SCRIPT_NAME}] generation complete — exit 0", flush=True)
        return 0

    except Exception as exc:
        print(f"[{_SCRIPT_NAME}] ERROR: {exc}", flush=True)
        return 1
    finally:
        conn.close()


# ===========================================================================
# CLI
# ===========================================================================

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="health_report.py",
        description="Program Health Report — main entry point.",
    )
    parser.add_argument(
        "--root",
        required=True,
        metavar="<Reporting/>",
        help="Path to the Reporting/ directory.",
    )

    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        "--generate",
        action="store_true",
        help="Force generate a new cycle right now.",
    )
    action_group.add_argument(
        "--cycle-check",
        action="store_true",
        dest="cycle_check",
        help="Generate only if cadence says a new cycle is due; exit 0 silently if not due.",
    )
    action_group.add_argument(
        "--map-sections",
        action="store_true",
        dest="map_sections",
        help="Run hr_section_mapper to (re)discover section config, then exit 0.",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Generate but don't write files or update DB.",
    )

    args = parser.parse_args(argv)
    root = Path(args.root).resolve()

    # ------------------------------------------------------------------
    # --map-sections mode
    # ------------------------------------------------------------------
    if args.map_sections:
        print(f"[{_SCRIPT_NAME}] running hr_section_mapper ...", flush=True)
        return hr_section_mapper.main(["--root", str(root)])

    # ------------------------------------------------------------------
    # Load config
    # ------------------------------------------------------------------
    try:
        cfg = _load_config(root)
    except FileNotFoundError as exc:
        print(f"[{_SCRIPT_NAME}] ERROR: {exc}", flush=True)
        return 1

    # ------------------------------------------------------------------
    # Default action: cycle-check
    # ------------------------------------------------------------------
    if not args.generate and not args.cycle_check:
        args.cycle_check = True

    # ------------------------------------------------------------------
    # --cycle-check: gate on cadence
    # ------------------------------------------------------------------
    if args.cycle_check and not args.generate:
        if not _is_cycle_due(cfg):
            print(
                f"[{_SCRIPT_NAME}] cycle not due yet (frequency="
                f"{cfg.get('cadence', {}).get('frequency', '?')!r}, "
                f"last_cycle_date="
                f"{cfg.get('cadence', {}).get('last_cycle_date')!r}) — exiting 0",
                flush=True,
            )
            return 0

    # ------------------------------------------------------------------
    # Generate
    # ------------------------------------------------------------------
    try:
        return generate(root, cfg, dry_run=args.dry_run)
    except Exception as exc:
        print(f"[{_SCRIPT_NAME}] FATAL: {exc}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
