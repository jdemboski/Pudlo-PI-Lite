# Releases Page Redesign — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Redesign the Releases page in `app.html` into a 3-tab layout with a simplified card design and a full in-page release detail view replacing the current iframe overlay.

**Architecture:** All changes are within `Reporting/platform_server/app.html`. The `#releases-content` div acts as a sub-state container: `showReleaseList()` renders the tabbed list, `showReleaseDetail(name, href)` renders the detail panel. `loadReleases()` fetches data and calls `showReleaseList()`. No new routes, no new API endpoints (Zone 5 issues fetch uses an existing endpoint).

**Tech Stack:** Vanilla JS, CSS custom properties (`--var`), Chart.js (already loaded), platform server at `http://localhost:8421`

**Spec:** `docs/superpowers/specs/2026-09-01-releases-page-redesign.md`

## Global Constraints

- All changes are in `Reporting/platform_server/app.html` only — no Python, no pipeline changes.
- Use only existing CSS tokens (`--red`, `--amber`, `--green`, `--accent`, `--surface`, `--border`, `--text`, `--text-m`, `--text-2`, `--surface-2`, `var(--r)`, `var(--r-sm)`). Never hardcode hex/rgb colors.
- Reuse existing CSS classes where available: `.tab-bar`, `.tab-btn`, `.tab-panel` for tab switching; `.release-card`, `.rel-verdict`, `.rel-verdict-label` for card chrome; `.risk-row`, `.risk-row-main` for escalation rows.
- The `openReport()` function must be preserved in the codebase — it is used elsewhere (CCB view). Only `openRelease()` changes.
- `state.*` fields must not be re-fetched if already populated — always check before fetching.
- Server: `cd Reporting && python platform_server.py` (port 8421). After each task, verify in browser at `http://localhost:8421`.

---

## File Map

Single file modified throughout: `Reporting/platform_server/app.html`

| Line range | Area | What changes |
|------------|------|--------------|
| ~316–565 | CSS: Release explorer | New detail zone styles, CTA row style, two-segment bar, Go/No-Go checklist, count badge on chips |
| ~2248 | `nav()` | Replace `scrollToRelease(releaseTarget)` with `showReleaseDetail(releaseTarget)` |
| ~2794–2905 | `loadReleases()` | Restructure to call `showReleaseList()` instead of building HTML inline |
| ~3257–3275 | `_renderFilterBar()` | Add count badges; change chip filter to hide/show |
| ~3300–3315 | `_applyRelFilterDim()` | Replace opacity dimming with `display:none`/`display:''` |
| ~3621–3761 | `_renderReleaseCard()` | Simplify to 5 elements |
| ~3764–3781 | `_reRenderReleases()` | Update to re-call `showReleaseList()` tab content only |
| ~3930–3973 | `renderRelKPIs()` | Make "At Risk" tile clickable |
| ~4792–4814 | `navToRelease()`, `openRelease()` | Wire to `showReleaseDetail` |
| New (after 4814) | `showReleaseList()` | New function — renders 3-tab list into `#releases-content` |
| New (after showReleaseList) | `showReleaseDetail()` | New function — renders 6-zone detail panel |
| New (after showReleaseDetail) | `_renderDetailZone*()` helpers | Zone-specific rendering helpers |

---

## Task 1: Routing foundation

**Files:**
- Modify: `Reporting/platform_server/app.html:2248` — `nav()` second-param handling
- Modify: `Reporting/platform_server/app.html:4808–4813` — `openRelease()`
- Modify: `Reporting/platform_server/app.html:4792–4793` — `navToRelease()`
- Modify: `Reporting/platform_server/app.html:4796–4806` — `scrollToRelease()` preserved but unused from nav

**Interfaces:**
- Produces: `showReleaseDetail(name, href)` — stub only in this task, full implementation in Task 5
- Produces: `showReleaseList()` — stub only in this task, full implementation in Task 2
- Produces: `_relTab` — module-level string variable, default `'status'`

- [ ] **Step 1: Add module-level state variable**

