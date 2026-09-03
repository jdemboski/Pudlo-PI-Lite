# Defect Integration — Releases & Delivery Intelligence Pages

**Date:** 2026-09-03
**Scope:** Approach B — Release readiness gate + defect velocity/trend
**Pages affected:** Releases (cards + detail drill-down), Delivery Intelligence (KPI strip + trend panel)
**Approach excluded:** Escape rate analytics, component breakdown, re-open rate (future backlog)

---

## 1. Background & Goal

Defect data is fully ingested and aggregated in the pipeline but surfaces nowhere in the platform UI. The `cs_jira_release_pressure` table already computes `bugs_open`, `bugs_critical_open`, `bugs_total`, `bugs_done`, and `bugs_multi_release` per release — these fields arrive in the browser on the Releases page today via `GET /api/data/pressure` but are never rendered.

**Goal:** Surface defect health as a first-class delivery signal across two pages, covering both current-state readiness (how many open / critical bugs block this release?) and velocity trend (are we improving or worsening as we approach go-live?). Phase of origin (SIT / UAT / Prod) is a mandatory first-class dimension — a UAT defect is a fundamentally different signal than a SIT defect.

---

## 2. Data Model Reference

All defect data lives in the generic issue tables, distinguished by `route_bucket = 'defect'` and `issue_type LIKE '%Bug%'`.

| Table | Relevant columns |
| --- | --- |
| `issue_current` | `issue_key`, `issue_type`, `status`, `priority`, `summary`, `assignee`, `resolved_at`, `route_bucket`, `extras_json` |
| `issue_fix_version` | `issue_key`, `fix_version_name`, `route_bucket`, `status_class`, `is_multi_release` |
| `release_mapping` | `ipp_release`, `jira_fix_version` |
| `issue_history` | `issue_key`, `active_flag`, `valid_from_utc`, `valid_to_utc`, `payload_json` |
| `cs_jira_release_pressure` | `ipp_release`, `bugs_total`, `bugs_open`, `bugs_done`, `bugs_critical_open`, `bugs_multi_release` |

**Phase derivation:** `extras_json -> 'jira_field::Environments'` is the phase-of-origin field (where the defect was found: SIT, UAT, Production). `issue_current.status` is the current-fix-phase. Both are used together.

**Defect aging:** First appearance in `issue_history.valid_from_utc` (earliest batch where the issue_key appears).

**Late-breaking threshold:** Defects with `valid_from_utc >= (today - 7 days)` and `active_flag = 1`.

**Carryover:** `issue_fix_version.is_multi_release = 1`.

**Exit proximity:** `(criticals_total - bugs_critical_open) / criticals_total` — fraction of critical bugs resolved. `criticals_total` is computed by endpoint 3a (count of defects with priority in Critical/Blocker/Highest). Displayed as "N of M criticals resolved."

---

## 3. Data Layer Changes

### 3a. New endpoint: `GET /api/data/release-defects?release=<ipp_release>`

**Purpose:** Individual defect records for the release detail Defects tab.

**Query logic:**

```sql
SELECT
    ic.issue_key,
    ic.priority,
    ic.status,
    ifv.status_class,
    ic.summary,
    ic.assignee,
    ic.resolved_at,
    ifv.is_multi_release,
    json_extract(ic.extras_json, '$."jira_field::Environments"') AS environment,
    MIN(ih.valid_from_utc) AS first_seen_utc   -- defect age origin
FROM issue_current ic
JOIN issue_fix_version ifv
    ON ic.issue_key = ifv.issue_key
    AND ic.client = ifv.client
    AND ic.account = ifv.account
JOIN release_mapping rm
    ON rm.jira_fix_version = ifv.fix_version_name
LEFT JOIN issue_history ih
    ON ih.issue_key = ic.issue_key
    AND ih.client = ic.client
    AND ih.account = ic.account
WHERE rm.ipp_release = ?
  AND ifv.route_bucket = 'defect'
GROUP BY ic.issue_key
ORDER BY
    CASE COALESCE(json_extract(ic.extras_json, '$."jira_field::Environments"'), '')
        WHEN 'Production' THEN 1
        WHEN 'Prod'       THEN 1
        WHEN 'UAT'        THEN 2
        WHEN 'SIT'        THEN 3
        ELSE 4
    END,
    CASE ic.priority
        WHEN 'Critical' THEN 1 WHEN 'Blocker'  THEN 1 WHEN 'Highest' THEN 1
        WHEN 'High'     THEN 2
        WHEN 'Medium'   THEN 3
        ELSE 4
    END,
    ic.status
```

