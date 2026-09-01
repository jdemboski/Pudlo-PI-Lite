"""hr_render.py — HTML report renderer for the Program Health Report.

Library module — no CLI.  Takes a fully-authored report payload (dict with
cover info + list of authored section dicts) and produces a self-contained
HTML file.  Uses shared_design.py for all CSS tokens.

Public API
----------
render_report(payload, output_path) -> str
"""

from __future__ import annotations

import html
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# sys.path bootstrap
# ---------------------------------------------------------------------------

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shared" / "scripts"))

from shared_design import head_block  # noqa: E402

_SCRIPT_NAME = "hr_render"

# ---------------------------------------------------------------------------
# Report-specific CSS
# ---------------------------------------------------------------------------

REPORT_EXTRA_CSS = """
/* ── Cover page ─────────────────────────────────────────────────────────── */
.pi-report-cover {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 60vh;
  background: var(--pi-chrome-bg);
  padding: var(--sp-12) var(--sp-8);
  margin-bottom: var(--sp-8);
}
.pi-cover-content {
  text-align: center;
  max-width: 640px;
}
.pi-cover-program {
  font-size: var(--pi-text-sm);
  font-weight: 600;
  color: var(--pi-chrome-muted);
  letter-spacing: 0.08em;
  text-transform: uppercase;
  margin: 0 0 var(--sp-3);
}
.pi-cover-title {
  font-size: clamp(2rem, 5vw, 3.25rem);
  font-weight: 800;
  color: var(--pi-chrome-text);
  margin: 0 0 var(--sp-2);
  line-height: 1.1;
}
.pi-cover-subtitle {
  font-size: var(--pi-text-lg);
  color: var(--pi-chrome-muted);
  margin: 0 0 var(--sp-6);
}
.pi-cover-date,
.pi-cover-generated {
  font-size: var(--pi-text-sm);
  color: var(--pi-chrome-muted);
  font-family: var(--pi-font-mono, "DM Mono", monospace);
  margin: 0 0 var(--sp-1);
}

/* ── Review gate banner ─────────────────────────────────────────────────── */
.pi-review-banner {
  background: oklch(0.97 0.05 68);
  border-left: 4px solid var(--pi-warning);
  color: oklch(0.28 0.10 68);
  padding: var(--sp-3) var(--sp-5);
  font-size: var(--pi-text-sm);
  font-weight: 600;
  margin-bottom: var(--sp-6);
}

/* ── Key Things to Know ─────────────────────────────────────────────────── */
.pi-report-kttk {
  max-width: 1100px;
  margin: 0 auto var(--sp-10);
  padding: var(--sp-6) var(--sp-8);
  background: var(--pi-surface);
  border-radius: var(--pi-r-md);
  box-shadow: var(--pi-shadow-sm);
}
.pi-report-kttk h2 {
  font-size: var(--pi-text-xl);
  font-weight: 700;
  margin: 0 0 var(--sp-4);
  color: var(--pi-text);
}
.pi-kttk-table th,
.pi-kttk-table td {
  vertical-align: top;
}
.pi-program-narrative {
  margin-top: var(--sp-5);
  font-size: var(--pi-text-sm);
  color: var(--pi-text-muted);
  line-height: 1.6;
  white-space: pre-line;
}

/* ── Status chips ───────────────────────────────────────────────────────── */
.pi-status-chip {
  display: inline-block;
  padding: 3px 10px;
  border-radius: var(--pi-r-pill);
  font-size: var(--pi-text-sm);
  font-weight: 600;
  white-space: nowrap;
}
.pi-chip-on-track  { background: oklch(0.92 0.06 142); color: oklch(0.30 0.12 142); }
.pi-chip-at-risk   { background: oklch(0.95 0.06 68);  color: oklch(0.35 0.12 68);  }
.pi-chip-impacted  { background: oklch(0.95 0.05 22);  color: oklch(0.35 0.15 22);  }
.pi-chip-on-hold   { background: var(--pi-surface-3);  color: var(--pi-text-muted); }
.pi-chip-complete  { background: var(--pi-accent-dim); color: var(--pi-accent-text); }

/* ── Section card ───────────────────────────────────────────────────────── */
.pi-report-section {
  max-width: 1100px;
  margin: 0 auto var(--sp-10);
  background: var(--pi-surface);
  border-radius: var(--pi-r-md);
  box-shadow: var(--pi-shadow-sm);
  overflow: hidden;
}
.pi-section-header {
  background: var(--pi-chrome-bg);
  padding: var(--sp-4) var(--sp-6);
  display: flex;
  align-items: center;
  gap: var(--sp-4);
}
.pi-section-date {
  font-size: var(--pi-text-xs);
  font-family: var(--pi-font-mono, "DM Mono", monospace);
  color: var(--pi-chrome-muted);
  white-space: nowrap;
}
.pi-section-title {
  flex: 1;
  font-size: var(--pi-text-lg);
  font-weight: 700;
  color: var(--pi-chrome-text);
  margin: 0;
}
.pi-section-leader {
  font-size: var(--pi-text-xs);
  color: var(--pi-chrome-muted);
  white-space: nowrap;
}

/* ── Top Focus Areas ────────────────────────────────────────────────────── */
.pi-top-focus {
  background: oklch(0.96 0.03 196);
  border-bottom: 1px solid oklch(0.88 0.05 196);
  padding: var(--sp-4) var(--sp-6);
}
.pi-top-focus h3 {
  font-size: var(--pi-text-sm);
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: oklch(0.35 0.10 196);
  margin: 0 0 var(--sp-2);
}
.pi-top-focus ul {
  margin: 0;
  padding-left: var(--sp-5);
}
.pi-top-focus li {
  font-size: var(--pi-text-sm);
  color: oklch(0.28 0.08 196);
  margin-bottom: var(--sp-1);
  line-height: 1.4;
}
.pi-bottom-line {
  background: oklch(0.97 0.02 240);
  border-bottom: 1px solid oklch(0.89 0.03 240);
  padding: var(--sp-4) var(--sp-6);
}
.pi-bottom-line h3 {
  font-size: var(--pi-text-sm);
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: oklch(0.32 0.08 240);
  margin: 0 0 var(--sp-2);
}
.pi-bottom-line p {
  margin: 0;
  font-size: var(--pi-text-base);
  line-height: 1.5;
  color: var(--pi-text);
}

/* ── Two-column section body ────────────────────────────────────────────── */
.pi-section-body {
  display: flex;
  gap: 0;
  align-items: flex-start;
}
.pi-milestones-col {
  flex: 0 0 45%;
  padding: var(--sp-5) var(--sp-6);
  border-right: 1px solid var(--pi-border);
}
.pi-activities-col {
  flex: 1;
  padding: var(--sp-5) var(--sp-6);
}
.pi-milestones-col h4,
.pi-activities-col h4 {
  font-size: var(--pi-text-sm);
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--pi-text-muted);
  margin: 0 0 var(--sp-3);
}
.pi-activities-accomplished,
.pi-activities-planned {
  margin-bottom: var(--sp-5);
}
.pi-activities-accomplished ul,
.pi-activities-planned ul {
  margin: 0;
  padding-left: var(--sp-5);
}
.pi-activities-accomplished li,
.pi-activities-planned li {
  font-size: var(--pi-text-sm);
  color: var(--pi-text);
  margin-bottom: var(--sp-1);
  line-height: 1.5;
}

/* ── RAG badges ─────────────────────────────────────────────────────────── */
.pi-rag {
  display: inline-block;
  padding: 2px 8px;
  border-radius: var(--pi-r-pill);
  font-size: var(--pi-text-xs);
  font-weight: 700;
  font-family: var(--pi-font-mono, "DM Mono", monospace);
}
.pi-rag-c  { background: var(--pi-accent);     color: white; }
.pi-rag-g  { background: oklch(0.55 0.17 142); color: white; }
.pi-rag-y  { background: oklch(0.75 0.15 68);  color: oklch(0.2 0 0); }
.pi-rag-r  { background: oklch(0.52 0.22 22);  color: white; }
.pi-rag-ns { background: var(--pi-surface-3);  color: var(--pi-text-muted); }

/* ── Shared table styles ────────────────────────────────────────────────── */
.pi-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--pi-text-sm);
}
.pi-table th {
  background: var(--pi-surface-2);
  font-weight: 700;
  font-size: var(--pi-text-xs);
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--pi-text-muted);
  padding: var(--sp-2) var(--sp-3);
  text-align: left;
  border-bottom: 1px solid var(--pi-border-strong);
}
.pi-table td {
  padding: var(--sp-2) var(--sp-3);
  border-bottom: 1px solid var(--pi-border);
  vertical-align: top;
  color: var(--pi-text);
  line-height: 1.4;
}
.pi-table tr:last-child td {
  border-bottom: none;
}

/* ── Priority badges ────────────────────────────────────────────────────── */
.pi-priority {
  display: inline-block;
  padding: 1px 7px;
  border-radius: var(--pi-r-sm);
  font-size: var(--pi-text-xs);
  font-weight: 700;
  font-family: var(--pi-font-mono, "DM Mono", monospace);
}
.pi-priority-critical { background: oklch(0.95 0.05 22);  color: oklch(0.35 0.15 22); }
.pi-priority-high     { background: oklch(0.95 0.06 68);  color: oklch(0.35 0.12 68); }
.pi-priority-medium   { background: oklch(0.96 0.03 196); color: oklch(0.35 0.10 196); }
.pi-priority-low      { background: var(--pi-surface-2);  color: var(--pi-text-muted); }

/* ── RAID table ─────────────────────────────────────────────────────────── */
.pi-raids {
  padding: 0 var(--sp-6) var(--sp-6);
  border-top: 1px solid var(--pi-border);
}
.pi-raids h4 {
  font-size: var(--pi-text-sm);
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--pi-text-muted);
  margin: var(--sp-5) 0 var(--sp-3);
}

/* ── Key Takeaways ──────────────────────────────────────────────────────── */
.pi-report-takeaways {
  max-width: 1100px;
  margin: 0 auto var(--sp-10);
  padding: var(--sp-6) var(--sp-8);
  background: var(--pi-surface);
  border-radius: var(--pi-r-md);
  box-shadow: var(--pi-shadow-sm);
}
.pi-report-takeaways h2 {
  font-size: var(--pi-text-xl);
  font-weight: 700;
  margin: 0 0 var(--sp-4);
  color: var(--pi-text);
}
.pi-takeaways-list {
  margin: 0;
  padding-left: var(--sp-5);
}
.pi-takeaways-list li {
  font-size: var(--pi-text-sm);
  color: var(--pi-text);
  margin-bottom: var(--sp-2);
  line-height: 1.5;
}

/* ── Footer ─────────────────────────────────────────────────────────────── */
.pi-report-footer {
  max-width: 1100px;
  margin: 0 auto var(--sp-12);
  padding: var(--sp-4) var(--sp-8);
  border-top: 1px solid var(--pi-border);
  font-size: var(--pi-text-xs);
  color: var(--pi-text-subtle);
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-family: var(--pi-font-mono, "DM Mono", monospace);
}

/* ── Empty state ────────────────────────────────────────────────────────── */
.pi-empty {
  font-size: var(--pi-text-sm);
  color: var(--pi-text-muted);
  font-style: italic;
  margin: var(--sp-2) 0;
}
"""