Find the block of `let`/`var` declarations near the top of the `<script>` section (search for `let relFilter` — it's around line 2100). Add directly after it:

```javascript
let _relTab = 'status'; // 'status' | 'risks' | 'timeline'
```

- [ ] **Step 2: Add stub functions before `navToRelease`** (insert before line 4792)

```javascript
function showReleaseList() {
  // Full implementation in Task 2 — stub re-renders current content
  const container = document.getElementById('releases-content');
  if (container) container.innerHTML = '<div style="padding:20px;color:var(--text-m)">Loading…</div>';
}

function showReleaseDetail(name, href) {
  // Full implementation in Task 5 — stub confirms routing works
  const container = document.getElementById('releases-content');
  if (container) container.innerHTML =
    `<div style="padding:20px">
      <button class="back-btn" onclick="showReleaseList()">← Releases</button>
      <h2 style="margin-top:12px;font-size:1.2rem;font-weight:800">${esc(name)}</h2>
      <p style="color:var(--text-m);margin-top:8px">Detail view — coming in Task 5</p>
    </div>`;
}
```

- [ ] **Step 3: Update `openRelease()` (line 4808)**

Replace the entire `openRelease` function:

```javascript
function openRelease(name, href) {
  showReleaseDetail(name, href);
}
```

- [ ] **Step 4: Update `nav()` second-param handling (line 2248)**

Replace:
```javascript
if (releaseTarget && route === 'releases') scrollToRelease(releaseTarget);
```
With:
```javascript
if (releaseTarget && route === 'releases') showReleaseDetail(releaseTarget);
```

- [ ] **Step 5: Verify in browser**

Start server: `cd Reporting && python platform_server.py --no-browser`
Open `http://localhost:8421`, click **Releases** in the sidebar.
Click any release card → should show the stub detail panel with the release name and "← Releases" back button.
Click "← Releases" → should show "Loading…" (stub, not yet broken).
Click a sidebar sub-item release link → should also open the stub detail panel.

- [ ] **Step 6: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(releases): add routing foundation for detail/list sub-states"
```

---

## Task 2: Tab structure and list page reorganization

**Files:**
- Modify: `Reporting/platform_server/app.html` — `loadReleases()`, `showReleaseList()`, `_reRenderReleases()`

**Interfaces:**
- Consumes: `_relTab` (from Task 1), `state.*` (all already loaded by `loadReleases()`), `renderRelKPIs()`, `_renderFilterBar()`, `_renderYesterday()`, `_renderRiskStrip()`, `_renderAlertStrip()`, `_renderNotableChanges()`, `_renderTimeline()`, `_buildReleaseSectionsHtml()`
- Produces: `showReleaseList()` — full implementation rendering 3 tabs

- [ ] **Step 1: Add tab-switching CSS** (add inside the `<style>` block, near line 560, after the existing `.nav-sub-*` rules)

```css
/* ── Releases tab active/future pill toggle ──────────────────────────── */
.rel-scope-toggle { display:flex; gap:4px; margin-bottom:14px; }
.rel-scope-btn {
  font-size:11px; font-weight:600; padding:4px 12px; border-radius:20px;
  border:1px solid var(--border); background:var(--surface); color:var(--text-m);
  cursor:pointer; transition:all 120ms;
}
.rel-scope-btn.active {
  background:var(--accent); color:#fff; border-color:var(--accent);
}
```

- [ ] **Step 2: Replace `showReleaseList()` stub with full implementation**

Replace the stub created in Task 1 with:

```javascript
function showReleaseList() {
  const container = document.getElementById('releases-content');
  if (!container) return;

  const all      = state.qual || [];
  const filtered = applyRelFilter(all);
  const pressureMap = {};
  for (const p of (state.pressure || [])) pressureMap[p.ipp_release] = p;
  const watchMap = state.watch || {};
  const hrefMap  = {};
  for (const r of (state.releaseHrefs || [])) hrefMap[r.release] = r.href;

  // ── Tab bar ──────────────────────────────────────────────────────────
  const tabBar = `
    <div class="tab-bar" id="rel-tab-bar">
      <button class="tab-btn${_relTab==='status'?' active':''}" onclick="switchRelTab('status')">Status</button>
      <button class="tab-btn${_relTab==='risks'?' active':''}" onclick="switchRelTab('risks')">Risks &amp; Actions</button>
      <button class="tab-btn${_relTab==='timeline'?' active':''}" onclick="switchRelTab('timeline')">Timeline</button>
    </div>`;

  // ── Status tab ───────────────────────────────────────────────────────
  const {activeRels, futureRels} = _splitActiveFuture(filtered);
  const statusContent = `
    <div id="rel-kpi-row" class="rel-kpi-row"></div>
    <div id="pi-filter-bar-wrap"></div>
    <div class="rel-scope-toggle">
      <button class="rel-scope-btn active" id="scope-btn-active" onclick="switchRelScope('active')">
        Active <span class="pi-badge">${activeRels.length}</span>
      </button>
      <button class="rel-scope-btn" id="scope-btn-future" onclick="switchRelScope('future')">
        Future <span class="pi-badge">${futureRels.length}</span>
      </button>
    </div>
    <div id="release-grid">
      <div id="scope-active" class="release-grid">
        ${activeRels.map(r => _renderReleaseCard(r, pressureMap, watchMap, hrefMap, {isFuture:false})).join('')}
      </div>
      <div id="scope-future" class="release-grid" style="display:none">
        ${futureRels.map(r => _renderReleaseCard(r, pressureMap, watchMap, hrefMap, {isFuture:true})).join('')}
      </div>
    </div>`;

  // ── Risks & Actions tab ──────────────────────────────────────────────
  const risksContent = `
    <div id="pi-action-body" style="margin-bottom:20px">
      <div style="color:var(--text-m);font-size:13px">Loading actions…</div>
    </div>
    <div style="margin-bottom:20px">
      <div style="font-size:9px;font-weight:800;text-transform:uppercase;letter-spacing:.10em;color:var(--text-m);margin-bottom:8px">Notable Changes</div>
      <div id="pi-notable-body"><div style="color:var(--text-m);font-size:13px">Loading…</div></div>
    </div>
    <div style="margin-bottom:20px">
      <div style="font-size:9px;font-weight:800;text-transform:uppercase;letter-spacing:.10em;color:var(--text-m);margin-bottom:8px">Since Yesterday</div>
      ${_renderYesterday(state.yesterday || [])}
    </div>
    <div>
      <div style="font-size:9px;font-weight:800;text-transform:uppercase;letter-spacing:.10em;color:var(--text-m);margin-bottom:8px">Program Risks</div>
      ${_renderRiskStrip(state.escalations || [])}
    </div>`;

  // ── Timeline tab ─────────────────────────────────────────────────────
  const timelineContent = _renderTimeline(filtered, state.escalations || []);

  container.innerHTML = tabBar + `
    <div class="tab-panel${_relTab==='status'?' active':''}" id="rel-tab-status">${statusContent}</div>
    <div class="tab-panel${_relTab==='risks'?' active':''}" id="rel-tab-risks">${risksContent}</div>
    <div class="tab-panel${_relTab==='timeline'?' active':''}" id="rel-tab-timeline">${timelineContent}</div>`;

  // Post-render wiring
  renderRelKPIs(filtered);
  const filterWrap = document.getElementById('pi-filter-bar-wrap');
  if (filterWrap) { filterWrap.innerHTML = _renderFilterBar(filtered); _initFilterBar(); }
  _fetchRelIntelligence();
}
```

- [ ] **Step 3: Add `switchRelTab()` and `switchRelScope()` functions** (insert after `showReleaseList`)

```javascript
function switchRelTab(tab) {
  _relTab = tab;
  document.querySelectorAll('#rel-tab-bar .tab-btn').forEach((btn, i) => {
    const tabs = ['status', 'risks', 'timeline'];
    btn.classList.toggle('active', tabs[i] === tab);
  });
  document.querySelectorAll('#releases-content .tab-panel').forEach(panel => {
    panel.classList.toggle('active', panel.id === 'rel-tab-' + tab);
  });
}

function switchRelScope(scope) {
  document.getElementById('scope-active').style.display = scope === 'active' ? '' : 'none';
  document.getElementById('scope-future').style.display = scope === 'future' ? '' : 'none';
  document.getElementById('scope-btn-active').classList.toggle('active', scope === 'active');
  document.getElementById('scope-btn-future').classList.toggle('active', scope === 'future');
}
```

- [ ] **Step 4: Update `loadReleases()` to call `showReleaseList()`**

In `loadReleases()` (line ~2836), after the data is fetched and cached (`state.qual`, `state.pressure`, etc. are set), replace the entire HTML-building section from `const container = document.getElementById('releases-content');` through `_fetchRelIntelligence();` with:

```javascript
  renderSidebarReleases();
  showReleaseList();
```

- [ ] **Step 5: Update `_reRenderReleases()`** (line ~3764)

Replace the entire body of `_reRenderReleases()` with:

```javascript
function _reRenderReleases() {
  showReleaseList();
}
```

- [ ] **Step 6: Verify in browser**

Open `http://localhost:8421` → Releases.
- Tab bar shows "Status / Risks & Actions / Timeline"
- Status tab: KPI tiles, filter chips, Active/Future pill toggle, card grid
- Risks & Actions tab: action items loading → populates, Since Yesterday, Program Risks
- Timeline tab: go-live timeline SVG
- Active/Future pills switch grid content
- Clicking a card still opens the stub detail panel (from Task 1)

- [ ] **Step 7: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(releases): 3-tab list layout (Status / Risks & Actions / Timeline)"
```

---

## Task 3: Filter behavior and KPI interactivity

**Files:**
- Modify: `Reporting/platform_server/app.html` — `_applyRelFilterDim()`, `_renderFilterBar()`, `renderRelKPIs()`

**Interfaces:**
- Consumes: `_relFilterState`, `state.qual`, `state.releaseHrefs`
- Produces: no new exports — behavioral changes to existing functions

- [ ] **Step 1: Change filter dimming to hide/show in `_applyRelFilterDim()` (line ~3300)**

Replace the entire function body:

```javascript
function _applyRelFilterDim() {
  const allAll = _relFilterState.releases['__all__'];
  document.querySelectorAll('.release-card[data-release]').forEach(function(card) {
    const rel   = card.dataset.release;
    const match = allAll || !!_relFilterState.releases[rel];
    card.style.display = match ? '' : 'none';
  });
  const filterAllRels = _relFilterState.releases['__all__'];
  document.querySelectorAll('.risk-row[data-releases]').forEach(row => {
    const rels  = (row.dataset.releases || '').split('|').filter(Boolean);
    const match = filterAllRels || rels.some(r => !!_relFilterState.releases[r]);
    row.style.display = match ? '' : 'none';
  });
}
```

- [ ] **Step 2: Add count badges to chips in `_renderFilterBar()` (line ~3257)**

The function currently renders chips without counts. Replace `_renderFilterBar`:

```javascript
function _renderFilterBar(releases) {
  const hlMap = _relHealthMap();
  const _health = r => hlMap[r.ipp_release] ||
    (r.signal === 'significant_gap' ? 'red' : (r.signal === 'aligned' || r.signal === 'ipp_ahead') ? 'green' : 'amber');

  const releaseChips = releases.map(function(r) {
    return '<span class="pi-chip" data-filter-release="' + esc(r.ipp_release) + '">' +
      esc(r.ipp_release) + '</span>';
  }).join('');

  const atRiskCount   = releases.filter(r => _health(r) === 'red').length;
  const signalChips = [
    {key:'at_risk',      label:'At Risk',       count: atRiskCount},
    {key:'overdue',      label:'Overdue',        count: null},
    {key:'scope_change', label:'Scope Changes',  count: null}
  ].map(function(s) {
    const badge = s.count !== null
      ? ' <span class="pi-badge" style="background:var(--red-bg);color:var(--red)">' + s.count + '</span>'
      : '';
    return '<span class="pi-chip" data-filter-signal="' + s.key + '">' + s.label + badge + '</span>';
  }).join('');

  return '<div class="pi-filter-bar" id="pi-filter-bar">' +
    '<span class="pi-filter-bar-label">Focus:</span>' +
    '<span class="pi-chip active" data-filter-release="__all__">All</span>' +
    releaseChips +
    '<span class="pi-filter-divider"></span>' +
    '<span class="pi-chip active" data-filter-signal="__all__">All Signals</span>' +
    signalChips + '</div>';
}
```

- [ ] **Step 3: Make "At Risk" KPI tile clickable in `renderRelKPIs()` (line ~3963)**

Locate the `tile(atRisk, 'At Risk', ...)` call. Replace:

```javascript
  el.innerHTML =
    tile(releases.length, 'Active Releases') +
    tile(atRisk,  'At Risk',  atRisk  > 0 ? 'var(--red)'   : null) +
    tile(avgIpp + '%', 'Avg Completion', null, deltaStr);
```

With:

```javascript
  const atRiskTile = `<div class="rel-kpi-tile" style="cursor:${atRisk>0?'pointer':'default'}"
    ${atRisk>0 ? 'onclick="toggleRelHealthFilter(\'red\')" title=\"Filter to at-risk releases\"' : ''}>
    <div class="rel-kpi-val" ${atRisk>0?'style="color:var(--red)"':''}>${atRisk}</div>
    <div class="rel-kpi-lbl">At Risk</div>
  </div>`;

  el.innerHTML =
    tile(releases.length, 'Active Releases') +
    atRiskTile +
    tile(avgIpp + '%', 'Avg Completion', null, deltaStr);
```

- [ ] **Step 4: Verify in browser**

Open Releases → Status tab.
- Filter chips: clicking a release chip hides non-matching cards (not fades — cards disappear)
- Clicking "All" restores all cards
- "At Risk" chip shows red badge with count
- "At Risk" KPI tile is clickable when count > 0; clicking it filters the grid to red cards only

- [ ] **Step 5: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(releases): filter hides cards, count badges on chips, clickable At Risk KPI"
```

---

## Task 4: Release card redesign

**Files:**
- Modify: `Reporting/platform_server/app.html` — `_renderReleaseCard()` (line ~3621), CSS block (~line 330)

**Interfaces:**
- Consumes: same inputs as current (`r`, `pressureMap`, `watchMap`, `hrefMap`, `opts`)
- Produces: simplified card HTML — 5 elements only

- [ ] **Step 1: Add new card CSS** (add after the existing `.rel-ask` rule, ~line 372)

```css
/* ── Redesigned card: CTA ask row ───────────────────────────────────── */
.rel-cta {
  font-size: 11px; font-weight: 600; color: var(--text);
  background: var(--surface-2); border-left: 3px solid var(--accent);
  border-radius: var(--r-sm); padding: 8px 10px; margin: 8px 0;
  display: flex; align-items: flex-start; gap: 6px; line-height: 1.45;
}
.rel-cta-arrow { color: var(--accent); font-size: 13px; flex-shrink: 0; }

/* ── Two-segment completion bar ─────────────────────────────────────── */
.rel-two-seg-wrap { margin: 8px 0 4px; }
.rel-two-seg-track {
  height: 8px; border-radius: 4px; background: var(--border);
  overflow: hidden; display: flex;
}
.rel-two-seg-done { height: 100%; border-radius: 4px 0 0 4px; transition: width .4s ease; }
.rel-two-seg-remaining { height: 100%; flex: 1; }
.rel-two-seg-meta {
  display: flex; justify-content: space-between;
  font-size: 10px; color: var(--text-m); margin-top: 3px;
}
.rel-projection { font-size: 10px; color: var(--text-m); font-style: italic; }
.rel-projection.miss { color: var(--amber); font-weight: 600; }
```

- [ ] **Step 2: Rewrite `_renderReleaseCard()` (line ~3621)**

Replace the entire function with:

```javascript
function _renderReleaseCard(r, pressureMap, watchMap, hrefMap, opts) {
  opts = opts || {};
  const isFuture = opts.isFuture || false;

  const apiRel  = (state.releaseHrefs || []).find(x => x.release === r.ipp_release);
  const sig     = r.signal || 'no_match';
  const health  = apiRel?.health ||
    (sig === 'significant_gap' ? 'red' : (sig === 'aligned' || sig === 'ipp_ahead') ? 'green' : 'amber');
  const healthLabel = health === 'red' ? 'At Risk' : health === 'green' ? 'On Track' : 'Caution';
  const nav     = (state.narratives || {})[r.ipp_release] || {};
  const href    = hrefMap[r.ipp_release] || apiRel?.href || '';
  const isNear  = apiRel?.near_term || false;

  // Element 1: Verdict strip badges (consolidated)
  const daysHtml = (() => {
    if (isFuture) return '';
    const relDate = _parsedReleaseDate(r.ipp_release);
    if (!relDate) return '';
    const days = Math.ceil((relDate - new Date()) / 86400000);
    return (days >= 0 && days <= 120)
      ? `<span class="rel-days-badge">${days}d</span>` : '';
  })();
  const nearBadge = isNear ? '<span class="near-term-badge" style="margin-left:4px">Near-term</span>' : '';
  const delta = apiRel?.completion_delta_str || '';
  const trendBadge = _trendBadge(delta);

  // Element 2: AI headline (plain sentence, no quotes)
  const headline = (nav.headline || '').trim();
  const headlineEl = headline
    ? `<div style="font-size:12px;color:var(--text-2);line-height:1.45;margin:6px 0 4px">${esc(headline)}</div>`
    : '';

  // Element 3: Key ask CTA (from best-matched escalation)
  function _relMatch(text) {
    const MONTH_ABBR = {january:'jan',february:'feb',march:'mar',april:'apr',may:'may',june:'jun',
      july:'jul',august:'aug',september:'sep',october:'oct',november:'nov',december:'dec'};
    const relLower = (r.ipp_release || '').toLowerCase();
    let relAbbr = relLower;
    for (const [full, abbr] of Object.entries(MONTH_ABBR)) relAbbr = relAbbr.replace(full, abbr);
    const t = (text || '').toLowerCase().replace(/\*\*/g, '');
    return t.includes(relAbbr) || (relAbbr !== relLower && t.includes(relLower));
  }
  const bestEsc = (state.escalations || []).find(e =>
    _relMatch(e.brief_situation) || _relMatch(e.summary) || _relMatch(e.brief_action_required)
  );
  const escAsk = bestEsc
    ? (bestEsc.brief_action_required || '').replace(/\*\*/g, '')
        .match(/(?:1\.|(?:\(1\)))\s*(.*?)(?:\.\s*Owner:|$)/s)?.[1]?.replace(/\s+/g, ' ').trim() || ''
    : '';
  const ctaEl = escAsk
    ? `<div class="rel-cta"><span class="rel-cta-arrow">→</span>${esc(escAsk.slice(0, 160))}</div>`
    : '';

  // Element 4: Two-segment completion bar
  const pct = Math.round(apiRel?.completion_pct ?? r.ipp_completion_pct ?? 0);
  const doneColor = health === 'red' ? 'var(--red)' : health === 'green' ? 'var(--green)' : 'var(--amber)';
  const deltaNum = delta ? (delta.match(/([+-]?\d+)/) || [])[1] : null;
  const deltaInt = deltaNum !== null ? parseInt(deltaNum) : null;
  const deltaBarStr = deltaInt === null ? '→ flat'
    : deltaInt > 0 ? `↑ +${deltaInt}pp` : deltaInt < 0 ? `↓ ${deltaInt}pp` : '→ flat';

  // Projected completion
  let projEl = '';
  if (!isFuture && deltaInt !== null && deltaInt !== 0) {
    const relDate = _parsedReleaseDate(r.ipp_release);
    if (relDate) {
      const weeksLeft = Math.max(0, Math.ceil((relDate - new Date()) / (7 * 86400000)));
      const projected = Math.min(100, Math.round(pct + (deltaInt * weeksLeft)));
      const isMiss = projected < 95;
      projEl = `<div class="rel-projection${isMiss?' miss':''}">
        at this pace: ~${projected}% by go-live${isMiss?' — may fall short':''}
      </div>`;
    }
  }

  const twoSegBar = `<div class="rel-two-seg-wrap">
    <div class="rel-two-seg-track">
      <div class="rel-two-seg-done" style="width:${pct}%;background:${doneColor}"></div>
      <div class="rel-two-seg-remaining"></div>
    </div>
    <div class="rel-two-seg-meta">
      <span>${pct}% complete · ${deltaBarStr}</span>
    </div>
    ${projEl}
  </div>`;

  const cardClass = `release-card health-${health}${isFuture ? ' pi-rel-future-card' : ''}`;

  return `<div class="${cardClass}" onclick="openRelease('${esc(r.ipp_release)}','${esc(href)}')"
    data-release="${esc(r.ipp_release)}" data-health="${health}">
    <div class="rel-verdict">
      <div class="rel-card-top">
        <div class="rel-card-hdr">
          <span class="rel-verdict-label">${healthLabel}</span>
          ${daysHtml}${trendBadge}${nearBadge}
        </div>
      </div>
    </div>
    <div class="release-name">${esc(r.ipp_release)}</div>
    ${headlineEl}
    ${ctaEl}
    ${twoSegBar}
  </div>`;
}
```

- [ ] **Step 3: Verify in browser**

Open Releases → Status tab. Each release card should show:
1. Colored verdict header with health label, days badge, trend, near-term badge
2. Release name
3. AI headline (plain sentence, not italic quoted)
4. Key ask CTA box with left blue border (only for releases with matched escalations)
5. Two-segment bar (colored fill + grey remaining) with "X% complete · ↑ +Npp"
6. Projected label (italic, amber if miss) — only when delta is non-zero and release date parseable
No bullet lists, no drift label, no viz slot.

- [ ] **Step 4: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(releases): simplify card to 5 elements with CTA and projection bar"
```

---

## Task 5: Detail view — Zones 1 and 2 (Situation + Actions)

**Files:**
- Modify: `Reporting/platform_server/app.html` — replace `showReleaseDetail()` stub, add CSS

**Interfaces:**
- Consumes: `state.narratives`, `state.releaseHrefs`, `_parsedReleaseDate()`, `_relHealthMap()`, `/api/releases/intelligence` (POST with `focus:[name]`)
- Produces: `showReleaseDetail(name, href)` — full Zone 1 + Zone 2; Zones 3–6 stubs

- [ ] **Step 1: Add detail panel CSS** (add after `.rel-projection.miss` rule from Task 4)

```css
/* ── Release detail panel ─────────────────────────────────────────────── */
.rd-header {
  display:flex; align-items:center; gap:12px; padding:16px 20px 14px;
  background:var(--surface); border-bottom:1px solid var(--border); flex-wrap:wrap;
}
.rd-back { font-size:12px; color:var(--accent); background:none; border:none; cursor:pointer; padding:0; display:flex; align-items:center; gap:4px; flex-shrink:0; }
.rd-back:hover { opacity:.75; }
.rd-name { font-size:1.2rem; font-weight:800; color:var(--text); flex:1; min-width:0; }
.rd-health-badge { font-size:11px; font-weight:700; padding:3px 10px; border-radius:20px; flex-shrink:0; }
.rd-health-badge.red   { background:var(--red-bg);   color:var(--red);   border:1px solid var(--red-border); }
.rd-health-badge.amber { background:var(--amber-bg); color:var(--amber); border:1px solid var(--amber-border); }
.rd-health-badge.green { background:var(--green-bg); color:var(--green); border:1px solid var(--green-border); }
.rd-days { font-size:12px; color:var(--text-m); flex-shrink:0; }
.rd-headline { font-size:13px; color:var(--text-2); font-style:italic; padding:10px 20px 0; }
.rd-open-link { font-size:12px; color:var(--accent); background:none; border:none; cursor:pointer; margin-left:auto; flex-shrink:0; text-decoration:none; }
.rd-body { padding:20px; display:flex; flex-direction:column; gap:24px; }
.rd-zone { background:var(--surface); border:1px solid var(--border); border-radius:var(--r); overflow:hidden; }
.rd-zone-hdr { padding:10px 16px; background:var(--surface-2); border-bottom:1px solid var(--border); font-size:9px; font-weight:800; text-transform:uppercase; letter-spacing:.10em; color:var(--text-m); }
.rd-zone-body { padding:14px 16px; }
.rd-confirm-ok { font-size:13px; color:var(--green); display:flex; align-items:center; gap:6px; }

/* Zone 2: action items */
.rd-action-item { padding:10px 12px; border-bottom:1px solid var(--border); cursor:pointer; }
.rd-action-item:last-child { border-bottom:none; }
.rd-action-item:hover { background:var(--surface-2); }
.rd-action-header { display:flex; align-items:flex-start; gap:10px; }
.rd-action-text { flex:1; font-size:13px; color:var(--text); line-height:1.45; }
.rd-action-owner { font-size:11px; color:var(--text-m); white-space:nowrap; flex-shrink:0; }
.rd-action-deadline { font-size:11px; font-weight:600; padding:2px 6px; border-radius:3px; background:var(--surface-2); color:var(--text-m); white-space:nowrap; flex-shrink:0; }
.rd-action-deadline.urgent { background:oklch(0.55 0.22 22 / .12); color:var(--red); }
.rd-action-deadline.soon   { background:oklch(0.72 0.18 68 / .12); color:var(--amber); }
.rd-action-expand { font-size:11px; color:var(--text-m); padding:8px 0 0; display:none; line-height:1.55; }
.rd-action-item.expanded .rd-action-expand { display:block; }
.rd-action-situation { margin-bottom:4px; }
.rd-action-ask { color:var(--accent); font-weight:500; }
```

- [ ] **Step 2: Replace `showReleaseDetail()` stub with full Zone 1 + Zone 2 implementation**

```javascript
function showReleaseDetail(name, href) {
  const container = document.getElementById('releases-content');
  if (!container) return;

  // Resolve health and metadata
  const apiRel   = (state.releaseHrefs || []).find(x => x.release === name) || {};
  const hlMap    = _relHealthMap();
  const sig      = ((state.qual || []).find(r => r.ipp_release === name) || {}).signal || 'no_match';
  const health   = hlMap[name] || apiRel.health ||
    (sig === 'significant_gap' ? 'red' : (sig === 'aligned' || sig === 'ipp_ahead') ? 'green' : 'amber');
  const healthLabel = health === 'red' ? 'At Risk' : health === 'green' ? 'On Track' : 'Caution';
  const navData  = (state.narratives || {})[name] || {};
  const headline = (navData.headline || '').trim();
  const resolvedHref = href || apiRel.href || '';

  // Days to go-live
  const relDate  = _parsedReleaseDate(name);
  const daysLeft = relDate ? Math.ceil((relDate - new Date()) / 86400000) : null;
  const daysEl   = daysLeft !== null && daysLeft >= 0
    ? `<span class="rd-days">${daysLeft}d to go-live</span>` : '';

  // Open report link (only if href exists)
  const openLinkEl = resolvedHref && resolvedHref !== 'null' && resolvedHref !== 'undefined'
    ? `<a class="rd-open-link" href="${esc(resolvedHref)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">Open full report ↗</a>`
    : '';

  container.innerHTML = `
    <div class="rd-header">
      <button class="rd-back" onclick="showReleaseList()">← Releases</button>
      <span class="rd-name">${esc(name)}</span>
      <span class="rd-health-badge ${health}">${healthLabel}</span>
      ${daysEl}
      ${openLinkEl}
    </div>
    ${headline ? `<div class="rd-headline">${esc(headline)}</div>` : ''}
    <div class="rd-body">
      <div class="rd-zone" id="rd-zone-actions">
        <div class="rd-zone-hdr">Actions I Need to Take</div>
        <div class="rd-zone-body" id="rd-actions-body">
          <div style="color:var(--text-m);font-size:13px">Loading…</div>
        </div>
      </div>
      <div class="rd-zone" id="rd-zone-health">
        <div class="rd-zone-hdr">Delivery Health</div>
        <div class="rd-zone-body" id="rd-health-body">
          <div class="skeleton" style="height:60px"></div>
        </div>
      </div>
      <div class="rd-zone" id="rd-zone-escalations">
        <div class="rd-zone-hdr">Open Escalations</div>
        <div class="rd-zone-body" id="rd-esc-body">
          <div class="skeleton" style="height:60px"></div>
        </div>
      </div>
      <div class="rd-zone" id="rd-zone-issues">
        <div class="rd-zone-hdr">Issues</div>
        <div class="rd-zone-body" id="rd-issues-body">
          <div class="skeleton" style="height:40px"></div>
        </div>
      </div>
    </div>`;

  // Async: fetch intelligence for this release (Zone 2)
  _fetchDetailActions(name);

  // Render remaining zones from cached state (Tasks 6-8)
  _renderDetailHealth(name);
  _renderDetailEscalations(name);
  _renderDetailIssues(name);
}

async function _fetchDetailActions(name) {
  const body = document.getElementById('rd-actions-body');
  if (!body) return;
  try {
    const resp = await fetch('/api/releases/intelligence', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({focus: [name], signals: [], question: null})
    });
    if (!resp.ok) throw new Error('server error');
    const data = await resp.json();
    const items = data.action_items || [];
    if (!items.length) {
      body.innerHTML = '<div class="rd-confirm-ok">✓ No actions required for this release</div>';
      return;
    }
    body.innerHTML = items.map((item, idx) => {
      const days = item.deadline ? _relDeadlineDays(item.deadline) : null;
      const urgCls = days === 0 ? 'urgent' : (days !== null && days <= 10) ? 'soon' : '';
      const deadlineEl = item.deadline
        ? `<span class="rd-action-deadline ${urgCls}">${esc(item.deadline)}</span>` : '';
      const ownerEl = item.owner
        ? `<span class="rd-action-owner">Owner: ${esc(item.owner)}</span>` : '';
      const sitEl = item.situation
        ? `<div class="rd-action-situation">${esc(item.situation)}</div>` : '';
      const askEl = item.recommendation
        ? `<div class="rd-action-ask">→ ${esc(item.recommendation)}</div>` : '';
      return `<div class="rd-action-item" onclick="this.classList.toggle('expanded')">
        <div class="rd-action-header">
          <span class="rd-action-text">${esc(item.text || '')}</span>
          ${ownerEl}${deadlineEl}
        </div>
        <div class="rd-action-expand">${sitEl}${askEl}</div>
      </div>`;
    }).join('');
  } catch(e) {
    body.innerHTML = '<div style="color:var(--text-m);font-size:12px">Actions unavailable — check after next pipeline run.</div>';
  }
}

