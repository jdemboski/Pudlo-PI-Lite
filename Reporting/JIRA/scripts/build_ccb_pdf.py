"""build_ccb_pdf.py -- CCB Readiness Briefing markdown -> styled PDF.

Converts the assembled CCB brief markdown to a print-quality HTML document
matching the CCB Readiness Briefing visual spec, then converts to PDF via
wkhtmltopdf (if available).

Usage
-----
    python build_ccb_pdf.py --input brief.md [--output brief.pdf]
    python build_ccb_pdf.py --input brief.md --html-only    # HTML preview only

wkhtmltopdf install
-------------------
    Windows: https://wkhtmltopdf.org/downloads.html
             -> C:\\Program Files\\wkhtmltopdf\\bin\\wkhtmltopdf.exe
    Without it the script writes brief_<date>.html; open in Chrome and
    use File > Print > Save as PDF for a quick fallback.

Visual spec
-----------
    Font     : Helvetica/Arial sans-serif  (10pt body, line-height 1.45)
    Navy     : #1b3a6b  -- H1, H2, H3, table headers
    Gold     : #c8860a  -- H4 subsection labels, recommendation/posture lines
    Body     : #1a1a1a
    Meta     : #666
    Footer   : #888
    Table    : navy header; #eef1f6 even-row stripe; #d7dde5 cell borders
    Markers  : single solid-square (u25a0) for CR Recommended Decision
               double solid-square for RAID CCB Posture
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

try:
    import markdown
except ImportError:
    sys.exit("ERROR: 'markdown' package missing.  Run: pip install markdown")


# ==============================================================================
# CSS
# ==============================================================================

_CSS = r"""
/* ============================================================
   Page / Reset
   ============================================================ */
* { box-sizing: border-box; margin: 0; padding: 0; }

body {
    font-family: Helvetica, Arial, sans-serif;
    font-size: 10pt;
    line-height: 1.45;
    color: #1a1a1a;
    background: #ffffff;
}

/* ============================================================
   Document header block
   ============================================================ */
p.doc-title {
    font-size: 19pt;
    font-weight: bold;
    color: #1b3a6b;
    margin-bottom: 5px;
    line-height: 1.2;
}
p.doc-subhead {
    font-size: 9pt;
    color: #666;
    margin-bottom: 3px;
}
p.doc-provenance {
    font-size: 9pt;
    color: #666;
    font-style: italic;
    margin-bottom: 10px;
}
hr.doc-rule {
    border: none;
    border-top: 1.5px solid #a9bcd6;
    margin: 10px 0 18px;
}

/* ============================================================
   Headings
   ============================================================ */

/* Major sections: Key Things to Know, Decision Summary, Conditions */
h2.section-header {
    font-size: 15pt;
    font-weight: bold;
    color: #1b3a6b;
    margin-top: 22px;
    margin-bottom: 10px;
    padding-top: 14px;
    border-top: 1px solid #a9bcd6;
    page-break-after: avoid;
}

/* Section separators: "Change Requests -- Full Review", "RAID Escalations..." */
h2.section-sep {
    font-size: 15pt;
    font-weight: bold;
    color: #1b3a6b;
    margin-top: 28px;
    margin-bottom: 12px;
    padding-top: 16px;
    border-top: 2px solid #a9bcd6;
    page-break-after: avoid;
}

/* Individual issue headers: BDEV-XXXXX -- Title */
h2.item-header {
    font-size: 12.5pt;
    font-weight: bold;
    color: #1b3a6b;
    margin-top: 22px;
    margin-bottom: 4px;
    padding-top: 14px;
    border-top: 1px solid #d7dde5;
    page-break-after: avoid;
}

/* Subsection labels: Change Summary, Items in Scope, CCB Decision Points */
h4.subsection-label {
    font-size: 10.5pt;
    font-weight: bold;
    color: #c8860a;
    margin-top: 12px;
    margin-bottom: 5px;
    page-break-after: avoid;
}

/* Recommendation line: Approve / Defer */
h4.recommendation {
    font-size: 10.5pt;
    font-weight: bold;
    color: #c8860a;
    margin-top: 12px;
    margin-bottom: 5px;
    page-break-after: avoid;
}
h4.recommendation::before {
    content: "\25A0\00A0";
    color: #c8860a;
}

/* RAID posture line */
h4.posture {
    font-size: 10.5pt;
    font-weight: bold;
    color: #c8860a;
    margin-top: 12px;
    margin-bottom: 5px;
    page-break-after: avoid;
}
h4.posture::before {
    content: "\25A0\25A0\00A0";
    color: #c8860a;
}

