"""test_excel_workbook.py — Unit tests for excel_workbook/scripts/excel_workbook.py.

Covers:
  - find_source_csv() / collect_source_files()
  - load_csv()
  - auto_col_widths()
  - apply_signal_formatting()
  - write_cover_sheet()
  - write_data_sheet()
  - write_unavailable_sheet()
  - build_workbook()
  - default_output_path()
  - CLI main()
"""

import importlib.util
import os
import time
from pathlib import Path

import openpyxl

# ---------------------------------------------------------------------------
# Module loader
# ---------------------------------------------------------------------------

def _load_module():
    here   = Path(__file__).resolve().parent
    target = here.parent / "excel_workbook" / "scripts" / "excel_workbook.py"
    spec   = importlib.util.spec_from_file_location("excel_workbook", str(target))
    mod    = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ew = _load_module()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _csv(tmp_path: Path, rel_path: str, headers: list[str], rows: list[list[str]]) -> Path:
    """Write a minimal CSV file at tmp_path / rel_path and return its Path."""
    p = tmp_path / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(str(p), "w", newline="", encoding="utf-8") as fh:
        fh.write(",".join(headers) + "\n")
        for row in rows:
            fh.write(",".join(str(v) for v in row) + "\n")
    return p


def _make_root(tmp_path: Path) -> Path:
    """Create a minimal Reporting/ with one qualification CSV."""
    _csv(
        tmp_path,
        "cross_source/outputs/consumer/cross_source_qualification_test.csv",
        ["ipp_release", "signal", "delta_pct"],
        [["October 2026", "significant_gap", "85.0"],
         ["November 2026", "qualified", "5.0"]],
    )
    return tmp_path


# ===========================================================================
# find_source_csv
# ===========================================================================

class TestFindSourceCsv:
    def test_returns_path_when_found(self, tmp_path):
        _csv(tmp_path, "cross_source/outputs/consumer/qual_test.csv", ["a"], [["1"]])
        result = _ew.find_source_csv(str(tmp_path), "cross_source/outputs/consumer/qual_*.csv")
        assert result is not None
        assert result.endswith(".csv")

    def test_returns_none_when_not_found(self, tmp_path):
        result = _ew.find_source_csv(str(tmp_path), "cross_source/outputs/consumer/qual_*.csv")
        assert result is None

    def test_returns_most_recent_when_multiple(self, tmp_path):
        _csv(tmp_path, "cross_source/outputs/consumer/qual_01.csv", ["a"], [["1"]])
        time.sleep(0.05)
        _csv(tmp_path, "cross_source/outputs/consumer/qual_02.csv", ["a"], [["2"]])
        result = _ew.find_source_csv(str(tmp_path), "cross_source/outputs/consumer/qual_*.csv")
        assert os.path.basename(result) == "qual_02.csv"


# ===========================================================================
# collect_source_files
# ===========================================================================

class TestCollectSourceFiles:
    def test_found_flag_true_for_existing_csv(self, tmp_path):
        _make_root(tmp_path)
        results = _ew.collect_source_files(str(tmp_path))
        qual = next(r for r in results if r["sheet_name"] == "Qualification")
        assert qual["found"] is True
        assert qual["csv_path"] is not None

    def test_found_flag_false_for_missing_csv(self, tmp_path):
        results = _ew.collect_source_files(str(tmp_path))
        qual = next(r for r in results if r["sheet_name"] == "Qualification")
        assert qual["found"] is False
        assert qual["csv_path"] is None

    def test_returns_entry_for_every_sheet_def(self, tmp_path):
        results = _ew.collect_source_files(str(tmp_path))
        expected_names = {d["sheet_name"] for d in _ew._SHEET_DEFS}
        result_names   = {r["sheet_name"] for r in results}
        assert expected_names == result_names


# ===========================================================================
# load_csv
# ===========================================================================

class TestLoadCsv:
    def test_returns_headers_and_rows(self, tmp_path):
        p = _csv(tmp_path, "test.csv", ["a", "b"], [["1", "2"], ["3", "4"]])
        headers, rows = _ew.load_csv(str(p))
        assert headers == ["a", "b"]
        assert rows == [["1", "2"], ["3", "4"]]

    def test_empty_file_returns_empty(self, tmp_path):
        p = tmp_path / "empty.csv"
        p.write_text("")
        headers, rows = _ew.load_csv(str(p))
        assert headers == []
        assert rows == []

    def test_header_only_file(self, tmp_path):
        p = _csv(tmp_path, "hdr.csv", ["x", "y", "z"], [])
        headers, rows = _ew.load_csv(str(p))
        assert headers == ["x", "y", "z"]
        assert rows == []

    def test_handles_utf8_bom(self, tmp_path):
        p = tmp_path / "bom.csv"
        p.write_bytes(b"\xef\xbb\xbfa,b\n1,2\n")
        headers, rows = _ew.load_csv(str(p))
        assert headers[0] == "a"   # BOM stripped


