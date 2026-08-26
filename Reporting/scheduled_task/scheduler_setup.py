"""scheduler_setup.py — Logic layer for Windows Task Scheduler integration.

Provides pure-Python helpers for setup_task.ps1 and run_scheduled.ps1:
  - Locating the Python executable
  - Validating the Reporting/ directory structure
  - Building the Task Scheduler XML definition
  - Managing scheduled log files (creation path, rotation)

All functions are fully unit-testable without Windows admin privileges or a
real Task Scheduler instance.  The PowerShell scripts call this module via
subprocess and consume its JSON output, or import it directly when invoked by
the orchestrator's PYTHONPATH.

Standalone usage (diagnostic / setup verification)
---------------------------------------------------
    python scheduler_setup.py --root <path-to-Reporting/>
    python scheduler_setup.py --root <path-to-Reporting/> --validate-only
    python scheduler_setup.py --root <path-to-Reporting/> --write-xml <output.xml>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SCHEDULED_LOG_DIR_NAME = os.path.join("orchestrator", "logs", "scheduled")
_ORCHESTRATOR_SCRIPT    = os.path.join("orchestrator", "scripts", "orchestrator.py")
_ORCH_CONFIG            = os.path.join("orchestrator", "config", "orchestrator_config.json")
_TASK_XML_TEMPLATE      = """\
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{description}</Description>
    <Author>PI Enablement Lite</Author>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{start_boundary}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>{disallow_battery}</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>{stop_battery}</StopIfGoingOnBatteries>
    <WakeToRun>{wake_to_run}</WakeToRun>
    <RunOnlyIfNetworkAvailable>{network_required}</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>{execution_limit}</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <UseUnifiedSchedulingEngine>true</UseUnifiedSchedulingEngine>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>powershell.exe</Command>
      <Arguments>-NonInteractive -ExecutionPolicy Bypass -File &quot;{run_script}&quot;</Arguments>
      <WorkingDirectory>{working_dir}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


# ---------------------------------------------------------------------------
# Python executable detection
# ---------------------------------------------------------------------------

def find_python_exe(preferred: str = "") -> str:
    """Return the path to the Python executable for scheduled runs.

    Search order:
    1. ``preferred`` (if non-empty and the file exists)
    2. ``sys.executable`` (the interpreter running this script)
    3. ``python`` from PATH
    4. ``python3`` from PATH

    Returns an empty string if no Python is found.
    """
    if preferred and os.path.isfile(preferred):
        return preferred

    # sys.executable is reliable when invoked from the setup script
    if sys.executable and os.path.isfile(sys.executable):
        return sys.executable

    for candidate in ("python", "python3"):
        found = shutil.which(candidate)
        if found:
            return found

    return ""


# ---------------------------------------------------------------------------
# Reporting root validation
# ---------------------------------------------------------------------------

def validate_reporting_root(root: str) -> list[str]:
    """Check that *root* is a valid Reporting/ directory.

    Returns a list of error strings.  An empty list means the root is valid.
    """
    errors: list[str] = []
    if not os.path.isdir(root):
        errors.append(f"Directory not found: {root}")
        return errors  # further checks are meaningless

    for required in (_ORCHESTRATOR_SCRIPT, _ORCH_CONFIG):
        path = os.path.join(root, required)
        if not os.path.isfile(path):
            errors.append(f"Required file not found: {os.path.join(root, required)}")

    return errors


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------

def load_scheduler_config(scheduled_task_dir: str) -> dict:
    """Load and return ``config.json`` from *scheduled_task_dir*.

    Merges over a set of safe defaults so callers can rely on every key being
    present regardless of what the user has customised.
    """
    defaults: dict = {
        "task_name":                   "PI Enablement Lite — Daily Pipeline",
        "task_description":            "PI Enablement Lite daily reporting pipeline.",
        "schedule_time":               "06:00",
        "python_exe":                  "",
        "orchestrator_flags":          ["--no-gate", "--parallel"],
        "log_retention_days":          30,
        "run_only_if_network_available": True,
        "wake_to_run":                 False,
        "stop_if_on_battery":          False,
    }
    cfg_path = os.path.join(scheduled_task_dir, "config.json")
    if os.path.isfile(cfg_path):
        with open(cfg_path, encoding="utf-8") as fh:
            user_cfg = json.load(fh)
        defaults.update({k: v for k, v in user_cfg.items() if not k.startswith("_")})
    return defaults


