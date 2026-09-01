# Releases Page Redesign
**Date:** 2026-09-01
**Status:** Approved for implementation planning

---

## Problem

The Releases page presents data organized by type (KPIs → changes → filters → risks → cards → timeline → changes) rather than by urgency or user intent. The result is a page that reads as a dump of information without enabling a user to understand what demands attention or take a clear action. Secondary problems: release cards with broken click affordances (dead clicks for releases without an external href), AI insights scattered across four disconnected surfaces, and no in-platform detail view for a release.

---

## Goals

1. Restructure the list page so the most actionable information is the first thing seen.
2. Give release cards a clear information hierarchy with a single obvious call-to-action per card.
3. Replace dead clicks with a consistent in-platform release detail view.
4. Build a detail view organized around outcomes, not data types.

---

## Out of scope

- Changes to the pipeline or API layer (all data used is already available via existing endpoints).
- Modifications to any page other than the Releases view within `app.html`.
- The "release rail" (narrow release picker pinned to the left of the detail view) — deferred to a follow-on.

---

## Architecture

### Approach: Sub-state within the releases view (Approach A)

`#view-releases` contains a single `#releases-content` div. Two rendering functions swap its contents:

- `showReleaseList()` — renders the tabbed list view (current behavior, restructured)
- `showReleaseDetail(name)` — renders the in-page detail panel for a named release

No new routes are added to the `nav()` router. The existing unused second parameter `nav('releases', releaseTarget)` is wired to call `showReleaseDetail(releaseTarget)` after ensuring list data is loaded.

All data for the detail view is sourced from already-cached `state.*` fields. A single issues fetch (`GET /api/data/issues?release=X`) is made in parallel with detail panel render — Zone 5 populates asynchronously without blocking panel open.

---

## Section 1 — List page: tab structure

The single scrolling page with stacked collapsible sections is replaced by three tabs within the releases view. This follows the existing tab pattern used in the Issues view (`.tab-bar` / `.tab-btn` / `.tab-panel` classes).

### Tab 1 — Status (default)

Content, top to bottom:
1. **KPI tiles** — Active Releases count, At Risk count (clickable: activates health filter on cards), Avg Completion % with inline delta.
2. **Filter chips** — release name chips + signal chips. Filter behavior changes from `opacity: 0.4` dimming to `display: none` hide. Each chip shows a count badge.
3. **Active release cards** — grid, Active / Future toggled by pill chips above the grid (not collapsible sections).

Nothing else. No risk strip, no timeline, no notable changes. This tab answers: *where is each release right now?*

### Tab 2 — Risks & Actions

Content, top to bottom:
1. **Action Required** — AI-generated action items from `/api/releases/intelligence`. Always fully visible (no collapsible). Zero items → green "No actions required" confirmation row. 1–N items → inline cards with owner and deadline prominent. No cap on items shown (previously capped at 3).
2. **Notable Changes** — AI-generated, moved up from below the fold.
3. **Since Yesterday** — the existing change-log items, moved here from the top of the list page.
4. **Program Risks** — full escalation strip (existing `_renderRiskStrip`), unchanged in behavior.

This tab answers: *what needs my attention?*

### Tab 3 — Timeline

Content: the go-live timeline SVG (`_renderTimeline`), full width, unchanged in behavior.

This tab answers: *are we going to make the dates?*

---

## Section 2 — Release card redesign

Each card renders five elements in order. Elements beyond these five are removed.

| # | Element | Notes |
|---|---------|-------|
| 1 | Verdict strip | Health color + label ("At Risk / Caution / On Track"). Unchanged. |
| 2 | Release name + AI headline | Name bold, headline as a plain sentence on the line below. Not quoted/italic. |
| 3 | Key ask | Highlighted row (left-accent border, `surface-2` background). Absent if no ask exists — no empty placeholder. |
| 4 | Stage distribution bar | Two-segment bar: completion % (health color fill) + remaining % (border color). A compact, always-available visual that pairs with the completion bar below it. Full multi-stage breakdown (done / in-progress / blocked / not-started, derived from issues data) is reserved for Zone 3 of the detail panel where the issues fetch has already run. |
| 5 | Completion bar | Existing bar + delta. Adds projected label: "at this pace: ~X% by go-live" computed from `completion_delta_str` and days remaining. |

**Removed from cards:**
- Drift label ("Signal changed since last run") → tooltip only via existing DQ icon
- Bullet list of risk signals → belongs in detail panel and Risks & Actions tab
- Per-card AI visualization slot (`pi-viz-slot`) → replaced by deterministic stage bar
- Days badge, trend badge, near-term badge, DQ icon → consolidated into verdict strip

**Click behavior:** Every card calls `openRelease(name)` regardless of whether an `href` exists. No dead clicks.

---

## Section 3 — Release detail view

Rendered by `showReleaseDetail(name)` into `#releases-content`. Six zones.

