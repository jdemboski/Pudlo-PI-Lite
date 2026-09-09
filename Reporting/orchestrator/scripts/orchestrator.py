"""orchestrator.py — Configurable multi-source pipeline runner.

Reads orchestrator_config.json and executes each enabled step in order,
handling per-step environment files, template variables, dependency tracking,
and structured run logging.

Usage
-----
    python orchestrator.py --root <path-to-Reporting/>
        [--run step1,step2,...]     # run ONLY these steps (comma-separated IDs)
        [--skip step1,step2,...]    # skip these steps
        [--dry-run]                 # print execution plan; do not run
        [--continue-on-error]       # continue to later steps even after a failure
        [--no-env]                  # do not load .env files
        [--parallel]                # enable parallel wave execution for independent steps
        [--config <path>]           # override config file location
        [--log-dir <path>]          # directory for run log JSON (default: orchestrator/logs/)

Parallel wave execution (--parallel)
-------------------------------------
When enabled, independent steps are grouped into *waves* based on their
dependency depth and run concurrently within each wave.  Steps that share a
dependency chain are placed in different waves and still run sequentially.

Wave 0 — steps with no dependencies (e.g. jira + ss_extract run together)
Wave 1 — steps whose deps are all in wave 0 (e.g. ss_pipeline + cs_jira_enrichment)
Wave N — steps whose deepest dependency is in wave N-1

Can also be enabled permanently via ``"parallel_waves": true`` in the config.

Step IDs (from default config):
    jira          JIRA CSV ingest pipeline
    ss_extract    Smartsheet live API pull
    ss_pipeline   Smartsheet IPP ingest pipeline
    qualify       Cross-source qualification engine

Examples:
    # Full end-to-end run
    python orchestrator.py --root ../..

    # Parallel execution — independent steps run concurrently
    python orchestrator.py --root ../.. --parallel

    # Skip the live API call (use last extract on disk)
    python orchestrator.py --root ../.. --skip ss_extract

    # Run only qualification (after data is already loaded)
    python orchestrator.py --root ../.. --run qualify

    # Preview the plan without executing
    python orchestrator.py --root ../.. --dry-run
"""