# ---------------------------------------------------------------------------
# Schedule time parsing
# ---------------------------------------------------------------------------

def parse_schedule_time(time_str: str) -> tuple[int, int]:
    """Parse ``"HH:MM"`` into ``(hour, minute)``.

    Raises:
        ValueError: if the string is not in HH:MM format or the values are
                    out of range.
    """
    parts = time_str.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Schedule time must be HH:MM, got: {time_str!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Schedule time out of range: {time_str!r}")
    return hour, minute


def build_start_boundary(schedule_time: str, reference_date: Optional[datetime] = None) -> str:
    """Return an ISO-8601 start boundary string for the Task XML.

    The boundary is set to *tomorrow* at *schedule_time* so the task does not
    fire immediately on registration.

    Args:
        schedule_time:   ``"HH:MM"`` string from config.
        reference_date:  Override 'today' (used in tests).  Defaults to UTC now.

    Returns:
        String like ``"2026-08-18T06:00:00"``.
    """
    hour, minute = parse_schedule_time(schedule_time)
    today = (reference_date or datetime.now(timezone.utc)).date()
    tomorrow = today + timedelta(days=1)
    return f"{tomorrow.isoformat()}T{hour:02d}:{minute:02d}:00"


# ---------------------------------------------------------------------------
# Task XML builder
# ---------------------------------------------------------------------------

def build_task_xml(
    task_name: str,
    task_description: str,
    schedule_time: str,
    run_script_path: str,
    working_dir: str,
    run_only_if_network: bool = True,
    wake_to_run: bool = False,
    stop_if_on_battery: bool = False,
    execution_limit: str = "PT2H",
    reference_date: Optional[datetime] = None,
) -> str:
    """Generate a Windows Task Scheduler XML definition string.

    Args:
        task_name:           Display name shown in Task Scheduler.
        task_description:    One-line description.
        schedule_time:       Daily trigger time as ``"HH:MM"``.
        run_script_path:     Absolute path to ``run_scheduled.ps1``.
        working_dir:         Working directory for the task action (Reporting/ root).
        run_only_if_network: Whether to require a network connection.
        wake_to_run:         Whether to wake the computer from sleep.
        stop_if_on_battery:  Whether to stop if the computer switches to battery.
        execution_limit:     ISO 8601 duration string (e.g. ``"PT2H"`` = 2 hours).
        reference_date:      Override 'today' for start boundary calculation.

    Returns:
        XML string (UTF-16 declaration included; caller must encode as UTF-16 when writing).
    """
    start_boundary = build_start_boundary(schedule_time, reference_date)

    def _bool(v: bool) -> str:
        return "true" if v else "false"

    return _TASK_XML_TEMPLATE.format(
        description       = task_description.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"),
        start_boundary    = start_boundary,
        disallow_battery  = _bool(False),          # always allow start on battery
        stop_battery      = _bool(stop_if_on_battery),
        wake_to_run       = _bool(wake_to_run),
        network_required  = _bool(run_only_if_network),
        execution_limit   = execution_limit,
        run_script        = run_script_path.replace("\\", "\\\\"),
        working_dir       = working_dir,
    )


# ---------------------------------------------------------------------------
# XML writer
# ---------------------------------------------------------------------------

def write_task_xml(xml_path: str, xml_content: str) -> None:
    """Write *xml_content* to *xml_path* encoded as UTF-16 LE with BOM.

    Windows Task Scheduler requires UTF-16 encoding when importing via
    ``schtasks /create /xml`` or ``Register-ScheduledTask -Xml``.
    """
    os.makedirs(os.path.dirname(xml_path), exist_ok=True)
    with open(xml_path, "w", encoding="utf-16") as fh:
        fh.write(xml_content)


# ---------------------------------------------------------------------------
# Log directory helpers
# ---------------------------------------------------------------------------

def get_log_dir(reporting_root: str) -> str:
    """Return the absolute path to the scheduled-run log directory."""
    return os.path.normpath(os.path.join(reporting_root, _SCHEDULED_LOG_DIR_NAME))


def get_log_path(log_dir: str, stamp: Optional[str] = None) -> str:
    """Return an absolute path for a new scheduled log file.

    Args:
        log_dir: Directory returned by :func:`get_log_dir`.
        stamp:   Override timestamp string (``YYYYMMDD_HHMMSS``).  Defaults to now.
    """
    if stamp is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return os.path.join(log_dir, f"scheduled_{stamp}.log")


def rotate_logs(log_dir: str, retention_days: int) -> int:
    """Delete scheduled log files older than *retention_days* days.

    Only files matching ``scheduled_*.log`` are considered.

    Returns:
        int: Number of files deleted.
    """
    if not os.path.isdir(log_dir):
        return 0

    cutoff   = datetime.now().timestamp() - retention_days * 86400
    deleted  = 0
    for fname in os.listdir(log_dir):
        if not (fname.startswith("scheduled_") and fname.endswith(".log")):
            continue
        fpath = os.path.join(log_dir, fname)
        try:
            if os.path.getmtime(fpath) < cutoff:
                os.remove(fpath)
                deleted += 1
        except OSError:
            pass  # file in use or already gone — skip silently

    return deleted


# ---------------------------------------------------------------------------
# Setup summary printer
# ---------------------------------------------------------------------------

def print_setup_summary(
    reporting_root: str,
    cfg: dict,
    python_exe: str,
    xml_path: str,
    errors: list[str],
) -> None:
    """Print a human-readable pre-flight summary before task registration."""
    width = 68
    print()
    print("=" * width)
    print("  PI Enablement Lite — Task Scheduler Setup")
    print("=" * width)
    print(f"  Reporting root  : {reporting_root}")
    print(f"  Python          : {python_exe or '(not found)'}")
    print(f"  Task name       : {cfg['task_name']}")
    print(f"  Schedule        : daily at {cfg['schedule_time']}")
    print(f"  Flags           : {' '.join(cfg['orchestrator_flags'])}")
    print(f"  Log retention   : {cfg['log_retention_days']} days")
    print(f"  XML path        : {xml_path}")

    if errors:
        print()
        print("  VALIDATION ERRORS:")
        for e in errors:
            print(f"    ✗  {e}")
        print()
        print("  Fix the errors above before registering the task.")
    else:
        print()
        print("  ✓  All pre-flight checks passed.")
    print("=" * width)
    print()


# ---------------------------------------------------------------------------
# Standalone CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="PI Enablement Lite — Task Scheduler setup helper.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--root", required=True,
                   help="Path to the Reporting/ root directory.")
    p.add_argument("--validate-only", action="store_true",
                   help="Run pre-flight checks and print summary without writing any files.")
    p.add_argument("--write-xml", default="",
                   help="Write the Task XML to this path instead of stdout.")
    p.add_argument("--json", action="store_true",
                   help="Output the setup configuration as JSON (for PowerShell consumption).")
    return p


