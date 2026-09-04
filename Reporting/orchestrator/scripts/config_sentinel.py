"""config_sentinel.py — Config consistency validator for PI Enablement Lite.

Validates orchestrator_config.json and related platform config files at pipeline
startup, catching misconfigurations that would cause runtime failures or produce
silently incorrect results.  Checks run *before* any step executes so operators
can catch broken paths, stale IDs, and dependency graph errors without waiting
for a step to fail mid-run.

Finding severities
------------------
  ERROR   Would cause a runtime failure if not fixed.
  WARN    Likely misconfiguration; pipeline may still run but produce wrong results.
  INFO    Informational note; no action required.

Checks performed
----------------
  duplicate_step_id     (ERROR)  Two or more steps share the same ``id``.
  empty_script          (WARN)   An enabled step has no ``script`` field.
  missing_script        (ERROR)  An enabled step's script file does not exist.
  broken_depends_on     (ERROR)  A ``depends_on`` entry references an unknown step ID.
  circular_dependency   (ERROR)  A cycle exists in the ``depends_on`` graph.
  duplicate_order       (WARN)   Two enabled steps share the same ``order`` value.
  missing_env_file      (WARN)   An ``env_file`` path resolves to a missing file.
  disabled_dependency   (INFO)   An enabled step depends on a disabled step.
  missing_ai_task       (WARN)   ``ai_models.json`` is missing an expected task name.
  invalid_ai_config     (WARN)   ``ai_models.json`` is present but unreadable/invalid.
  missing_ai_config     (WARN)   ``shared/config/ai_models.json`` does not exist.
  missing_chat_config   (WARN)   ``platform_server/config/chat_config.json`` not found.
  invalid_chat_config   (WARN)   Chat config exists but has invalid JSON/schema.

Usage (standalone CLI)
----------------------
    python config_sentinel.py --root <path-to-Reporting/>
    python config_sentinel.py --root <path-to-Reporting/> --exit-code
    python config_sentinel.py --root <path-to-Reporting/> --strict

Flags
-----
  --root        Path to the Reporting/ root directory (required).
  --config      Path to an alternative orchestrator_config.json (optional).
  --exit-code   Exit with code 1 if any ERRORs are found (implies --strict treats
                WARNs as blocking too — combine with --strict for that).
  --strict      Treat WARN findings as blocking (exit 1 on any WARN or ERROR).
  --quiet       Suppress INFO findings from output.
"""

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf-8", buffering=1)

_SCRIPTS_DIR = Path(__file__).resolve().parent
_SHARED_SCRIPTS_DIR = _SCRIPTS_DIR.parents[1] / "shared" / "scripts"
if str(_SHARED_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SHARED_SCRIPTS_DIR))

from env_loader import candidate_env_paths  # noqa: E402

# ---------------------------------------------------------------------------
# Finding type
# ---------------------------------------------------------------------------

@dataclass
class Finding:
    """One sentinel finding."""

    severity: str   # "ERROR", "WARN", "INFO"
    check:    str   # short slug, e.g. "missing_script"
    step_id:  str   # step id or "" for config-level findings
    message:  str

    def __str__(self) -> str:
        loc = f"[{self.step_id}]" if self.step_id else "[config]"
        return f"{self.severity:<5}  {loc:<22}  {self.message}"


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def _check_duplicate_ids(steps: list) -> list:
    """ERROR when two steps share the same ``id``."""
    findings = []
    seen: dict = {}
    for step in steps:
        sid = step.get("id", "")
        if sid in seen:
            findings.append(Finding(
                severity="ERROR",
                check="duplicate_step_id",
                step_id=sid,
                message=f"Step ID '{sid}' appears more than once in the config.",
            ))
        else:
            seen[sid] = True
    return findings


def _check_empty_scripts(steps: list) -> list:
    """WARN when an enabled step has no ``script`` field."""
    findings = []
    for step in steps:
        if not step.get("enabled", True):
            continue
        if not step.get("script", "").strip():
            sid = step.get("id", "?")
            findings.append(Finding(
                severity="WARN",
                check="empty_script",
                step_id=sid,
                message="Enabled step has no 'script' field — it will never execute.",
            ))
    return findings


def _check_missing_scripts(steps: list, reporting_root: str) -> list:
    """ERROR when an enabled step's ``script`` file does not exist on disk."""
    findings = []
    for step in steps:
        if not step.get("enabled", True):
            continue
        script_rel = step.get("script", "").strip()
        if not script_rel:
            continue  # empty_script check covers this
        script_abs = os.path.normpath(os.path.join(reporting_root, script_rel))
        if not os.path.isfile(script_abs):
            findings.append(Finding(
                severity="ERROR",
                check="missing_script",
                step_id=step.get("id", "?"),
                message=f"Script not found on disk: {script_rel}",
            ))
    return findings