# ===========================================================================
# auto_col_widths
# ===========================================================================

class TestAutoColWidths:
    def _ws_with_content(self, values: list[list[str]]):
        wb = openpyxl.Workbook()
        ws = wb.active
        for row_idx, row in enumerate(values, start=1):
            for col_idx, val in enumerate(row, start=1):
                ws.cell(row=row_idx, column=col_idx, value=val)
        return ws

    def test_sets_width_on_populated_columns(self):
        ws = self._ws_with_content([["short", "a much longer header"]])
        _ew.auto_col_widths(ws)
        w_a = ws.column_dimensions["A"].width
        w_b = ws.column_dimensions["B"].width
        assert w_b > w_a

    def test_caps_at_max_width(self):
        long_val = "X" * 100
        ws = self._ws_with_content([[long_val]])
        _ew.auto_col_widths(ws)
        assert ws.column_dimensions["A"].width <= _ew._MAX_COL_WIDTH

    def test_min_width_applied(self):
        ws = self._ws_with_content([["hi"]])
        _ew.auto_col_widths(ws)
        assert ws.column_dimensions["A"].width >= _ew._MIN_COL_WIDTH


# ===========================================================================
# apply_signal_formatting
# ===========================================================================

class TestApplySignalFormatting:
    def _ws_with_signal(self, signals: list[str]):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.cell(row=1, column=1, value="release")
        ws.cell(row=1, column=2, value="signal")
        for idx, sig in enumerate(signals, start=2):
            ws.cell(row=idx, column=1, value=f"Release {idx}")
            ws.cell(row=idx, column=2, value=sig)
        return ws

    def test_significant_gap_gets_amber_fill(self):
        ws = self._ws_with_signal(["significant_gap"])
        _ew.apply_signal_formatting(ws, signal_col_idx=2)
        fill = ws.cell(row=2, column=1).fill
        assert fill.fgColor.rgb.upper().endswith(_ew._SIGNAL_COLOURS["significant_gap"].upper())

    def test_qualified_gets_green_fill(self):
        ws = self._ws_with_signal(["qualified"])
        _ew.apply_signal_formatting(ws, signal_col_idx=2)
        fill = ws.cell(row=2, column=1).fill
        assert fill.fgColor.rgb.upper().endswith(_ew._SIGNAL_COLOURS["qualified"].upper())

    def test_unknown_signal_no_fill_change(self):
        ws = self._ws_with_signal(["unknown_signal"])
        # record original fill type
        orig = ws.cell(row=2, column=1).fill.fill_type
        _ew.apply_signal_formatting(ws, signal_col_idx=2)
        after = ws.cell(row=2, column=1).fill.fill_type
        assert after == orig   # unchanged

    def test_header_row_not_modified(self):
        ws = self._ws_with_signal(["significant_gap"])
        header_fill_before = ws.cell(row=1, column=2).fill.fill_type
        _ew.apply_signal_formatting(ws, signal_col_idx=2)
        header_fill_after  = ws.cell(row=1, column=2).fill.fill_type
        assert header_fill_before == header_fill_after

    def test_all_cells_in_row_coloured(self):
        ws = self._ws_with_signal(["no_match"])
        _ew.apply_signal_formatting(ws, signal_col_idx=2)
        # Both col 1 (release) and col 2 (signal) should have the fill
        for col in (1, 2):
            fill = ws.cell(row=2, column=col).fill
            assert fill.fgColor.rgb.upper().endswith(_ew._SIGNAL_COLOURS["no_match"].upper())


# ===========================================================================
# write_cover_sheet
# ===========================================================================