# ---------------------------------------------------------------------------
# Helper: HTML-escape shorthand
# ---------------------------------------------------------------------------

def _e(value: object) -> str:
    """HTML-escape a value, coercing None to empty string."""
    return html.escape(str(value) if value is not None else "")


def _status_slug(status_chip: str) -> str:
    """Derive CSS slug from status chip label: 'On Track' → 'on-track'."""
    return (status_chip or "").lower().replace(" ", "-")


def _rag_class(rag_flag: str) -> str:
    """Map a RAG flag character to the pi-rag-* CSS class suffix."""
    return (rag_flag or "ns").lower()


# ---------------------------------------------------------------------------
# Section renderers
# ---------------------------------------------------------------------------

def _render_milestones(milestones: list) -> str:
    if not milestones:
        return '<p class="pi-empty">No milestone data available for this section.</p>'

    rows = []
    for m in milestones:
        rag = _e(m.get("rag_flag") or "NS")
        rag_cls = _rag_class(m.get("rag_flag") or "NS")
        label = _e(m.get("label") or "")
        planned = _e(m.get("planned_end") or "—")
        rows.append(
            f"<tr>"
            f"<td>{label}</td>"
            f"<td>{planned}</td>"
            f'<td><span class="pi-rag pi-rag-{rag_cls}">{rag}</span></td>'
            f"</tr>"
        )
    rows_html = "\n".join(rows)
    return (
        '<table class="pi-table pi-milestone-table">'
        "<thead><tr><th>Milestone</th><th>Planned</th><th>Status</th></tr></thead>"
        f"<tbody>\n{rows_html}\n</tbody>"
        "</table>"
    )


