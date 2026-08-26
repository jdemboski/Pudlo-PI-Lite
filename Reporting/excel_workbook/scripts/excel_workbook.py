"""excel_workbook.py — Unified stakeholder Excel workbook for PI Enablement Lite.

Consolidates the key consumer CSVs from all three sources (JIRA, Smartsheet/IPP,
cross-source qualification) into a single, styled `.xlsx` file that can be
emailed to stakeholders in place of individual CSVs.

Sheet structure
---------------
0  Cover              — run metadata, source file inventory
1  Qualification       — cross-source signal table (main stakeholder view)
2  Release Mapping     — JIRA fix-version ↔ IPP release mapping status
3  Release Pressure    — JIRA ticket pressure per release
4  Fix Version Advisory— advisory signals for fix-version drift / mismatch
5  Gap Review          — releases with significant IPP ↔ JIRA delta
6  Gap Milestones      — milestone-level gap detail
7  IPP Readiness       — overall IPP completion by release
8  IPP At Risk         — at-risk and overdue milestones
9  IPP Accountability  — missing owner / assignment gaps
10 JIRA Hygiene        — executive hygiene dashboard
11 SLA Breaches        — JIRA issues breaching status SLA

Styling
-------
- Header row: bold white text on a source-keyed colour band
- Auto column widths capped at 50 characters
- Freeze row 1 on every data sheet
- Alternating row tint (very light grey on even rows)
- Signal column conditional colours on Qualification sheet
- Numeric cells right-aligned; number format applied to pct / count columns

CLI usage
---------
    python excel_workbook.py --root <Reporting/> [--output <path.xlsx>] [--dry-run]
"""

from __future__ import annotations

import argparse
import csv
import glob
import os
import sys
from datetime import datetime, timezone
from typing import Optional

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MAX_COL_WIDTH = 50    # characters — Excel clips anything wider
_MIN_COL_WIDTH = 8
_ALT_ROW_FILL  = PatternFill(fill_type="solid", fgColor="F2F2F2")   # light grey

# Signal column conditional colours (Qualification sheet)
_SIGNAL_COLOURS: dict[str, str] = {
    "significant_gap":          "FFD966",   # amber
    "significant_gap_inverse":  "FCE4D6",   # pale orange
    "no_match":                 "D9D9D9",   # grey
    "qualified":                "E2EFDA",   # green
    "marginal":                 "FFF2CC",   # pale yellow
}

# Source-keyed header colours
_SOURCE_COLOURS: dict[str, str] = {
    "cross_source": "1F4E79",   # dark blue
    "smartsheet":   "1E5631",   # dark green
    "jira":         "843C0C",   # dark orange
    "cover":        "2D2D2D",   # near-black
}

# Sheet definitions — ordered; glob is relative to Reporting/
_SHEET_DEFS: list[dict] = [
    {
        "sheet_name": "Qualification",
        "glob":       "cross_source/outputs/consumer/cross_source_qualification_*.csv",
        "source":     "cross_source",
        "description": "Cross-source JIRA ↔ IPP qualification signals by release.",
        "signal_col": "signal",   # column to colour-code
    },
    {
        "sheet_name": "Release Mapping",
        "glob":       "cross_source/outputs/consumer/release_mapping_report_*.csv",
        "source":     "cross_source",
        "description": "JIRA fix-version ↔ IPP release mapping status and match type.",
    },
    {
        "sheet_name": "Release Pressure",
        "glob":       "cross_source/outputs/consumer/cs_jira_release_pressure_*.csv",
        "source":     "cross_source",
        "description": "JIRA ticket pressure (open / in-progress counts) per release.",
    },
    {
        "sheet_name": "Fix Version Advisory",
        "glob":       "cross_source/outputs/consumer/cs_jira_fix_version_advisory_*.csv",
        "source":     "cross_source",
        "description": "Advisory signals for fix-version drift and version mismatches.",
    },
    {
        "sheet_name": "Gap Review",
        "glob":       "cross_source/outputs/consumer/gap_review_summary_*.csv",
        "source":     "cross_source",
        "description": "Releases with significant IPP ↔ JIRA completion delta (team annotation template).",
    },
    {
        "sheet_name": "Gap Milestones",
        "glob":       "cross_source/outputs/consumer/gap_review_milestones_*.csv",
        "source":     "cross_source",
        "description": "Milestone-level detail for gap releases.",
    },
    {
        "sheet_name": "IPP Readiness",
        "glob":       "Smartsheet/outputs/consumer/ss_ipp_release_readiness_*.csv",
        "source":     "smartsheet",
        "description": "Overall IPP milestone completion and readiness signal by release.",
    },
    {
        "sheet_name": "IPP At Risk",
        "glob":       "Smartsheet/outputs/consumer/ss_ipp_at_risk_overdue_*.csv",
        "source":     "smartsheet",
        "description": "At-risk and overdue milestones flagged for review.",
    },
    {
        "sheet_name": "IPP Accountability",
        "glob":       "Smartsheet/outputs/consumer/ss_ipp_accountability_gaps_*.csv",
        "source":     "smartsheet",
        "description": "Milestones with missing owner or accountability gaps.",
    },
    {
        "sheet_name": "JIRA Hygiene",
        "glob":       "JIRA/outputs/consumer/executive_hygiene_dashboard_*.csv",
        "source":     "jira",
        "description": "Executive hygiene dashboard — open age, stale items, missing fields.",
    },
    {
        "sheet_name": "SLA Breaches",
        "glob":       "JIRA/outputs/consumer/status_sla_breaches_*.csv",
        "source":     "jira",
        "description": "JIRA issues that have exceeded their status-based SLA.",
    },
]