def _check_broken_depends_on(steps: list) -> list:
    """ERROR when a ``depends_on`` entry references an ID not defined anywhere."""
    all_ids = {s.get("id", "") for s in steps}
    findings = []
    for step in steps:
        sid = step.get("id", "?")
        for dep in step.get("depends_on", []):
            if dep not in all_ids:
                findings.append(Finding(
                    severity="ERROR",
                    check="broken_depends_on",
                    step_id=sid,
                    message=(
                        f"depends_on references '{dep}' which is not defined "
                        "as any step ID in the config."
                    ),
                ))
    return findings


def _check_circular_dependencies(steps: list) -> list:
    """ERROR when a cycle exists in the ``depends_on`` graph.

    Uses three-colour DFS (white / gray / black) to detect back-edges.
    Only considers IDs that exist in the current step list — external refs
    (disabled steps removed from ``steps``) are ignored.
    """
    findings = []
    id_to_step = {s["id"]: s for s in steps if "id" in s}

    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict = {sid: WHITE for sid in id_to_step}
    _reported: set = set()  # avoid duplicate cycle findings for same root

    def _dfs(sid: str, path: list) -> list | None:
        color[sid] = GRAY
        step = id_to_step.get(sid)
        if step is None:
            color[sid] = BLACK
            return None
        for dep in step.get("depends_on", []):
            if dep not in color:
                continue  # external / disabled dep — skip
            if color[dep] == GRAY:
                # Back-edge found — slice the cycle portion of the path
                idx = path.index(dep) if dep in path else 0
                return path[idx:] + [dep]
            if color[dep] == WHITE:
                result = _dfs(dep, path + [dep])
                if result:
                    return result
        color[sid] = BLACK
        return None

    for sid in list(id_to_step):
        if color[sid] == WHITE:
            cycle = _dfs(sid, [sid])
            if cycle:
                cycle_key = "→".join(cycle)
                if cycle_key not in _reported:
                    _reported.add(cycle_key)
                    findings.append(Finding(
                        severity="ERROR",
                        check="circular_dependency",
                        step_id=sid,
                        message=f"Circular dependency detected: {' → '.join(cycle)}",
                    ))

    return findings


def _check_duplicate_orders(steps: list) -> list:
    """WARN when two enabled steps share the same ``order`` value."""
    findings = []
    seen_orders: dict = {}  # order_value → first step_id
    for step in steps:
        if not step.get("enabled", True):
            continue
        order = step.get("order")
        if order is None:
            continue
        sid = step.get("id", "?")
        if order in seen_orders:
            findings.append(Finding(
                severity="WARN",
                check="duplicate_order",
                step_id=sid,
                message=(
                    f"Enabled step order={order} conflicts with step '{seen_orders[order]}'. "
                    "Steps with identical order values have non-deterministic sort priority."
                ),
            ))
        else:
            seen_orders[order] = sid
    return findings


def _check_missing_env_files(steps: list, reporting_root: str) -> list:
    """WARN when an ``env_file`` is specified but the file does not exist."""
    findings = []
    seen: set = set()
    for step in steps:
        env_file = step.get("env_file", "").strip()
        if not env_file or env_file in seen:
            continue
        seen.add(env_file)
        env_abs = os.path.normpath(os.path.join(reporting_root, env_file))
        if os.path.isfile(env_abs):
            continue
        if Path(env_file).name == ".env":
            shared_candidates = candidate_env_paths(Path(reporting_root))
            if any(path.is_file() for path in shared_candidates):
                continue
        if not os.path.isfile(env_abs):
            findings.append(Finding(
                severity="WARN",
                check="missing_env_file",
                step_id=step.get("id", "?"),
                message=f"env_file not found on disk: {env_file}",
            ))
    return findings


def _check_disabled_dependencies(steps: list) -> list:
    """INFO when an enabled step depends on a disabled step.

    This is legal — the step assumes its dependency's data already exists
    on disk from a previous run — but it is flagged as informational in case
    the dependency was disabled unintentionally.
    """
    findings = []
    disabled_ids = {
        s["id"] for s in steps
        if not s.get("enabled", True) and "id" in s
    }
    for step in steps:
        if not step.get("enabled", True):
            continue
        sid = step.get("id", "?")
        for dep in step.get("depends_on", []):
            if dep in disabled_ids:
                findings.append(Finding(
                    severity="INFO",
                    check="disabled_dependency",
                    step_id=sid,
                    message=(
                        f"Depends on disabled step '{dep}'. Step assumes "
                        f"'{dep}' data already exists on disk from a prior run."
                    ),
                ))
    return findings