def main(argv=None) -> int:
    p    = _build_parser()
    args = p.parse_args(argv)

    root = os.path.normpath(args.root)
    task_dir = os.path.join(root, "scheduled_task")

    cfg        = load_scheduler_config(task_dir)
    errors     = validate_reporting_root(root)
    python_exe = find_python_exe(cfg.get("python_exe", ""))
    run_script = os.path.join(task_dir, "run_scheduled.ps1")
    xml_path   = os.path.join(task_dir, "pi_enablement_lite.xml")

    if args.json:
        output = {
            "reporting_root": root,
            "python_exe":     python_exe,
            "run_script":     run_script,
            "xml_path":       xml_path,
            "config":         cfg,
            "errors":         errors,
        }
        print(json.dumps(output, indent=2))
        return 0 if not errors else 1

    print_setup_summary(root, cfg, python_exe, xml_path, errors)

    if errors:
        return 1

    if args.validate_only:
        return 0

    # Build and write / print XML
    xml_content = build_task_xml(
        task_name           = cfg["task_name"],
        task_description    = cfg["task_description"],
        schedule_time       = cfg["schedule_time"],
        run_script_path     = run_script,
        working_dir         = root,
        run_only_if_network = cfg["run_only_if_network_available"],
        wake_to_run         = cfg["wake_to_run"],
        stop_if_on_battery  = cfg["stop_if_on_battery"],
    )

    if args.write_xml:
        write_task_xml(args.write_xml, xml_content)
        print(f"Task XML written → {args.write_xml}")
    else:
        print(xml_content)

    return 0


if __name__ == "__main__":
    sys.exit(main())
