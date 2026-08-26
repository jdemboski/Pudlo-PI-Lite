"""shared_design.py — PI Enablement Platform · Shared Design System

Implements the "Enterprise Intelligence" aesthetic:
  Base:     SaaS Minimalist — one accent color, generous spacing, card-based layouts
  Tailored: data-forward character, dark chrome navigation, strong typographic hierarchy

Design decisions
----------------
Typography
  DM Sans (body) + DM Mono (code/data) — clean and distinctive without being Inter.
  Weight extremes: 300/400 body, 600/700 labels, 800 display.  Size jumps 3x+, not 1.5x.
  Never: Inter, Roboto, Arial, system-ui as the *only* choice.

Color system
  Single --brand-hue: 222 (deep blue-indigo) drives the entire palette via OKLCH math.
  One accent color only — no competing accent families.
  Signal palette (success / warning / danger) fixed in hue; independent of brand hue.
  Chrome (header, sidebar) is always dark for navigation clarity and contrast.

Spacing
  4-pt grid: --sp-1 = 0.25rem through --sp-16 = 4rem.
  Generous content padding (--sp-5 / --sp-6). Data tables breathe.

Motion
  Subtle page-load stagger via CSS animation-delay.
  High-impact moments only — no scattered micro-interactions.
  CSS-only (no JS libraries) for self-contained HTML files.

Usage
-----
    from shared_design import GOOGLE_FONTS_LINK, CSS_TOKENS, CSS_BASE, CSS_COMPONENTS

    In your HTML generator:

        html = f'''<!DOCTYPE html>
        <html lang="en">
        <head>
        <meta charset="UTF-8">
        {GOOGLE_FONTS_LINK}
        <style>
          {CSS_BASE}
          {CSS_COMPONENTS}
          /* page-specific styles here */
        </style>
        </head>
        ...'''

Token naming
------------
All tokens use the --pi- prefix to avoid collisions with page-specific styles.

    --pi-bg          background of the page
    --pi-surface     card / panel surface
    --pi-surface-2   slightly elevated surface (hover states, inset)
    --pi-border      default border
    --pi-border-strong  stronger separator
    --pi-text        body copy
    --pi-text-muted  secondary labels, captions
    --pi-text-subtle tertiary, disabled
    --pi-accent      primary action color
    --pi-accent-dim  accent at low opacity (backgrounds, rings)
    --pi-accent-text accent-toned text on light surfaces
    --pi-success / --pi-warning / --pi-danger   signal colors
    --pi-chrome-bg   header/sidebar dark background
    --pi-chrome-text primary text on dark chrome
    --pi-chrome-muted secondary text on dark chrome
    --pi-chrome-hover hover state on dark chrome
    --pi-chrome-active selected item on dark chrome
    --pi-font-sans   sans-serif stack
    --pi-font-mono   monospaced stack
    --sp-N           spacing (4-pt grid, N = 1..16)
    --pi-r-sm/md/lg  border-radius
    --pi-shadow-*    elevation shadows
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Self-contained HTML outputs
# ---------------------------------------------------------------------------

# These reports are designed to open offline or be emailed as standalone files,
# so avoid external font fetches and rely on the system font stacks below.
GOOGLE_FONTS_LINK = ""

# ---------------------------------------------------------------------------
# CSS custom properties  (paste inside <style> or a :root {} block)
# ---------------------------------------------------------------------------

CSS_TOKENS = """
/* ── PI Design System — Enterprise Intelligence ─────────────────────── */
:root {
  /* Brand hue knob — change this ONE value to re-theme the entire palette */
  --pi-brand-hue: 222;

  /* Surfaces */
  --pi-bg:            oklch(0.975 0.006 var(--pi-brand-hue));
  --pi-surface:       oklch(1.00  0.000 var(--pi-brand-hue));
  --pi-surface-2:     oklch(0.963 0.008 var(--pi-brand-hue));
  --pi-surface-3:     oklch(0.940 0.011 var(--pi-brand-hue));

  /* Borders */
  --pi-border:        oklch(0.876 0.012 var(--pi-brand-hue));
  --pi-border-strong: oklch(0.780 0.018 var(--pi-brand-hue));

  /* Text */
  --pi-text:          oklch(0.160 0.025 var(--pi-brand-hue));
  --pi-text-muted:    oklch(0.480 0.022 var(--pi-brand-hue));
  --pi-text-subtle:   oklch(0.660 0.016 var(--pi-brand-hue));

  /* Accent — deep indigo-blue, one color only */
  --pi-accent:        oklch(0.520 0.205 var(--pi-brand-hue));
  --pi-accent-hover:  oklch(0.460 0.215 var(--pi-brand-hue));
  --pi-accent-dim:    oklch(0.940 0.060 var(--pi-brand-hue));
  --pi-accent-text:   oklch(0.360 0.155 var(--pi-brand-hue));

  /* Signal palette — fixed hues, independent of brand */
  --pi-success:       oklch(0.600 0.175 142);
  --pi-success-dim:   oklch(0.950 0.055 142);
  --pi-success-text:  oklch(0.340 0.130 142);
  --pi-warning:       oklch(0.680 0.165  68);
  --pi-warning-dim:   oklch(0.960 0.060  68);
  --pi-warning-text:  oklch(0.420 0.130  68);
  --pi-danger:        oklch(0.560 0.220  22);
  --pi-danger-dim:    oklch(0.950 0.055  22);
  --pi-danger-text:   oklch(0.360 0.175  22);

  /* Chrome — always dark for navigation clarity */
  --pi-chrome-bg:     oklch(0.130 0.028 var(--pi-brand-hue));
  --pi-chrome-border: oklch(0.210 0.025 var(--pi-brand-hue));
  --pi-chrome-text:   oklch(0.860 0.010 var(--pi-brand-hue));
  --pi-chrome-muted:  oklch(0.540 0.018 var(--pi-brand-hue));
  --pi-chrome-hover:  oklch(0.200 0.026 var(--pi-brand-hue));
  --pi-chrome-active: oklch(0.260 0.060 var(--pi-brand-hue));

  /* Typography */
  --pi-font-sans: "DM Sans", -apple-system, "Segoe UI", system-ui, sans-serif;
  --pi-font-mono: "DM Mono", "Cascadia Code", "Fira Code", ui-monospace, monospace;

  /* Type scale — 3x jumps minimum */
  --pi-text-2xs: 0.640rem;
  --pi-text-xs:  0.715rem;
  --pi-text-sm:  0.813rem;
  --pi-text-base:0.875rem;
  --pi-text-lg:  1.000rem;
  --pi-text-xl:  1.125rem;
  --pi-text-2xl: 1.375rem;
  --pi-text-3xl: 1.750rem;
  --pi-text-4xl: 2.250rem;

  /* Spacing — 4-pt grid */
  --sp-1:  0.250rem;
  --sp-2:  0.500rem;
  --sp-3:  0.750rem;
  --sp-4:  1.000rem;
  --sp-5:  1.250rem;
  --sp-6:  1.500rem;
  --sp-8:  2.000rem;
  --sp-10: 2.500rem;
  --sp-12: 3.000rem;
  --sp-16: 4.000rem;

  /* Border radius */
  --pi-r-xs:   3px;
  --pi-r-sm:   6px;
  --pi-r-md:  10px;
  --pi-r-lg:  16px;
  --pi-r-xl:  24px;
  --pi-r-pill:999px;

  /* Elevation shadows */
  --pi-shadow-xs: 0 1px 2px  oklch(0 0 0 / 0.05);
  --pi-shadow-sm: 0 2px 6px  oklch(0 0 0 / 0.07);
  --pi-shadow-md: 0 4px 14px oklch(0 0 0 / 0.09);
  --pi-shadow-lg: 0 8px 28px oklch(0 0 0 / 0.12);

  /* Animation */
  --pi-duration-fast:   120ms;
  --pi-duration-base:   200ms;
  --pi-duration-slow:   350ms;
  --pi-ease:            cubic-bezier(0.16, 1, 0.3, 1);
}