**Response shape:**

```json
{
  "defects": [
    {
      "issue_key": "BIOS-1234",
      "priority": "Critical",
      "status": "In UAT",
      "status_class": "active",
      "summary": "Login fails on mobile Safari",
      "assignee": "Jane Smith",
      "resolved_at": null,
      "is_multi_release": 0,
      "environment": "UAT",
      "phase_label": "UAT",
      "first_seen_utc": "2026-08-01T10:22:00",
      "age_days": 33
    }
  ],
  "summary": {
    "total": 18,
    "open": 14,
    "critical_open": 3,
    "by_phase": { "Prod": 0, "UAT": 5, "SIT": 9, "Unknown": 0 },
    "multi_release": 2,
    "late_breaking": 3,
    "oldest_critical_key": "BIOS-1098",
    "oldest_critical_age_days": 41,
    "criticals_resolved": 2,
    "criticals_total": 5
  }
}
```

`phase_label` is derived server-side: normalize `environment` field to one of `Prod / UAT / SIT / Unknown`. `age_days` is `(today - first_seen_utc)` in days. The `summary` block pre-computes everything the card chip and tab header need without the client iterating the list.

---

### 3b. New endpoint: `GET /api/data/release-defect-trend?release=<ipp_release>`

**Purpose:** Weekly open defect count series for the burn-down chart in the release detail Defects tab.

**Approach:** Point-in-time reconstruction from `issue_history`. For each of the last 8 ISO week-end timestamps (Sunday 23:59 UTC), count defects associated with the release where the history row was active and open at that moment:

```sql
-- Executed once per week-end timestamp W (parametrized in Python loop):
SELECT
    json_extract(ic.extras_json, '$."jira_field::Environments"') AS environment,
    COUNT(*) AS open_count
FROM issue_history ih
JOIN issue_current ic ON ic.issue_key = ih.issue_key
    AND ic.client = ih.client AND ic.account = ih.account
JOIN issue_fix_version ifv ON ifv.issue_key = ih.issue_key
    AND ifv.client = ih.client AND ifv.account = ih.account
JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
WHERE rm.ipp_release = ?
  AND ifv.route_bucket = 'defect'
  AND ih.valid_from_utc <= ?          -- week-end timestamp W
  AND (ih.valid_to_utc IS NULL OR ih.valid_to_utc > ?)   -- same W
  AND ih.active_flag = 1
GROUP BY environment
```

Run in a Python loop for 8 weeks. Aggregate phase labels server-side. Compute `trend_direction` from week[-1] vs week[-3] open count delta: `< -1` → "improving", `> 1` → "worsening", else "stable".

**Response shape:**

```json
{
  "weeks": [
    {
      "week_label": "Aug 3",
      "week_end_utc": "2026-08-03T23:59:59",
      "open_total": 22,
      "by_phase": { "Prod": 0, "UAT": 8, "SIT": 14, "Unknown": 0 }
    }
  ],
  "trend_direction": "improving",
  "trend_delta": -8
}
```

---

### 3c. New endpoint: `GET /api/data/defect-trend-summary?releases=<csv>`

**Purpose:** Aggregated weekly defect trend across multiple releases for the Delivery Intelligence trend panel.

