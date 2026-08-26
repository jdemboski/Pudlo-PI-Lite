import csv as _csv
import json
import os
import sqlite3
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SS_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "Smartsheet", "scripts"))
sys.path.insert(0, _SS_SCRIPTS)

from ss_pipeline import init_db  # noqa: E402


def test_init_db_creates_provenance_tables(tmp_path):
    db_path = str(tmp_path / "test.db")
    conn = init_db(db_path)
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "ss_extract_fingerprint" in tables
    assert "ss_change_ledger" in tables
    assert "ss_schema_mapping_override" in tables
    conn.close()


def test_schema_mapping_override_unique_constraint(tmp_path):
    db_path = str(tmp_path / "test.db")
    conn = init_db(db_path)
    conn.execute(
        "INSERT INTO ss_schema_mapping_override "
        "(client, account, internal_field, sheet_column, original_column, "
        " confidence_score, applied_at, applied_batch_id, is_active) "
        "VALUES ('c','a','team_responsible','Team Responsible','Team (Responsible)',0.96,'2026-08-20',1,1)"
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO ss_schema_mapping_override "
            "(client, account, internal_field, sheet_column, original_column, "
            " confidence_score, applied_at, applied_batch_id, is_active) "
            "VALUES ('c','a','team_responsible','Team Resp v2','Team (Responsible)',0.88,'2026-08-20',2,1)"
        )
        conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Fingerprint generation tests (Task 2)
# ---------------------------------------------------------------------------

def _write_csv(path, rows, headers):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = _csv.DictWriter(fh, fieldnames=headers)
        w.writeheader()
        w.writerows(rows)


def _import_sentinel():
    """Lazy import so tests fail informatively when the module doesn't exist yet."""
    import importlib
    _SS_SCRIPTS_LOCAL = os.path.normpath(
        os.path.join(_HERE, "..", "Smartsheet", "scripts")
    )
    if _SS_SCRIPTS_LOCAL not in sys.path:
        sys.path.insert(0, _SS_SCRIPTS_LOCAL)
    return importlib.import_module("ss_schema_sentinel")


def test_compute_column_signature_categorical():
    _sentinel = _import_sentinel()
    values = ["FW", "SW", "BIOS", "FW", "", "SW"]
    sig = _sentinel.compute_column_signature(values)
    assert sig["value_count"] == 5
    assert sig["unique_count"] == 3
    assert set(sig["stored_unique"]) == {"BIOS", "FW", "SW"}
    assert len(sig["unique_hash"]) == 64


def test_compute_column_signature_empty():
    _sentinel = _import_sentinel()
    sig = _sentinel.compute_column_signature(["", "", ""])
    assert sig["value_count"] == 0
    assert sig["unique_count"] == 0


def test_compute_fingerprint_from_csv(tmp_path):
    _sentinel = _import_sentinel()
    headers = ["Activity", "Release", "Status", "Depth"]
    rows = [
        {"Activity": "Task A", "Release": "November 2026",
         "Status": "Not Started", "Depth": "Milestone"},
        {"Activity": "Task B", "Release": "November 2026",
         "Status": "In Progress", "Depth": "Subtask"},
        {"Activity": "Task C", "Release": "November 2025",
         "Status": "Complete", "Depth": "Milestone"},
    ]
    csv_path = tmp_path / "extract.csv"
    _write_csv(str(csv_path), rows, headers)
    col_map = {
        "activity": "Activity", "release": "Release",
        "status": "Status", "depth": "Depth",
    }
    fp = _sentinel.compute_fingerprint(str(csv_path), col_map)
    assert fp["row_count"] == 3
    assert set(fp["release_set"]) == {"November 2026", "November 2025"}
    assert fp["release_counts"]["November 2026"] == 2
    assert fp["release_counts"]["November 2025"] == 1
    assert "Activity" in fp["column_signatures"]
    assert fp["purge_count"] == 0


def test_load_impact_registry(tmp_path):
    _sentinel = _import_sentinel()
    reg_path = tmp_path / "impact_registry.json"
    reg_path.write_text(
        '{"field_impacts": {"release": ["Dashboard"]}, "change_type_impacts": {}}',
        encoding="utf-8",
    )
    reg = _sentinel.load_impact_registry(str(tmp_path))
    assert "release" in reg["field_impacts"]
    assert "Dashboard" in reg["field_impacts"]["release"]


# ---------------------------------------------------------------------------
# Confidence scoring + column diff tests (Task 3)
# ---------------------------------------------------------------------------

