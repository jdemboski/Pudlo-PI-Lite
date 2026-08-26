# Cross-Source Layer

Qualification and comparison reports that join data from multiple source modules.

## Structure

```
cross_source/
  config/
    qualification_config.json   ← thresholds, IPP/JIRA status categories
  scripts/
    qualify_progress.py         ← cross-source qualification engine
    gap_review.py               ← gap confirmation packet generator
  outputs/
    consumer/                   ← generated CSVs (written on each run)
  README.md                     ← this file
```

## Scripts

### `qualify_progress.py`

Compares IPP milestone completion (Smartsheet) against JIRA fix-version done % for every
mapped release, and assigns a qualification signal.

**Usage:**
```
python qualify_progress.py --root <path-to-Reporting/>
    [--ss-client <client>] [--ss-account <account>]
    [--output-dir <path>]
```

**Qualification signals (priority order):**

| Signal | Meaning |
|--------|---------|
| `no_match` | Release has no JIRA fix-version mapping (no_match / label_only / unrecognized) |
| `no_ipp_data` | No IPP milestone rows found for this release |
| `no_jira_data` | IPP data present, but fewer than `min_jira_issues` JIRA issues for the fix version |
| `significant_gap` | `\|delta\|` > `significant_gap_delta_pct` (default 30%) |
| `ipp_ahead` | `15% < delta ≤ 30%` — IPP reports more progress than JIRA |
| `jira_ahead` | `−30% ≤ delta < −15%` — JIRA reports more progress than IPP |
| `aligned` | `\|delta\| ≤ 15%` — sources broadly agree |

Delta = (IPP milestone completion %) − (JIRA fix-version done %).

**DB table:** `cross_source_qualification` (append-on-run; `cross_source_qualification_latest` view shows most-recent per release).

**Consumer CSVs:**
- `cross_source_qualification_{client}_{account}.csv` — one row per release, all metrics + signal
- `release_mapping_report_{client}_{account}.csv` — full release mapping table dump

### `gap_review.py`

Generates a team-facing confirmation packet for releases with significant data quality gaps.
Designed to be shared with release leads for annotation and returned as the "source of truth" resolution.

**Usage:**
```
python gap_review.py --root <path-to-Reporting/>
    [--signals significant_gap,ipp_ahead,jira_ahead]   # default: significant_gap
    [--output-dir <path>]
```

**Or via orchestrator (on-demand, disabled by default):**
```powershell
.\run_pipeline.ps1 -Run gap_review
```

**Output files:**
- `gap_review_summary_{client}_{account}.csv` — one row per flagged release with blank
  `gap_explanation` and `action_items` columns for team annotation
- `gap_review_milestones_{client}_{account}.csv` — one row per milestone in each flagged release,
  showing activity / team / workstream / IPP status / is_terminal / overdue flag / JIRA keys,
  with a blank `team_comment` column for team annotation

**Workflow:**
1. Run `gap_review.py` → share both CSVs with release leads
2. Release leads fill in `gap_explanation` / `team_comment` columns and return
3. Common explanations: "JIRA fix version not tagged consistently", "milestones completed out-of-band",
   "this release's JIRA work is tracked under a label not a fix version"
4. Findings feed into the data hygiene backlog and release mapping improvements

## Live Findings (August 2026 data)

| IPP Release | JIRA Fix Version | Signal | IPP Done | JIRA Done | Delta |
|-------------|-----------------|--------|----------|-----------|-------|
| August 2026 | 2026.Aug | **significant_gap** | 100% | 0.6% | +99.4% |
| November 2025 | 2025.Nov | **significant_gap** | 98.7% | 0.0% | +98.7% |
| October 2026 | 2026.Oct | **significant_gap** | 72.7% | 0.0% | +72.7% |
| Q3 Aug 2026 | 2026.Q3.Aug | **significant_gap** | 68.2% | 0.0% | +68.2% |
| Q4 Nov 2026 | 2026.Q4.Nov | aligned (ipp_ahead) | 10.8% | 0.0% | +10.8% |
| Q1 Feb 2027 | 2027.Q1.Feb | aligned | 0.0% | 0.0% | 0.0% |

**Key observation:** IPP milestones are showing high completion rates for past releases, but
corresponding JIRA fix-version issues show near-zero done %. This pattern indicates either:
- Teams marking IPP milestones Complete without closing JIRA tickets
- JIRA fix-version tagging is inconsistently applied (many issues may lack fix versions)
- The quarterly JIRA fix versions capture more work than the monthly IPP release labels

This discrepancy report is the primary output of the qualify-progress engine.

## Configuration

See `config/qualification_config.json` to adjust:
- `thresholds.aligned_delta_pct` (default 15.0)
- `thresholds.significant_gap_delta_pct` (default 30.0)
- `ipp_terminal_statuses` — IPP statuses counted as "done"
- `jira_status_categories.terminal` — JIRA statuses counted as "done"
- `min_ipp_rows` / `min_jira_issues` — data quality gates before qualifying

## Bookmarks

- **Row-level JIRA link join**: The IPP `Links` column has very low population — 0.7% of rows in sample
  data (25/3,424), only 6 rows with actual JIRA keys. Not actionable at scale with current data.
  Revisit after a full live Smartsheet pull to re-assess population rate.
- **Claude integration**: The qualification signals + IPP/JIRA metrics table is a natural input for
  Claude-generated narrative insights. Each `significant_gap` release is a conversation starter.
  Design principle: one specific question, minimum data sent, constrained output format (bullet list,
  not prose) to contain token cost.
- **Retro releases**: `Aug 2026 Retro` is C&T change management only (no JIRA). `August Retro 2026`
  includes Go-Live/Hypercare/UAT milestones (Deployment Hub) — clarify with team whether these have
  JIRA tracking and under what label/project before including them in qualification.