class TestWriteCoverSheet:
    def _wb_with_cover(self, source_summary=None) -> openpyxl.Workbook:
        wb = openpyxl.Workbook()
        summary = source_summary or [
            {"sheet_name": "Qualification", "source": "cross_source",
             "found": True, "csv_path": "/fake/qual.csv"},
        ]
        _ew.write_cover_sheet(wb, "2026-08-17 06:00 UTC", summary)
        return wb

    def test_sheet_named_cover(self):
        wb = self._wb_with_cover()
        assert wb.active.title == "Cover"

    def test_title_cell_contains_platform_name(self):
        wb = self._wb_with_cover()
        ws = wb.active
        assert "PI Enablement Lite" in str(ws["A1"].value)

    def test_run_ts_appears_in_sheet(self):
        wb = self._wb_with_cover()
        ws = wb.active
        all_vals = " ".join(str(c.value or "") for row in ws.iter_rows() for c in row)
        assert "2026-08-17 06:00 UTC" in all_vals

    def test_source_file_inventory_includes_sheet_name(self):
        wb = self._wb_with_cover()
        ws = wb.active
        all_vals = " ".join(str(c.value or "") for row in ws.iter_rows() for c in row)
        assert "Qualification" in all_vals

    def test_freeze_pane_set(self):
        wb = self._wb_with_cover()
        ws = wb.active
        assert ws.freeze_panes is not None


# ===========================================================================
# write_data_sheet
# ===========================================================================

class TestWriteDataSheet:
    def _make_wb(self, headers, rows, signal_col=None):
        wb = openpyxl.Workbook()
        _ew.write_data_sheet(
            wb, "Test Sheet", "cross_source", "A test sheet.",
            headers, rows, signal_col=signal_col,
        )
        return wb

    def test_sheet_created_with_correct_name(self):
        wb = self._make_wb(["a", "b"], [["1", "2"]])
        assert "Test Sheet" in wb.sheetnames

    def test_header_row_values(self):
        wb = self._make_wb(["col_a", "col_b"], [])
        ws = wb["Test Sheet"]
        assert ws.cell(row=1, column=1).value == "col_a"
        assert ws.cell(row=1, column=2).value == "col_b"

    def test_header_bold(self):
        wb = self._make_wb(["header"], [])
        ws = wb["Test Sheet"]
        assert ws.cell(row=1, column=1).font.bold is True

    def test_data_rows_written(self):
        wb = self._make_wb(["x"], [["alpha"], ["beta"]])
        ws = wb["Test Sheet"]
        assert ws.cell(row=2, column=1).value == "alpha"
        assert ws.cell(row=3, column=1).value == "beta"

    def test_freeze_pane_on_row2(self):
        wb = self._make_wb(["a"], [["1"]])
        ws = wb["Test Sheet"]
        assert ws.freeze_panes == "A2"

    def test_empty_headers_writes_placeholder(self):
        wb = self._make_wb([], [])
        ws = wb["Test Sheet"]
        assert "No data" in str(ws["A1"].value)

    def test_signal_column_applies_formatting(self):
        wb = self._make_wb(["release", "signal"], [["Oct 2026", "significant_gap"]], signal_col="signal")
        ws = wb["Test Sheet"]
        fill = ws.cell(row=2, column=1).fill
        assert fill.fgColor.rgb.upper().endswith(_ew._SIGNAL_COLOURS["significant_gap"].upper())

    def test_signal_col_not_in_headers_is_ignored(self):
        # Should not raise even when signal_col isn't in headers
        wb = self._make_wb(["release", "delta"], [["Oct 2026", "50"]], signal_col="signal")
        # Just verify it completed without error and the sheet exists
        assert "Test Sheet" in wb.sheetnames

    def test_sheet_name_truncated_to_31_chars(self):
        wb = openpyxl.Workbook()
        long_name = "A" * 50
        _ew.write_data_sheet(wb, long_name, "jira", "desc", ["col"], [["val"]])
        assert len(list(wb.sheetnames)[-1]) <= 31


# ===========================================================================
# write_unavailable_sheet
# ===========================================================================

class TestWriteUnavailableSheet:
    def test_sheet_created(self):
        wb = openpyxl.Workbook()
        _ew.write_unavailable_sheet(wb, "Missing Sheet", "some/glob/*.csv")
        assert "Missing Sheet" in wb.sheetnames

    def test_contains_unavailable_message(self):
        wb = openpyxl.Workbook()
        _ew.write_unavailable_sheet(wb, "Missing Sheet", "some/glob/*.csv")
        ws = wb["Missing Sheet"]
        assert ws["A1"].value is not None
        assert "not available" in str(ws["A1"].value).lower()

    def test_contains_glob_pattern(self):
        wb = openpyxl.Workbook()
        _ew.write_unavailable_sheet(wb, "Sheet X", "cross_source/outputs/*.csv")
        ws = wb["Sheet X"]
        all_vals = " ".join(str(c.value or "") for row in ws.iter_rows() for c in row)
        assert "cross_source/outputs/*.csv" in all_vals


# ===========================================================================
# build_workbook
# ===========================================================================

