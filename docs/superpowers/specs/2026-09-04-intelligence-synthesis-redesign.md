# Intelligence Synthesis Redesign
**Date:** 2026-09-04  
**Scope:** Intelligence page Executive Brief + Key Things to Know + Release status card "why" explanation  
**Status:** Awaiting implementation plan

---

## Problem

The current synthesis produces narrated metrics, not intelligence. The AI receives aggregated signals and is asked to "write a brief" — the result is description dressed as insight. Three compounding failures:

1. **No causal depth.** The synthesis prompt receives counts and severity labels (`"11 stale decisions"`, `"6 escalated RAID items"`). It cannot explain *why* a release is in its state because it never sees the actual content of those items.

2. **Wrong task framing.** "Write a brief about these signals" is a summarization task. What's needed is a reasoning task: *make a call about what matters and why, then state it.*

3. **No mission-critical filter.** Items surface because they pattern-match severity thresholds, not because they change executive decision-making. Governance hygiene, x-of-y counts, and delivery mechanics all pass the current filter.

The result on the intelligence page is KTK items that read as better-formatted metrics. The result on release cards is a health verdict with no explanation of its root cause.

---

## Design Goals

**Intelligence page KTK:** Each item must pass one test before inclusion — *if the program executive did not know this today, would it meaningfully change their decision-making or risk exposure?* If no, it is hygiene and does not belong.

**Release status card:** Answers one question — *why is this release in the state it is?* Root cause first. Business stakes named. One coherent paragraph, not a list of contributing metrics.

**Both surfaces:** Conclusion-first structure. The insight leads. Evidence supports it. Stakes are named. What resolves it is stated.

---

## Architecture

### What changes

**Single synthesis call with extended thinking** replaces the current `generate_intelligence_synthesis()` call.

- Extended thinking is enabled so the model reasons analytically before writing. Thinking budget: 8,000 tokens.
- Full item content for top RAID/CR/decisions flows in — not counts, not finding summaries.
- Program mission context lives in the system prompt (prompt-cached via existing `cache_control: ephemeral`).
- The task framing changes from "write a brief" to "reason causally, apply the mission-critical filter, write conclusions."
- The model produces KTK items and a per-release `why_status` explanation in one pass.

**Per-release hub calls are unchanged.** They serve the release pages (accomplished/coming_soon/at_risk/actions/wtm) and already have full item content. This redesign does not touch them.

### What stays the same

- SHA256-based output caching on synthesis results
- Deterministic fallback (`_ktk_fallback`) when AI is unavailable
- Validation layer (`_validate_synthesis`)
- Cost telemetry via `ai_client`
- Manual overrides mechanism (`intelligence_manual_overrides.json`)

---

## Data Changes

### New: full item content for top blockers

Current synthesis receives structured finding objects (title, metric, severity). New synthesis receives the actual substance of the items that drove those findings.

Specifically, add a new data prep function `_synthesis_item_content()` that pulls for each near-term release:

- **Escalated RAID items** (up to 5 per release): `issue_key`, `summary`, `status`, `age_days`, `owner`, `workstream`. Priority order: escalated first, then by age descending.
- **Open CRs with scope impact** (up to 3 per release): `issue_key`, `summary`, `scope_impact`, `status`. Priority order: scope impact size descending, then age.
- **Critical/P1 open defects** (up to 5 per release): `issue_key`, `summary`, `component`, `age_days`. Priority order: P1 first, then P2 by age descending.

Stale decisions are explicitly excluded. Decision hygiene is managed through recurring program governance, not surfaced as intelligence.

This replaces the current `critical_open_items` list (which contains only keys and labels) in the synthesis context.

### Existing inputs retained

- `release_picture` — per-release IPP/JIRA/velocity/signal snapshot
- `owner_concentration` — workload concentration data
- `near_done_features` — features near completion (for business value context)
- `milestone_gates` — next 3 upcoming milestone dates
- `prev_kpi_by_label` — delta context from prior run

---

## Prompt Redesign

### System prompt (prompt-cached)

Replaces `_SYNTHESIS_SYSTEM`. Three sections:

**Program context** — what this program exists to deliver, who is affected, what success means. Not generic "ERP implementation" framing — specific business capabilities, user populations, geographic scope. This is the anchor for "mission critical."

**Mission-critical filter** — explicit definition, not a tone instruction:
> An item is mission critical if a program executive who reads only this item would have information that changes their decision-making or risk exposure today. Governance hygiene, x-of-y counts, and status descriptions that do not name a business consequence do not pass this filter.

**Writing rules** — conclusion-first structure, required fields per item, prohibited patterns.

### Task framing (user message)

Current: `json.dumps(context)` — a data dump with an implicit "figure out what matters" task.

New: structured user message with two parts:

1. **The analytical task** (stated explicitly):
   > For each near-term release: identify the root cause of its current status — not the symptom, but the program-level decision or condition that produced it. Then identify what cross-release patterns emerge from those root causes. Apply the mission-critical filter. Write conclusions.

2. **The data** — structured JSON with full item content as defined above.

The explicit task framing is necessary because without it the model defaults to summarization.

---

## Schema Redesign

### `executive_brief`

Current: two paragraphs assembled from narrated signals — "business capabilities at stake" + "consequence if risk materialises." Same summarization failure as KTK items; no causal reasoning, no mission-critical filter applied.

New behavior: the executive brief is the conclusion of the synthesis, not its starting point. The model reasons through the causal drivers and KTK items first (via extended thinking), then writes the brief from those conclusions. This means the brief reflects the actual analytical output rather than re-narrating the input data.