function _renderDetailHealth(name) { /* Task 6 */ }
function _renderDetailEscalations(name) { /* Task 6 */ }
function _renderDetailIssues(name) { /* Task 7 */ }
```

- [ ] **Step 3: Verify in browser**

Click any release card → detail panel opens with:
- Header: "← Releases" button, release name, health badge, days to go-live, "Open full report ↗" (if href exists)
- AI headline below header in italics
- "Actions I Need to Take" zone: loading → populates with action items; each expandable on click
- Delivery Health / Escalations / Issues zones show skeletons (not yet implemented)
- "← Releases" returns to the list, correct tab restored

- [ ] **Step 4: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(releases): detail view Zones 1 and 2 (situation header + actions)"
```

---

## Task 6: Detail view — Zones 3 and 4 (Delivery Health + Escalations)

**Files:**
- Modify: `Reporting/platform_server/app.html` — `_renderDetailHealth()`, `_renderDetailEscalations()`

**Interfaces:**
- Consumes: `state.qual`, `state.releaseHrefs`, `state.escalations`, `_parsedReleaseDate()`, `_relMatch()` logic (inline), `_relDeadlineDays()`
- Produces: populates `#rd-health-body` and `#rd-esc-body`

- [ ] **Step 1: Add Zone 3 CSS** (add after `.rd-action-ask` rule from Task 5)