/* ── Dark mode — same chrome, lighter content surfaces inverted ─────── */
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --pi-bg:            oklch(0.110 0.018 var(--pi-brand-hue));
    --pi-surface:       oklch(0.160 0.022 var(--pi-brand-hue));
    --pi-surface-2:     oklch(0.200 0.024 var(--pi-brand-hue));
    --pi-surface-3:     oklch(0.240 0.026 var(--pi-brand-hue));
    --pi-border:        oklch(0.270 0.026 var(--pi-brand-hue));
    --pi-border-strong: oklch(0.360 0.030 var(--pi-brand-hue));
    --pi-text:          oklch(0.930 0.008 var(--pi-brand-hue));
    --pi-text-muted:    oklch(0.640 0.018 var(--pi-brand-hue));
    --pi-text-subtle:   oklch(0.480 0.014 var(--pi-brand-hue));
    --pi-accent:        oklch(0.680 0.170 var(--pi-brand-hue));
    --pi-accent-hover:  oklch(0.730 0.150 var(--pi-brand-hue));
    --pi-accent-dim:    oklch(0.210 0.065 var(--pi-brand-hue));
    --pi-accent-text:   oklch(0.780 0.120 var(--pi-brand-hue));
    --pi-success-dim:   oklch(0.180 0.060 142);
    --pi-success-text:  oklch(0.720 0.165 142);
    --pi-warning-dim:   oklch(0.200 0.065  68);
    --pi-warning-text:  oklch(0.820 0.145  68);
    --pi-danger-dim:    oklch(0.190 0.070  22);
    --pi-danger-text:   oklch(0.760 0.200  22);
    /* Chrome stays dark — only slightly adjusted for dark mode */
    --pi-chrome-bg:     oklch(0.085 0.020 var(--pi-brand-hue));
    --pi-chrome-border: oklch(0.160 0.022 var(--pi-brand-hue));
  }
}
:root[data-theme="dark"] {
  --pi-bg:            oklch(0.110 0.018 var(--pi-brand-hue));
  --pi-surface:       oklch(0.160 0.022 var(--pi-brand-hue));
  --pi-surface-2:     oklch(0.200 0.024 var(--pi-brand-hue));
  --pi-surface-3:     oklch(0.240 0.026 var(--pi-brand-hue));
  --pi-border:        oklch(0.270 0.026 var(--pi-brand-hue));
  --pi-border-strong: oklch(0.360 0.030 var(--pi-brand-hue));
  --pi-text:          oklch(0.930 0.008 var(--pi-brand-hue));
  --pi-text-muted:    oklch(0.640 0.018 var(--pi-brand-hue));
  --pi-text-subtle:   oklch(0.480 0.014 var(--pi-brand-hue));
  --pi-accent:        oklch(0.680 0.170 var(--pi-brand-hue));
  --pi-accent-hover:  oklch(0.730 0.150 var(--pi-brand-hue));
  --pi-accent-dim:    oklch(0.210 0.065 var(--pi-brand-hue));
  --pi-accent-text:   oklch(0.780 0.120 var(--pi-brand-hue));
  --pi-success-dim:   oklch(0.180 0.060 142);
  --pi-success-text:  oklch(0.720 0.165 142);
  --pi-warning-dim:   oklch(0.200 0.065  68);
  --pi-warning-text:  oklch(0.820 0.145  68);
  --pi-danger-dim:    oklch(0.190 0.070  22);
  --pi-danger-text:   oklch(0.760 0.200  22);
  --pi-chrome-bg:     oklch(0.085 0.020 var(--pi-brand-hue));
  --pi-chrome-border: oklch(0.160 0.022 var(--pi-brand-hue));
}
"""

# ---------------------------------------------------------------------------
# Base reset + global typography
# ---------------------------------------------------------------------------

CSS_BASE = CSS_TOKENS + """
/* ── Reset ───────────────────────────────────────────────────────────── */
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