New schema (same two-paragraph structure, different task):
```json
"executive_brief": "<Paragraph 1 (2-3 sentences): the single most important thing about program delivery today — stated as a conclusion, not a description. Names the root condition driving program risk, the specific business capabilities affected, and why this matters now rather than next week. Paragraph 2 (1-2 sentences): what resolves it — framed as the program-level decision or action, not as an instruction to the reader.>"
```

Prohibited in the new brief (same as current, plus additions):

- Opening with a capability inventory ("November 2026 carries X, Y, Z...") — this is table-setting, not insight
- Restating what the data shows rather than what it means
- Conclusions that would be equally true for any large ERP program

### `key_things_to_know` items

Current schema:
```json
{
  "severity": "critical|warning|info",
  "text": "40-50 words...",
  "related_finding": "finding id"
}
```

New schema:
```json
{
  "severity": "critical|warning|info",
  "conclusion": "One sentence. The call. What is true and why it matters — not what the data shows.",
  "causal_explanation": "1-2 sentences. What produced this situation — the decision, condition, or pattern at the root. Not the symptom.",
  "business_stakes": "1 sentence. What specific business capability or program outcome is affected, and what happens to it if this is not addressed.",
  "resolution": "1 sentence. What specifically resolves this and by when the decision window closes.",
  "related_finding": "finding id or null"
}
```

Rendering: `conclusion` displays as the lead. `causal_explanation` and `business_stakes` follow. `resolution` is the closing line. Total word count target: 60-80 words across all four fields combined. No field should be skippable in display.

Count: 3-5 items, same as current. Each item must surface a different root cause or pattern — no two items from the same causal driver.

### `why_status` per release (new field)

New field added to the synthesis output, one entry per near-term release:

```json
"why_status": {
  "<release name>": {
    "verdict": "AT RISK|WATCH|ON TRACK",
    "explanation": "2-3 sentences. Start with root cause — the program-level condition driving this status. Name the specific business capabilities affected. Close with what resolves it or what changes the verdict."
  }
}
```

`explanation` must start from root cause, not symptom. "November is At Risk because IPP is 67%" is a symptom statement. The explanation names what produced that state — the decision, constraint, or structural condition — and what it means for the specific capabilities this release carries.

This field is consumed by the release hub cards to replace the current deterministic health driver strings.

### `kpi_signals`, `feature_highlights`, `critical_item_context`

These three sections are retained with minor changes:
- `kpi_signals`: no change to schema; context field now required to state consequence, not attribution
- `feature_highlights`: no change; `business_outcome` field remains required
- `critical_item_context`: add `root_cause` field — one sentence on what is driving the item, distinct from the consequence

---

## Caching Strategy

**Synthesis output cache:** Same SHA256 hash mechanism. Cache key includes a hash of the full item content (RAID summaries, decision summaries) so content changes trigger a fresh call.

**Prompt caching:** System prompt is already wrapped with `cache_control: ephemeral`. Program context section should be the first block in the system prompt to maximize cache hit rate across runs. Variable data (new items, metrics) belongs in the user message only.

**Extended thinking and caching:** Extended thinking tokens are not cached. Only the system prompt tokens benefit from prompt caching. Budget thinking at 8,000 tokens — sufficient for 4-release causal reasoning without excessive cost.

---

## Extended Thinking Integration

Extended thinking is passed via `**overrides` to `ai_client.call()`:

```python
ai_call(
    "intelligence_synthesis",
    messages=[{"role": "user", "content": user_content}],
    system=_SYNTHESIS_SYSTEM,
    thinking={"type": "enabled", "budget_tokens": 8000},
    max_tokens=16000,  # must exceed thinking budget
)
```

The existing content extraction in `ai_client._call_sdk` already handles thinking blocks — it finds the first `type == "text"` block, which is the final output after thinking. No changes needed to `ai_client.py`.

Model: `claude-sonnet-4-6` (current synthesis model). Extended thinking is supported on this model.

---

## Validation Changes

`_validate_synthesis` updates:

- Add validation for `why_status` — required, one entry per release in `NEAR_TERM_RELEASES`
- Update KTK item validation — require `conclusion`, `causal_explanation`, `business_stakes`, `resolution` fields
- Add word count check on `conclusion` (≤ 20 words) and `explanation` in `why_status` (≥ 30 words)
- Retain existing count checks (4 KPI signals, 3-5 KTK items)

---

## Deterministic Fallback

`_ktk_fallback` is retained but updated to produce the new schema shape — populate `conclusion` from `finding.title`, `causal_explanation` from `finding.body`, leave `business_stakes` and `resolution` from `finding.action`. This ensures the page renders correctly even without AI.

`why_status` fallback: derive from existing `_health_verdict()` logic — `verdict` from the verdict function, `explanation` assembled from `health_drivers` strings. Not as good as AI-generated, but functional.

---

## What This Does Not Change

- Release pages (release_report.py, release_hub.py per-release narratives)
- Structural findings generation logic
- Manual overrides mechanism
- Pipeline orchestration
- HTML rendering templates (except adding `why_status` rendering to release hub cards)

---

## Out of Scope (follow-on)

**`executive_brief` field** — the two-paragraph summary at the top of the intelligence page has the same word-soup problem as KTK items (same root cause: summarization task, no mission-critical filter). It is excluded from this iteration to keep scope bounded. The same conclusion-first, causal-reasoning principles apply and should be addressed in a follow-on spec once KTK and `why_status` are validated in production.