# ---------------------------------------------------------------------------
# CSV discovery
# ---------------------------------------------------------------------------

def find_source_csv(reporting_root: str, glob_pattern: str) -> Optional[str]:
    """Return the most recently modified file matching *glob_pattern* under *reporting_root*.

    Returns ``None`` if no match is found.
    """
    pattern = os.path.normpath(os.path.join(reporting_root, glob_pattern))
    matches = glob.glob(pattern)
    if not matches:
        return None
    # Prefer the most recently modified file when multiple match (e.g. dated outputs)
    return max(matches, key=os.path.getmtime)


def collect_source_files(reporting_root: str) -> list[dict]:
    """Resolve each sheet definition to its source CSV path.

    Returns a list of dicts, one per sheet def, each enriched with:
      - ``csv_path``: resolved path (or ``None`` if not found)
      - ``found``: bool
    """
    results = []
    for defn in _SHEET_DEFS:
        csv_path = find_source_csv(reporting_root, defn["glob"])
        results.append({**defn, "csv_path": csv_path, "found": csv_path is not None})
    return results


# ---------------------------------------------------------------------------
# CSV loading
# ---------------------------------------------------------------------------

def load_csv(path: str) -> tuple[list[str], list[list[str]]]:
    """Return ``(headers, rows)`` from a CSV file.

    Headers are the first row; rows are lists of string values.  Empty files
    return ``([], [])``.
    """
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.reader(fh)
        rows = list(reader)
    if not rows:
        return [], []
    return rows[0], rows[1:]


# ---------------------------------------------------------------------------
# Style helpers
# ---------------------------------------------------------------------------

def _header_fill(hex_colour: str) -> PatternFill:
    return PatternFill(fill_type="solid", fgColor=hex_colour)


def _header_font() -> Font:
    return Font(bold=True, color="FFFFFF", size=11)


def _bold_font() -> Font:
    return Font(bold=True, size=11)


def auto_col_widths(ws) -> None:
    """Resize each column to fit its content, bounded to [_MIN_COL_WIDTH, _MAX_COL_WIDTH]."""
    col_widths: dict[int, int] = {}
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is None:
                continue
            length = len(str(cell.value))
            col = cell.column
            col_widths[col] = max(col_widths.get(col, 0), length)
    for col_idx, width in col_widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = max(
            _MIN_COL_WIDTH, min(width + 2, _MAX_COL_WIDTH)
        )


def apply_signal_formatting(ws, signal_col_idx: int) -> None:
    """Colour-code rows in *ws* based on the value of the signal column.

    *signal_col_idx* is 1-based (openpyxl convention).
    """
    for row_idx in range(2, ws.max_row + 1):   # skip header
        cell = ws.cell(row=row_idx, column=signal_col_idx)
        signal_val = str(cell.value or "").strip().lower()
        hex_colour = _SIGNAL_COLOURS.get(signal_val)
        if hex_colour:
            fill = PatternFill(fill_type="solid", fgColor=hex_colour)
            for col in range(1, ws.max_column + 1):
                ws.cell(row=row_idx, column=col).fill = fill


