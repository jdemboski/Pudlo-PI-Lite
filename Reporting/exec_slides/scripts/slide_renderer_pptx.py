# Reporting/exec_slides/scripts/slide_renderer_pptx.py
"""PPTX renderer for exec slide generator. Uses python-pptx."""
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN
from pptx.util import Inches, Pt

# ── Slide colours ──────────────────────────────────────────────────────────
NAVY   = RGBColor(0x1F, 0x36, 0x48)
GREEN  = RGBColor(0x54, 0x81, 0x35)
ORANGE = RGBColor(0xC5, 0x5A, 0x11)
BLUE   = RGBColor(0x44, 0x72, 0xC4)
WHITE  = RGBColor(0xFF, 0xFF, 0xFF)
DARK   = RGBColor(0x26, 0x26, 0x26)

# ── Layout constants (inches) ──────────────────────────────────────────────
W           = Inches(13.33)
H           = Inches(7.5)
HEADER_H    = Inches(1.25)
BODY_TOP    = Inches(1.35)
BODY_H      = Inches(4.75)
FOCUS_TOP   = Inches(6.1)
FOCUS_H     = Inches(1.0)
FOOTER_TOP  = Inches(7.1)
FOOTER_H    = Inches(0.4)
COL_W       = Inches(6.0)
R_COL_LEFT  = Inches(6.6)
R_COL_W     = Inches(6.73)
PAD         = Inches(0.25)
CHIP_H      = Inches(0.32)


def _fill(shape, colour: RGBColor) -> None:
    shape.fill.solid()
    shape.fill.fore_color.rgb = colour


def _rect(slide, left, top, width, height, colour: RGBColor):
    shape = slide.shapes.add_shape(1, left, top, width, height)  # MSO_SHAPE_TYPE.RECTANGLE
    _fill(shape, colour)
    shape.line.fill.background()
    return shape


def _txbox(slide, left, top, width, height):
    return slide.shapes.add_textbox(left, top, width, height)


def _para(tf, text: str, font_size: int, bold: bool = False,
          colour: RGBColor = DARK, align=PP_ALIGN.LEFT) -> None:
    p = tf.add_paragraph()
    p.alignment = align
    run = p.add_run()
    run.text = text
    run.font.size = Pt(font_size)
    run.font.bold = bold
    run.font.name = "Calibri"
    run.font.color.rgb = colour


def _bullet_para(tf, bold_lead: str, body: str, lead_colour: RGBColor) -> None:
    """Add a bullet paragraph with coloured bold lead-in + normal body text."""
    p = tf.add_paragraph()
    p.alignment = PP_ALIGN.LEFT
    p.space_before = Pt(4)
    # bullet character
    r_bullet = p.add_run()
    r_bullet.text = "• "
    r_bullet.font.size = Pt(10)
    r_bullet.font.name = "Calibri"
    r_bullet.font.color.rgb = lead_colour
    if bold_lead:
        r_lead = p.add_run()
        r_lead.text = bold_lead + ": "
        r_lead.font.size = Pt(10)
        r_lead.font.bold = True
        r_lead.font.name = "Calibri"
        r_lead.font.color.rgb = lead_colour
    r_body = p.add_run()
    r_body.text = body
    r_body.font.size = Pt(10)
    r_body.font.name = "Calibri"
    r_body.font.color.rgb = DARK