html { font-size: 16px; }

body {
  font-family:    var(--pi-font-sans);
  font-size:      var(--pi-text-base);
  font-weight:    400;
  line-height:    1.55;
  color:          var(--pi-text);
  background:     var(--pi-bg);
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
}

/* ── Typography ──────────────────────────────────────────────────────── */
h1, h2, h3, h4, h5, h6 {
  font-family: var(--pi-font-sans);
  font-weight: 700;
  line-height: 1.20;
  color: var(--pi-text);
  letter-spacing: -0.01em;
}
h1 { font-size: var(--pi-text-4xl); font-weight: 800; letter-spacing: -0.02em; }
h2 { font-size: var(--pi-text-3xl); font-weight: 700; }
h3 { font-size: var(--pi-text-2xl); font-weight: 700; }
h4 { font-size: var(--pi-text-xl);  font-weight: 600; }
h5 { font-size: var(--pi-text-lg);  font-weight: 600; }
h6 { font-size: var(--pi-text-base);font-weight: 600; }

p  { line-height: 1.6; }
p + p { margin-top: var(--sp-3); }

a  { color: var(--pi-accent); text-decoration: none; }
a:hover { text-decoration: underline; }

code, kbd, pre {
  font-family: var(--pi-font-mono);
  font-size: 0.92em;
}
code {
  background: var(--pi-surface-2);
  border: 1px solid var(--pi-border);
  border-radius: var(--pi-r-xs);
  padding: 0.1em 0.35em;
  color: var(--pi-accent-text);
}
pre {
  background: var(--pi-surface-2);
  border: 1px solid var(--pi-border);
  border-radius: var(--pi-r-sm);
  padding: var(--sp-4);
  overflow-x: auto;
}
pre code { background: none; border: none; padding: 0; color: inherit; }