# ---------------------------------------------------------------------------
# Sheet writers
# ---------------------------------------------------------------------------

def write_cover_sheet(wb: openpyxl.Workbook, run_ts: str, source_summary: list[dict]) -> None:
    """Write the Cover sheet with run metadata and source file inventory."""
    ws = wb.active
    ws.title = "Cover"

    header_fill = _header_fill(_SOURCE_COLOURS["cover"])
    hf           = _header_font()
    bf           = _bold_font()

    # Title row
    ws.merge_cells("A1:D1")
    title_cell = ws["A1"]
    title_cell.value = "PI Enablement Lite — Stakeholder Workbook"
    title_cell.font  = Font(bold=True, size=14, color="FFFFFF")
    title_cell.fill  = header_fill
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28

    # Run metadata
    meta_rows = [
        ("Generated", run_ts),
        ("Platform", "PI Enablement Lite (multi-source SQLite reporting)"),
        ("Sources", "JIRA, Smartsheet/IPP, Cross-source qualification"),
        ("", ""),
    ]
    for offset, (label, value) in enumerate(meta_rows, start=2):
        ws.cell(row=offset, column=1, value=label).font = bf
        ws.cell(row=offset, column=2, value=value)
    ws.row_dimensions[2 + len(meta_rows) - 1].height = 6  # spacer

    # Source inventory header
    inv_start = 2 + len(meta_rows)
    inv_header_labels = ["Sheet", "Source", "CSV File", "Status"]
    for col, label in enumerate(inv_header_labels, start=1):
        c = ws.cell(row=inv_start, column=col, value=label)
        c.font = hf
        c.fill = _header_fill("404040")
        c.alignment = Alignment(horizontal="left", vertical="center")

    # Source rows
    for row_offset, defn in enumerate(source_summary, start=1):
        row_idx = inv_start + row_offset
        status  = "✓  Found" if defn["found"] else "—  Not available"
        fname   = os.path.basename(defn["csv_path"]) if defn["csv_path"] else "(not found)"
        values  = [defn["sheet_name"], defn["source"].replace("_", " ").title(), fname, status]
        alt_fill = _ALT_ROW_FILL if row_offset % 2 == 0 else None
        for col, val in enumerate(values, start=1):
            c = ws.cell(row=row_idx, column=col, value=val)
            if alt_fill:
                c.fill = alt_fill

    auto_col_widths(ws)
    ws.freeze_panes = "A2"


def write_data_sheet(
    wb: openpyxl.Workbook,
    sheet_name: str,
    source: str,
    description: str,
    headers: list[str],
    rows: list[list[str]],
    signal_col: Optional[str] = None,
) -> None:
    """Append a styled data sheet to *wb*.

    Args:
        sheet_name:  Tab label (max 31 chars for Excel compatibility).
        source:      Source key for header colour lookup.
        description: One-line description written as a sub-header.
        headers:     Column header names.
        rows:        Data rows as lists of string values.
        signal_col:  Column name whose values drive row colour-coding, or ``None``.
    """
    ws = wb.create_sheet(title=sheet_name[:31])

    if not headers:
        ws["A1"] = "No data available for this sheet."
        return

    header_fill = _header_fill(_SOURCE_COLOURS.get(source, "404040"))
    hf          = _header_font()

    # Header row
    for col, header in enumerate(headers, start=1):
        c = ws.cell(row=1, column=col, value=header)
        c.font      = hf
        c.fill      = header_fill
        c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=False)
    ws.row_dimensions[1].height = 20

    # Data rows
    for row_idx, row_data in enumerate(rows, start=2):
        alt_fill = _ALT_ROW_FILL if row_idx % 2 == 0 else None
        for col_idx, value in enumerate(row_data, start=1):
            c = ws.cell(row=row_idx, column=col_idx, value=value)
            if alt_fill:
                c.fill = alt_fill

    # Freeze header
    ws.freeze_panes = "A2"

    # Signal column conditional formatting
    if signal_col and signal_col in headers:
        sig_col_idx = headers.index(signal_col) + 1
        apply_signal_formatting(ws, sig_col_idx)

    # Column widths
    auto_col_widths(ws)

    # Description as a tab comment (cell A1 comment alternative: sheet tab tooltip)
    # Stored as a hidden row just after the data for reference
    desc_row = ws.max_row + 2
    c = ws.cell(row=desc_row, column=1, value=f"Source: {description}")
    c.font = Font(italic=True, color="808080", size=9)