Same query logic as 3b but the `WHERE rm.ipp_release IN (?, ?, ...)` clause spans all specified releases. Returns one combined weekly series (sum across releases) plus per-release summary rows. `trend_direction` uses the same threshold as 3b (`< -1` / `> 1`).

**Response shape:**

```json
{
  "aggregate_weeks": [
    { "week_label": "Aug 3", "open_total": 61, "by_phase": { "Prod": 2, "UAT": 19, "SIT": 40, "Unknown": 0 } }
  ],
  "trend_direction": "improving",
  "per_release": [
    {
      "release": "August 2026",
      "bugs_open": 14,
      "bugs_critical_open": 3,
      "trend_direction": "improving",
      "multi_release": 2,
      "late_breaking": 1,
      "oldest_critical_age_days": 41,
      "criticals_resolved": 2,
      "criticals_total": 5
    }
  ]
}
```

---

### 3d. `exec_report.py` prompt enrichment

**Purpose:** AI-generated narratives in `intelligence_latest.json` should naturally mention defect health when material.

**Change:** In the existing context-building block (before the Claude API call), pull a defect summary dict from `cs_jira_release_pressure` plus a 2-snapshot delta (current vs. 2 weeks ago from `issue_history`) for each near-term release. Inject into the existing per-release context dict under key `defect_context`:

```python
defect_context = {
    "bugs_open": 14,
    "bugs_critical_open": 3,
    "bugs_multi_release": 2,
    "late_breaking_count": 1,
    "trend_direction": "improving",   # improving / stable / worsening
    "oldest_critical_age_days": 41
}
```

No new AI calls. No new prompt structure. Just richer context so the model mentions defect risk when `bugs_critical_open > 0` or `trend_direction == "worsening"` or `late_breaking_count` spikes.

---

## 4. Releases Page Changes

### 4a. Release card — defect chip

Added to the existing risk chip row (alongside RAID/CR chip). Data source: `state.pressureData[releaseName]` — already present, **no new fetch**. Phase breakdown is intentionally not shown on the card to avoid N+1 API calls at grid load time; phase context is reserved for the detail tab.

**Display logic (pressure data only):**

| Condition | Chip appearance |
| --- | --- |
| `bugs_open === 0` | Chip hidden |
| `bugs_open > 0`, `bugs_critical_open === 0` | Neutral — `🐛 N open` |
| `bugs_critical_open > 0` | Amber — `🐛 N open · C critical` |

Color tier is sufficient for the card-level scan; clicking through to the Defects tab reveals phase breakdown.

### 4b. Release detail — Defects tab

New 4th tab in the release detail drawer. Tab label: `Defects (N)` where N = `summary.open` from endpoint 3a. Both endpoints (3a and 3b) called in parallel when the tab is first opened.

**Layout:**

```text
┌─────────────────────────────────────────────────────┐
│ DEFECT BURN-DOWN                    ↓ improving     │
│ [Phase-stratified area chart — 8 weeks]             │
│  ■ SIT  ■ UAT  ■ Prod                               │
└─────────────────────────────────────────────────────┘
┌─────────────────────────────────────────────────────┐
│ 14 open  ·  3 critical  ·  2 carryover  ·  1 late  │
│ Exit: 2 of 5 criticals resolved                     │
│                                                      │
│ Key  │ Phase │ Priority │ Status    │ Summary   │ … │
│──────┼───────┼──────────┼───────────┼───────────┼───│
│ B-12 │ UAT   │ Critical │ In UAT    │ Login f…  │ … │
│ B-98 │ SIT   │ High     │ In SIT    │ Timeout…  │ … │
│ ──── Resolved ──────────────────────────────────── │
│ B-55 │ SIT   │ Medium   │ Done      │ CSS over… │ … │
└─────────────────────────────────────────────────────┘
```

**Defect list details:**