def _make_fp(col_names, col_value_lists, releases=None):
    """Build a minimal fingerprint for testing."""
    _sentinel = _import_sentinel()
    sigs = {
        c: _sentinel.compute_column_signature(vs)
        for c, vs in zip(col_names, col_value_lists)
    }
    return {
        "column_names":      col_names,
        "column_signatures": sigs,
        "release_set":       releases or [],
        "release_counts":    {},
        "row_count":         10,
        "live_row_count":    10,
        "purge_count":       0,
        "depth_distribution": {},
        "orphan_pct":        0.0,
    }


def test_name_similarity_identical():
    s = _import_sentinel()
    assert s.name_similarity("Team (Responsible)", "Team (Responsible)") == 1.0


def test_name_similarity_close_rename():
    s = _import_sentinel()
    score = s.name_similarity("Team (Responsible)", "Team Responsible")
    assert score > 0.80


def test_name_similarity_unrelated():
    s = _import_sentinel()
    assert s.name_similarity("Activity", "Percent Complete") < 0.50


def test_value_overlap_identical_hash():
    s = _import_sentinel()
    sig = {"unique_hash": "abc", "stored_unique": ["FW", "SW"]}
    assert s.value_overlap(sig, sig) == 1.0


def test_value_overlap_same_values_different_name():
    s = _import_sentinel()
    sig_a = s.compute_column_signature(["FW", "SW", "BIOS"])
    sig_b = s.compute_column_signature(["FW", "SW", "BIOS"])
    assert s.value_overlap(sig_a, sig_b) == 1.0


def test_value_overlap_disjoint():
    s = _import_sentinel()
    sig_a = {"unique_hash": "aaa", "stored_unique": ["FW", "SW"]}
    sig_b = {"unique_hash": "bbb", "stored_unique": ["Q1", "Q2"]}
    assert s.value_overlap(sig_a, sig_b) == 0.0


def test_confidence_score_formula():
    s = _import_sentinel()
    # 0.35 * 0.88 + 0.65 * 1.0 = 0.308 + 0.65 = 0.958
    result = s.confidence_score(0.88, 1.0)
    assert abs(result - 0.958) < 0.001


def test_diff_columns_high_confidence_rename():
    s = _import_sentinel()
    col_map = {"team_responsible": "Team (Responsible)"}
    vals = ["FW", "SW", "BIOS", "FW", "SW"]
    prev_fp = _make_fp(
        ["Activity", "Team (Responsible)", "Status"],
        [["Task A", "Task B", "Task C", "Task D", "Task E"], vals, ["Not Started"] * 5],
    )
    curr_fp = _make_fp(
        ["Activity", "Team Responsible", "Status"],
        [["Task A", "Task B", "Task C", "Task D", "Task E"], vals, ["Not Started"] * 5],
    )
    changes = s.diff_columns(prev_fp, curr_fp, col_map)
    renames = [c for c in changes if c["change_type"] == "column_renamed"]
    assert len(renames) == 1
    r = renames[0]
    assert r["impact_class"] == "AUTO_HEAL"
    assert r["confidence_score"] >= 0.80
    assert r["old_value"] == "Team (Responsible)"
    assert r["new_value"] == "Team Responsible"
    assert r["is_mapped"] is True


def test_diff_columns_show_stopper_removal():
    s = _import_sentinel()
    col_map = {"team_responsible": "Team (Responsible)"}
    prev_fp = _make_fp(
        ["Activity", "Team (Responsible)"],
        [["T1", "T2"], ["FW", "SW"]],
    )
    curr_fp = _make_fp(["Activity"], [["T1", "T2"]])
    changes = s.diff_columns(prev_fp, curr_fp, col_map)
    removals = [c for c in changes if c["change_type"] == "column_removed"]
    assert len(removals) == 1
    assert removals[0]["impact_class"] == "SHOW_STOPPER"


def test_diff_columns_new_unmapped_column_auto_heals():
    s = _import_sentinel()
    col_map = {"activity": "Activity"}
    prev_fp = _make_fp(["Activity"], [["T1"]])
    curr_fp = _make_fp(["Activity", "Comments"], [["T1"], ["a note"]])
    changes = s.diff_columns(prev_fp, curr_fp, col_map)
    additions = [c for c in changes if c["change_type"] == "column_added"]
    assert len(additions) == 1
    assert additions[0]["impact_class"] == "AUTO_HEAL"


def test_diff_columns_no_changes_returns_empty():
    s = _import_sentinel()
    col_map = {"activity": "Activity"}
    fp = _make_fp(["Activity"], [["T1", "T2"]])
    assert s.diff_columns(fp, fp, col_map) == []


# ---------------------------------------------------------------------------
# Structural change detection tests (Task 4)
# ---------------------------------------------------------------------------