def write_unavailable_sheet(wb: openpyxl.Workbook, sheet_name: str, glob_pattern: str) -> None:
    """Create a placeholder sheet for a CSV that was not found."""
    ws = wb.create_sheet(title=sheet_name[:31])
    ws["A1"] = "Data not available — source CSV not found."
    ws["A1"].font = Font(italic=True, color="808080")
    ws["A2"] = f"Expected pattern: {glob_pattern}"
    ws["A2"].font = Font(italic=True, color="AAAAAA", size=9)
    ws["A3"] = "Run the relevant pipeline step to generate this sheet's data."
    ws["A3"].font = Font(italic=True, color="AAAAAA", size=9)
    ws.column_dimensions["A"].width = 70


# ---------------------------------------------------------------------------
# Main builder
# ---------------------------------------------------------------------------

def build_workbook(reporting_root: str, output_path: str) -> dict:
    """Build the unified Excel workbook and write it to *output_path*.

    Returns a summary dict with keys:
      ``output_path``, ``sheets_written``, ``sheets_unavailable``, ``run_ts``
    """
    run_ts       = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    source_files = collect_source_files(reporting_root)

    wb = openpyxl.Workbook()

    # Cover sheet (uses wb.active — the default sheet created by Workbook())
    write_cover_sheet(wb, run_ts, source_files)

    sheets_written     = 0
    sheets_unavailable = 0

    for defn in source_files:
        if not defn["found"]:
            write_unavailable_sheet(wb, defn["sheet_name"], defn["glob"])
            sheets_unavailable += 1
            continue

        headers, rows = load_csv(defn["csv_path"])
        write_data_sheet(
            wb           = wb,
            sheet_name   = defn["sheet_name"],
            source       = defn["source"],
            description  = defn["description"],
            headers      = headers,
            rows         = rows,
            signal_col   = defn.get("signal_col"),
        )
        sheets_written += 1

    os.makedirs(os.path.dirname(output_path) if os.path.dirname(output_path) else ".", exist_ok=True)
    wb.save(output_path)

    return {
        "output_path":        output_path,
        "sheets_written":     sheets_written,
        "sheets_unavailable": sheets_unavailable,
        "run_ts":             run_ts,
    }


# ---------------------------------------------------------------------------
# Default output path helper
# ---------------------------------------------------------------------------

def default_output_path(reporting_root: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d")
    return os.path.normpath(
        os.path.join(reporting_root, "excel_workbook", "outputs", f"pi_enablement_{stamp}.xlsx")
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="PI Enablement Lite — unified stakeholder Excel workbook generator.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--root", required=True,
                   help="Path to the Reporting/ root directory.")
    p.add_argument("--output", default="",
                   help="Output path for the .xlsx file. Defaults to excel_workbook/outputs/pi_enablement_YYYYMMDD.xlsx")
    p.add_argument("--dry-run", action="store_true",
                   help="Print the list of source CSVs that would be included without writing the workbook.")
    return p


def main(argv=None) -> int:
    p    = _build_parser()
    args = p.parse_args(argv)

    root = os.path.normpath(args.root)
    if not os.path.isdir(root):
        print(f"[excel_workbook] ERROR: Reporting root not found: {root}", file=sys.stderr)
        return 1

    output_path = os.path.normpath(args.output) if args.output else default_output_path(root)

    source_files = collect_source_files(root)
    found   = sum(1 for d in source_files if d["found"])
    missing = len(source_files) - found

    if args.dry_run:
        print(f"\nDry run — reporting root: {root}")
        print(f"Output would be written to: {output_path}\n")
        for defn in source_files:
            mark = "✓" if defn["found"] else "—"
            csv_name = os.path.basename(defn["csv_path"]) if defn["csv_path"] else "(not found)"
            print(f"  [{mark}] {defn['sheet_name']:<22} {csv_name}")
        print(f"\n  {found} available, {missing} not found.\n")
        return 0

    print(f"[excel_workbook] Building workbook → {output_path}")
    summary = build_workbook(root, output_path)
    print(
        f"[excel_workbook] Done — {summary['sheets_written']} sheets written, "
        f"{summary['sheets_unavailable']} unavailable. "
        f"Output: {summary['output_path']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