```css
/* Zone 3: delivery health */
.rd-health-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(140px,1fr)); gap:1px; background:var(--border); margin-bottom:14px; }
.rd-health-stat { background:var(--surface); padding:12px 14px; }
.rd-health-stat-val { font-size:1.5rem; font-weight:800; font-variant-numeric:tabular-nums; color:var(--text); }
.rd-health-stat-lbl { font-size:9px; font-weight:700; text-transform:uppercase; letter-spacing:.08em; color:var(--text-m); margin-top:3px; }
.rd-miss-warning { font-size:12px; font-weight:600; color:var(--amber); padding:8px 10px; background:var(--amber-bg); border-radius:var(--r-sm); border:1px solid var(--amber-border); }
```

- [ ] **Step 2: Implement `_renderDetailHealth(name)`**

Replace the stub:

```javascript
function _renderDetailHealth(name) {
  const body = document.getElementById('rd-health-body');
  if (!body) return;

  const apiRel  = (state.releaseHrefs || []).find(x => x.release === name) || {};
  const qualRel = (state.qual || []).find(r => r.ipp_release === name) || {};
  const pct     = Math.round(apiRel.completion_pct ?? qualRel.ipp_completion_pct ?? 0);
  const delta   = apiRel.completion_delta_str || '';
  const deltaNum = delta ? (delta.match(/([+-]?\d+)/) || [])[1] : null;
  const deltaInt = deltaNum !== null ? parseInt(deltaNum) : null;

  const hlMap  = _relHealthMap();
  const sig    = qualRel.signal || 'no_match';
  const health = hlMap[name] || apiRel.health ||
    (sig === 'significant_gap' ? 'red' : (sig === 'aligned' || sig === 'ipp_ahead') ? 'green' : 'amber');
  const barColor = health === 'red' ? 'var(--red)' : health === 'green' ? 'var(--green)' : 'var(--amber)';

  const deltaLabel = deltaInt === null ? '—'
    : deltaInt > 0 ? `+${deltaInt}pp / week`
    : deltaInt < 0 ? `${deltaInt}pp / week` : 'flat';

  // Projection
  let projHtml = '';
  const relDate = _parsedReleaseDate(name);
  if (relDate && deltaInt !== null && deltaInt !== 0) {
    const weeksLeft = Math.max(0, Math.ceil((relDate - new Date()) / (7 * 86400000)));
    const projected = Math.min(100, Math.round(pct + (deltaInt * weeksLeft)));
    if (projected < 95) {
      projHtml = `<div class="rd-miss-warning">At current pace: ~${projected}% by go-live — ${95 - projected}pp short of target</div>`;
    }
  }

  const doneColor = barColor;
  body.innerHTML = `
    <div class="rd-health-grid">
      <div class="rd-health-stat">
        <div class="rd-health-stat-val" style="color:${doneColor}">${pct}%</div>
        <div class="rd-health-stat-lbl">Complete</div>
      </div>
      <div class="rd-health-stat">
        <div class="rd-health-stat-val" style="font-size:1rem">${esc(deltaLabel)}</div>
        <div class="rd-health-stat-lbl">Weekly trend</div>
      </div>
    </div>
    <div class="pi-completion-bar-track" style="height:10px;border-radius:5px;margin-bottom:8px">
      <div class="pi-completion-bar-fill" style="width:${pct}%;background:${doneColor}"></div>
    </div>
    ${projHtml}`;
}
```