/* ============================================================
   Meta lines  (priority · status · due · assignee)
   ============================================================ */
p.meta-line {
    font-size: 9pt;
    color: #666;
    margin-top: 2px;
    margin-bottom: 8px;
}

/* ============================================================
   Body text
   ============================================================ */
p { margin-bottom: 7px; }
ul, ol { margin: 6px 0 8px 20px; }
li { margin-bottom: 4px; }
strong { font-weight: bold; }
em     { font-style: italic; }

/* ============================================================
   Tables
   ============================================================ */
table {
    width: 100%;
    border-collapse: collapse;
    margin: 8px 0 14px;
    font-size: 9.3pt;
}
thead tr { background: #1b3a6b; }
thead th {
    padding: 5px 8px;
    font-weight: bold;
    color: #ffffff;
    text-align: left;
    border-bottom: 2px solid #1b3a6b;
}
tbody tr:nth-child(even) { background: #eef1f6; }
tbody tr:nth-child(odd)  { background: #ffffff; }
tbody td {
    padding: 4px 8px;
    border-bottom: 1px solid #d7dde5;
    vertical-align: top;
}

/* ============================================================
   Code / issue keys in backticks
   ============================================================ */
code {
    font-family: Helvetica, Arial, sans-serif;
    font-weight: bold;
    font-size: inherit;
    background: none;
    color: #1a1a1a;
}

/* ============================================================
   Blockquotes  (footnotes: "Plus N additional items")
   ============================================================ */
blockquote {
    font-size: 9pt;
    color: #555;
    border-left: 3px solid #d7dde5;
    padding: 2px 10px;
    margin: 4px 0 6px 4px;
}
blockquote p { margin-bottom: 0; }

/* ============================================================
   Horizontal rules (between individual items)
   ============================================================ */
hr {
    border: none;
    border-top: 1px solid #d7dde5;
    margin: 16px 0;
}

/* ============================================================
   Footer
   ============================================================ */
div.doc-footer {
    margin-top: 28px;
    padding-top: 10px;
    border-top: 1px solid #d7dde5;
    font-size: 8.5pt;
    color: #888;
    font-style: italic;
}
div.doc-footer p { margin-bottom: 0; }

/* ============================================================
   OVERDUE marker
   ============================================================ */
span.overdue { font-weight: bold; }

/* ============================================================
   Print safety
   ============================================================ */
@media print {
    h2, h4        { page-break-after: avoid; }
    table         { page-break-inside: avoid; }
    tr            { page-break-inside: avoid; }
    blockquote    { page-break-inside: avoid; }
}
"""

_HTML_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>{title}</title>
  <style>
{css}
  </style>
</head>
<body>
{body}
</body>
</html>"""


# ==============================================================================
# Step 1 -- Pre-process markdown
# ==============================================================================

def preprocess_markdown(text: str) -> str:
    """
    Strip leading whitespace from heading/table/HR lines that got accidentally
    indented by the assembler's textwrap.dedent blocks.
    """
    lines = text.splitlines()
    out = []
    for line in lines:
        stripped = line.lstrip()
        if (
            stripped.startswith("#")          # headings
            or stripped.startswith("|")       # table rows
            or stripped == "---"              # HR / thematic break
            or stripped.startswith("> ")      # blockquote
        ):
            out.append(stripped)
        else:
            out.append(line)
    return "\n".join(out)


# ==============================================================================
# Step 2 -- Convert markdown to HTML
# ==============================================================================

def markdown_to_html(text: str) -> str:
    """Run Python-markdown with table support."""
    md = markdown.Markdown(
        extensions=["tables", "fenced_code", "sane_lists"],
        output_format="html",
    )
    return md.convert(text)


# ==============================================================================
# Step 3 -- Post-process HTML (add CSS classes)
# ==============================================================================

def postprocess_html(raw_html: str) -> str:
    """
    Walk the HTML line by line with a small state machine and apply
    CSS classes per the visual spec.

    State machine:
        header_title       -- just saw the document title H1
        header_subhead     -- just emitted doc-subhead
        header_provenance  -- just emitted doc-provenance
        after_item         -- just emitted an item-header H2
        main               -- all other content
    """
    state = "start"
    h1_count = 0
    result = []

    for line in raw_html.splitlines():

        # ------------------------------------------------------------------ H1
        if re.match(r"^<h1>", line, re.I):
            h1_count += 1
            inner = _extract_inner("h1", line)
            if h1_count == 1:
                # Document title
                result.append(f'<p class="doc-title">{inner}</p>')
                state = "header_title"
            else:
                # Section separator ("Change Requests -- Full Review", etc.)
                result.append(f'<h2 class="section-sep">{inner}</h2>')
                state = "main"
            continue

        # ------------------------------------------------------------------ H2
        if re.match(r"^<h2>", line, re.I):
            inner = _extract_inner("h2", line)
            if re.search(r"BDEV-\d+", inner):
                result.append(f'<h2 class="item-header">{inner}</h2>')
                state = "after_item"
            else:
                result.append(f'<h2 class="section-header">{inner}</h2>')
                state = "main"
            continue

        # ------------------------------------------------------------------ H3 -> H4
        if re.match(r"^<h3>", line, re.I):
            inner = _extract_inner("h3", line)
            if re.search(r"Recommended Decision", inner, re.I):
                result.append(f'<h4 class="recommendation">{inner}</h4>')
            elif re.search(r"CCB Posture", inner, re.I):
                result.append(f'<h4 class="posture">{inner}</h4>')
            else:
                result.append(f'<h4 class="subsection-label">{inner}</h4>')
            state = "main"
            continue

        # ------------------------------------------------------------------ HR
        if line.strip() in ("<hr />", "<hr/>", "<hr>"):
            if state == "header_title" or state == "header_provenance":
                result.append('<hr class="doc-rule" />')
            else:
                result.append("<hr />")
            state = "main"
            continue

        # ------------------------------------------------------------------ <p>
        if re.match(r"^<p>", line, re.I):
            if state == "header_title" and "<strong>" in line:
                # Program name / item counts
                result.append(line.replace("<p>", '<p class="doc-subhead">', 1))
                state = "header_subhead"
                continue

            if state in ("header_title", "header_subhead") and "<em>" in line:
                # Data provenance line
                result.append(line.replace("<p>", '<p class="doc-provenance">', 1))
                state = "header_provenance"
                continue

            if state == "after_item" and "<strong>" in line:
                # Priority · Status · Due · Assignee meta line
                result.append(line.replace("<p>", '<p class="meta-line">', 1))
                state = "main"
                continue

            if "<em>Generated " in line or line.startswith("<p><em>*Generated"):
                # Footer provenance
                result.append(f'<div class="doc-footer">{line}</div>')
                state = "main"
                continue

            # Any non-empty paragraph resets header/item states
            if state in ("header_title", "header_subhead", "after_item"):
                state = "main"

        # ------------------------------------------------------------------ Default
        if state in ("header_title", "after_item") and line.strip():
            state = "main"

        result.append(line)

    html = "\n".join(result)

    # ------------------------------------------------------------------
    # Bold bare BDEV-NNNNN keys that aren't already inside <strong> or
    # a tag attribute.  Use a two-pass approach to avoid double-wrapping.
    # ------------------------------------------------------------------
    # First, normalise <strong><strong>BDEV-X</strong></strong>
    html = re.sub(r"<strong><strong>(BDEV-\d+)</strong></strong>",
                  r"<strong>\1</strong>", html)

    # Then bold any bare occurrences (not already wrapped)
    def _bold_key(m):
        key = m.group(1)
        preceding = html[max(0, m.start() - 8):m.start()]
        # Skip if immediately preceded by <strong> or inside a tag
        if preceding.endswith("<strong>") or re.search(r"<[^>]*$", preceding):
            return key
        return f"<strong>{key}</strong>"

    html = re.sub(r"(?<![\"'\-\w])(BDEV-\d{4,6})(?!\w)", _bold_key, html)

    # Normalise any double-wrapping that slipped through
    html = re.sub(r"<strong><strong>(BDEV-\d+)</strong></strong>",
                  r"<strong>\1</strong>", html)

    # Mark OVERDUE in bold
    html = re.sub(r"\b(OVERDUE)\b", r'<span class="overdue">\1</span>', html)

    return html


def _extract_inner(tag: str, line: str) -> str:
    """Return the content between <tagN>...</tagN> on a single line."""
    m = re.match(rf"^<{tag}[^>]*>(.*)</{tag}>$", line, re.I)
    return m.group(1) if m else line


# ==============================================================================
# Step 4 -- Assemble full HTML document
# ==============================================================================

def build_html(md_path: str) -> tuple[str, str]:
    """
    Read markdown, pre-process, convert, post-process, wrap in full HTML.
    Returns (html_string, document_title).
    """
    text = Path(md_path).read_text(encoding="utf-8")

    # Extract title for the <title> tag before we transform headings
    title_match = re.search(r"^#\s+(.+)", text, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else "CCB Readiness Briefing"

    text = preprocess_markdown(text)
    body  = markdown_to_html(text)
    body  = postprocess_html(body)

    html = _HTML_TEMPLATE.format(
        title=title,
        css=_CSS,
        body=body,
    )
    return html, title


# ==============================================================================
# Step 5 -- PDF conversion (wkhtmltopdf → Edge headless fallback)
# ==============================================================================

def find_wkhtmltopdf() -> str | None:
    """Search PATH and common Windows install dirs for wkhtmltopdf."""
    exe = shutil.which("wkhtmltopdf")
    if exe:
        return exe
    for c in [
        r"C:\Program Files\wkhtmltopdf\bin\wkhtmltopdf.exe",
        r"C:\Program Files (x86)\wkhtmltopdf\bin\wkhtmltopdf.exe",
    ]:
        if os.path.isfile(c):
            return c
    return None


def find_edge() -> str | None:
    """Search common Windows install paths for Microsoft Edge."""
    exe = shutil.which("msedge")
    if exe:
        return exe
    for c in [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]:
        if os.path.isfile(c):
            return c
    return None


def convert_to_pdf(html_path: str, pdf_path: str, wkhtml: str) -> None:
    """Run wkhtmltopdf to produce the final PDF."""
    cmd = [
        wkhtml,
        "--enable-local-file-access",
        "--page-size",      "A4",
        "--margin-top",     "18mm",
        "--margin-bottom",  "18mm",
        "--margin-left",    "20mm",
        "--margin-right",   "20mm",
        "--encoding",       "UTF-8",
        "--print-media-type",
        "--footer-right",   "Page [page] of [topage]",
        "--footer-font-size", "8",
        "--footer-font-name", "Arial",
        "--footer-spacing",   "5",
        "--quiet",
        html_path,
        pdf_path,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"wkhtmltopdf failed:\n{r.stderr.strip()}")


def convert_to_pdf_edge(html_path: str, pdf_path: str, edge: str) -> None:
    """Use Microsoft Edge headless to print HTML to PDF."""
    file_url = Path(html_path).resolve().as_uri()
    user_data = Path(html_path).parent / ".edge_tmp_profile"
    cmd = [
        edge,
        "--headless=new",
        "--disable-gpu",
        f"--user-data-dir={user_data}",
        f"--print-to-pdf={pdf_path}",
        "--print-to-pdf-no-header",
        "--no-margins",
        file_url,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"Edge headless failed:\n{r.stderr.strip()}")


# ==============================================================================
# CLI
# ==============================================================================

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Convert CCB brief markdown to styled PDF."
    )
    ap.add_argument("--input",     required=True,
                    help="Path to the assembled brief .md file")
    ap.add_argument("--output",    default=None,
                    help="Output .pdf path (default: <run_dir>/<stem>.pdf)")
    ap.add_argument("--html-only", action="store_true",
                    help="Write the intermediate HTML only; skip PDF conversion")
    args = ap.parse_args()

    md_path = Path(args.input).resolve()
    if not md_path.is_file():
        sys.exit(f"ERROR: Input not found: {md_path}")

    run_dir  = md_path.parent
    stem     = md_path.stem
    html_out = run_dir / f"{stem}.html"
    pdf_out  = Path(args.output).resolve() if args.output else run_dir / f"{stem}.pdf"

    # --- HTML ---
    print(f"[pdf_builder] Building HTML from {md_path.name} ...")
    html, title = build_html(str(md_path))
    html_out.write_text(html, encoding="utf-8")
    print(f"[pdf_builder] HTML -> {html_out}")

    if args.html_only:
        print("[pdf_builder] --html-only: done.")
        return

    # --- PDF ---
    wkhtml = find_wkhtmltopdf()
    if wkhtml:
        print("[pdf_builder] Converting to PDF via wkhtmltopdf ...")
        convert_to_pdf(str(html_out), str(pdf_out), wkhtml)
        print(f"[pdf_builder] PDF  -> {pdf_out}")
        return

    edge = find_edge()
    if edge:
        print("[pdf_builder] wkhtmltopdf not found — using Edge headless ...")
        convert_to_pdf_edge(str(html_out), str(pdf_out), edge)
        print(f"[pdf_builder] PDF  -> {pdf_out}")
        return

    print()
    print("[pdf_builder] No PDF renderer found (wkhtmltopdf or Edge).")
    print(f"[pdf_builder] HTML is at: {html_out}")
    print("[pdf_builder] Open in Chrome/Edge -> File > Print -> Save as PDF as a fallback.")


if __name__ == "__main__":
    main()