strong { font-weight: 600; }
small  { font-size: var(--pi-text-xs); }
.muted { color: var(--pi-text-muted); }
.subtle { color: var(--pi-text-subtle); }

/* ── Page-load entrance animation ────────────────────────────────────── */
@keyframes pi-fade-up {
  from { opacity: 0; transform: translateY(8px); }
  to   { opacity: 1; transform: translateY(0); }
}
.pi-animate {
  animation: pi-fade-up var(--pi-duration-slow) var(--pi-ease) both;
}
.pi-animate-1 { animation-delay:  60ms; }
.pi-animate-2 { animation-delay: 120ms; }
.pi-animate-3 { animation-delay: 180ms; }
.pi-animate-4 { animation-delay: 240ms; }
.pi-animate-5 { animation-delay: 300ms; }
"""

# ---------------------------------------------------------------------------
# Component library — paste after CSS_BASE
# ---------------------------------------------------------------------------

CSS_COMPONENTS = """
/* ── Cards ───────────────────────────────────────────────────────────── */
.pi-card {
  background:    var(--pi-surface);
  border:        1px solid var(--pi-border);
  border-radius: var(--pi-r-md);
  padding:       var(--sp-5) var(--sp-6);
  box-shadow:    var(--pi-shadow-sm);
}
.pi-card-title {
  font-size:   var(--pi-text-sm);
  font-weight: 600;
  color:       var(--pi-text);
  letter-spacing: 0.01em;
  text-transform: uppercase;
  margin-bottom: var(--sp-4);
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.pi-card-title .icon { font-size: var(--pi-text-lg); }

/* ── Buttons ─────────────────────────────────────────────────────────── */
.pi-btn {
  display:         inline-flex;
  align-items:     center;
  gap:             var(--sp-2);
  padding:         var(--sp-2) var(--sp-4);
  border-radius:   var(--pi-r-sm);
  font-family:     var(--pi-font-sans);
  font-size:       var(--pi-text-sm);
  font-weight:     500;
  line-height:     1;
  cursor:          pointer;
  border:          1px solid transparent;
  transition:      background var(--pi-duration-fast) var(--pi-ease),
                   border-color var(--pi-duration-fast) var(--pi-ease),
                   color var(--pi-duration-fast) var(--pi-ease),
                   box-shadow var(--pi-duration-fast) var(--pi-ease);
  text-decoration: none;
  white-space:     nowrap;
}
.pi-btn-primary {
  background:   var(--pi-accent);
  color:        #fff;
  border-color: var(--pi-accent);
}
.pi-btn-primary:hover {
  background:   var(--pi-accent-hover);
  border-color: var(--pi-accent-hover);
  text-decoration: none;
}
.pi-btn-secondary {
  background:   var(--pi-surface-2);
  color:        var(--pi-text);
  border-color: var(--pi-border);
}
.pi-btn-secondary:hover {
  background:   var(--pi-surface-3);
  border-color: var(--pi-border-strong);
  text-decoration: none;
}
.pi-btn-ghost {
  background:   transparent;
  color:        var(--pi-accent);
  border-color: var(--pi-accent);
}
.pi-btn-ghost:hover {
  background:   var(--pi-accent-dim);
  text-decoration: none;
}
.pi-btn-sm { padding: var(--sp-1) var(--sp-3); font-size: var(--pi-text-xs); }
.pi-btn-lg { padding: var(--sp-3) var(--sp-6); font-size: var(--pi-text-base); }

/* ── Badges ──────────────────────────────────────────────────────────── */
.pi-badge {
  display:       inline-block;
  padding:       0.2em 0.6em;
  border-radius: var(--pi-r-pill);
  font-size:     var(--pi-text-2xs);
  font-weight:   600;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  line-height:   1;
}
.pi-badge-neutral { background: var(--pi-surface-2); color: var(--pi-text-muted); border: 1px solid var(--pi-border); }
.pi-badge-accent  { background: var(--pi-accent-dim); color: var(--pi-accent-text); border: 1px solid oklch(from var(--pi-accent) l c h / 0.25); }
.pi-badge-success { background: var(--pi-success-dim); color: var(--pi-success-text); }
.pi-badge-warning { background: var(--pi-warning-dim); color: var(--pi-warning-text); }
.pi-badge-danger  { background: var(--pi-danger-dim);  color: var(--pi-danger-text);  }

/* ── Chips (clickable pill tags) ─────────────────────────────────────── */
.pi-chip {
  display:       inline-block;
  padding:       var(--sp-1) var(--sp-3);
  border-radius: var(--pi-r-pill);
  background:    var(--pi-surface-2);
  border:        1px solid var(--pi-border);
  font-size:     var(--pi-text-sm);
  font-weight:   500;
  color:         var(--pi-text);
  cursor:        pointer;
  transition:    background var(--pi-duration-fast), color var(--pi-duration-fast);
  text-decoration: none;
}
.pi-chip:hover {
  background: var(--pi-accent);
  color: #fff;
  border-color: var(--pi-accent);
  text-decoration: none;
}

/* ── Data tables ─────────────────────────────────────────────────────── */
.pi-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--pi-text-sm);
}
.pi-table th {
  text-align:     left;
  padding:        var(--sp-2) var(--sp-3);
  border-bottom:  2px solid var(--pi-border);
  font-size:      var(--pi-text-2xs);
  font-weight:    700;
  color:          var(--pi-text-muted);
  text-transform: uppercase;
  letter-spacing: 0.06em;
  white-space:    nowrap;
}
.pi-table td {
  padding:       var(--sp-2) var(--sp-3);
  border-bottom: 1px solid var(--pi-border);
  vertical-align: middle;
}
.pi-table tbody tr:last-child td { border-bottom: none; }
.pi-table tbody tr:hover td { background: var(--pi-surface-2); }