- [ ] **Step 3: Implement `_renderDetailEscalations(name)`**

Replace the stub:

```javascript
function _renderDetailEscalations(name) {
  const body = document.getElementById('rd-esc-body');
  if (!body) return;

  const MONTH_ABBR = {january:'jan',february:'feb',march:'mar',april:'apr',may:'may',june:'jun',
    july:'jul',august:'aug',september:'sep',october:'oct',november:'nov',december:'dec'};
  const relLower = (name || '').toLowerCase();
  let relAbbr = relLower;
  for (const [full, abbr] of Object.entries(MONTH_ABBR)) relAbbr = relAbbr.replace(full, abbr);
  function matchesRelease(text) {
    const t = (text || '').toLowerCase().replace(/\*\*/g, '');
    return t.includes(relAbbr) || (relAbbr !== relLower && t.includes(relLower));
  }

  const matched = (state.escalations || []).filter(e =>
    matchesRelease(e.brief_situation) || matchesRelease(e.summary) || matchesRelease(e.brief_action_required)
  );

  if (!matched.length) {
    body.innerHTML = '<div class="rd-confirm-ok">✓ No open escalations for this release</div>';
    return;
  }

  // Sort by deadline ascending
  const sorted = [...matched].sort((a, b) => {
    const da = _relDeadlineDays(a.brief_action_required || '');
    const db = _relDeadlineDays(b.brief_action_required || '');
    return (da !== null ? da : 999) - (db !== null ? db : 999);
  });

  body.innerHTML = _renderRiskStrip(sorted);
}
```

