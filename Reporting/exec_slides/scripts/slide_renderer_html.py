# Reporting/exec_slides/scripts/slide_renderer_html.py
"""HTML renderer for exec slides. f-string only; imports shared_design for tokens."""
import os, sys
from pathlib import Path

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.normpath(os.path.join(_SCRIPTS_DIR, "..", ".."))
_SHARED_SCRIPTS = os.path.join(_ROOT_DIR, "shared", "scripts")
if _SHARED_SCRIPTS not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS)

try:
    from shared_design import GOOGLE_FONTS_LINK, CSS_BASE, CSS_COMPONENTS
except ImportError:
    GOOGLE_FONTS_LINK = ""
    CSS_BASE = ""
    CSS_COMPONENTS = ""

_SLIDE_CSS = """
:root {
  --slide-navy: #1F3648;
  --slide-green: #548135;
  --slide-orange: #C55A11;
  --slide-blue: #4472C4;
  --slide-white: #FFFFFF;
  --slide-dark: #262626;
}
body { margin: 0; padding: 24px; background: #f0f2f5; font-family: "DM Sans", sans-serif; }
.slide-wrapper { margin-bottom: 40px; }
.slide-container {
  width: 1280px; height: 720px; position: relative;
  background: #fff; box-shadow: 0 4px 24px rgba(0,0,0,0.18);
  overflow: hidden; display: flex; flex-direction: column;
}
.slide-header {
  background: var(--slide-navy); color: var(--slide-white);
  padding: 14px 24px 10px; flex-shrink: 0; min-height: 88px;
}
.slide-title { font-size: 22px; font-weight: 700; margin: 0 0 6px; letter-spacing: -0.3px; }
.slide-subheader { font-size: 12px; font-weight: 400; margin: 0; line-height: 1.45; opacity: 0.92; }
.slide-body { display: flex; flex: 1; min-height: 0; }
.progress-col { flex: 1; border-right: 1px solid #e0e4e9; display: flex; flex-direction: column; }
.watch-col { flex: 1; display: flex; flex-direction: column; }
.section-chip {
  padding: 6px 14px; font-size: 11px; font-weight: 700;
  color: var(--slide-white); letter-spacing: 0.6px; flex-shrink: 0;
}
.progress-chip { background: var(--slide-green); }
.watch-chip { background: var(--slide-orange); }
.section-content { padding: 10px 14px; flex: 1; overflow: hidden; }
.bullet { display: flex; gap: 6px; margin-bottom: 8px; font-size: 10.5px; line-height: 1.45; color: var(--slide-dark); }
.bullet-dot { flex-shrink: 0; margin-top: 1px; }
.bold-lead { font-weight: 700; }
.bold-lead.green { color: var(--slide-green); }
.bold-lead.orange { color: var(--slide-orange); }
.focus-band {
  background: var(--slide-blue); color: var(--slide-white);
  padding: 8px 14px; flex-shrink: 0; min-height: 64px;
  display: flex; align-items: flex-start; gap: 16px;
}
.focus-label { font-size: 10px; font-weight: 700; letter-spacing: 0.5px; white-space: nowrap; padding-top: 2px; min-width: 60px; }
.focus-bullets { flex: 1; }
.focus-bullet { font-size: 10.5px; line-height: 1.4; margin-bottom: 4px; }
.slide-footer {
  background: var(--slide-navy); color: rgba(255,255,255,0.7);
  padding: 4px 14px; font-size: 8.5px; display: flex;
  justify-content: space-between; flex-shrink: 0;
}
@media print {
  body { padding: 0; background: none; }
  .slide-wrapper { margin: 0; page-break-after: always; }
  .slide-container { box-shadow: none; width: 100%; height: 100vh; }
}
.reference-panel {
  width: 1280px; margin: 8px 0 32px;
  font-family: "DM Sans", sans-serif; font-size: 11px;
}
.reference-panel summary {
  cursor: pointer; padding: 6px 12px;
  background: #f0f2f5; border: 1px solid #dde1e7; border-radius: 4px;
  color: #4a5568; font-weight: 600; letter-spacing: 0.3px;
  list-style: none; display: flex; align-items: center; gap: 6px;
}
.reference-panel summary::-webkit-details-marker { display: none; }
.reference-panel summary::before { content: "▶"; font-size: 9px; }
details[open] summary::before { content: "▼"; }
.reference-panel-body {
  padding: 12px 16px; border: 1px solid #dde1e7; border-top: none;
  border-radius: 0 0 4px 4px; background: #fafbfc;
}
.ref-section { margin-bottom: 10px; }
.ref-section-label {
  font-size: 10px; font-weight: 700; letter-spacing: 0.5px;
  color: #718096; margin-bottom: 4px; text-transform: uppercase;
}
.ref-bullet { margin-bottom: 6px; }
.ref-bullet-lead { font-weight: 600; color: #2d3748; }
.ref-source { color: #4a5568; margin-left: 12px; }
.ref-source::before { content: "→ "; color: #a0aec0; }
"""