import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Path injection
# ---------------------------------------------------------------------------
_ORCH_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SHARED_SCRIPTS_DIR = os.path.normpath(
    os.path.join(_ORCH_SCRIPTS_DIR, "..", "..", "shared", "scripts")
)
# Both directories must be on sys.path:
#   _SHARED_SCRIPTS_DIR  → shared_lib and other cross-module imports
#   _ORCH_SCRIPTS_DIR    → config_sentinel (co-located with this script)
for _p in (_SHARED_SCRIPTS_DIR, _ORCH_SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from shared_lib import utc_now  # noqa: E402
from env_loader import candidate_env_paths  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG_NAME = "orchestrator_config.json"
_DEFAULT_LOG_DIR_NAME = os.path.join("orchestrator", "logs")

# Outcome strings
_OK      = "OK"
_FAILED  = "FAILED"
_SIGNAL  = "SIGNAL"   # exit code in signal_exit_codes: data signal, not a failure
_SKIPPED = "SKIPPED"
_DRY_RUN = "DRY-RUN"

# ANSI codes (stripped when writing to non-TTY)
_GREEN  = "\033[92m"
_RED    = "\033[91m"
_YELLOW = "\033[93m"
_CYAN   = "\033[96m"
_BOLD   = "\033[1m"
_RESET  = "\033[0m"


def _colour(text: str, code: str) -> str:
    if sys.stdout.isatty():
        return f"{code}{text}{_RESET}"
    return text


# ---------------------------------------------------------------------------
# .env loader
# ---------------------------------------------------------------------------

def load_env_file(env_path: str) -> dict:
    """Parse a .env file and return {key: value} without setting os.environ.

    Handles:
      # comment lines
      KEY=value
      KEY="quoted value"
      KEY='single-quoted value'
      (blank lines ignored)
    """
    if not env_path or not os.path.isfile(env_path):
        return {}

    result: dict = {}
    with open(env_path, encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            # Strip surrounding quotes
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if key:
                result[key] = val
    return result


def resolve_env_file_paths(reporting_root: str, env_file: str) -> list[str]:
    """Return candidate env file paths for a step, preferring local then shared."""
    env_text = str(env_file or "").strip()
    if not env_text:
        return []

    env_path = Path(env_text).expanduser()
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        normalized = os.path.normcase(str(path.resolve()))
        if normalized in seen:
            return
        seen.add(normalized)
        candidates.append(str(path.resolve()))

    if env_path.is_absolute():
        _add(env_path)
        return candidates

    local = Path(reporting_root) / env_path
    _add(local)

    if env_path.name == ".env":
        for shared_path in candidate_env_paths(Path(reporting_root)):
            _add(shared_path)

    return candidates


def resolve_existing_env_file(reporting_root: str, env_file: str) -> str:
    """Return the first existing env file path, or empty string if none exist."""
    for candidate in resolve_env_file_paths(reporting_root, env_file):
        if os.path.isfile(candidate):
            return candidate
    return ""


# ---------------------------------------------------------------------------
# Template variable resolution
# ---------------------------------------------------------------------------

def _make_template_vars(reporting_root: str) -> dict:
    """Return the set of template variables available in arg lists."""
    return {
        "{{REPORTING_ROOT}}":   reporting_root,
        "{{JIRA_ROOT}}":        os.path.join(reporting_root, "JIRA"),
        "{{SS_ROOT}}":          os.path.join(reporting_root, "Smartsheet"),
        "{{CS_ROOT}}":          os.path.join(reporting_root, "cross_source"),
        "{{EXEC_REPORT_ROOT}}": os.path.join(reporting_root, "exec_report"),
    }


def _build_pythonpath(reporting_root: str) -> str:
    """Build a PYTHONPATH string covering all module scripts directories.

    When set on os.environ before any subprocess is spawned, every step script
    can import cross-module dependencies (shared_lib, jira_shared, ss_shared, …)
    without manual sys.path manipulation. Existing sys.path blocks in individual
    scripts remain harmless but are now redundant for orchestrator-invoked runs.
    """
    scripts_dirs = [
        os.path.join(reporting_root, "shared",       "scripts"),
        os.path.join(reporting_root, "JIRA",          "scripts"),
        os.path.join(reporting_root, "Smartsheet",    "scripts"),
        os.path.join(reporting_root, "cross_source",  "scripts"),
        os.path.join(reporting_root, "exec_report",   "scripts"),
        os.path.join(reporting_root, "orchestrator",  "scripts"),
    ]
    existing = os.environ.get("PYTHONPATH", "")
    all_paths = [p for p in scripts_dirs if os.path.isdir(p)]
    if existing:
        all_paths.append(existing)
    return os.pathsep.join(all_paths)


def resolve_args(args: list, template_vars: dict) -> list:
    """Replace template variables in a list of argument strings."""
    resolved = []
    for a in args:
        for token, value in template_vars.items():
            a = a.replace(token, value)
        resolved.append(a)
    return resolved


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------

def load_config(reporting_root: str, config_override: str = "") -> dict:
    """Load orchestrator_config.json.  config_override takes absolute priority."""
    if config_override and os.path.isfile(config_override):
        path = config_override
    else:
        path = os.path.join(
            reporting_root, "orchestrator", "config", _DEFAULT_CONFIG_NAME
        )
    if not os.path.isfile(path):
        raise RuntimeError(f"Orchestrator config not found: {path}")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Step selection
# ---------------------------------------------------------------------------

def select_steps(
    all_steps: list,
    run_ids: Optional[list],
    skip_ids: Optional[list],
) -> list:
    """Return ordered, filtered list of steps to execute.

    Applies --run (whitelist) then --skip (blacklist) to the full step list.
    """
    # Filter to enabled steps and sort by order
    steps = [s for s in all_steps if s.get("enabled", True)]
    steps.sort(key=lambda s: s.get("order", 999))

    # --run whitelist
    if run_ids:
        run_set = {r.strip() for r in run_ids}
        steps = [s for s in steps if s["id"] in run_set]

    # --skip blacklist
    if skip_ids:
        skip_set = {r.strip() for r in skip_ids}
        steps = [s for s in steps if s["id"] not in skip_set]

    return steps


# ---------------------------------------------------------------------------
# Wave-level assignment (for parallel execution)
# ---------------------------------------------------------------------------

def _assign_wave_levels(steps: list) -> dict:
    """Assign each step a wave level based on its dependency depth.

    Wave 0 — steps with no in-set dependencies (can start immediately).
    Wave N — steps whose deepest dependency in the current step set is at level N-1.

    Steps at the same level have no dependency relationship with each other and
    can safely run concurrently.  Only considers dependencies that are part of
    the *current* selected step set — external deps (disabled or unscheduled
    steps) are ignored for the level calculation.

    Returns a dict mapping step_id → int wave level.
    """
    id_set     = {s["id"] for s in steps}
    id_to_step = {s["id"]: s for s in steps}
    memo: dict = {}

    def _level(sid: str, visiting: frozenset) -> int:
        if sid in memo:
            return memo[sid]
        if sid in visiting:
            return 0  # cycle guard (shouldn't happen with well-formed config)
        visiting = visiting | {sid}
        step = id_to_step.get(sid)
        if step is None:
            return 0
        # Only traverse deps that are in the current run set
        in_set_deps = [d for d in step.get("depends_on", []) if d in id_set]
        lvl = (max(_level(d, visiting) for d in in_set_deps) + 1) if in_set_deps else 0
        memo[sid] = lvl
        return lvl

    for step in steps:
        _level(step["id"], frozenset())

    return memo


def _preload_wave_env_files(wave_steps: list, reporting_root: str) -> int:
    """Load all .env files for a wave's steps into os.environ before threading.

    Doing this synchronously before spawning threads avoids race conditions
    when multiple threads would otherwise call os.environ.update() concurrently.
    Returns the number of environment variables loaded.
    """
    loaded = 0
    seen_files: set = set()
    for step in wave_steps:
        env_file = step.get("env_file", "")
        if not env_file:
            continue
        env_abs = resolve_existing_env_file(reporting_root, env_file)
        if not env_abs:
            continue
        if env_abs in seen_files:
            continue
        seen_files.add(env_abs)
        env_vars = load_env_file(env_abs)
        if env_vars:
            os.environ.update(env_vars)
            loaded += len(env_vars)
    return loaded


# ---------------------------------------------------------------------------
# Dependency checker
# ---------------------------------------------------------------------------

def check_dependencies(
    step: dict, outcomes: dict, continue_on_error: bool
) -> tuple:
    """Return (can_run, skip_reason) for a step given prior outcomes.

    A step is blocked only if a dependency that was part of the *current run*
    resulted in FAILED or SKIPPED.  Dependencies that weren't scheduled in this
    run are assumed to have satisfied data already on disk (the caller used
    --run explicitly or the step was disabled).
    """
    depends_on = step.get("depends_on", [])
    for dep_id in depends_on:
        dep_outcome = outcomes.get(dep_id)  # None = not in this run
        if dep_outcome is not None and dep_outcome in (_FAILED, _SKIPPED):
            return False, f"dependency '{dep_id}' {dep_outcome.lower()}"
    return True, ""


# ---------------------------------------------------------------------------
# Step runner
# ---------------------------------------------------------------------------

def run_step(
    step: dict,
    reporting_root: str,
    template_vars: dict,
    load_env: bool,
    dry_run: bool,
) -> dict:
    """Execute one step.  Returns a result dict.

    Result keys: id, label, status, exit_code, duration_s, command, message
    """
    step_id    = step["id"]
    label      = step.get("label", step_id)
    script_rel = step.get("script", "")
    script_abs = os.path.normpath(os.path.join(reporting_root, script_rel))
    raw_args   = step.get("args", [])
    env_file   = step.get("env_file", "")

    args_resolved = resolve_args(raw_args, template_vars)
    command = [sys.executable, script_abs] + args_resolved

    result = {
        "id":         step_id,
        "label":      label,
        "exit_code":  None,
        "duration_s": 0.0,
        "command":    " ".join(f'"{c}"' if " " in c else c for c in command),
        "message":    "",
    }

    if dry_run:
        result["status"] = _DRY_RUN
        result["message"] = "Dry run — not executed."
        return result

    # Validate script exists before running
    if not os.path.isfile(script_abs):
        result["status"]  = _FAILED
        result["message"] = f"Script not found: {script_abs}"
        return result

    # Load .env into current process environment (inherited by subprocess)
    if load_env and env_file:
        env_abs = resolve_existing_env_file(reporting_root, env_file)
        env_vars = load_env_file(env_abs)
        if env_vars:
            os.environ.update(env_vars)
            result["message"] += f"Loaded {len(env_vars)} var(s) from {env_abs}.  "
        else:
            searched = ", ".join(resolve_env_file_paths(reporting_root, env_file))
            result["message"] += f"Note: env_file not found ({searched}).  "

    # Run
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            capture_output=False,  # let stdout/stderr stream to console
            text=True,
        )
        elapsed = time.monotonic() - t0
        result["duration_s"] = round(elapsed, 2)
        result["exit_code"]  = proc.returncode
        signal_codes = step.get("signal_exit_codes", [])
        if proc.returncode == 0:
            result["status"]  = _OK
        elif proc.returncode in signal_codes:
            result["status"]  = _SIGNAL
            result["message"] += f"Signal exit {proc.returncode} (expected)."
        else:
            result["status"]  = _FAILED
            result["message"] += f"Exit code {proc.returncode}."
    except Exception as exc:
        elapsed = time.monotonic() - t0
        result["duration_s"] = round(elapsed, 2)
        result["status"]     = _FAILED
        result["exit_code"]  = -1
        result["message"]   += f"Exception: {exc}"

    return result


# ---------------------------------------------------------------------------
# Summary table
# ---------------------------------------------------------------------------

def _status_display(status: str) -> str:
    if status == _OK:
        return _colour("  OK  ", _GREEN)
    if status == _FAILED:
        return _colour("FAILED", _RED)
    if status == _SIGNAL:
        return _colour("SIGNAL", _YELLOW)
    if status == _SKIPPED:
        return _colour("SKIP  ", _YELLOW)
    if status == _DRY_RUN:
        return _colour("DRY   ", _CYAN)
    return status.ljust(6)


def print_summary(results: list, run_ts: str, dry_run: bool) -> None:
    """Print a formatted run-summary table."""
    w_label = max(len(r["label"]) for r in results) + 2
    w_label = max(w_label, 30)
    hr = "+-{0}-+-{1}-+-{2}-+".format(
        "-" * 4, "-" * w_label, "-" * 8
    )

    mode_label = "DRY RUN" if dry_run else "PIPELINE RUN"
    header = f"  PI Enablement Lite  |  {mode_label}  |  {run_ts[:19]} UTC"

    print()
    print("=" * len(hr))
    print(_colour(header, _BOLD))
    print("=" * len(hr))
    print(hr)
    print("| {:4s} | {:<{w}} | {:8s} |".format(
        "Ord", "Step", "Status", w=w_label
    ))
    print(hr)
    for i, r in enumerate(results, 1):
        status_str = _status_display(r["status"])
        dur_str = f"({r['duration_s']:.1f}s)" if r["duration_s"] else ""
        label_col = r["label"][:w_label]
        print("| {:4d} | {:<{w}} | {} |  {}".format(
            i, label_col, status_str, dur_str, w=w_label
        ))
        msg = r.get("message", "").strip()
        if msg:
            # Indent message on its own line, truncated to fit
            print("|      | {:<{w}} |        |".format(
                f"  -> {msg[:w_label-4]}", w=w_label
            ))
    print(hr)

    ok_cnt     = sum(1 for r in results if r["status"] == _OK)
    signal_cnt = sum(1 for r in results if r["status"] == _SIGNAL)
    fail_cnt   = sum(1 for r in results if r["status"] == _FAILED)
    skip_cnt   = sum(1 for r in results if r["status"] == _SKIPPED)
    dry_cnt    = sum(1 for r in results if r["status"] == _DRY_RUN)
    total_t    = sum(r["duration_s"] for r in results)

    parts = [f"OK={ok_cnt}"]
    if signal_cnt:
        parts.append(f"SIGNAL={signal_cnt}")
    parts += [f"FAILED={fail_cnt}", f"SKIPPED={skip_cnt}"]
    if dry_cnt:
        parts.append(f"DRY-RUN={dry_cnt}")
    parts.append(f"Total time: {total_t:.1f}s")
    print("  " + "  ".join(parts))
    print()


# ---------------------------------------------------------------------------
# Step manifests (handoff contracts)
# ---------------------------------------------------------------------------

_MANIFESTS_DIR_NAME = os.path.join("orchestrator", "manifests")
_MANIFEST_MAX_AGE_HOURS = 48  # warn if a dependency's last-OK run is older than this


def _manifests_dir(reporting_root: str) -> str:
    return os.path.join(reporting_root, _MANIFESTS_DIR_NAME)


def write_step_manifest(
    step_id: str,
    label: str,
    run_ts: str,
    status: str,
    duration_s: float,
    reporting_root: str,
) -> str:
    """Write a JSON manifest for a completed step.

    The manifest is the step's 'handoff contract' — downstream steps can
    inspect it to confirm the dependency ran successfully and when.
    Returns the manifest file path.
    """
    mdir = _manifests_dir(reporting_root)
    os.makedirs(mdir, exist_ok=True)
    path = os.path.join(mdir, f"{step_id}_manifest.json")
    manifest = {
        "step_id":    step_id,
        "label":      label,
        "run_ts":     run_ts,
        "status":     status,
        "duration_s": duration_s,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    return path


def check_dependency_manifests(
    step: dict,
    outcomes: dict,
    reporting_root: str,
    run_ts: str,
) -> list:
    """Inspect manifests for each declared dependency.

    Returns a list of warning strings (empty = all clear). Warns on:
      - Dependency not in current run AND no manifest on disk (never ran)
      - Dependency manifest shows last status != OK
      - Dependency manifest is older than _MANIFEST_MAX_AGE_HOURS

    These are warnings, not hard blockers — data may legitimately be on disk
    from a previous run even without a fresh manifest.
    """
    warnings = []
    mdir = _manifests_dir(reporting_root)
    dep_ids = step.get("depends_on", [])

    for dep_id in dep_ids:
        # Skip deps that were in this run — they already have up-to-date status
        if dep_id in outcomes:
            continue

        manifest_path = os.path.join(mdir, f"{dep_id}_manifest.json")
        if not os.path.isfile(manifest_path):
            warnings.append(
                f"dependency '{dep_id}' has no manifest — it may never have run "
                f"or ran before manifest tracking was added"
            )
            continue

        try:
            with open(manifest_path, encoding="utf-8") as fh:
                m = json.load(fh)
        except (json.JSONDecodeError, OSError) as exc:
            warnings.append(f"dependency '{dep_id}' manifest unreadable: {exc}")
            continue

        last_status = m.get("status", "UNKNOWN")
        if last_status != _OK:
            warnings.append(
                f"dependency '{dep_id}' last manifest status={last_status!r} "
                f"(ran {m.get('run_ts', 'unknown')})"
            )

        last_ts_str = m.get("run_ts", "")
        if last_ts_str:
            try:
                # run_ts format: "2026-08-17 16:00:00 UTC" → parse UTC datetime
                last_ts = datetime.strptime(last_ts_str, "%Y-%m-%d %H:%M:%S UTC").replace(
                    tzinfo=timezone.utc
                )
                now_ts = datetime.strptime(run_ts, "%Y-%m-%d %H:%M:%S UTC").replace(
                    tzinfo=timezone.utc
                )
                age_hours = (now_ts - last_ts).total_seconds() / 3600
                if age_hours > _MANIFEST_MAX_AGE_HOURS:
                    warnings.append(
                        f"dependency '{dep_id}' manifest is {age_hours:.0f}h old "
                        f"(threshold: {_MANIFEST_MAX_AGE_HOURS}h) — data may be stale"
                    )
            except ValueError:
                pass  # Non-standard timestamp format; skip age check

    return warnings


# ---------------------------------------------------------------------------
# Run log (JSON)
# ---------------------------------------------------------------------------

def write_run_log(
    results: list,
    run_ts: str,
    reporting_root: str,
    log_dir: str,
    dry_run: bool,
) -> str:
    """Write a JSON run log.  Returns the log file path."""
    if not log_dir:
        log_dir = os.path.join(reporting_root, _DEFAULT_LOG_DIR_NAME)
    os.makedirs(log_dir, exist_ok=True)

    stamp  = run_ts.replace(":", "-").replace(" ", "T")[:19]
    prefix = "dryrun_" if dry_run else "run_"
    path   = os.path.join(log_dir, f"{prefix}{stamp}.json")

    log = {
        "run_ts":         run_ts,
        "dry_run":        dry_run,
        "reporting_root": reporting_root,
        "steps":          results,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(log, fh, indent=2, default=str)
    return path


# ---------------------------------------------------------------------------
# Config consistency sentinel
# ---------------------------------------------------------------------------

def _run_config_sentinel(
    cfg: dict,
    reporting_root: str,
    strict_config: bool = False,
    no_sentinel: bool = False,
) -> bool:
    """Run config_sentinel validation and print the report.

    Returns ``True`` if the pipeline should proceed, ``False`` if it should halt.

    - With ``strict_config=True``: halt on any ERROR or WARN finding.
    - Otherwise: print findings but always proceed (ERRORs are shown as warnings,
      giving the operator visibility without blocking the run).
    - ``no_sentinel=True``: skip silently, always return True.
    """
    if no_sentinel:
        return True

    try:
        import config_sentinel as _cs
    except ImportError:
        print(
            "[sentinel] config_sentinel module not found — skipping config validation.\n"
            "           (Expected at orchestrator/scripts/config_sentinel.py)"
        )
        return True

    findings = _cs.validate_orchestrator_config(cfg, reporting_root)
    _cs.print_sentinel_report(findings)

    if strict_config:
        blocking = [f for f in findings if f.severity in ("ERROR", "WARN")]
        if blocking:
            print(
                "[orchestrator] --strict-config: halting due to config finding(s) above.\n"
                "               Fix the issues or remove --strict-config to proceed anyway."
            )
            return False

    return True


# ---------------------------------------------------------------------------
# Failure diagnostic agent
# ---------------------------------------------------------------------------

_FAILURE_REPORTS_DIR_NAME = os.path.join("orchestrator", "failure_reports")

# Prompt template — populated with step-specific context before sending to Claude
_DIAG_PROMPT_TEMPLATE = """\
You are a senior Python/DevOps engineer reviewing a failed step in "PI Enablement \
Lite", an automated reporting pipeline.  The platform ingests JIRA and Smartsheet \
data into SQLite, runs cross-source qualification, and generates AI-authored program \
health briefs.  Each step runs as a Python subprocess launched by orchestrator.py.

## Failed Step
- **ID**: {step_id}
- **Label**: {label}
- **Script**: {script}
- **Full command**: `{command}`
- **Exit code**: {exit_code}
- **Duration**: {duration_s}s
- **Step notes**: {notes}
- **Env file**: {env_file}
- **Error message**: {message}

The error output was streamed to the console during execution — check the terminal \
above for the actual Python traceback or subprocess error.

## Diagnostic Request
Produce a concise Markdown diagnostic with exactly these three sections:

### Likely Root Causes
List 2–3 specific, ranked hypotheses for why this step exited with code {exit_code}. \
Be concrete and specific to the script path, env_file, and step notes — avoid generic advice.

### Diagnostic Checklist
Immediate things to verify right now (e.g., check that a file exists, verify an env \
variable is set, look at a specific log).  Reference the actual file paths and env keys \
from the step config above.

### Quick Fixes
Exact remediation steps — include full commands, config keys to change, or files to check. \
One action per bullet.  Do not repeat information from the checklist.
"""


def _call_claude_diag(prompt: str, timeout: int = 90) -> str:
    """Call ``claude -p`` for failure diagnosis.  Returns the analysis text.

    Degrades gracefully — returns a human-readable error string if the CLI is
    unavailable, times out, or returns non-zero so the report file is still
    created with useful context even without an AI analysis.
    """
    try:
        proc = subprocess.run(
            ["claude", "-p", prompt, "--model", "claude-haiku-4-5-20251001"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        stderr_snip = proc.stderr.strip()[:300] if proc.stderr else ""
        return (
            f"*claude CLI returned exit code {proc.returncode}.*\n\n"
            f"```\n{stderr_snip}\n```\n\n"
            "Check the terminal output above for the actual step error."
        )
    except FileNotFoundError:
        return (
            "*`claude` CLI not found in PATH — install Claude Code CLI to enable AI diagnostics.*\n\n"
            "Check the terminal output above for the actual step error."
        )
    except subprocess.TimeoutExpired:
        return f"*Claude CLI timed out after {timeout}s.*"
    except Exception as exc:
        return f"*Diagnostic error: {exc}*"


def run_failure_diagnostic(
    result: dict,
    step: dict,
    reporting_root: str,
    _call_diag_fn=None,  # injectable for tests; defaults to _call_claude_diag
) -> Optional[str]:
    """Generate a Claude-powered failure diagnostic report for a failed step.

    Builds a context-rich prompt from the step configuration and result, calls
    the Claude CLI (or a test double), and writes a Markdown report to
    ``orchestrator/failure_reports/<step_id>_failure_<timestamp>.md``.

    Returns the report file path, or ``None`` if the step did not fail.
    Does not raise — all errors are caught and embedded in the report.
    """
    if result.get("status") != _FAILED:
        return None

    call_diag = _call_diag_fn or _call_claude_diag
    step_id   = result["id"]
    label     = step.get("label", step_id)
    script    = step.get("script", "")
    notes     = step.get("_notes", "(no notes)")
    env_file  = step.get("env_file", "none") or "none"

    prompt = _DIAG_PROMPT_TEMPLATE.format(
        step_id   = step_id,
        label     = label,
        script    = script,
        command   = result.get("command", ""),
        exit_code = result.get("exit_code", "?"),
        duration_s= result.get("duration_s", 0),
        notes     = notes,
        env_file  = env_file,
        message   = result.get("message", "").strip() or "(none)",
    )

    print(f"\n[orchestrator] ⚕  Failure diagnostic running for '{step_id}'...")
    try:
        analysis = call_diag(prompt)
    except Exception as exc:
        analysis = f"*Diagnostic function raised an unexpected error: {exc}*"

    stamp      = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report_dir = os.path.join(reporting_root, _FAILURE_REPORTS_DIR_NAME)
    os.makedirs(report_dir, exist_ok=True)
    report_path = os.path.join(report_dir, f"{step_id}_failure_{stamp}.md")

    report_md = (
        f"# Failure Diagnostic — {label}\n\n"
        f"| Field | Value |\n"
        f"|---|---|\n"
        f"| Step ID | `{step_id}` |\n"
        f"| Script | `{script}` |\n"
        f"| Exit code | `{result.get('exit_code', '?')}` |\n"
        f"| Duration | {result.get('duration_s', 0):.1f}s |\n"
        f"| Env file | `{env_file}` |\n"
        f"| Timestamp | {stamp} |\n\n"
        f"---\n\n"
        f"{analysis}\n\n"
        f"---\n\n"
        f"*Generated by the PI Enablement Lite failure diagnostic agent.*  \n"
        f"*Check the orchestrator run log for full pipeline context.*\n"
    )

    with open(report_path, "w", encoding="utf-8") as fh:
        fh.write(report_md)

    rel = os.path.relpath(report_path, reporting_root)
    print(f"[orchestrator] ⚕  Diagnostic report → {rel}")
    return report_path


# ---------------------------------------------------------------------------
# Human gate checkpoints
# ---------------------------------------------------------------------------

_GATE_WIDTH = 72


def _prompt_gate(
    gate_step_id: str,
    gate_step_label: str,
    outcomes: dict,
    upcoming_steps: list,
    no_gate: bool,
    _input_fn=None,  # overridable in tests — defaults to built-in input()
) -> str:
    """Display a pipeline gate checkpoint and wait for operator confirmation.

    Returns ``'proceed'`` or ``'abort'``.

    Auto-proceeds (returns ``'proceed'``) without prompting when:
    - ``no_gate=True`` (``--no-gate`` CLI flag)
    - ``sys.stdin`` is not a TTY (CI / headless / piped mode)

    ``_input_fn`` lets tests inject a callable instead of ``input()``
    so the interactive path is exercisable without a real terminal.
    """
    header = f"GATE after '{gate_step_id}'"

    if no_gate:
        print(f"\n[orchestrator] {header} — skipping (--no-gate)")
        return "proceed"
    if not sys.stdin.isatty():
        print(f"\n[orchestrator] {header} — auto-proceeding (non-interactive stdin)")
        return "proceed"

    # ── Interactive gate display ──────────────────────────────────────────────
    read = _input_fn or input
    bar  = "=" * _GATE_WIDTH
    thin = "-" * _GATE_WIDTH

    print()
    print(bar)
    print(_colour(f"  ⏸  PIPELINE GATE — {gate_step_label}", _BOLD))
    print(bar)

    print("\n  Completed this run:")
    for sid, status in outcomes.items():
        sym = (_colour("✓", _GREEN)   if status == _OK
               else _colour("✗", _RED)   if status == _FAILED
               else _colour("—", _YELLOW))
        print(f"    {sym}  {sid:<30}  {status}")

    if upcoming_steps:
        print(f"\n  Up next ({len(upcoming_steps)} step(s)):")
        for step in upcoming_steps[:10]:
            print(f"    →  {step['id']:<30}  {step.get('label', step['id'])}")
        if len(upcoming_steps) > 10:
            print(f"    ... and {len(upcoming_steps) - 10} more")
    else:
        print("\n  (No further steps — this is the final gate)")

    print()
    print("  Press [Enter] to continue, or type  abort  to stop the pipeline.")
    print(thin)

    while True:
        try:
            response = read("  > ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            print("[orchestrator] Gate interrupted — aborting pipeline.")
            return "abort"

        if response in ("", "continue", "c", "proceed", "p", "yes", "y"):
            print("[orchestrator] Gate cleared — proceeding.\n")
            return "proceed"
        if response in ("abort", "a", "stop", "quit", "q", "no", "n"):
            print(f"[orchestrator] Pipeline aborted at gate '{gate_step_id}'.")
            return "abort"
        print("  Unrecognised input.  Press [Enter] to continue or type 'abort'.")


def _check_wave_gate(
    wave_steps: list,
    outcomes: dict,
    all_steps: list,
    dry_run: bool,
    no_gate: bool,
) -> str:
    """Fire a gate checkpoint if any step in this wave has ``gate_after: true``.

    Only fires if the gate-flagged step ran (not SKIPPED) — skipping a data-ingest
    step means there's nothing new to review.

    Returns ``'proceed'`` (no gate or gate cleared) or ``'abort'``.
    In dry-run mode prints a plan note instead of prompting.
    """
    for step in wave_steps:
        if not step.get("gate_after"):
            continue
        step_status = outcomes.get(step["id"])
        if step_status in (None, _SKIPPED):
            continue  # Step didn't run — don't pause for nothing

        if dry_run:
            label = step.get("label", step["id"])
            print(f"\n[orchestrator] [DRY RUN] ⏸  GATE CHECKPOINT after '{step['id']}' ({label})")
            print("               — in a live run the pipeline would pause here for operator review")
            return "proceed"

        remaining = [s for s in all_steps if s["id"] not in outcomes]
        action = _prompt_gate(
            gate_step_id=step["id"],
            gate_step_label=step.get("label", step["id"]),
            outcomes=outcomes,
            upcoming_steps=remaining,
            no_gate=no_gate,
        )
        return action

    return "proceed"


# ---------------------------------------------------------------------------
# Main orchestration loop
# ---------------------------------------------------------------------------

def run_orchestrator(
    reporting_root: str,
    run_ids: Optional[list] = None,
    skip_ids: Optional[list] = None,
    dry_run: bool = False,
    continue_on_error: bool = False,
    load_env: bool = True,
    parallel_waves: bool = False,
    no_gate: bool = False,
    no_diag: bool = False,
    no_sentinel: bool = False,
    strict_config: bool = False,
    config_override: str = "",
    log_dir: str = "",
) -> dict:
    """Run the pipeline orchestrator.

    When ``parallel_waves`` is True (or ``"parallel_waves": true`` in config),
    independent steps are grouped by dependency depth and executed concurrently
    within each wave using a thread pool.  Steps in different waves still run
    sequentially in dependency order.

    When ``no_gate`` is True (or ``--no-gate`` CLI flag), all gate checkpoints
    are skipped and the pipeline runs end-to-end without pausing.

    When ``no_diag`` is True (or ``--no-diag`` CLI flag), the Claude-powered
    failure diagnostic agent is disabled.  By default, a Markdown diagnostic
    report is generated for any failed step using the Claude CLI.

    When ``no_sentinel`` is True (or ``--no-sentinel`` CLI flag), the config
    consistency sentinel is skipped.  By default it validates all cross-file
    references before any step runs and prints a report of discrepancies.

    When ``strict_config`` is True (or ``--strict-config`` CLI flag), the pipeline
    halts immediately if the config sentinel finds any ERROR or WARN findings.

    Returns a summary dict with keys: status, results, run_ts, log_path.
    """
    run_ts    = utc_now().strftime("%Y-%m-%d %H:%M:%S") + " UTC"
    cfg       = load_config(reporting_root, config_override)
    all_steps = cfg.get("steps", [])

    # Config consistency sentinel — validates all cross-file references before
    # any step executes.  Prints a report of discrepancies (ERROR/WARN/INFO).
    # With --strict-config, halts if any ERROR or WARN is found.
    sentinel_ok = _run_config_sentinel(
        cfg, reporting_root,
        strict_config=strict_config,
        no_sentinel=no_sentinel,
    )
    if not sentinel_ok:
        return {
            "status":  "failed",
            "message": "Config sentinel found blocking issues (--strict-config). Fix config and re-run.",
            "results": [],
            "run_ts":  run_ts,
        }

    # Config can permanently enable parallel mode; CLI flag takes precedence
    parallel_waves = parallel_waves or bool(cfg.get("parallel_waves", False))

    steps = select_steps(all_steps, run_ids, skip_ids)
    if not steps:
        return {
            "status":  "warning",
            "message": "No steps selected — nothing to run.  Check --run/--skip flags or enable steps in config.",
            "results": [],
            "run_ts":  run_ts,
        }

    template_vars = _make_template_vars(reporting_root)

    # Inject PYTHONPATH so every subprocess step can import cross-module
    # dependencies (shared_lib, jira_shared, ss_shared, …) without manual
    # sys.path manipulation.  Existing sys.path blocks in individual scripts
    # remain harmless for standalone invocations but are redundant here.
    pythonpath = _build_pythonpath(reporting_root)
    if pythonpath:
        os.environ["PYTHONPATH"] = pythonpath
        print(f"[orchestrator] PYTHONPATH set ({len(pythonpath.split(os.pathsep))} dirs)")

    # Force UTF-8 I/O for all child scripts so non-ASCII characters (arrows,
    # emoji, box-drawing) don't crash on Windows cp1252 consoles.
    os.environ["PYTHONUTF8"] = "1"

    # ── Wave assignment ────────────────────────────────────────────────────────
    # In sequential mode every step is its own single-item wave (preserves the
    # original execution order exactly).  In parallel mode, steps that share no
    # dependency relationship land in the same wave and run concurrently.
    if parallel_waves:
        wave_levels = _assign_wave_levels(steps)
        waves: dict = {}
        for step in steps:
            lvl = wave_levels.get(step["id"], 0)
            waves.setdefault(lvl, []).append(step)
        max_width = max(len(w) for w in waves.values()) if waves else 1
        print(f"[orchestrator] Parallel wave mode: {len(waves)} wave(s), "
              f"up to {max_width} concurrent step(s) per wave")
    else:
        # Each step gets its own numbered wave → sequential execution
        waves = {i: [s] for i, s in enumerate(steps)}

    outcomes: dict = {}   # {step_id: status_str}
    results:  list = []
    fatal            = False

    for wave_idx in sorted(waves.keys()):
        wave_steps = waves[wave_idx]

        # ── Dependency check ─────────────────────────────────────────────────
        # Partition this wave's steps into runnable vs. must-skip.
        runnable: list = []
        for step in wave_steps:
            step_id = step["id"]
            label   = step.get("label", step_id)
            can_run, skip_reason = check_dependencies(step, outcomes, continue_on_error)
            if not can_run:
                print(f"\n[orchestrator] SKIP  {label}  ({skip_reason})")
                skip_result = {
                    "id":         step_id,
                    "label":      label,
                    "status":     _SKIPPED,
                    "exit_code":  None,
                    "duration_s": 0.0,
                    "command":    "",
                    "message":    skip_reason,
                }
                outcomes[step_id] = _SKIPPED
                results.append(skip_result)
            else:
                runnable.append(step)

        if not runnable:
            continue

        # ── Manifest staleness warnings (before execution) ───────────────────
        if not dry_run:
            for step in runnable:
                label = step.get("label", step["id"])
                for w in check_dependency_manifests(step, outcomes, reporting_root, run_ts):
                    print(f"{_colour('  [manifest-warn]', _YELLOW)} {label}: {w}")

        # ── Execute ───────────────────────────────────────────────────────────
        run_in_parallel = parallel_waves and len(runnable) > 1

        if run_in_parallel:
            # Pre-load .env files synchronously to avoid os.environ race between threads
            n_env = _preload_wave_env_files(runnable, reporting_root)
            if n_env:
                print(f"  [wave] Pre-loaded {n_env} env var(s) before parallel launch")

            step_ids = [s["id"] for s in runnable]
            print(f"\n[orchestrator] WAVE ×{len(runnable)}  "
                  f"{'PLAN' if dry_run else 'RUN '}  steps: {', '.join(step_ids)}")

            # Run all steps in this wave concurrently.
            # Pass load_env=False because env files were already loaded above.
            wave_result_map: dict = {}
            with ThreadPoolExecutor(max_workers=len(runnable)) as pool:
                future_to_step = {
                    pool.submit(
                        run_step, step, reporting_root, template_vars, False, dry_run
                    ): step
                    for step in runnable
                }
                for future in as_completed(future_to_step):
                    step = future_to_step[future]
                    wave_result_map[step["id"]] = future.result()

            # Collect results in original wave order, write manifests, run diagnostics
            for step in runnable:
                step_id = step["id"]
                label   = step.get("label", step_id)
                result  = wave_result_map[step_id]
                outcomes[step_id] = result["status"]
                results.append(result)

                if not dry_run:
                    mpath = write_step_manifest(
                        step_id=step_id, label=label, run_ts=run_ts,
                        status=result["status"], duration_s=result["duration_s"],
                        reporting_root=reporting_root,
                    )
                    if result["status"] in (_OK, _SIGNAL):
                        print(f"  [manifest] {step_id}: {os.path.relpath(mpath, reporting_root)}")

                if result["status"] == _FAILED and not dry_run:
                    if not no_diag:
                        diag_path = run_failure_diagnostic(result, step, reporting_root)
                        if diag_path:
                            result["diag_report"] = diag_path
                    if not continue_on_error:
                        fatal = True

            if fatal:
                failed_ids = [s["id"] for s in runnable if wave_result_map[s["id"]]["status"] == _FAILED]
                print(f"\n[orchestrator] Wave had failure(s): {', '.join(failed_ids)} — halting.  "
                      "Use --continue-on-error to proceed past failures, or add signal_exit_codes "
                      "to the step config for expected non-zero exit codes.")
                break

            # Gate checkpoint — fires after wave if any wave step has gate_after=true
            gate_action = _check_wave_gate(wave_steps, outcomes, steps, dry_run, no_gate)
            if gate_action == "abort":
                print("[orchestrator] Pipeline aborted at gate checkpoint.")
                fatal = True
                break

        else:
            # Sequential single-step execution (parallel disabled, or wave has only one step)
            step    = runnable[0]
            step_id = step["id"]
            label   = step.get("label", step_id)

            print(f"\n[orchestrator] {'PLAN' if dry_run else 'RUN '}"
                  f"  step={step_id!r}  {label}")
            result = run_step(step, reporting_root, template_vars, load_env, dry_run)
            outcomes[step_id] = result["status"]
            results.append(result)

            if not dry_run:
                mpath = write_step_manifest(
                    step_id=step_id, label=label, run_ts=run_ts,
                    status=result["status"], duration_s=result["duration_s"],
                    reporting_root=reporting_root,
                )
                if result["status"] in (_OK, _SIGNAL):
                    print(f"  [manifest] Written: {os.path.relpath(mpath, reporting_root)}")

            if result["status"] == _FAILED and not dry_run:
                # Failure diagnostic — best-effort; never raises
                if not no_diag:
                    diag_path = run_failure_diagnostic(result, step, reporting_root)
                    if diag_path:
                        result["diag_report"] = diag_path
                if not continue_on_error:
                    fatal = True
                    print(f"\n[orchestrator] Step '{step_id}' FAILED — halting.  "
                          "Use --continue-on-error to proceed past failures, or add signal_exit_codes "
                          "to the step config for expected non-zero exit codes.")
                    break

            # Gate checkpoint — fires after sequential step if gate_after=true
            gate_action = _check_wave_gate([step], outcomes, steps, dry_run, no_gate)
            if gate_action == "abort":
                print("[orchestrator] Pipeline aborted at gate checkpoint.")
                fatal = True
                break

    # Summary
    print_summary(results, run_ts, dry_run)

    # Write log
    log_path = write_run_log(results, run_ts, reporting_root, log_dir, dry_run)
    print(f"[orchestrator] Run log: {log_path}")

    overall = "ok" if not fatal else "failed"
    if any(r["status"] == _FAILED for r in results):
        overall = "failed"
    if dry_run:
        overall = "dry_run"

    return {
        "status":   overall,
        "results":  results,
        "run_ts":   run_ts,
        "log_path": log_path,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "PI Enablement Lite — configurable multi-source pipeline orchestrator."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument(
        "--root",
        required=True,
        help="Absolute path to the Reporting/ directory.",
    )
    p.add_argument(
        "--run",
        default="",
        help="Comma-separated step IDs to run (whitelist). Default: all enabled steps.",
    )
    p.add_argument(
        "--skip",
        default="",
        help="Comma-separated step IDs to skip (blacklist).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print execution plan without running any steps.",
    )
    p.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Continue to later steps even if an earlier step fails.",
    )
    p.add_argument(
        "--no-env",
        action="store_true",
        help="Do not load .env files (environment variables must be pre-set).",
    )
    p.add_argument(
        "--parallel",
        action="store_true",
        help=(
            "Enable parallel wave execution.  Independent steps (no shared dependency) "
            "run concurrently within each wave.  Can also be set permanently via "
            "\"parallel_waves\": true in orchestrator_config.json."
        ),
    )
    p.add_argument(
        "--no-gate",
        action="store_true",
        help=(
            "Skip all human gate checkpoints — the pipeline runs end-to-end without pausing.  "
            "Gates also auto-skip when stdin is not a TTY (CI / batch mode)."
        ),
    )
    p.add_argument(
        "--no-diag",
        action="store_true",
        help=(
            "Disable the Claude-powered failure diagnostic agent.  By default, a Markdown "
            "diagnostic report is generated for any failed step using the Claude CLI."
        ),
    )
    p.add_argument(
        "--no-sentinel",
        action="store_true",
        help=(
            "Skip the config consistency sentinel.  By default, cross-file references in "
            "orchestrator_config.json are validated before any step runs."
        ),
    )
    p.add_argument(
        "--strict-config",
        action="store_true",
        help=(
            "Treat config sentinel WARN findings as blocking errors.  The pipeline halts "
            "immediately if any ERROR or WARN is found.  Implies --no-sentinel is not set."
        ),
    )
    p.add_argument(
        "--config",
        default="",
        help="Path to an alternative orchestrator_config.json.",
    )
    p.add_argument(
        "--log-dir",
        default="",
        help="Directory for run log JSON files (default: orchestrator/logs/).",
    )
    return p


def main(argv=None) -> int:
    parser = _build_parser()
    args   = parser.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[orchestrator] ERROR: --root not found: {root}", file=sys.stderr)
        return 1

    run_ids  = [x.strip() for x in args.run.split(",")  if x.strip()] or None
    skip_ids = [x.strip() for x in args.skip.split(",") if x.strip()] or None

    result = run_orchestrator(
        reporting_root=root,
        run_ids=run_ids,
        skip_ids=skip_ids,
        dry_run=args.dry_run,
        continue_on_error=args.continue_on_error,
        load_env=not args.no_env,
        parallel_waves=args.parallel,
        no_gate=args.no_gate,
        no_diag=args.no_diag,
        no_sentinel=args.no_sentinel,
        strict_config=args.strict_config,
        config_override=args.config,
        log_dir=args.log_dir,
    )

    status = result.get("status", "unknown")
    if status in ("ok", "dry_run"):
        return 0
    # "warning" or "failed"
    if status == "warning":
        print(f"[orchestrator] WARNING: {result.get('message','')}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