- **Phase Found** badge: `Prod` (red), `UAT` (purple), `SIT` (blue), `Unknown` (grey)
- **Priority dot**: red = Critical/Blocker/Highest, orange = High, grey = Medium/Low
- **Carryover badge**: small "↩ carryover" tag if `is_multi_release = 1`
- **Late-breaking badge**: "🔴 new" tag if `age_days <= 7` and open
- **Issue key**: links to Jira (`target="_blank"`) — same pattern as RAID item links
- **Default sort:** Phase (Prod→UAT→SIT→Unknown), then Priority severity — open defects above the divider, resolved below
- **Column sort:** clicking column headers re-sorts client-side

---

## 5. Delivery Intelligence Page Changes

### 5a. Defect KPI tile — KPI Signals strip

New tile added to `_renderKPISignals()`. Data sourced from `state.pressureData` (already loaded) filtered to `NEAR_TERM_RELEASES`. Trend direction sourced from `intel.kpi_context.defect_trend_direction` (injected by exec_report 3d enrichment).

**Tile content:**

- Label: "Open Defects"
- Primary value: sum of `bugs_open` across near-term releases
- Secondary: `N critical` in red if total `bugs_critical_open > 0`
- Trend arrow: ↓ / → / ↑ from `kpi_context.defect_trend_direction`

### 5b. Defect trend panel — companion to pipeline funnel

The pipeline funnel section becomes a two-column row: funnel (left, existing), defect trend panel (right, new). Matches the existing "Feature Highlights / Critical Items" side-by-side pattern.

Data: fetched from endpoint 3c on `loadIntelligence()`, called in parallel with the existing funnel fetch. `releases` param = `NEAR_TERM_RELEASES` (same four releases the funnel uses).

**Panel layout:**

```text
┌────────────────────────────────────┐
│ DEFECT TREND — Near-Term           │
│ [Phase-stratified area chart]      │
│  ■ SIT  ■ UAT  ■ Prod   ↓ improving│
├────────────────────────────────────┤
│ August 2026                        │
│ 14 open · 3 critical · ↓ improving │
│ 2 of 5 criticals resolved          │
│ 2 carryover · 1 late-breaking      │
│ Oldest critical: 41 days (BIOS-1098)│
├────────────────────────────────────┤
│ November 2026                      │
│ 7 open · 0 critical · → stable     │
│ …                                  │
└────────────────────────────────────┘
```

Per-release rows are collapsed by default; clicking expands to show aging/carryover/late-breaking detail. If zero open defects for a release, the row shows "✓ No open defects" in muted style.

---

## 6. Files Touched

| File | Change |
| --- | --- |
| `Reporting/platform_server.py` | Add 3 new API endpoints (3a, 3b, 3c) |
| `Reporting/exec_report.py` | Defect context enrichment in prompt builder (3d) |
| `Reporting/platform_server/app.html` | Card chip (4a), Defects tab (4b), KPI tile (5a), trend panel (5b) |

No schema migrations required. No new tables. No changes to the ingestion pipeline.

---

## 7. Open Questions / Decisions Made

| Question | Decision |
| --- | --- |
| Rely on `Environments` field or status for phase? | Both: `Environments` = phase-of-origin (where found), `status` = current fix phase. If `Environments` is null/empty, label as "Unknown" rather than inferring from status. |
| Escape rate, component breakdown, re-open rate? | Future backlog. Not in this scope. |
| Defect trend: event-based (status_transition) or snapshot (issue_history)? | Snapshot via `issue_history` point-in-time — avoids re-open event ambiguity. |
| Late-breaking threshold? | 7 days. Adjustable via constant in platform_server.py. |
| Near-term releases set for DI page? | Same four as existing funnel: `['November 2026', 'Q4 Nov 2026', 'Q3 Aug 2026', 'August 2026']` — no config change needed. |

---

## 8. Out of Scope

- Escape rate (defects found post-SIT that should have been caught earlier) — needs phase data validation first
- Defect breakdown by Product Application / Component — needs `extras_json` extraction pattern established
- Re-open rate — needs status transition event analysis
- A dedicated Defect Health page or sub-route
- Any changes to the Jira ingest pipeline or `cs_jira_release_pressure` schema