class TestBuildWorkbook:
    def test_creates_xlsx_file(self, tmp_path):
        _make_root(tmp_path)
        out = str(tmp_path / "out" / "test.xlsx")
        _ew.build_workbook(str(tmp_path), out)
        assert os.path.isfile(out)

    def test_returned_dict_has_expected_keys(self, tmp_path):
        _make_root(tmp_path)
        out = str(tmp_path / "test.xlsx")
        summary = _ew.build_workbook(str(tmp_path), out)
        for key in ("output_path", "sheets_written", "sheets_unavailable", "run_ts"):
            assert key in summary

    def test_xlsx_has_cover_sheet(self, tmp_path):
        _make_root(tmp_path)
        out = str(tmp_path / "test.xlsx")
        _ew.build_workbook(str(tmp_path), out)
        wb = openpyxl.load_workbook(out)
        assert "Cover" in wb.sheetnames

    def test_sheets_written_count_matches_found_csvs(self, tmp_path):
        _make_root(tmp_path)
        out = str(tmp_path / "test.xlsx")
        summary = _ew.build_workbook(str(tmp_path), out)
        assert summary["sheets_written"] == 1   # only Qualification CSV exists

    def test_sheets_unavailable_filled_with_placeholder(self, tmp_path):
        _make_root(tmp_path)
        out = str(tmp_path / "test.xlsx")
        _ew.build_workbook(str(tmp_path), out)
        wb = openpyxl.load_workbook(out)
        # At least one unavailable sheet should exist and contain the placeholder message
        found_placeholder = False
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            if ws["A1"].value and "not available" in str(ws["A1"].value).lower():
                found_placeholder = True
                break
        assert found_placeholder

    def test_qualification_sheet_data_rows_present(self, tmp_path):
        _make_root(tmp_path)
        out = str(tmp_path / "test.xlsx")
        _ew.build_workbook(str(tmp_path), out)
        wb = openpyxl.load_workbook(out)
        ws = wb["Qualification"]
        assert ws.max_row >= 3   # header + 2 data rows

    def test_all_expected_tab_names_present(self, tmp_path):
        _make_root(tmp_path)
        out = str(tmp_path / "test.xlsx")
        _ew.build_workbook(str(tmp_path), out)
        wb = openpyxl.load_workbook(out)
        expected = {"Cover", "Qualification"}   # only these two CSVs exist
        for name in expected:
            assert name in wb.sheetnames


# ===========================================================================
# default_output_path
# ===========================================================================

class TestDefaultOutputPath:
    def test_returns_xlsx_path(self, tmp_path):
        path = _ew.default_output_path(str(tmp_path))
        assert path.endswith(".xlsx")

    def test_path_under_excel_workbook_outputs(self, tmp_path):
        path = _ew.default_output_path(str(tmp_path))
        assert "excel_workbook" in path
        assert "outputs" in path

    def test_filename_contains_date(self, tmp_path):
        from datetime import datetime
        stamp = datetime.now().strftime("%Y%m%d")
        path = _ew.default_output_path(str(tmp_path))
        assert stamp in os.path.basename(path)


# ===========================================================================
# CLI main()
# ===========================================================================

class TestExcelWorkbookMain:
    def test_missing_root_returns_1(self, tmp_path, capsys):
        rc = _ew.main(["--root", str(tmp_path / "no_such_dir")])
        assert rc == 1

    def test_dry_run_returns_0_without_writing(self, tmp_path):
        _make_root(tmp_path)
        output = tmp_path / "should_not_exist.xlsx"
        rc = _ew.main(["--root", str(tmp_path), "--dry-run", "--output", str(output)])
        assert rc == 0
        assert not output.exists()

    def test_dry_run_prints_source_inventory(self, tmp_path, capsys):
        _make_root(tmp_path)
        _ew.main(["--root", str(tmp_path), "--dry-run"])
        out = capsys.readouterr().out
        assert "Qualification" in out

    def test_writes_xlsx_file(self, tmp_path):
        _make_root(tmp_path)
        output = str(tmp_path / "out.xlsx")
        rc = _ew.main(["--root", str(tmp_path), "--output", output])
        assert rc == 0
        assert os.path.isfile(output)

    def test_default_output_path_used_when_not_specified(self, tmp_path):
        _make_root(tmp_path)
        rc = _ew.main(["--root", str(tmp_path)])
        assert rc == 0
        # Check that *some* xlsx was created under excel_workbook/outputs/
        from pathlib import Path
        outputs_dir = Path(tmp_path) / "excel_workbook" / "outputs"
        xlsx_files  = list(outputs_dir.glob("*.xlsx"))
        assert len(xlsx_files) == 1