# Expected task names that should be defined in ai_models.json
_EXPECTED_AI_TASKS = frozenset({
    "extraction",
    "brief_generation",
    "escalation_scoring",
    "per_release_insight",
})


def _check_ai_models_config(reporting_root: str) -> list:
    """WARN when ``shared/config/ai_models.json`` is missing or incomplete."""
    findings = []
    ai_cfg_path = os.path.normpath(
        os.path.join(reporting_root, "shared", "config", "ai_models.json")
    )

    if not os.path.isfile(ai_cfg_path):
        findings.append(Finding(
            severity="WARN",
            check="missing_ai_config",
            step_id="",
            message=(
                "shared/config/ai_models.json not found — AI scripts will use "
                "hardcoded model defaults."
            ),
        ))
        return findings

    try:
        with open(ai_cfg_path, encoding="utf-8-sig") as fh:
            ai_cfg = json.load(fh)
    except (json.JSONDecodeError, OSError) as exc:
        findings.append(Finding(
            severity="WARN",
            check="invalid_ai_config",
            step_id="",
            message=f"shared/config/ai_models.json is unreadable or invalid JSON: {exc}",
        ))
        return findings

    defined_tasks = set(ai_cfg.get("tasks", {}).keys())
    for task in sorted(_EXPECTED_AI_TASKS - defined_tasks):
        findings.append(Finding(
            severity="WARN",
            check="missing_ai_task",
            step_id="",
            message=(
                f"ai_models.json is missing expected task '{task}' — "
                "scripts requesting this task will fall back to Haiku."
            ),
        ))

    return findings


def _check_chat_config(reporting_root: str) -> list:
    """WARN when platform_server chat config is missing or invalid."""
    findings = []
    chat_cfg_path = os.path.normpath(
        os.path.join(reporting_root, "platform_server", "config", "chat_config.json")
    )
    if not os.path.isfile(chat_cfg_path):
        findings.append(Finding(
            severity="WARN",
            check="missing_chat_config",
            step_id="",
            message="platform_server/config/chat_config.json not found — platform chat will be disabled.",
        ))
        return findings

    try:
        with open(chat_cfg_path, encoding="utf-8-sig") as fh:
            chat_cfg = json.load(fh)
    except (json.JSONDecodeError, OSError) as exc:
        findings.append(Finding(
            severity="WARN",
            check="invalid_chat_config",
            step_id="",
            message=f"chat_config.json is unreadable or invalid JSON: {exc}",
        ))
        return findings

    schema_ok = (
        isinstance(chat_cfg, dict)
        and isinstance(chat_cfg.get("enabled"), bool)
        and isinstance(chat_cfg.get("allowed_data_domains"), list)
        and all(isinstance(x, str) and x.strip() for x in chat_cfg.get("allowed_data_domains", []))
        and isinstance(chat_cfg.get("response_style"), str)
        and bool(chat_cfg.get("response_style", "").strip())
        and isinstance(chat_cfg.get("max_context_rows"), int)
        and chat_cfg.get("max_context_rows", 0) > 0
        and isinstance(chat_cfg.get("max_turns"), int)
        and chat_cfg.get("max_turns", 0) > 0
        and (
            "system_prompt_template" not in chat_cfg
            or isinstance(chat_cfg.get("system_prompt_template"), str)
        )
        and (
            "freshness" not in chat_cfg
            or (
                isinstance(chat_cfg.get("freshness"), dict)
                and (
                    "enforce" not in chat_cfg["freshness"]
                    or isinstance(chat_cfg["freshness"].get("enforce"), bool)
                )
                and (
                    "max_age_hours" not in chat_cfg["freshness"]
                    or (
                        isinstance(chat_cfg["freshness"].get("max_age_hours"), (int, float))
                        and chat_cfg["freshness"].get("max_age_hours") > 0
                    )
                )
                and (
                    "block_on_parse_failure" not in chat_cfg["freshness"]
                    or isinstance(chat_cfg["freshness"].get("block_on_parse_failure"), bool)
                )
            )
        )
    )
    if not schema_ok:
        findings.append(Finding(
            severity="WARN",
            check="invalid_chat_config",
            step_id="",
            message=(
                "chat_config.json failed basic schema checks "
                "(enabled[bool], allowed_data_domains[list[str]], response_style[str], "
                "max_context_rows[int>0], max_turns[int>0], "
                "freshness.{enforce[bool], max_age_hours[number>0], block_on_parse_failure[bool]})."
            ),
        ))
    return findings


# ---------------------------------------------------------------------------
# Main validator
# ---------------------------------------------------------------------------