def _render_bullets(items: list, empty_msg: str) -> str:
    if not items:
        return f'<p class="pi-empty">{html.escape(empty_msg)}</p>'
    lis = "\n".join(f"<li>{_e(item)}</li>" for item in items)
    return f"<ul>\n{lis}\n</ul>"


def _render_raids(section: dict) -> str:
    """Render RAID table from raid_narratives (enriched list)."""
    raid_narratives: list = section.get("raid_narratives") or []
    if not raid_narratives:
        return ""

    rows = []
    for rn in raid_narratives:
        issue_key = _e(rn.get("issue_key") or "")
        summary = _e(rn.get("summary") or "")
        priority_raw = rn.get("priority") or ""
        priority = _e(priority_raw)
        priority_cls = priority_raw.lower().replace(" ", "-") if priority_raw else "low"
        narrative = _e(rn.get("narrative") or "")
        # updated_at from raids list if available; fall back to ""
        updated = ""
        raids_list = section.get("raids") or []
        for r in raids_list:
            if r.get("issue_key") == rn.get("issue_key"):
                updated_raw = r.get("updated_at") or ""
                updated = _e(updated_raw[:10]) if updated_raw else ""
                break
        rows.append(
            f"<tr>"
            f"<td><strong>{issue_key}</strong>: {summary}</td>"
            f"<td>{_e(rn.get('assignee') or '')}</td>"
            f'<td><span class="pi-priority pi-priority-{priority_cls}">{priority}</span></td>'
            f"<td>{narrative}</td>"
            f"<td>{updated}</td>"
            f"</tr>"
        )
    rows_html = "\n".join(rows)
    return (
        '<div class="pi-raids">'
        "<h4>Top Risks / Issues</h4>"
        '<table class="pi-table">'
        "<thead><tr>"
        "<th>Issue</th><th>Owner</th><th>Priority</th><th>Mitigation</th><th>Updated</th>"
        "</tr></thead>"
        f"<tbody>\n{rows_html}\n</tbody>"
        "</table>"
        "</div>"
    )


