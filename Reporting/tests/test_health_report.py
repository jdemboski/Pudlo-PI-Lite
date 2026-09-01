"""test_health_report.py — Unit tests for health_report.py (Task 7).

Covers:
  1. _compute_window — correct tuple with cycle_id == window_end
  2. _is_cycle_due   — all frequency branches + first-run
  3. collect_gated_fields — red_rag_change flag format
  4. generate()       — mocked submodules; DB rows, JSON, HTML written; exit codes
  5. --cycle-check    — exits 0 silently when not due
  6. --dry-run        — no files written

Note: Uses tempfile.mkdtemp() instead of pytest's tmp_path fixture because
pytest's tmp_path is blocked by access permissions in this environment.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

# ---------------------------------------------------------------------------
# Import path bootstrap
# ---------------------------------------------------------------------------
_TESTS_DIR = Path(__file__).parent
_HR_SCRIPTS = _TESTS_DIR.parent / "health_report" / "scripts"
_SHARED_SCRIPTS = _TESTS_DIR.parent / "shared" / "scripts"

for _p in [str(_HR_SCRIPTS), str(_SHARED_SCRIPTS)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

import health_report as hr  # noqa: E402
from health_report import (  # noqa: E402
    _compute_window,
    _is_cycle_due,
    collect_gated_fields,
    generate,
    main,
)

# ---------------------------------------------------------------------------
# Shared DDL for in-memory / on-disk DB (health_report tables only)
# ---------------------------------------------------------------------------

_DDL = """
CREATE TABLE IF NOT EXISTS health_report_cycle (
  cycle_id        TEXT PRIMARY KEY,
  generated_utc   TEXT NOT NULL,
  window_start    TEXT NOT NULL,
  window_end      TEXT NOT NULL,
  payload_path    TEXT,
  html_path       TEXT,
  status          TEXT NOT NULL DEFAULT 'draft',
  config_snapshot TEXT
);

CREATE TABLE IF NOT EXISTS health_report_section (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  cycle_id        TEXT NOT NULL REFERENCES health_report_cycle(cycle_id),
  section_id      TEXT NOT NULL,
  section_label   TEXT,
  section_payload TEXT,
  generated_utc   TEXT,
  review_status   TEXT NOT NULL DEFAULT 'pending',
  review_notes    TEXT,
  UNIQUE(cycle_id, section_id)
);

CREATE TABLE IF NOT EXISTS health_report_milestone_snapshot (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  cycle_id        TEXT NOT NULL,
  section_id      TEXT NOT NULL,
  milestone_label TEXT NOT NULL,
  planned_start   TEXT,
  planned_end     TEXT,
  actual_end      TEXT,
  rag_flag        TEXT,
  ipp_status      TEXT,
  UNIQUE(cycle_id, section_id, milestone_label)
);
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_root() -> Path:
    """Return a temporary Reporting/ root with DB and config dirs pre-created.

    DB lives at root/shared/db/reporting.db.
    get_db_path() is called with root/health_report (a sub-dir of Reporting/),
    so it resolves as dirname(root/health_report) / shared/db/reporting.db
    = root/shared/db/reporting.db. Matches the actual filesystem layout.
    """
    root = Path(tempfile.mkdtemp()) / "Reporting"
    (root / "health_report" / "config").mkdir(parents=True)
    (root / "shared" / "db").mkdir(parents=True)
    return root