- [ ] **Step 4: Verify in browser**

Click any release card → detail panel:
- "Delivery Health" zone: completion %, weekly trend stat, filled progress bar, amber miss-warning if projected short
- "Open Escalations" zone: escalations filtered to this release sorted by deadline, expandable rows; "No open escalations" confirmation if none

- [ ] **Step 5: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(releases): detail view Zones 3 and 4 (delivery health + escalations)"
```

---

## Task 7: Detail view — Zone 5 (Issues)

**Files:**
- Modify: `Reporting/platform_server/app.html` — `_renderDetailIssues()`

**Interfaces:**
- Consumes: `GET /api/data/issues?release=X&limit=200` (existing endpoint), `statusClass()`, `nav()` (to navigate to Issues tab prefilterd)
- Produces: populates `#rd-issues-body`

- [ ] **Step 1: Add Zone 5 CSS** (add after `.rd-miss-warning` rule)

```css
/* Zone 5: issues */
.rd-issue-chips { display:flex; gap:6px; flex-wrap:wrap; margin-bottom:12px; }
.rd-issue-chip { font-size:11px; font-weight:700; padding:3px 10px; border-radius:20px; cursor:default; }
.rd-issue-chip.critical { background:var(--red-bg);   color:var(--red);   border:1px solid var(--red-border); }
.rd-issue-chip.high     { background:var(--amber-bg); color:var(--amber); border:1px solid var(--amber-border); }
.rd-issue-chip.medium   { background:var(--grey-bg);  color:var(--grey);  border:1px solid var(--border); }
.rd-issue-chip.other    { background:var(--grey-bg);  color:var(--grey);  border:1px solid var(--border); }
.rd-issue-row { display:flex; align-items:center; gap:10px; padding:8px 0; border-bottom:1px solid var(--border); font-size:12px; }
.rd-issue-row:last-of-type { border-bottom:none; }
.rd-issue-key { font-family:var(--mono); font-size:11px; color:var(--accent); flex-shrink:0; }
.rd-issue-summary { flex:1; color:var(--text); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.rd-issue-status { flex-shrink:0; }
.rd-view-all { font-size:12px; color:var(--accent); background:none; border:none; cursor:pointer; padding:8px 0 0; display:block; }
.rd-view-all:hover { text-decoration:underline; }
```