def _bullet_html(bold_lead: str, body: str, lead_class: str) -> str:
    lead = f'<span class="bold-lead {lead_class}">{bold_lead}: </span>' if bold_lead else ""
    return (
        f'<div class="bullet">'
        f'<span class="bullet-dot">&#8226;</span>'
        f'<span>{lead}{body}</span>'
        f'</div>'
    )


def _build_reference_panel(slide_data: dict) -> str:
    """Build collapsible reference panel HTML for a slide.

    Returns empty string if no bullets have sources.
    """
    sections = [
        ("PROGRESS", slide_data.get("progress", []), "green"),
        ("WATCH AREAS", slide_data.get("watch_areas", []), "orange"),
        ("FOCUS AREAS", slide_data.get("focus_areas", []), "blue"),
    ]
    section_htmls = []
    for label, bullets, _ in sections:
        bullet_htmls = []
        for b in bullets:
            sources = b.get("sources") or []
            if not sources:
                continue
            lead = b.get("bold_lead") or b.get("body", "")[:60]
            src_lines = "".join(
                f'<div class="ref-source">{s}</div>' for s in sources
            )
            bullet_htmls.append(
                f'<div class="ref-bullet">'
                f'<div class="ref-bullet-lead">{lead}</div>'
                f'{src_lines}'
                f'</div>'
            )
        if bullet_htmls:
            section_htmls.append(
                f'<div class="ref-section">'
                f'<div class="ref-section-label">{label}</div>'
                + "".join(bullet_htmls)
                + '</div>'
            )

    if not section_htmls:
        return ""

    body = "\n".join(section_htmls)
    return (
        f'<div class="reference-panel">'
        f'<details>'
        f'<summary>Sources &amp; Citations</summary>'
        f'<div class="reference-panel-body">{body}</div>'
        f'</details>'
        f'</div>'
    )


def _slide_html(slide_data: dict, slide_num: int, total: int, week_start: str, week_end: str) -> str:
    title = slide_data.get("slide_title", "")
    subheader = slide_data.get("subheader", "")
    progress_bullets = "".join(
        _bullet_html(b.get("bold_lead", ""), b.get("body", ""), "green")
        for b in slide_data.get("progress", [])
    )
    watch_bullets = "".join(
        _bullet_html(b.get("bold_lead", ""), b.get("body", ""), "orange")
        for b in slide_data.get("watch_areas", [])
    )
    focus_bullets = "".join(
        f'<div class="focus-bullet">&#8226; {b.get("body", "")}</div>'
        for b in slide_data.get("focus_areas", [])
    )
    panel = _build_reference_panel(slide_data)
    return f"""
<div class="slide-wrapper">
  <div class="slide-container">
    <div class="slide-header">
      <p class="slide-title">{title}</p>
      <p class="slide-subheader">{subheader}</p>
    </div>
    <div class="slide-body">
      <div class="progress-col">
        <div class="section-chip progress-chip">PROGRESS</div>
        <div class="section-content">{progress_bullets}</div>
      </div>
      <div class="watch-col">
        <div class="section-chip watch-chip">KEY WATCH AREAS</div>
        <div class="section-content">{watch_bullets}</div>
      </div>
    </div>
    <div class="focus-band">
      <div class="focus-label">FOCUS AREAS</div>
      <div class="focus-bullets">{focus_bullets}</div>
    </div>
    <div class="slide-footer">
      <span>Week of {week_start} &#8211; {week_end}</span>
      <span>{slide_num} of {total}</span>
    </div>
  </div>
{panel}
</div>"""


def render_html(
    slides: list[dict],
    week_start: str,
    week_end: str,
    out_path: Path,
) -> None:
    """Render slide JSON list to a self-contained HTML file."""
    total = len(slides)
    slides_html = "\n".join(
        _slide_html(s, i + 1, total, week_start, week_end)
        for i, s in enumerate(slides)
    )
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=1320">
<title>BIOS Executive Update &#8211; Week of {week_start}</title>
{GOOGLE_FONTS_LINK}
<style>
{CSS_BASE}
{CSS_COMPONENTS}
{_SLIDE_CSS}
</style>
</head>
<body>
{slides_html}
</body>
</html>"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(page, encoding="utf-8")
