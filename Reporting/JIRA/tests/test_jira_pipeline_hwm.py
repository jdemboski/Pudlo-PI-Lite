import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from jira_pipeline import _parse_extract_timestamp, _filter_new_extract_files


def test_parse_extract_timestamp_valid():
    name = "jira_api_sw_bios_defects_daily_20260909T170352Z.csv"
    ts = _parse_extract_timestamp(name)
    assert ts == "20260909T170352Z"


def test_parse_extract_timestamp_no_match():
    assert _parse_extract_timestamp("some_other_file.csv") is None


def test_filter_new_extract_files_filters_old():
    files = [
        "/extracts/jira_api_sw_bios_defects_daily_20260908T120000Z.csv",
        "/extracts/jira_api_sw_bios_defects_daily_20260909T120000Z.csv",
        "/extracts/jira_api_sw_bios_defects_daily_20260909T170000Z.csv",
        "/extracts/no_timestamp_file.csv",
    ]
    result = _filter_new_extract_files(files, hwm_utc="2026-09-09T13:00:00+00:00")
    names = [os.path.basename(f) for f in result]
    assert "jira_api_sw_bios_defects_daily_20260909T170000Z.csv" in names
    assert "no_timestamp_file.csv" in names
    assert "jira_api_sw_bios_defects_daily_20260908T120000Z.csv" not in names
    assert "jira_api_sw_bios_defects_daily_20260909T120000Z.csv" not in names


def test_filter_new_extract_files_no_hwm_keeps_all():
    files = [
        "/extracts/jira_api_sw_bios_defects_daily_20260908T120000Z.csv",
        "/extracts/jira_api_sw_bios_defects_daily_20260909T120000Z.csv",
    ]
    result = _filter_new_extract_files(files, hwm_utc=None)
    assert result == files


def test_filter_new_extract_files_bad_hwm_keeps_all():
    files = ["/extracts/jira_api_sw_bios_defects_daily_20260909T170000Z.csv"]
    result = _filter_new_extract_files(files, hwm_utc="not-a-date")
    assert result == files


def test_filter_new_extract_files_all_old_returns_empty():
    files = [
        "/extracts/jira_api_sw_bios_defects_daily_20260908T120000Z.csv",
        "/extracts/jira_api_sw_bios_defects_daily_20260909T120000Z.csv",
    ]
    result = _filter_new_extract_files(files, hwm_utc="2026-09-09T20:00:00+00:00")
    assert result == []