- [ ] **Step 2: Implement `_renderDetailIssues(name)`**

Replace the stub:

```javascript
async function _renderDetailIssues(name) {
  const body = document.getElementById('rd-issues-body');
  if (!body) return;

  try {
    // Use jira_fix_version from qual data if available, fall back to release name
    const qualRel = (state.qual || []).find(r => r.ipp_release === name) || {};
    const releaseParam = qualRel.jira_fix_version || name;
    const params = new URLSearchParams({release: releaseParam, limit: '200'});
    const issues = await get('/api/data/issues?' + params.toString());

    if (!issues || !issues.length) {
      body.innerHTML = '<div class="rd-confirm-ok">✓ No open issues for this release</div>';
      return;
    }

    // Count by priority
    const counts = {Critical:0, High:0, Medium:0, Other:0};
    for (const i of issues) {
      const p = (i.priority || '').trim();
      if (p === 'Critical') counts.Critical++;
      else if (p === 'High')     counts.High++;
      else if (p === 'Medium')   counts.Medium++;
      else                        counts.Other++;
    }

    const chips = Object.entries(counts)
      .filter(([,n]) => n > 0)
      .map(([label, n]) =>
        `<span class="rd-issue-chip ${label.toLowerCase()}">${n} ${label}</span>`
      ).join('');

    // Top 2 critical issues inline
    const criticals = issues
      .filter(i => (i.priority || '').trim() === 'Critical')
      .slice(0, 2);

    const issueMeta = state.issueMeta || {};
    const jiraBase  = issueMeta.jira_base_url || '';

    const inlineRows = criticals.map(i => {
      const keyEl = jiraBase
        ? `<a class="rd-issue-key" href="${jiraBase}/${esc(i.issue_key)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${esc(i.issue_key)}</a>`
        : `<span class="rd-issue-key">${esc(i.issue_key)}</span>`;
      const sc = statusClass(i.status);
      return `<div class="rd-issue-row">
        ${keyEl}
        <span class="rd-issue-summary">${esc(i.summary || '')}</span>
        <span class="rd-issue-status"><span class="status-pill ${sc}">${esc(i.status || '')}</span></span>
      </div>`;
    }).join('');

    body.innerHTML = `
      <div class="rd-issue-chips">${chips}</div>
      ${inlineRows}
      <button class="rd-view-all" onclick="nav('issues'); setTimeout(()=>{
        const el = document.getElementById('release-filter');
        if (el) { el.value = ${JSON.stringify(releaseParam)}; filterIssues(); }
      }, 400)">View all ${issues.length} issues →</button>`;

  } catch(e) {
    body.innerHTML = '<div style="color:var(--text-m);font-size:12px">Issues unavailable.</div>';
  }
}
```

- [ ] **Step 3: Verify in browser**

Click a release card with known issues.
- "Issues" zone shows priority chips (Critical N / High N / Medium N)
- Up to 2 Critical issues shown inline with key, summary, status pill
- "View all X issues →" button navigates to Issues tab and pre-filters by this release

- [ ] **Step 4: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(releases): detail view Zone 5 (issues with priority chips and deep link)"
```

---

## Task 8: Detail view — Zone 6 (Go/No-Go) and sidebar fix

**Files:**
- Modify: `Reporting/platform_server/app.html` — `showReleaseDetail()` (add Zone 6 zone), new `_renderDetailGoNoGo()`, `navToRelease()`

**Interfaces:**
- Consumes: `state.escalations`, `state.decisions`, `state.releaseHrefs`, `_parsedReleaseDate()`, `_relMatch()` logic (same inline pattern as Task 6)
- Produces: Zone 6 zone conditionally in detail panel; sidebar navigation fixed

- [ ] **Step 1: Add Zone 6 CSS** (add after `.rd-view-all` rule)

```css
/* Zone 6: Go/No-Go */
.rd-gng-list { list-style:none; padding:0; margin:0; display:flex; flex-direction:column; gap:8px; }
.rd-gng-item { display:flex; align-items:flex-start; gap:10px; font-size:13px; }
.rd-gng-badge { font-size:10px; font-weight:700; padding:2px 8px; border-radius:20px; flex-shrink:0; margin-top:1px; }
.rd-gng-badge.pass { background:var(--green-bg); color:var(--green); border:1px solid var(--green-border); }
.rd-gng-badge.fail { background:var(--red-bg);   color:var(--red);   border:1px solid var(--red-border); }
.rd-gng-label { color:var(--text); line-height:1.4; }
.rd-gng-sub { font-size:11px; color:var(--text-m); margin-top:2px; }
```

- [ ] **Step 2: Add `_renderDetailGoNoGo()` function** (add after `_renderDetailIssues`)