### Zone 1 — Situation header
Release name, health badge, days-to-go-live, AI headline as a plain statement. "← Releases" back button top-left calls `showReleaseList()`. "Open full report ↗" link top-right, visible only for releases with an `href`. No decisions — orientation only.

### Zone 2 — Actions I need to take
All action items for this release from the intelligence data, untruncated. Each row: action text → owner → deadline (red/amber styling for overdue/soon). Row is expandable to show full situation + recommendation text. Zero actions → green "No actions required" confirmation. This is the primary outcome zone and is always visible, never collapsed.

### Zone 3 — Delivery health
Completion %, stage distribution bar (same as card), projected completion at current delta with explicit miss warning if projection falls short of 100% by go-live date. Uses `completion_pct`, `completion_delta_str`, and parsed go-live date from release name. No new data required.

### Zone 4 — Open escalations for this release
Escalations filtered to this release using the existing `_relMatch(text)` logic. Sorted by days-to-deadline ascending. Each row expandable: situation + ask + owner. Reuses `_renderRiskStrip` rendering with a release-scoped filter applied. Zero escalations → "No open escalations" confirmation.

### Zone 5 — Issues
Fetched via `GET /api/data/issues?release=X&limit=200` (existing endpoint). Count breakdown by priority rendered as chips (Critical N / High N / Medium N). "View all X issues →" button navigates to the Issues tab pre-filtered by this release. If any Critical issues exist, up to 2 are surfaced inline with title, status, assignee. Populates asynchronously — shows skeleton then fills.

### Zone 6 — Go/No-Go readiness
Rendered only when `isNear === true` or computed days-to-go-live ≤ 30. Four checklist items, each pass/fail derived from live state:

| Check | Pass condition |
|-------|---------------|
| Escalations resolved | Zero open escalations matched to this release |
| Decisions closed | Zero open decision items for this release (from `state.decisions`) |
| Completion on track | Projected completion ≥ 95% by go-live |
| Data quality clean | No `significant_gap` signal on this release |

No manual curation. Absent for releases with `days > 30`.

---

## Section 4 — Navigation & routing

### `openRelease(name, href)`
Simplified to a single path: store `href` on the detail panel for the "Open full report ↗" link, then call `showReleaseDetail(name)`. The iframe overlay (`openReport`) is no longer called from here.

### `showReleaseDetail(name)`
1. Replaces `#releases-content` with detail panel HTML (zones 1–4 rendered synchronously from `state.*`).
2. Fires async issues fetch for Zone 5.
3. Derives and renders Zone 6 if applicable.

### `showReleaseList()`
Re-renders the tabbed list into `#releases-content` from cached state. No re-fetch. Restores the previously active tab (`_relTab`). Called by the "← Releases" back button and by `nav('releases')` when no `releaseTarget` is passed.

### `nav('releases', releaseTarget)`
If `releaseTarget` is set: ensure list data is loaded (fetch if needed), then call `showReleaseDetail(releaseTarget)`. The sidebar sub-items (`navToRelease`) are updated to use this path instead of `scrollToRelease`.

### Tab state
Module-level `_relTab` variable (`'status'` | `'risks'` | `'timeline'`, default `'status'`). Tab switches update the variable and swap `.tab-panel.active`. `showReleaseList()` restores the saved tab.

---

## Files changed

- `Reporting/platform_server/app.html` — all changes are within this single file:
  - CSS: new tab panel styles for the releases view (reuse existing `.tab-bar`/`.tab-btn` classes); new detail panel zone styles; card simplification
  - HTML: `#view-releases` structure unchanged; tab bar injected by `showReleaseList()`
  - JS: `loadReleases()`, `_reRenderReleases()`, `openRelease()`, `_renderReleaseCard()`, `_buildReleaseSectionsHtml()`, new `showReleaseDetail()`, new `showReleaseList()`, `nav()` second-parameter handling, `navToRelease()`

No Python scripts, pipeline changes, or API changes required.

---

## Data sources (all existing)

| Zone | Data source |
|------|-------------|
| Card: stage bar | `state.qual[].ipp_completion_pct` + stage fields |
| Card: projection | `apiRel.completion_delta_str` + parsed go-live date |
| Detail Z1–Z2 | `state.narratives`, `/api/releases/intelligence` |
| Detail Z3 | `state.releaseHrefs`, parsed go-live date |
| Detail Z4 | `state.escalations` filtered by `_relMatch` |
| Detail Z5 | `GET /api/data/issues?release=X` (existing endpoint) |
| Detail Z6 | `state.escalations`, `state.decisions`, `state.releaseHrefs` |

---

## Success criteria

1. Every release card click opens the detail panel — no dead clicks.
2. Returning to the list from the detail panel is instant (no re-fetch).
3. The Status tab contains only KPI tiles, filter chips, and release cards.
4. Zone 2 of the detail panel is the first content zone that requires a response and is never collapsed.
5. Zone 6 only appears for near-term releases.
6. The existing iframe overlay (`openReport`) is preserved in the codebase but no longer called from `openRelease`.