/* ── Command blocks ──────────────────────────────────────────────────── */
.pi-cmd-block { margin-bottom: var(--sp-3); }
.pi-cmd-label {
  font-size:   var(--pi-text-xs);
  font-weight: 500;
  color:       var(--pi-text-muted);
  margin-bottom: var(--sp-1);
}
.pi-cmd-row {
  display:       flex;
  align-items:   center;
  gap:           var(--sp-2);
  background:    var(--pi-surface-2);
  border:        1px solid var(--pi-border);
  border-radius: var(--pi-r-sm);
  padding:       var(--sp-2) var(--sp-3);
}
.pi-cmd-code {
  font-family: var(--pi-font-mono);
  font-size:   var(--pi-text-xs);
  color:       var(--pi-text);
  flex:        1;
  word-break:  break-all;
  background:  none;
  border:      none;
  padding:     0;
}
.pi-copy-btn {
  flex-shrink:   0;
  padding:       var(--sp-1) var(--sp-3);
  font-size:     var(--pi-text-2xs);
  font-weight:   600;
  font-family:   var(--pi-font-sans);
  border-radius: var(--pi-r-xs);
  border:        1px solid var(--pi-border);
  background:    var(--pi-surface);
  color:         var(--pi-text-muted);
  cursor:        pointer;
  transition:    all var(--pi-duration-fast);
  letter-spacing: 0.04em;
  text-transform: uppercase;
}
.pi-copy-btn:hover  { background: var(--pi-accent); color: #fff; border-color: var(--pi-accent); }
.pi-copy-btn.copied { background: var(--pi-success); color: #fff; border-color: var(--pi-success); }

/* ── KPI strip ───────────────────────────────────────────────────────── */
.pi-kpi {
  display:       flex;
  flex-direction:column;
  align-items:   center;
  padding:       var(--sp-2) var(--sp-4);
  border-radius: var(--pi-r-sm);
  background:    oklch(1 0 0 / 0.06);
  gap:           var(--sp-1);
  min-width:     64px;
}
.pi-kpi-val   { font-size: var(--pi-text-xl); font-weight: 800; line-height: 1; }
.pi-kpi-label {
  font-size:      var(--pi-text-2xs);
  font-weight:    600;
  color:          oklch(1 0 0 / 0.55);
  text-transform: uppercase;
  letter-spacing: 0.07em;
  white-space:    nowrap;
}

/* ── Nav (sidebar items) ─────────────────────────────────────────────── */
.pi-nav-section {
  padding:        var(--sp-3) var(--sp-4) var(--sp-2);
  font-size:      var(--pi-text-2xs);
  font-weight:    700;
  letter-spacing: 0.10em;
  text-transform: uppercase;
  color:          var(--pi-chrome-muted);
}
.pi-nav-item {
  display:      flex;
  align-items:  center;
  justify-content: space-between;
  padding:      var(--sp-2) var(--sp-4);
  font-size:    var(--pi-text-sm);
  color:        var(--pi-chrome-text);
  border-left:  3px solid transparent;
  cursor:       pointer;
  transition:   background var(--pi-duration-fast), color var(--pi-duration-fast);
  text-decoration: none;
}
.pi-nav-item:hover {
  background:      var(--pi-chrome-hover);
  color:           #fff;
  text-decoration: none;
}
.pi-nav-item.active {
  background:   var(--pi-chrome-active);
  border-color: var(--pi-accent);
  color:        #fff;
}
.pi-nav-pct {
  font-size:   var(--pi-text-2xs);
  font-weight: 500;
  color:       var(--pi-chrome-muted);
  font-family: var(--pi-font-mono);
  padding-left: var(--sp-2);
}

/* ── Health dot ──────────────────────────────────────────────────────── */
.pi-dot {
  display:       inline-block;
  width:         8px;
  height:        8px;
  border-radius: var(--pi-r-pill);
  flex-shrink:   0;
  margin-right:  var(--sp-2);
  vertical-align: middle;
}
.pi-dot-green  { background: var(--pi-success); }
.pi-dot-amber  { background: var(--pi-warning); }
.pi-dot-red    { background: var(--pi-danger);  }
.pi-dot-grey   { background: var(--pi-text-subtle); }
"""

# ---------------------------------------------------------------------------
# JavaScript utilities — copy-to-clipboard
# ---------------------------------------------------------------------------

JS_COPY_CMD = """
function piCopyCmd(btn, text) {
  const plain = text
    .replace(/&amp;/g,'&').replace(/&lt;/g,'<')
    .replace(/&gt;/g,'>').replace(/&quot;/g,'"');
  navigator.clipboard.writeText(plain).then(() => {
    btn.classList.add('copied');
    btn.textContent = '✓ COPIED';
    setTimeout(() => {
      btn.classList.remove('copied');
      btn.textContent = 'COPY';
    }, 1800);
  }).catch(() => {
    btn.textContent = 'ERROR';
    setTimeout(() => { btn.textContent = 'COPY'; }, 1800);
  });
}
"""

# ---------------------------------------------------------------------------
# Convenience: full <head> block (link + base CSS)
# ---------------------------------------------------------------------------

def head_block(extra_css: str = "", title: str = "") -> str:
    """Return a complete <head> contents block (no <head> tags).

    Args:
        extra_css: Additional CSS rules to append after the base styles.
        title:     Page <title> text.
    """
    title_tag = f"<title>{title}</title>" if title else ""
    return f"""{title_tag}
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
{GOOGLE_FONTS_LINK}
<style>
{CSS_BASE}
{CSS_COMPONENTS}
{extra_css}
</style>"""


def cmd_block(cmd: str, label: str = "") -> str:
    """Return HTML for one copy-able command block."""
    label_html = f'<div class="pi-cmd-label">{label}</div>' if label else ""
    esc_cmd = (cmd.replace("&", "&amp;").replace("<", "&lt;")
                  .replace(">", "&gt;").replace('"', "&quot;"))
    return f"""
<div class="pi-cmd-block">
  {label_html}
  <div class="pi-cmd-row">
    <code class="pi-cmd-code">{esc_cmd}</code>
    <button class="pi-copy-btn" onclick="piCopyCmd(this, `{esc_cmd}`)">COPY</button>
  </div>
</div>"""


def health_dot(health: str) -> str:
    """Return an inline health indicator dot span."""
    cls = {"green": "pi-dot-green", "amber": "pi-dot-amber",
           "red":   "pi-dot-red"}.get(health, "pi-dot-grey")
    return f'<span class="pi-dot {cls}"></span>'
