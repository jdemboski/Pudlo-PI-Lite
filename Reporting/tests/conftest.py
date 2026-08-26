"""conftest.py — Pytest configuration for PI Enablement Lite tests.

Adds all scripts directories to sys.path so tests can import any module
without manual path manipulation.  This mirrors what the orchestrator does
via PYTHONPATH injection at runtime.
"""

import sys
from pathlib import Path

# Reporting/ root is two levels above this conftest.py (tests/conftest.py)
_REPORTING_ROOT = Path(__file__).resolve().parent.parent

_SCRIPTS_DIRS = [
    _REPORTING_ROOT / "shared"          / "scripts",
    _REPORTING_ROOT / "JIRA"            / "scripts",
    _REPORTING_ROOT / "Smartsheet"      / "scripts",
    _REPORTING_ROOT / "cross_source"    / "scripts",
    _REPORTING_ROOT / "exec_report"     / "scripts",
    _REPORTING_ROOT / "orchestrator"    / "scripts",
    _REPORTING_ROOT / "program_ops"     / "scripts",   # ← program ops signal assembly
    _REPORTING_ROOT / "meeting_minutes" / "scripts",   # ← meeting minutes pipeline
]

for _p in _SCRIPTS_DIRS:
    _s = str(_p)
    if _p.is_dir() and _s not in sys.path:
        sys.path.insert(0, _s)