def _add_slide(
    prs: Presentation,
    slide_data: dict,
    slide_num: int,
    total_slides: int,
    week_start: str,
    week_end: str,
) -> None:
    layout = prs.slide_layouts[6]   # blank
    sl = prs.slides.add_slide(layout)

    # ── Header bar ────────────────────────────────────────────────────────
    _rect(sl, 0, 0, W, HEADER_H, NAVY)
    tb = _txbox(sl, PAD, Inches(0.1), W - PAD * 2, Inches(0.55))
    tf = tb.text_frame
    tf.word_wrap = True
    _para(tf, slide_data.get("slide_title", ""), 24, bold=True, colour=WHITE)

    tb2 = _txbox(sl, PAD, Inches(0.65), W - PAD * 2, Inches(0.55))
    tf2 = tb2.text_frame
    tf2.word_wrap = True
    _para(tf2, slide_data.get("subheader", ""), 11, colour=WHITE)

    # ── Progress column ───────────────────────────────────────────────────
    _rect(sl, PAD, BODY_TOP, COL_W - PAD, CHIP_H, GREEN)
    chip_tb = _txbox(sl, PAD * 2, BODY_TOP + Inches(0.04), COL_W, Inches(0.25))
    _para(chip_tb.text_frame, "PROGRESS", 11, bold=True, colour=WHITE)

    prog_tb = _txbox(sl, PAD, BODY_TOP + CHIP_H + Inches(0.05),
                     COL_W - PAD, BODY_H - CHIP_H - Inches(0.15))
    prog_tf = prog_tb.text_frame
    prog_tf.word_wrap = True
    prog_tf.text = ""
    for bullet in slide_data.get("progress", []):
        _bullet_para(prog_tf, bullet.get("bold_lead", ""), bullet.get("body", ""), GREEN)

    # ── Watch Areas column ────────────────────────────────────────────────
    _rect(sl, R_COL_LEFT, BODY_TOP, R_COL_W - PAD, CHIP_H, ORANGE)
    wchip_tb = _txbox(sl, R_COL_LEFT + PAD, BODY_TOP + Inches(0.04), R_COL_W, Inches(0.25))
    _para(wchip_tb.text_frame, "KEY WATCH AREAS", 11, bold=True, colour=WHITE)

    watch_tb = _txbox(sl, R_COL_LEFT, BODY_TOP + CHIP_H + Inches(0.05),
                      R_COL_W - PAD, BODY_H - CHIP_H - Inches(0.15))
    watch_tf = watch_tb.text_frame
    watch_tf.word_wrap = True
    watch_tf.text = ""
    for bullet in slide_data.get("watch_areas", []):
        _bullet_para(watch_tf, bullet.get("bold_lead", ""), bullet.get("body", ""), ORANGE)

    # ── Focus Areas band ──────────────────────────────────────────────────
    _rect(sl, 0, FOCUS_TOP, W, FOCUS_H, BLUE)
    focus_label = _txbox(sl, PAD, FOCUS_TOP + Inches(0.04), Inches(1.4), Inches(0.9))
    _para(focus_label.text_frame, "FOCUS\nAREAS", 10, bold=True, colour=WHITE)

    focus_body = _txbox(sl, Inches(1.7), FOCUS_TOP + Inches(0.04), W - Inches(2.0), Inches(0.9))
    focus_tf = focus_body.text_frame
    focus_tf.word_wrap = True
    focus_tf.text = ""
    for bullet in slide_data.get("focus_areas", []):
        p = focus_tf.add_paragraph()
        p.space_before = Pt(2)
        r = p.add_run()
        r.text = "• " + bullet.get("body", "")
        r.font.size = Pt(10)
        r.font.name = "Calibri"
        r.font.color.rgb = WHITE

    # ── Footer ────────────────────────────────────────────────────────────
    _rect(sl, 0, FOOTER_TOP, W, FOOTER_H, NAVY)
    footer_text = f"Week of {week_start} – {week_end}  |  {slide_num} of {total_slides}"
    footer_tb = _txbox(sl, PAD, FOOTER_TOP + Inches(0.06), W - PAD * 2, Inches(0.28))
    _para(footer_tb.text_frame, footer_text, 8, colour=WHITE, align=PP_ALIGN.RIGHT)


def render_pptx(
    slides: list[dict],
    week_start: str,
    week_end: str,
    out_path: Path,
) -> None:
    """Render list of slide JSON dicts to a PPTX file at out_path."""
    prs = Presentation()
    prs.slide_width = W
    prs.slide_height = H
    total = len(slides)
    for i, slide_data in enumerate(slides, start=1):
        _add_slide(prs, slide_data, i, total, week_start, week_end)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