```javascript
function _renderDetailGoNoGo(name) {
  const MONTH_ABBR = {january:'jan',february:'feb',march:'mar',april:'apr',may:'may',june:'jun',
    july:'jul',august:'aug',september:'sep',october:'oct',november:'nov',december:'dec'};
  const relLower = (name || '').toLowerCase();
  let relAbbr = relLower;
  for (const [full, abbr] of Object.entries(MONTH_ABBR)) relAbbr = relAbbr.replace(full, abbr);
  function matchesRelease(text) {
    const t = (text || '').toLowerCase().replace(/\*\*/g, '');
    return t.includes(relAbbr) || (relAbbr !== relLower && t.includes(relLower));
  }

  const openEscs = (state.escalations || []).filter(e =>
    matchesRelease(e.brief_situation) || matchesRelease(e.summary) || matchesRelease(e.brief_action_required)
  );
  const openDecisions = (state.decisions || []).filter(d =>
    matchesRelease(d.summary || '') || matchesRelease(d.description || '')
  );
  const apiRel  = (state.releaseHrefs || []).find(x => x.release === name) || {};
  const qualRel = (state.qual || []).find(r => r.ipp_release === name) || {};
  const pct     = Math.round(apiRel.completion_pct ?? qualRel.ipp_completion_pct ?? 0);
  const sig     = qualRel.signal || 'no_match';

  const checks = [
    {
      label: 'Escalations resolved',
      pass: openEscs.length === 0,
      sub: openEscs.length === 0 ? 'No open escalations' : `${openEscs.length} open escalation${openEscs.length > 1 ? 's' : ''} need resolution`
    },
    {
      label: 'Open decisions closed',
      pass: openDecisions.length === 0,
      sub: openDecisions.length === 0 ? 'No open decisions' : `${openDecisions.length} decision${openDecisions.length > 1 ? 's' : ''} pending`
    },
    {
      label: 'Completion on track',
      pass: pct >= 85,
      sub: pct >= 85 ? `${pct}% complete — within target range` : `${pct}% complete — below 85% threshold`
    },
    {
      label: 'Data quality clean',
      pass: sig !== 'significant_gap',
      sub: sig !== 'significant_gap' ? 'No data quality flags' : 'Planning and delivery data misaligned'
    }
  ];

  const passCount = checks.filter(c => c.pass).length;
  const allPass   = passCount === checks.length;

  return `<div class="rd-zone" id="rd-zone-gng">
    <div class="rd-zone-hdr">Go / No-Go Readiness — ${allPass ? '✓ Ready' : passCount + '/' + checks.length + ' checks passing'}</div>
    <div class="rd-zone-body">
      <ul class="rd-gng-list">
        ${checks.map(c => `<li class="rd-gng-item">
          <span class="rd-gng-badge ${c.pass ? 'pass' : 'fail'}">${c.pass ? 'PASS' : 'FAIL'}</span>
          <div>
            <div class="rd-gng-label">${c.label}</div>
            <div class="rd-gng-sub">${c.sub}</div>
          </div>
        </li>`).join('')}
      </ul>
    </div>
  </div>`;
}
```

- [ ] **Step 3: Inject Zone 6 into `showReleaseDetail()` conditionally**

In `showReleaseDetail()`, find the `<div class="rd-body">` block. Before the closing `</div>`, the zones are: actions, health, escalations, issues. Add Zone 6 by inserting it into the `innerHTML` string — conditionally after issues, only when `daysLeft !== null && daysLeft <= 30`:

```javascript
  const showGoNoGo = daysLeft !== null && daysLeft <= 30;
```

Then in the `container.innerHTML` body block, after the issues zone div, add:

```javascript
      ${showGoNoGo ? `<div id="rd-zone-gng-placeholder"></div>` : ''}
```

And after `_renderDetailIssues(name);` add:

```javascript
  if (showGoNoGo) {
    const placeholder = document.getElementById('rd-zone-gng-placeholder');
    if (placeholder) placeholder.outerHTML = _renderDetailGoNoGo(name);
  }
```

- [ ] **Step 4: Fix `navToRelease()` to use `showReleaseDetail`**

`navToRelease` (line ~4792) calls `nav('releases', btn.dataset.releaseTarget)` which routes through `nav()`. Since `nav()` was updated in Task 1 to call `showReleaseDetail(releaseTarget)`, this already works correctly. Verify by clicking a sidebar sub-item and confirming the detail panel opens. No code change needed unless the sidebar still calls `scrollToRelease` directly — if so, replace with `showReleaseDetail`.

Verify `scrollToRelease` is no longer called from `nav()` (confirmed in Task 1). It can remain in the codebase but is now unused from navigation.

- [ ] **Step 5: Final end-to-end verify in browser**

Full journey test:
1. Navigate to Releases → Status tab → cards visible with 5-element design
2. Filter chip click → cards hide (not dim)
3. "At Risk" KPI tile → filters to red cards
4. Risks & Actions tab → action items, notable changes, since yesterday, program risks
5. Timeline tab → SVG renders
6. Click any release card → detail panel: header, actions, delivery health, escalations, issues
7. For a near-term release (≤30 days): Zone 6 Go/No-Go checklist appears
8. "Open full report ↗" appears only on releases with `href`
9. "← Releases" → returns to list, correct tab active
10. Sidebar release sub-item → opens detail panel directly

- [ ] **Step 6: Commit**

```
git add Reporting/platform_server/app.html
git commit -m "feat(releases): detail view Zone 6 (Go/No-Go readiness) and sidebar nav fix"
```

---

## Self-Review Checklist

**Spec coverage check:**

| Spec requirement | Covered by |
|-----------------|------------|
| 3-tab list: Status / Risks & Actions / Timeline | Task 2 |
| Status tab: KPIs + filter chips + card grid only | Task 2 |
| Action Required always visible, no cap | Task 2 + Task 5 (`_fetchDetailActions`) |
| Filter = hide not dim | Task 3 |
| Count badges on filter chips | Task 3 |
| At Risk KPI tile clickable | Task 3 |
| Card: 5 elements (verdict, name+headline, CTA, two-seg bar, completion+projection) | Task 4 |
| Card: remove drift label, bullets, viz slot | Task 4 |
| Every card click opens detail panel | Task 1 (`openRelease` → `showReleaseDetail`) |
| Detail Zone 1: header, health, days, headline, back, open report link | Task 5 |
| Detail Zone 2: action items, expandable, untruncated | Task 5 (`_fetchDetailActions`) |
| Detail Zone 3: completion %, bar, projection with miss warning | Task 6 |
| Detail Zone 4: escalations filtered to release, sorted by deadline | Task 6 |
| Detail Zone 5: issues fetch, priority chips, inline criticals, view-all link | Task 7 |
| Detail Zone 6: Go/No-Go, near-term only (≤30 days), 4 checks | Task 8 |
| `openReport()` preserved | Task 1 (only `openRelease` changed) |
| No re-fetch on back navigation | Task 2 (`showReleaseList` uses cached `state.*`) |
| `nav('releases', name)` deep-links to detail | Task 1 |
| `_relTab` restored on back | Task 2 (`switchRelTab` uses `_relTab`) |

**All spec requirements covered.**