_SEVERITY_ORDER = {"ERROR": 0, "WARN": 1, "INFO": 2}


def validate_orchestrator_config(cfg: dict, reporting_root: str) -> list:
    """Run all consistency checks against ``cfg`` (loaded orchestrator config dict).

    Returns a list of :class:`Finding` objects sorted ERROR → WARN → INFO.
    Findings within each severity tier are in check-function order.
    Never raises — all errors are caught and converted to findings.
    """
    steps = cfg.get("steps", [])
    findings: list = []

    findings += _check_duplicate_ids(steps)
    findings += _check_empty_scripts(steps)
    findings += _check_missing_scripts(steps, reporting_root)
    findings += _check_broken_depends_on(steps)
    findings += _check_circular_dependencies(steps)
    findings += _check_duplicate_orders(steps)
    findings += _check_missing_env_files(steps, reporting_root)
    findings += _check_disabled_dependencies(steps)
    findings += _check_ai_models_config(reporting_root)
    findings += _check_chat_config(reporting_root)

    findings.sort(key=lambda f: _SEVERITY_ORDER.get(f.severity, 9))
    return findings


# ---------------------------------------------------------------------------
# Report printer
# ---------------------------------------------------------------------------

def print_sentinel_report(
    findings: list,
    quiet: bool = False,
) -> None:
    """Print a formatted sentinel report to stdout.

    ``quiet=True`` suppresses INFO findings from the output.
    """
    visible = [f for f in findings if not (quiet and f.severity == "INFO")]
    errors  = [f for f in findings if f.severity == "ERROR"]
    warns   = [f for f in findings if f.severity == "WARN"]
    infos   = [f for f in findings if f.severity == "INFO"]

    is_tty = sys.stdout.isatty()

    _RED   = "\033[91m" if is_tty else ""
    _YELL  = "\033[93m" if is_tty else ""
    _CYAN  = "\033[96m" if is_tty else ""
    _BOLD  = "\033[1m"  if is_tty else ""
    _RESET = "\033[0m"  if is_tty else ""

    if not visible:
        print(f"[sentinel] {_BOLD}✓{_RESET} All config checks passed — no issues found.")
        return

    width = 72
    print()
    print("=" * width)
    print(f"  {_BOLD}Config Sentinel Report{_RESET}")
    print("=" * width)

    for f in visible:
        if f.severity == "ERROR":
            sev = f"{_RED}ERROR{_RESET}"
        elif f.severity == "WARN":
            sev = f"{_YELL}WARN {_RESET}"
        else:
            sev = f"{_CYAN}INFO {_RESET}"
        loc = f"[{f.step_id}]" if f.step_id else "[config]"
        print(f"  {sev}  {loc:<22}  {f.message}")

    print("=" * width)
    parts = []
    if errors:
        parts.append(f"{_RED}{len(errors)} ERROR(s){_RESET}")
    if warns:
        parts.append(f"{_YELL}{len(warns)} WARNING(s){_RESET}")
    if infos and not quiet:
        parts.append(f"{_CYAN}{len(infos)} INFO(s){_RESET}")
    print(f"  {', '.join(parts)}")
    print()


# ---------------------------------------------------------------------------
# Standalone CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="PI Enablement Lite — config consistency sentinel.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument(
        "--root",
        required=True,
        help="Path to the Reporting/ root directory.",
    )
    p.add_argument(
        "--config",
        default="",
        help="Path to an alternative orchestrator_config.json (optional).",
    )
    p.add_argument(
        "--exit-code",
        action="store_true",
        help="Exit with code 1 if any ERROR findings are found.",
    )
    p.add_argument(
        "--strict",
        action="store_true",
        help="Treat WARN findings as blocking; exit 1 on any ERROR or WARN.",
    )
    p.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress INFO findings from output.",
    )
    return p


def main(argv=None) -> int:
    p = _build_parser()
    args = p.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[sentinel] ERROR: --root not found: {root}", file=sys.stderr)
        return 1

    # Load config
    if args.config and os.path.isfile(args.config):
        cfg_path = args.config
    else:
        cfg_path = os.path.join(root, "orchestrator", "config", "orchestrator_config.json")

    if not os.path.isfile(cfg_path):
        print(f"[sentinel] ERROR: Config not found: {cfg_path}", file=sys.stderr)
        return 1

    try:
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[sentinel] ERROR: Cannot read config: {exc}", file=sys.stderr)
        return 1

    findings = validate_orchestrator_config(cfg, root)
    print_sentinel_report(findings, quiet=args.quiet)

    if args.strict:
        if any(f.severity in ("ERROR", "WARN") for f in findings):
            return 1
    elif args.exit_code:
        if any(f.severity == "ERROR" for f in findings):
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