def _render_section(section: dict, window_end: str) -> str:
    """Render one authored section dict to HTML."""
    section_id = _e(section.get("section_id") or "")
    section_label = _e(section.get("section_label") or "")
    leader = _e(section.get("leader") or "")
    window_end_safe = _e(window_end)
    bottom_line = _e(section.get("bottom_line") or "")

    # Top Focus Areas
    focus_areas: list = section.get("top_focus_areas") or []
    if focus_areas:
        focus_lis = "\n".join(f"<li>{_e(b)}</li>" for b in focus_areas)
        focus_html = f"<ul>\n{focus_lis}\n</ul>"
    else:
        focus_html = '<p class="pi-empty">No focus areas recorded.</p>'

    # Milestones
    milestones_html = _render_milestones(section.get("milestones") or [])

    # Activities
    accomplished_html = _render_bullets(
        section.get("accomplished") or [],
        "No activities recorded for this period.",
    )
    planned_html = _render_bullets(
        section.get("planned") or [],
        "No activities planned for next period.",
    )

    # RAID
    raids_html = _render_raids(section)

    leader_span = f'<span class="pi-section-leader">Leader: {leader}</span>' if leader else ""

    return f"""<section class="pi-report-section" id="section-{section_id}">
  <div class="pi-section-header">
    <span class="pi-section-date">{window_end_safe}</span>
    <h2 class="pi-section-title">{section_label}</h2>
    {leader_span}
  </div>

  <div class="pi-bottom-line">
    <h3>Bottom Line</h3>
    <p>{bottom_line or 'No section summary available.'}</p>
  </div>

  <div class="pi-top-focus">
    <h3>Top Focus Areas</h3>
    {focus_html}
  </div>

  <div class="pi-section-body">
    <div class="pi-milestones-col">
      <h4>Upcoming Milestones</h4>
      {milestones_html}
    </div>
    <div class="pi-activities-col">
      <div class="pi-activities-accomplished">
        <h4>Accomplished This Period</h4>
        {accomplished_html}
      </div>
      <div class="pi-activities-planned">
        <h4>Planned for Next Period</h4>
        {planned_html}
      </div>
    </div>
  </div>
  {raids_html}
</section>"""