def _write_config(root: Path, cfg: dict) -> None:
    cfg_path = root / "health_report" / "config" / "health_report_config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _init_db(root: Path) -> str:
    """Create the DB with health_report tables; return db_path string."""
    db_path = str(root / "shared" / "db" / "reporting.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(_DDL)
    conn.close()
    return db_path


def _minimal_cfg(
    window_days: int = 14,
    frequency: str = "biweekly",
    last_cycle_date=None,
) -> dict:
    return {
        "program": {"name": "Test Program", "client": "tc", "account": "ta"},
        "cadence": {
            "frequency": frequency,
            "window_days": window_days,
            "last_cycle_date": last_cycle_date,
        },
        "sections": [
            {
                "id": "sec_alpha",
                "label": "Alpha Section",
                "enabled": True,
                "jira_fix_versions": [],
                "ipp_release_filter": [],
                "ipp_team_filter": [],
            }
        ],
    }


def _make_authored(
    section_id: str = "sec_alpha",
    section_label: str = "Alpha Section",
    data_flags: list | None = None,
) -> dict:
    return {
        "section_id": section_id,
        "section_label": section_label,
        "top_focus_areas": ["Focus area one"],
        "accomplished": ["Completed task A"],
        "planned": ["Will do task B"],
        "raid_narratives": [],
        "track_rag": "G",
        "milestones": [],
        "raids": [],
        "data_flags": data_flags if data_flags is not None else [],
        "authored": False,
    }


def _make_exec_summary(gated_fields: list | None = None) -> dict:
    return {
        "key_things_to_know": [],
        "program_narrative": "Narrative text.",
        "key_takeaways": ["Takeaway one"],
        "gated_fields": gated_fields if gated_fields is not None else [],
        "authored": False,
    }


def _make_section_data() -> dict:
    return {
        "section_id": "sec_alpha",
        "section_label": "Alpha Section",
        "milestones": [],
        "track_rag": "G",
        "raids": [],
        "accomplished": [],
        "planned": [],
        "prior_delta": {},
        "data_flags": [],
    }


# ===========================================================================
# 1. _compute_window
# ===========================================================================

class TestComputeWindow:
    def test_cycle_id_equals_window_end(self):
        cfg = _minimal_cfg(window_days=14)
        cycle_id, window_start, window_end = _compute_window(cfg)
        assert cycle_id == window_end

    def test_window_end_is_today(self):
        cfg = _minimal_cfg(window_days=14)
        _cycle_id, _window_start, window_end = _compute_window(cfg)
        assert window_end == date.today().isoformat()

    def test_window_start_is_14_days_before_window_end(self):
        cfg = _minimal_cfg(window_days=14)
        _cycle_id, window_start, window_end = _compute_window(cfg)
        expected_start = (date.today() - timedelta(days=14)).isoformat()
        assert window_start == expected_start

    def test_window_start_uses_config_window_days(self):
        cfg = _minimal_cfg(window_days=7)
        _cycle_id, window_start, window_end = _compute_window(cfg)
        expected_start = (date.today() - timedelta(days=7)).isoformat()
        assert window_start == expected_start

    def test_returns_iso_date_strings(self):
        cfg = _minimal_cfg()
        cycle_id, window_start, window_end = _compute_window(cfg)
        # Verify each is a parseable ISO date (YYYY-MM-DD)
        date.fromisoformat(cycle_id)
        date.fromisoformat(window_start)
        date.fromisoformat(window_end)


# ===========================================================================
# 2. _is_cycle_due
# ===========================================================================

class TestIsCycleDue:
    def test_none_last_cycle_date_returns_true(self):
        cfg = _minimal_cfg(last_cycle_date=None)
        assert _is_cycle_due(cfg) is True

    def test_biweekly_13_days_ago_returns_false(self):
        last = (date.today() - timedelta(days=13)).isoformat()
        cfg = _minimal_cfg(frequency="biweekly", last_cycle_date=last)
        assert _is_cycle_due(cfg) is False

    def test_biweekly_14_days_ago_returns_true(self):
        last = (date.today() - timedelta(days=14)).isoformat()
        cfg = _minimal_cfg(frequency="biweekly", last_cycle_date=last)
        assert _is_cycle_due(cfg) is True

    def test_biweekly_15_days_ago_returns_true(self):
        last = (date.today() - timedelta(days=15)).isoformat()
        cfg = _minimal_cfg(frequency="biweekly", last_cycle_date=last)
        assert _is_cycle_due(cfg) is True

    def test_weekly_6_days_ago_returns_false(self):
        last = (date.today() - timedelta(days=6)).isoformat()
        cfg = _minimal_cfg(frequency="weekly", last_cycle_date=last)
        assert _is_cycle_due(cfg) is False

    def test_weekly_7_days_ago_returns_true(self):
        last = (date.today() - timedelta(days=7)).isoformat()
        cfg = _minimal_cfg(frequency="weekly", last_cycle_date=last)
        assert _is_cycle_due(cfg) is True

    def test_monthly_same_month_returns_false(self):
        today = date.today()
        same_month = today.replace(day=1).isoformat()
        cfg = _minimal_cfg(frequency="monthly", last_cycle_date=same_month)
        assert _is_cycle_due(cfg) is False

    def test_monthly_prior_month_returns_true(self):
        today = date.today()
        if today.month == 1:
            prior = today.replace(year=today.year - 1, month=12, day=1)
        else:
            prior = today.replace(month=today.month - 1, day=1)
        cfg = _minimal_cfg(frequency="monthly", last_cycle_date=prior.isoformat())
        assert _is_cycle_due(cfg) is True

    def test_unknown_frequency_returns_true(self):
        last = date.today().isoformat()
        cfg = _minimal_cfg(frequency="unknown_freq", last_cycle_date=last)
        assert _is_cycle_due(cfg) is True

    def test_unparseable_last_cycle_date_returns_true(self):
        cfg = _minimal_cfg(last_cycle_date="not-a-date")
        assert _is_cycle_due(cfg) is True


# ===========================================================================
# 3. collect_gated_fields
# ===========================================================================

class TestCollectGatedFields:
    def test_empty_sections_and_exec_returns_empty(self):
        result = collect_gated_fields([], _make_exec_summary())
        assert result == []

    def test_red_rag_change_flag_formatted_correctly(self):
        sections = [_make_authored(section_id="sec_alpha", data_flags=["red_rag_change"])]
        result = collect_gated_fields(sections, _make_exec_summary())
        assert "red_rag_change:sec_alpha" in result

    def test_multiple_sections_with_red_rag(self):
        sections = [
            _make_authored(section_id="sec_a", data_flags=["red_rag_change"]),
            _make_authored(section_id="sec_b", data_flags=["red_rag_change"]),
        ]
        result = collect_gated_fields(sections, _make_exec_summary())
        assert "red_rag_change:sec_a" in result
        assert "red_rag_change:sec_b" in result

    def test_section_without_red_rag_not_included(self):
        sections = [_make_authored(section_id="sec_a", data_flags=["no_jira_scope"])]
        result = collect_gated_fields(sections, _make_exec_summary())
        assert not any("red_rag" in f for f in result)

    def test_exec_summary_gated_fields_included(self):
        sections = [_make_authored()]
        exec_summary = _make_exec_summary(gated_fields=["exec_summary_needs_review"])
        result = collect_gated_fields(sections, exec_summary)
        assert "exec_summary_needs_review" in result

    def test_result_is_sorted(self):
        sections = [
            _make_authored(section_id="sec_z", data_flags=["red_rag_change"]),
            _make_authored(section_id="sec_a", data_flags=["red_rag_change"]),
        ]
        exec_summary = _make_exec_summary(gated_fields=["exec_summary_needs_review"])
        result = collect_gated_fields(sections, exec_summary)
        assert result == sorted(result)

    def test_none_data_flags_handled_gracefully(self):
        sections = [_make_authored(data_flags=None)]
        result = collect_gated_fields(sections, _make_exec_summary())
        assert result == []


# ===========================================================================
# 4. generate() — mocked submodules
# ===========================================================================

class TestGenerate:
    """Tests for the generate() pipeline with hr_data, hr_author, hr_render mocked."""

    def _run_generate(
        self,
        root: Path,
        cfg: dict,
        authored: list,
        exec_summary: dict,
        dry_run: bool = False,
        fake_render=None,
    ):
        """Patch all external submodule calls and run generate()."""

        def _default_render(payload, output_path):
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            Path(output_path).write_text("<html>rendered</html>", encoding="utf-8")
            return "<html>rendered</html>"

        render_fn = fake_render or _default_render

        with (
            patch.object(hr, "gather_section_data", return_value=_make_section_data()) as mock_gsd,
            patch.object(hr, "author_section", return_value=authored[0]) as mock_as,
            patch.object(hr, "author_exec_summary", return_value=exec_summary) as mock_aes,
            patch.object(hr, "render_report", side_effect=render_fn) as mock_rr,
            patch.object(hr, "save_milestone_snapshot") as mock_sms,
        ):
            exit_code = generate(root, cfg, dry_run=dry_run)

        return exit_code, mock_gsd, mock_as, mock_aes, mock_rr, mock_sms

    def test_exit_code_0_no_gated_fields(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _init_db(root)
            authored = [_make_authored(data_flags=[])]
            exec_summary = _make_exec_summary(gated_fields=[])

            exit_code, *_ = self._run_generate(root, cfg, authored, exec_summary)
            assert exit_code == 0
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_exit_code_2_with_gated_fields(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _init_db(root)
            authored = [_make_authored(data_flags=["red_rag_change"])]
            exec_summary = _make_exec_summary(gated_fields=["exec_summary_needs_review"])

            exit_code, *_ = self._run_generate(root, cfg, authored, exec_summary)
            assert exit_code == 2
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_db_cycle_row_created(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            db_path = _init_db(root)
            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            self._run_generate(root, cfg, authored, exec_summary)

            conn = sqlite3.connect(db_path)
            rows = conn.execute("SELECT cycle_id FROM health_report_cycle").fetchall()
            conn.close()
            assert len(rows) == 1
            assert rows[0][0] == date.today().isoformat()
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_db_section_row_created(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            db_path = _init_db(root)
            authored = [_make_authored(section_id="sec_alpha")]
            exec_summary = _make_exec_summary()

            self._run_generate(root, cfg, authored, exec_summary)

            conn = sqlite3.connect(db_path)
            rows = conn.execute("SELECT section_id FROM health_report_section").fetchall()
            conn.close()
            assert len(rows) == 1
            assert rows[0][0] == "sec_alpha"
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_payload_json_written_to_cycles_dir(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _init_db(root)
            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            self._run_generate(root, cfg, authored, exec_summary)

            cycle_id = date.today().isoformat()
            payload_path = (
                root
                / "health_report"
                / "outputs"
                / "cycles"
                / cycle_id
                / f"health_report_{cycle_id}_payload.json"
            )
            assert payload_path.is_file()
            data = json.loads(payload_path.read_text(encoding="utf-8"))
            assert data["cycle_id"] == cycle_id
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_payload_json_written_to_latest_dir(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _init_db(root)
            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            self._run_generate(root, cfg, authored, exec_summary)

            latest_path = (
                root / "health_report" / "outputs" / "latest" / "health_report_latest.json"
            )
            assert latest_path.is_file()
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_html_written_to_cycles_dir(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _init_db(root)
            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            self._run_generate(root, cfg, authored, exec_summary)

            cycle_id = date.today().isoformat()
            html_path = (
                root
                / "health_report"
                / "outputs"
                / "cycles"
                / cycle_id
                / f"health_report_{cycle_id}.html"
            )
            assert html_path.is_file()
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_html_copied_to_latest_dir(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _init_db(root)
            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            self._run_generate(root, cfg, authored, exec_summary)

            latest_html = root / "health_report" / "outputs" / "latest" / "health_report_latest.html"
            assert latest_html.is_file()
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_config_last_cycle_date_updated(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _write_config(root, cfg)
            _init_db(root)
            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            self._run_generate(root, cfg, authored, exec_summary)

            cfg_path = root / "health_report" / "config" / "health_report_config.json"
            reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert reloaded["cadence"]["last_cycle_date"] == date.today().isoformat()
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_submodule_calls_made(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _init_db(root)
            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            _, mock_gsd, mock_as, mock_aes, mock_rr, mock_sms = self._run_generate(
                root, cfg, authored, exec_summary
            )

            mock_gsd.assert_called_once()
            mock_as.assert_called_once()
            mock_aes.assert_called_once()
            mock_rr.assert_called_once()
            mock_sms.assert_called_once()
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_anchor_mode_dry_run_prints_manifests_and_counts_before_authoring(self, capsys):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            cfg["areas_requiring_update"] = ["November 2026"]
            _init_db(root)
            manifest = {
                "anchor": "November 2026",
                "resolved": {
                    "ipp_milestones": {"match_on": ["release"], "values": ["November 2026"], "confidence": 0.99},
                    "delivery": {"features": {"fix_version_in": ["2026.Nov"]}, "bugs": {"fix_version_in": ["2026.Nov"]}},
                },
                "review_queue": [],
                "status": "confirmed",
            }
            section_data = {
                **_make_section_data(),
                "section_id": "november_2026",
                "section_label": "November 2026",
                "delivery_summary": {
                    "delivered_feature_count": 3,
                    "delivered_bug_count": 1,
                    "count_open_carryover": 2,
                },
            }

            with (
                patch.object(hr.hr_resolution, "resolve_release_manifests", return_value=[manifest]),
                patch.object(hr, "gather_anchor_section_data", return_value=section_data),
                patch.object(hr, "author_section") as mock_as,
                patch.object(hr, "author_exec_summary") as mock_aes,
                patch.object(hr, "render_report") as mock_rr,
            ):
                exit_code = generate(root, cfg, dry_run=True)

            output = capsys.readouterr().out
            assert exit_code == 0
            assert "manifests" in output
            assert "per-workstream counts" in output
            mock_as.assert_not_called()
            mock_aes.assert_not_called()
            mock_rr.assert_not_called()
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_generate_creates_shared_db_directory_when_missing(self):
        root = Path(tempfile.mkdtemp()) / "Reporting"
        (root / "health_report" / "config").mkdir(parents=True)
        try:
            cfg = _minimal_cfg()
            _write_config(root, cfg)
            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            with (
                patch.object(hr, "gather_section_data", return_value=_make_section_data()),
                patch.object(hr, "author_section", return_value=authored[0]),
                patch.object(hr, "author_exec_summary", return_value=exec_summary),
                patch.object(hr, "render_report", return_value="<html></html>"),
                patch.object(hr, "save_milestone_snapshot"),
            ):
                exit_code = generate(root, cfg, dry_run=True)

            assert exit_code == 0
            assert (root / "shared" / "db").is_dir()
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)


# ===========================================================================
# 5. --cycle-check exits 0 when not due
# ===========================================================================

class TestCycleCheck:
    def test_exits_0_when_not_due(self):
        root = _make_root()
        try:
            # Set last_cycle_date to today (definitely not due)
            cfg = _minimal_cfg(frequency="biweekly", last_cycle_date=date.today().isoformat())
            _write_config(root, cfg)

            with patch.object(hr, "generate") as mock_gen:
                exit_code = main(["--root", str(root), "--cycle-check"])

            mock_gen.assert_not_called()
            assert exit_code == 0
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_exits_via_generate_when_due(self):
        root = _make_root()
        try:
            # last_cycle_date 14 days ago → due
            last = (date.today() - timedelta(days=14)).isoformat()
            cfg = _minimal_cfg(frequency="biweekly", last_cycle_date=last)
            _write_config(root, cfg)

            with patch.object(hr, "generate", return_value=0) as mock_gen:
                exit_code = main(["--root", str(root), "--cycle-check"])

            mock_gen.assert_called_once()
            assert exit_code == 0
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_default_action_is_cycle_check(self):
        root = _make_root()
        try:
            # No action flag → defaults to cycle-check
            cfg = _minimal_cfg(frequency="biweekly", last_cycle_date=date.today().isoformat())
            _write_config(root, cfg)

            with patch.object(hr, "generate") as mock_gen:
                exit_code = main(["--root", str(root)])  # no --generate or --cycle-check

            # Cycle not due today, so generate should not be called
            mock_gen.assert_not_called()
            assert exit_code == 0
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)


# ===========================================================================
# 6. --dry-run does not write files
# ===========================================================================

class TestDryRun:
    def test_dry_run_no_files_written(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _init_db(root)

            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            with (
                patch.object(hr, "gather_section_data", return_value=_make_section_data()),
                patch.object(hr, "author_section", return_value=authored[0]),
                patch.object(hr, "author_exec_summary", return_value=exec_summary),
                patch.object(hr, "render_report", return_value="<html/>") as mock_rr,
                patch.object(hr, "save_milestone_snapshot") as mock_sms,
            ):
                exit_code = generate(root, cfg, dry_run=True)

            # render_report should NOT be called in dry-run
            mock_rr.assert_not_called()
            # save_milestone_snapshot should NOT be called in dry-run
            mock_sms.assert_not_called()

            cycle_id = date.today().isoformat()
            payload_path = (
                root
                / "health_report"
                / "outputs"
                / "cycles"
                / cycle_id
                / f"health_report_{cycle_id}_payload.json"
            )
            latest_path = root / "health_report" / "outputs" / "latest" / "health_report_latest.json"

            assert not payload_path.exists(), "payload JSON should not be written in dry-run"
            assert not latest_path.exists(), "latest JSON should not be written in dry-run"

            # DB should also be empty (no cycle row)
            db_path = root / "shared" / "db" / "reporting.db"
            conn = sqlite3.connect(str(db_path))
            rows = conn.execute("SELECT COUNT(*) FROM health_report_cycle").fetchone()
            conn.close()
            assert rows[0] == 0, "DB should not be updated in dry-run"

            assert exit_code == 0
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)

    def test_dry_run_config_not_updated(self):
        root = _make_root()
        try:
            cfg = _minimal_cfg()
            _write_config(root, cfg)
            _init_db(root)

            authored = [_make_authored()]
            exec_summary = _make_exec_summary()

            with (
                patch.object(hr, "gather_section_data", return_value=_make_section_data()),
                patch.object(hr, "author_section", return_value=authored[0]),
                patch.object(hr, "author_exec_summary", return_value=exec_summary),
                patch.object(hr, "render_report", return_value="<html/>"),
                patch.object(hr, "save_milestone_snapshot"),
            ):
                generate(root, cfg, dry_run=True)

            # Config last_cycle_date should remain None
            cfg_path = root / "health_report" / "config" / "health_report_config.json"
            reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert reloaded["cadence"]["last_cycle_date"] is None
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)


# ===========================================================================
# 7. --map-sections delegates to hr_section_mapper
# ===========================================================================

class TestMapSections:
    def test_map_sections_calls_mapper(self):
        root = _make_root()
        try:
            with patch.object(hr.hr_section_mapper, "main", return_value=0) as mock_mapper:
                exit_code = main(["--root", str(root), "--map-sections"])

            mock_mapper.assert_called_once_with(["--root", str(root)])
            assert exit_code == 0
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)


# ===========================================================================
# 8. main() error handling: missing config
# ===========================================================================

class TestMainErrorHandling:
    def test_missing_config_returns_1(self):
        root = _make_root()
        try:
            # Don't write any config — config dir exists but no JSON file
            exit_code = main(["--root", str(root)])
            assert exit_code == 1
        finally:
            shutil.rmtree(root.parent, ignore_errors=True)