def _make_struct_fp(release_counts, live_row_count, orphan_pct=0.0):
    return {
        "column_names":      [],
        "column_signatures": {},
        "release_set":       sorted(release_counts),
        "release_counts":    release_counts,
        "row_count":         live_row_count,
        "live_row_count":    live_row_count,
        "purge_count":       0,
        "depth_distribution": {},
        "orphan_pct":        orphan_pct,
    }


_DEFAULT_THRESHOLDS = {"ack_purge": 0.15, "mass_purge": 0.30, "orphan_jump": 0.20}


def test_release_shifted_detected():
    s = _import_sentinel()
    prev = _make_struct_fp({"October 2026": 100, "November 2025": 50}, 150)
    curr = _make_struct_fp({"November 2026": 105, "November 2025": 50}, 155)
    changes = s.diff_structural(prev, curr, purge_count=95,
                                thresholds=_DEFAULT_THRESHOLDS)
    shifts = [c for c in changes if c["change_type"] == "release_shifted"]
    assert len(shifts) == 1
    assert shifts[0]["old_value"] == "October 2026"
    assert shifts[0]["new_value"] == "November 2026"
    assert shifts[0]["impact_class"] == "ACKNOWLEDGE"


def test_mass_purge_show_stopper():
    s = _import_sentinel()
    prev = _make_struct_fp({"October 2026": 100}, 100)
    curr = _make_struct_fp({}, 60)
    changes = s.diff_structural(prev, curr, purge_count=40,
                                thresholds=_DEFAULT_THRESHOLDS)
    purges = [c for c in changes if c["change_type"] == "mass_purge"]
    assert purges
    assert purges[0]["impact_class"] == "SHOW_STOPPER"


def test_mass_purge_acknowledge_tier():
    s = _import_sentinel()
    prev = _make_struct_fp({"October 2026": 100}, 100)
    curr = _make_struct_fp({}, 80)
    changes = s.diff_structural(prev, curr, purge_count=20,
                                thresholds=_DEFAULT_THRESHOLDS)
    purges = [c for c in changes if c["change_type"] == "mass_purge"]
    assert purges
    assert purges[0]["impact_class"] == "ACKNOWLEDGE"


def test_small_purge_generates_no_event():
    s = _import_sentinel()
    prev = _make_struct_fp({"November 2026": 100}, 100)
    curr = _make_struct_fp({"November 2026": 95}, 95)
    changes = s.diff_structural(prev, curr, purge_count=5,
                                thresholds=_DEFAULT_THRESHOLDS)
    assert not any(c["change_type"] == "mass_purge" for c in changes)


def test_hierarchy_change_detected():
    s = _import_sentinel()
    prev = _make_struct_fp({"November 2026": 100}, 100, orphan_pct=0.02)
    curr = _make_struct_fp({"November 2026": 100}, 100, orphan_pct=0.25)
    changes = s.diff_structural(prev, curr, purge_count=0,
                                thresholds=_DEFAULT_THRESHOLDS)
    hier = [c for c in changes if c["change_type"] == "hierarchy_change"]
    assert hier
    assert hier[0]["impact_class"] == "ACKNOWLEDGE"


# ---------------------------------------------------------------------------
# Explanation engine + run_sentinel tests (Task 5)
# ---------------------------------------------------------------------------

def _sample_registry():
    return {
        "field_impacts": {
            "release":          ["Release Dashboard", "Executive Report"],
            "team_responsible": ["Team Progress", "Milestone Status"],
        },
        "change_type_impacts": {
            "release_shifted": "Any view filtered by release is affected",
            "mass_purge":      "All release-filtered views show reduced row counts",
            "column_removed":  "Reports consuming this field show blank values",
        },
    }


def test_get_affected_reports_for_release_change():
    s = _import_sentinel()
    reports = s.get_affected_reports("release_shifted", "release", _sample_registry())
    assert "Release Dashboard" in reports
    assert "Executive Report" in reports


def test_get_affected_reports_fallback_to_change_type():
    s = _import_sentinel()
    reports = s.get_affected_reports("mass_purge", None, _sample_registry())
    assert isinstance(reports, list)


def test_build_plain_language_release_shifted():
    s = _import_sentinel()
    change = {
        "change_type":      "release_shifted",
        "impact_class":     "ACKNOWLEDGE",
        "confidence_score": None,
        "old_value":        "October 2026",
        "new_value":        "November 2026",
        "details": {"old_count": 1368, "new_count": 1402, "purge_count": 1368},
    }
    text = s.build_plain_language(change, "Aug 13, 2026", _sample_registry())
    assert "October 2026" in text
    assert "November 2026" in text
    assert "1,368" in text


