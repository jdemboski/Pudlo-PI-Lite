# tests/test_ai_cost_summary.py
"""Unit tests for ai_cost_summary.py — ceiling status and exit code logic.

Coverage
--------
TestBuildSummary       — _build_summary ceiling thresholds (4 tests)
TestMainExitCode       — main() exit code 0/2 based on ceiling_status (3 tests)
                                             Total = 7
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

_TESTS_DIR = Path(__file__).parent
_REPORTING_ROOT = _TESTS_DIR.parent

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))

from ai_cost_summary import _build_summary  # noqa: E402

# ===========================================================================
# TestBuildSummary — ceiling threshold logic
# ===========================================================================

class TestBuildSummary:

    def _make_rows(self, cost: float, n: int = 2) -> list:
        """Minimal rows: n rows, cost shared equally, spanning >1 day."""
        from datetime import datetime, timedelta, timezone
        base = datetime(2026, 8, 1, tzinfo=timezone.utc)
        rows = []
        per = cost / n
        for i in range(n):
            ts = (base + timedelta(days=i)).isoformat()
            rows.append({
                "task": "meeting_minutes_extraction",
                "model": "claude-haiku-4-5-20251001",
                "call_method": "sdk",
                "input_tokens": 1000,
                "output_tokens": 500,
                "cache_creation_tokens": 0,
                "cache_read_tokens": 0,
                "cost": per,
                "run_id": "run-001",
                "created_at": ts,
            })
        return rows

    def test_build_summary_no_rows_returns_green(self):
        result = _build_summary([], ceiling=75.0)
        assert result["ceiling_status"] == "green"
        assert result["projected_monthly_usd"] == 0.0
        assert result["total_cost"] == 0.0

    def test_build_summary_green_below_75pct(self):
        # Spend that projects to $50/mo against $75 ceiling = 66% → green
        rows = self._make_rows(cost=50 / 30)  # 2 rows over 1 day → projected = (cost/1)*30
        result = _build_summary(rows, ceiling=75.0)
        assert result["ceiling_status"] == "green"

    def test_build_summary_amber_at_75_to_99pct(self):
        # Need projected >= 75% of ceiling but < 100%
        # ceiling=100, target projected ~80/mo
        # rows span 1 day, total = 80/30 → projected = (80/30/1)*30 = 80
        rows = self._make_rows(cost=80 / 30, n=2)
        result = _build_summary(rows, ceiling=100.0)
        assert result["ceiling_status"] == "amber"

    def test_build_summary_red_at_or_above_ceiling(self):
        # ceiling=50, projected=60 → 120% → red
        rows = self._make_rows(cost=60 / 30, n=2)
        result = _build_summary(rows, ceiling=50.0)
        assert result["ceiling_status"] == "red"


# ===========================================================================
# TestMainExitCode — exit code emitted by main()
# ===========================================================================

class TestMainExitCode:
    """Patch DB, config, and _write_html to isolate exit code logic.

    Uses tempfile.mkdtemp() instead of the tmp_path fixture because
    pytest's tmp_path is blocked by access permissions in this environment.
    """

    def _run_main(self, ceiling_status: str, monkeypatch) -> int:
        """Run main() with a patched payload that has the given ceiling_status."""
        import ai_cost_summary as acs
        import shared_lib

        tmpdir = Path(tempfile.mkdtemp())
        try:
            fake_payload = {
                "ceiling_status": ceiling_status,
                "projected_monthly_usd": {"green": 30.0, "amber": 80.0, "red": 120.0}[ceiling_status],
                "total_cost": 1.0,
                "cache_hit_rate": 0.5,
                "last_run": {"total_cost": 0.0, "calls": 0, "fallback_count": 0, "fallback_steps": []},
                "fallback_count": 0,
                "fallback_steps": [],
                "by_task": {},
                "generated_at": "2026-08-24T00:00:00Z",
            }

            # Patch _find_root to return tmpdir
            monkeypatch.setattr(acs, "_find_root", lambda start: tmpdir)

            # Write minimal config
            cfg_path = tmpdir / "shared" / "config"
            cfg_path.mkdir(parents=True, exist_ok=True)
            (cfg_path / "ai_models.json").write_text(
                json.dumps({"monthly_budget_usd": 100.0}), encoding="utf-8"
            )

            # Patch DB and summary builders to return controlled payload
            fake_conn = MagicMock()
            monkeypatch.setattr(acs, "_query_summary", lambda conn, days=30: [])
            monkeypatch.setattr(acs, "_build_summary", lambda rows, ceiling: fake_payload)
            monkeypatch.setattr(acs, "_last_run_summary", lambda conn: fake_payload["last_run"])
            monkeypatch.setattr(acs, "_write_html", lambda payload, out, sd: None)
            monkeypatch.setattr(shared_lib, "open_db", lambda path: fake_conn)
            monkeypatch.setattr(shared_lib, "utc_now",
                                lambda: MagicMock(isoformat=lambda: "2026-08-24T00:00:00Z"))

            # Create outputs dir
            (tmpdir / "shared" / "outputs").mkdir(parents=True, exist_ok=True)

            return acs.main(["--root", str(tmpdir)])
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_main_returns_0_when_green(self, monkeypatch):
        code = self._run_main("green", monkeypatch)
        assert code == 0

    def test_main_returns_0_when_amber(self, monkeypatch):
        """Amber is a warning print only; exit 0 — not a pipeline block."""
        code = self._run_main("amber", monkeypatch)
        assert code == 0

    def test_main_returns_2_when_red(self, monkeypatch):
        """Red ceiling breach must exit 2 (SIGNAL to orchestrator)."""
        code = self._run_main("red", monkeypatch)
        assert code == 2