def _render_kttk(exec_summary: dict) -> str:
    """Render the Key Things to Know section."""
    rows = exec_summary.get("key_things_to_know") or []
    row_htmls = []
    for row in rows:
        section_label = _e(row.get("section_label") or "")
        status_chip = row.get("status_chip") or "On Hold"
        slug = _status_slug(status_chip)
        chip_html = (
            f'<span class="pi-status-chip pi-chip-{html.escape(slug)}">'
            f"{_e(status_chip)}</span>"
        )
        where_we_stand = _e(row.get("where_we_stand") or "")
        areas_monitoring = _e(row.get("areas_monitoring") or "")
        row_htmls.append(
            f"<tr>"
            f"<td>{section_label}</td>"
            f"<td>{chip_html}</td>"
            f"<td>{where_we_stand}</td>"
            f"<td>{areas_monitoring}</td>"
            f"</tr>"
        )
    rows_html = "\n".join(row_htmls)

    table_html = (
        '<table class="pi-table pi-kttk-table">'
        "<thead><tr>"
        "<th>Release / Track</th>"
        "<th>Status</th>"
        "<th>Where We Stand</th>"
        "<th>Areas We&#39;re Monitoring</th>"
        "</tr></thead>"
        f"<tbody>\n{rows_html}\n</tbody>"
        "</table>"
    )

    narrative = exec_summary.get("program_narrative") or ""
    narrative_html = ""
    if narrative:
        narrative_html = f'<p class="pi-program-narrative">{_e(narrative)}</p>'

    return f"""<section class="pi-report-kttk">
  <h2>Key Things to Know</h2>
  {table_html}
  {narrative_html}
</section>"""