def test_build_plain_language_column_renamed_auto():
    s = _import_sentinel()
    change = {
        "change_type":      "column_renamed",
        "impact_class":     "AUTO_HEAL",
        "confidence_score": 0.958,
        "old_value":        "Team (Responsible)",
        "new_value":        "Team Responsible",
        "details":          {},
    }
    text = s.build_plain_language(change, "Aug 20, 2026", _sample_registry())
    assert "Team (Responsible)" in text
    assert "Team Responsible" in text
    assert "96%" in text
    assert "automatically" in text.lower()


def test_build_plain_language_column_removed():
    s = _import_sentinel()
    change = {
        "change_type":      "column_removed",
        "impact_class":     "SHOW_STOPPER",
        "confidence_score": None,
        "old_value":        "Team (Responsible)",
        "new_value":        None,
        "details":          {},
    }
    text = s.build_plain_language(change, "Aug 20, 2026", _sample_registry())
    assert "Team (Responsible)" in text
    assert "carry" in text.lower() or "last-known" in text.lower()


def test_run_sentinel_first_run_returns_empty():
    s = _import_sentinel()
    curr_fp = _make_struct_fp({"November 2026": 100}, 100)
    curr_fp["column_names"] = ["Activity", "Release"]
    curr_fp["column_signatures"] = {}
    result = s.run_sentinel(
        prev_fp=None,
        curr_fp=curr_fp,
        col_map={"release": "Release"},
        purge_count=0,
        thresholds=_DEFAULT_THRESHOLDS,
        impact_registry=_sample_registry(),
        prev_batch_date="",
    )
    assert result == []


# ---------------------------------------------------------------------------
# Extract fingerprint writing tests (Task 6)
# ---------------------------------------------------------------------------

def test_fingerprint_json_written_alongside_extract(tmp_path):
    """Verify ss_api_extract writes a _fingerprint.json next to the CSV."""
    import importlib
    _SS_SCRIPTS = os.path.normpath(
        os.path.join(_HERE, "..", "Smartsheet", "scripts")
    )
    if _SS_SCRIPTS not in sys.path:
        sys.path.insert(0, _SS_SCRIPTS)

    ss_extract = importlib.import_module("ss_api_extract")

    # write_fingerprint_for_extract is the function we'll add
    assert hasattr(ss_extract, "write_fingerprint_for_extract"), (
        "ss_api_extract must expose write_fingerprint_for_extract()"
    )

    headers = ["Activity", "Release", "Status"]
    rows_data = [
        {"Activity": "T1", "Release": "November 2026", "Status": "Not Started"},
        {"Activity": "T2", "Release": "November 2026", "Status": "In Progress"},
    ]
    csv_path = tmp_path / "test_extract.csv"
    _write_csv(str(csv_path), rows_data, headers)

    col_map = {"activity": "Activity", "release": "Release", "status": "Status"}
    fp_path = ss_extract.write_fingerprint_for_extract(str(csv_path), col_map)

    assert fp_path.endswith("_fingerprint.json")
    assert os.path.exists(fp_path)
    with open(fp_path, encoding="utf-8") as fh:
        fp = json.load(fh)
    assert "Release" in fp["column_signatures"]
    assert "November 2026" in fp["release_set"]


# ---------------------------------------------------------------------------
# Override loading + merge tests (Task 7)
# ---------------------------------------------------------------------------

def test_load_mapping_overrides_returns_active_only(tmp_path):
    from ss_pipeline import init_db, load_mapping_overrides
    db_path = str(tmp_path / "test.db")
    conn = init_db(db_path)
    conn.execute(
        "INSERT INTO ss_schema_mapping_override "
        "(client, account, internal_field, sheet_column, original_column, "
        " confidence_score, applied_at, applied_batch_id, is_active) "
        "VALUES ('c','a','team_responsible','Team Responsible',"
        "'Team (Responsible)',0.96,'2026-08-20',1,1)"
    )
    conn.execute(
        "INSERT INTO ss_schema_mapping_override "
        "(client, account, internal_field, sheet_column, original_column, "
        " confidence_score, applied_at, applied_batch_id, is_active) "
        "VALUES ('c','a','activity','Old Activity Name',"
        "'Activity',0.90,'2026-08-10',1,0)"
    )
    conn.commit()
    overrides = load_mapping_overrides(conn, "c", "a")
    assert overrides.get("team_responsible") == "Team Responsible"
    assert "activity" not in overrides   # is_active=0
    conn.close()


def test_merge_col_map_override_wins():
    from ss_pipeline import merge_col_map
    json_map = {
        "team_responsible": "Team (Responsible)",
        "activity": "Activity",
    }
    overrides = {"team_responsible": "Team Responsible"}
    merged = merge_col_map(json_map, overrides)
    assert merged["team_responsible"] == "Team Responsible"
    assert merged["activity"] == "Activity"  # unaffected