def _render_takeaways(exec_summary: dict) -> str:
    """Render the Key Takeaways section."""
    takeaways = exec_summary.get("key_takeaways") or []
    lis = "\n".join(f"<li>{_e(bullet)}</li>" for bullet in takeaways)
    list_html = f'<ul class="pi-takeaways-list">\n{lis}\n</ul>' if lis else '<p class="pi-empty">No key takeaways recorded.</p>'
    return f"""<section class="pi-report-takeaways">
  <h2>Key Takeaways</h2>
  {list_html}
</section>"""


def _render_cover(payload: dict) -> str:
    """Render the cover page block."""
    program_name = _e(payload.get("program_name") or "")
    window_start = _e(payload.get("window_start") or "")
    window_end = _e(payload.get("window_end") or "")
    generated_utc = payload.get("generated_utc") or ""
    generated_date = _e(generated_utc[:10]) if generated_utc else ""

    return f"""<div class="pi-report-cover">
  <div class="pi-cover-content">
    <p class="pi-cover-program">{program_name}</p>
    <h1 class="pi-cover-title">Program Health Report</h1>
    <p class="pi-cover-subtitle">Delivering More Value, Faster</p>
    <p class="pi-cover-date">Period: {window_start} – {window_end}</p>
    <p class="pi-cover-generated">Generated: {generated_date}</p>
  </div>
</div>"""


def _render_review_banner(gated_fields: list) -> str:
    """Render the review gate banner if gated_fields is non-empty."""
    if not gated_fields:
        return ""
    fields_escaped = html.escape(", ".join(str(f) for f in gated_fields))
    return (
        '<div class="pi-review-banner">'
        f"⚠ This report contains fields requiring human review before publishing: "
        f"{fields_escaped}"
        "</div>"
    )


def _render_footer(payload: dict) -> str:
    """Render the report footer."""
    cycle_id = _e(payload.get("cycle_id") or "")
    generated_utc = _e(payload.get("generated_utc") or "")
    return f"""<footer class="pi-report-footer">
  <span>Program Health Report &mdash; Cycle {cycle_id}</span>
  <span>Generated {generated_utc}</span>
</footer>"""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def render_report(payload: dict, output_path: str) -> str:
    """Render a complete health report HTML file and write it to output_path.

    Args:
        payload: dict with keys:
            program_name: str
            cycle_id: str           — e.g. "2026-08-25"
            window_start: str
            window_end: str
            generated_utc: str
            sections: list[dict]    — authored section dicts from hr_author.author_section()
            exec_summary: dict      — from hr_author.author_exec_summary()
            gated_fields: list[str]
        output_path: str — absolute path to write HTML file

    Returns:
        str — the rendered HTML string (also written to output_path)
    """
    cycle_id = payload.get("cycle_id") or ""
    window_end = payload.get("window_end") or ""
    sections: list = payload.get("sections") or []
    exec_summary: dict = payload.get("exec_summary") or {}
    gated_fields: list = payload.get("gated_fields") or []

    print(
        f"[{_SCRIPT_NAME}] rendering report: cycle={cycle_id!r}, "
        f"sections={len(sections)}, gated={len(gated_fields)}",
        flush=True,
    )

    # -- Build body fragments --------------------------------------------------
    cover_html = _render_cover(payload)
    banner_html = _render_review_banner(gated_fields)
    kttk_html = _render_kttk(exec_summary)
    sections_html = "\n\n".join(_render_section(s, window_end) for s in sections)
    takeaways_html = _render_takeaways(exec_summary)
    footer_html = _render_footer(payload)

    title = f"Program Health Report — {cycle_id}"
    head = head_block(title=title, extra_css=REPORT_EXTRA_CSS)

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
{head}
</head>
<body>
{cover_html}

<div style="max-width:1100px;margin:0 auto;padding:0 var(--sp-6)">
{banner_html}
</div>

{kttk_html}

{sections_html}

{takeaways_html}

{footer_html}
</body>
</html>"""

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_doc, encoding="utf-8")

    print(f"[{_SCRIPT_NAME}] wrote report -> {output_path}", flush=True)
    return html_doc
