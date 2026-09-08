# Intelligence Synthesis Redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the current AI summarization pipeline with a causal-reasoning synthesis that surfaces mission-critical program intelligence — conclusion-first, root-cause-grounded — across the intelligence page (executive brief, KTK items) and release hub status cards (`why_status`).

**Architecture:** Single synthesis call with extended thinking (8,000 token budget) replaces the current data-dump-to-brief pattern. Full RAID/CR/defect item content flows in, replacing count-only aggregates. New KTK schema enforces conclusion → causal explanation → business stakes → resolution structure. New `why_status` field per release answers "why is this release in this state" for hub card rendering.

**Tech Stack:** Python 3.11, SQLite, Anthropic SDK (`claude-sonnet-4-6`), `ai_client.call()` with `thinking` override, pytest

**Spec:** `docs/superpowers/specs/2026-09-04-intelligence-synthesis-redesign.md`

## Global Constraints

- All DB queries: `client = 'SW' AND account = 'BIOS'`
- All DB queries: `COALESCE(ifv.canonical_release_flag, 1) = 1` on `issue_fix_version` joins
- NEAR_TERM_RELEASES constant in `generate_structural_findings.py` governs all release scoping — never hardcode release names
- No changes to `ai_client.py` — extended thinking passes through existing `**overrides` mechanism
- No changes to `release_hub.py` per-release AI narrative (`_ai_update`) — only add `why_status` reading and rendering
- `intelligence_synthesis` task in `ai_models.json` max_tokens must be ≥ 16000 (exceeds thinking budget)
- Stale decisions are explicitly excluded from synthesis inputs — do not add them back
- Tests use in-memory SQLite — never touch `reporting.db`

---

### Task 1: `_synthesis_item_content()` data prep + tests

**Files:**
- Modify: `Reporting/exec_report/scripts/generate_structural_findings.py`
- Test: `Reporting/tests/exec_report/test_generate_structural_findings.py`

**Interfaces:**
- Produces: `_synthesis_item_content(payload: dict, conn: sqlite3.Connection, releases: list[str]) -> dict` returning `{"escalated_raids": list, "open_crs": dict, "critical_defects": dict}`

---

- [ ] **Step 1: Write failing tests for `_synthesis_item_content()`**

Add to `Reporting/tests/exec_report/test_generate_structural_findings.py`:

```python
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "exec_report/scripts"))

import sqlite3
from generate_structural_findings import _synthesis_item_content


def _make_item_content_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE issue_fix_version (
            issue_key TEXT, client TEXT, account TEXT,
            fix_version_name TEXT, issue_type TEXT,
            status TEXT, status_class TEXT, route_bucket TEXT,
            canonical_release_flag INTEGER, priority TEXT
        );
        CREATE TABLE issue_current (
            issue_key TEXT, client TEXT, account TEXT,
            summary TEXT, status TEXT, assignee TEXT,
            priority TEXT, extras_json TEXT
        );
        CREATE TABLE issue_history (
            issue_key TEXT, client TEXT, account TEXT,
            valid_from_utc TEXT, valid_to_utc TEXT, active_flag INTEGER
        );
        CREATE TABLE release_mapping (
            ipp_release TEXT, jira_fix_version TEXT
        );
    """)
    conn.execute("INSERT INTO release_mapping VALUES ('November 2026','FV-NOV')")
    # CR item
    conn.execute("INSERT INTO issue_fix_version VALUES ('CR-1','SW','BIOS','FV-NOV','Change Request','In Progress','active','cr',1,'High')")
    conn.execute("INSERT INTO issue_current VALUES ('CR-1','SW','BIOS','EMEA UOM scope change','In Progress','Alice',NULL,NULL)")
    conn.execute("INSERT INTO issue_history VALUES ('CR-1','SW','BIOS','2026-01-01T00:00:00',NULL,1)")
    # Defect P1
    conn.execute("INSERT INTO issue_fix_version VALUES ('DEF-1','SW','BIOS','FV-NOV','Bug','In Progress','active','defect',1,'Critical')")
    conn.execute("INSERT INTO issue_current VALUES ('DEF-1','SW','BIOS','Bank integration failure','In Progress','Bob','Critical',NULL)")
    conn.execute("INSERT INTO issue_history VALUES ('DEF-1','SW','BIOS','2026-06-01T00:00:00',NULL,1)")
    conn.commit()
    return conn


def test_synthesis_item_content_returns_expected_structure():
    conn = _make_item_content_conn()
    payload = {"escalation_radar": {"escalate_to_ccb": [
        {"issue_key": "BDEV-100", "summary": "EMEA resourcing gap", "owner": "Carol",
         "status": "Open", "situation": "Resource not allocated", "brief_situation": ""}
    ]}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    assert "escalated_raids" in result
    assert "open_crs" in result
    assert "critical_defects" in result
    conn.close()


def test_synthesis_item_content_escalated_raids_from_payload():
    conn = _make_item_content_conn()
    payload = {"escalation_radar": {"escalate_to_ccb": [
        {"issue_key": "BDEV-100", "summary": "EMEA resourcing gap", "owner": "Carol",
         "status": "Open", "situation": "Resource not allocated", "brief_situation": "Brief A"},
        {"issue_key": "BDEV-101", "summary": "OSD cloud migration", "owner": "",
         "status": "Open", "situation": "No plan exists", "brief_situation": ""},
    ]}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    raids = result["escalated_raids"]
    assert len(raids) == 2
    assert raids[0]["issue_key"] == "BDEV-100"
    assert "summary" in raids[0]
    assert "situation" in raids[0]
    conn.close()


def test_synthesis_item_content_crs_per_release():
    conn = _make_item_content_conn()
    payload = {"escalation_radar": {"escalate_to_ccb": []}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    crs = result["open_crs"].get("November 2026", [])
    assert len(crs) == 1
    assert crs[0]["issue_key"] == "CR-1"
    assert "summary" in crs[0]
    assert "age_days" in crs[0]
    conn.close()


def test_synthesis_item_content_defects_per_release():
    conn = _make_item_content_conn()
    payload = {"escalation_radar": {"escalate_to_ccb": []}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    defects = result["critical_defects"].get("November 2026", [])
    assert len(defects) == 1
    assert defects[0]["issue_key"] == "DEF-1"
    assert "summary" in defects[0]
    assert "age_days" in defects[0]
    conn.close()


def test_synthesis_item_content_caps_at_limits():
    conn = _make_item_content_conn()
    # Add 6 more CRs to exceed the 3-per-release cap
    for i in range(2, 8):
        conn.execute(f"INSERT INTO issue_fix_version VALUES ('CR-{i}','SW','BIOS','FV-NOV','Change Request','In Progress','active','cr',1,'High')")
        conn.execute(f"INSERT INTO issue_current VALUES ('CR-{i}','SW','BIOS','CR summary {i}','In Progress','Owner',NULL,NULL)")
        conn.execute(f"INSERT INTO issue_history VALUES ('CR-{i}','SW','BIOS','2026-01-01T00:00:00',NULL,1)")
    conn.commit()
    payload = {"escalation_radar": {"escalate_to_ccb": []}}
    result = _synthesis_item_content(payload, conn, ["November 2026"])
    assert len(result["open_crs"].get("November 2026", [])) <= 3
    conn.close()
```

- [ ] **Step 2: Run tests to confirm they fail**

```powershell
cd Reporting; python -m pytest tests/exec_report/test_generate_structural_findings.py -k "synthesis_item_content" -v
```

Expected: ImportError or AttributeError — `_synthesis_item_content` does not exist yet.

- [ ] **Step 3: Implement `_synthesis_item_content()` in `generate_structural_findings.py`**

Add this function after `_critical_open_issues()` (after line ~1038):

```python
def _synthesis_item_content(
    payload: dict, conn: sqlite3.Connection, releases: list[str]
) -> dict:
    """Full item content for synthesis: escalated RAIDs (from payload),
    open CRs, and critical/P1 defects (both from DB) per release."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    # ── Escalated RAIDs from payload (already rich: summary, owner, situation) ──
    raw_raids = (payload.get("escalation_radar") or {}).get("escalate_to_ccb") or []
    escalated_raids = [
        {
            "issue_key": r.get("issue_key", ""),
            "summary": r.get("summary", ""),
            "owner": r.get("owner", ""),
            "status": r.get("status", ""),
            "situation": r.get("brief_situation") or r.get("situation") or "",
        }
        for r in raw_raids[:5]
    ]

    open_crs: dict = {}
    critical_defects: dict = {}

    if not releases:
        return {"escalated_raids": escalated_raids, "open_crs": open_crs, "critical_defects": critical_defects}

    kp = ",".join("?" * len(releases))

    # ── Open CRs: up to 3 per release, age from first issue_history record ───
    try:
        cr_rows = conn.execute(f"""
            SELECT ifv.issue_key, ic.summary, ic.assignee AS owner,
                   ifv.status, rm.ipp_release,
                   CAST(
                       (julianday('{today_str}') - julianday(MIN(ih.valid_from_utc)))
                   AS INTEGER) AS age_days
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic
                ON ic.issue_key = ifv.issue_key
               AND ic.client = ifv.client AND ic.account = ifv.account
            LEFT JOIN issue_history ih
                ON ih.issue_key = ifv.issue_key
               AND ih.client = ifv.client AND ih.account = ifv.account
               AND ih.active_flag = 1
            WHERE ifv.issue_type = 'Change Request'
              AND ifv.status_class IN ('active', 'backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND rm.ipp_release IN ({kp})
            GROUP BY ifv.issue_key, ic.summary, ic.assignee, ifv.status, rm.ipp_release
            ORDER BY rm.ipp_release, age_days DESC
        """, releases).fetchall()
        seen: dict[str, int] = {}
        for r in cr_rows:
            rel = r["ipp_release"]
            if seen.get(rel, 0) >= 3:
                continue
            open_crs.setdefault(rel, []).append({
                "issue_key": r["issue_key"],
                "summary": r["summary"] or "",
                "owner": r["owner"] or "",
                "status": r["status"] or "",
                "age_days": r["age_days"] or 0,
            })
            seen[rel] = seen.get(rel, 0) + 1
    except Exception:
        pass

    # ── Critical/P1 defects: up to 5 per release, P1 first then P2 by age ──
    _CRIT_PRIORITIES = ("Critical", "Highest", "1 - Critical", "Blocker")
    _HIGH_PRIORITIES = ("High", "2 - High")
    try:
        def_rows = conn.execute(f"""
            SELECT ifv.issue_key, ic.summary, ic.priority,
                   ic.assignee AS owner, rm.ipp_release,
                   CAST(
                       (julianday('{today_str}') - julianday(MIN(ih.valid_from_utc)))
                   AS INTEGER) AS age_days
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            JOIN issue_current ic
                ON ic.issue_key = ifv.issue_key
               AND ic.client = ifv.client AND ic.account = ifv.account
            LEFT JOIN issue_history ih
                ON ih.issue_key = ifv.issue_key
               AND ih.client = ifv.client AND ih.account = ifv.account
               AND ih.active_flag = 1
            WHERE ifv.route_bucket = 'defect'
              AND ic.priority IN (
                  'Critical','Highest','1 - Critical','Blocker','High','2 - High'
              )
              AND ifv.status_class IN ('active', 'backlog')
              AND COALESCE(ifv.canonical_release_flag, 1) = 1
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
              AND rm.ipp_release IN ({kp})
            GROUP BY ifv.issue_key, ic.summary, ic.priority, ic.assignee, rm.ipp_release
            ORDER BY rm.ipp_release,
                     CASE ic.priority
                       WHEN 'Critical' THEN 1 WHEN 'Highest' THEN 1
                       WHEN '1 - Critical' THEN 1 WHEN 'Blocker' THEN 1
                       WHEN 'High' THEN 2 WHEN '2 - High' THEN 2
                       ELSE 3 END,
                     age_days DESC
        """, releases).fetchall()
        seen2: dict[str, int] = {}
        for r in def_rows:
            rel = r["ipp_release"]
            if seen2.get(rel, 0) >= 5:
                continue
            critical_defects.setdefault(rel, []).append({
                "issue_key": r["issue_key"],
                "summary": r["summary"] or "",
                "priority": r["priority"] or "",
                "owner": r["owner"] or "",
                "age_days": r["age_days"] or 0,
            })
            seen2[rel] = seen2.get(rel, 0) + 1
    except Exception:
        pass

    return {
        "escalated_raids": escalated_raids,
        "open_crs": open_crs,
        "critical_defects": critical_defects,
    }
```

- [ ] **Step 4: Run tests to confirm they pass**

```powershell
cd Reporting; python -m pytest tests/exec_report/test_generate_structural_findings.py -k "synthesis_item_content" -v
```

Expected: all 5 tests PASS.

- [ ] **Step 5: Commit**

```powershell
git add Reporting/exec_report/scripts/generate_structural_findings.py Reporting/tests/exec_report/test_generate_structural_findings.py
git commit -m "feat: add _synthesis_item_content() for full RAID/CR/defect content in synthesis"
```

---

### Task 2: New synthesis system prompt + extended thinking + `ai_models.json`

**Files:**
- Modify: `Reporting/exec_report/scripts/generate_structural_findings.py` (lines 408–530, `_SYNTHESIS_SYSTEM` and `generate_intelligence_synthesis`)
- Modify: `Reporting/shared/config/ai_models.json` (line 67, `max_tokens`)

**Interfaces:**
- Consumes: `_synthesis_item_content()` result from Task 1
- Modifies: `generate_intelligence_synthesis(findings, release_picture, owner_concentration, near_done_features, item_content, milestone_gates, prev_kpi_by_label, previous_verdict)` — `critical_open_items` param renamed to `item_content`, type changes from `list` to `dict`

---

- [ ] **Step 1: Update `ai_models.json` — raise `intelligence_synthesis` max_tokens to 16000**

In `Reporting/shared/config/ai_models.json`, change:
```json
"intelligence_synthesis": {
  "model": "claude-sonnet-4-6",
  "max_tokens": 4000,
```
To:
```json
"intelligence_synthesis": {
  "model": "claude-sonnet-4-6",
  "max_tokens": 16000,
```

- [ ] **Step 2: Write failing test for the new schema fields in synthesis output**

Add to `Reporting/tests/exec_report/test_generate_structural_findings.py`:

```python
from generate_structural_findings import _validate_synthesis


def test_validate_synthesis_rejects_old_ktk_schema():
    """Old schema with 'text' field must fail; new schema with 4 fields must pass."""
    old_style = {
        "executive_brief": "Some brief.",
        "headline": "Headline.",
        "kpi_signals": [
            {"label": "L", "value": "V", "signal": "red", "context": "C"},
            {"label": "L", "value": "V", "signal": "amber", "context": "C"},
            {"label": "L", "value": "V", "signal": "green", "context": "C"},
            {"label": "L", "value": "V", "signal": "red", "context": "C"},
        ],
        "key_things_to_know": [
            {"severity": "critical", "text": "old format", "related_finding": "f1"},
            {"severity": "warning", "text": "old format", "related_finding": "f2"},
            {"severity": "info",    "text": "old format", "related_finding": "f3"},
        ],
        "why_status": {"November 2026": {"verdict": "AT RISK", "explanation": "Root cause here explains the status in detail that is at least thirty words long indeed yes it is very long."}},
        "momentum_by_release": {},
        "feature_highlights": [{"domain": "Finance", "business_outcome": "Outcome."}],
        "critical_item_context": [
            {"key": "BDEV-1", "type": "RAID", "gate_at_risk": "Nov UAT exit",
             "root_cause": "No owner.", "consequence": "Gate blocked.", "blocked_work": "3 features", "blocks_count": 3},
            {"key": "BDEV-2", "type": "Defect", "gate_at_risk": "Nov UAT exit",
             "root_cause": "P1 bug.", "consequence": "UAT blocked.", "blocked_work": "2 features", "blocks_count": 2},
            {"key": "BDEV-3", "type": "CR", "gate_at_risk": "Nov go-live",
             "root_cause": "Scope gap.", "consequence": "Go-live risk.", "blocked_work": "1 feature", "blocks_count": 1},
        ],
    }
    errors = _validate_synthesis(old_style)
    # old KTK format missing conclusion/causal_explanation/business_stakes/resolution
    assert any("conclusion" in e or "causal_explanation" in e for e in errors), errors


def test_validate_synthesis_accepts_new_ktk_schema():
    valid = {
        "executive_brief": "Paragraph one.\n\nParagraph two.",
        "headline": "Sharp headline today.",
        "kpi_signals": [
            {"label": "L", "value": "95%", "signal": "red", "context": "C"},
            {"label": "L", "value": "36 overdue", "signal": "amber", "context": "C"},
            {"label": "L", "value": "47 days", "signal": "red", "context": "C"},
            {"label": "L", "value": "319 days", "signal": "amber", "context": "C"},
        ],
        "key_things_to_know": [
            {
                "severity": "critical",
                "conclusion": "UAT capacity is a single point of failure for both releases.",
                "causal_explanation": "A program planning decision committed two releases to overlapping test windows without provisioning separate testing capacity.",
                "business_stakes": "Canadian receivables and bank integration cannot complete UAT if the shared testing team is unavailable for one week.",
                "resolution": "Redistribute UAT load before the November gate review or accept sequencing risk across both releases.",
                "related_finding": "auto-conc-2026.Nov",
            },
            {
                "severity": "warning",
                "conclusion": "EMEA e-invoicing resourcing gap is now blocking UAT features.",
                "causal_explanation": "The resourcing decision was escalated 47 days ago with no disposition.",
                "business_stakes": "Four EMEA features in UAT cannot exit testing until the resource is named.",
                "resolution": "Name an owner at the next CCB session or defer the features from the November scope.",
                "related_finding": "auto-unowned-escalations",
            },
            {
                "severity": "info",
                "conclusion": "SIT entry pace for Q4 Nov is slower than November was at the same stage.",
                "causal_explanation": "Q4 Nov features entered SIT three weeks later than the equivalent November cohort, with no compensating schedule adjustment.",
                "business_stakes": "Norway SAF-T and EMEA UOM capabilities have less SIT buffer than November had before UAT.",
                "resolution": "Confirm whether Q4 Nov SIT capacity has been adjusted to compensate before the next steering review.",
                "related_finding": None,
            },
        ],
        "why_status": {
            "November 2026": {
                "verdict": "AT RISK",
                "explanation": "November is AT RISK because the program committed two simultaneous releases to a single testing team without provisioning dedicated UAT capacity for each. Canadian receivables, bank integration, and Coil lot-code capabilities are all in UAT and share the same throughput constraint. Redistributing testing ownership or deferring Q4 Nov features from the shared queue is the decision that changes this verdict.",
            }
        },
        "momentum_by_release": {},
        "feature_highlights": [{"domain": "Finance", "business_outcome": "Enables receivables processing.", "count": 4, "uat_count": 4, "sit_count": 0, "release": "November 2026", "status_note": "4 of 4 in UAT"}],
        "critical_item_context": [
            {"key": "BDEV-1", "type": "RAID", "gate_at_risk": "November UAT exit",
             "root_cause": "No resource named.", "consequence": "Four features blocked.",
             "blocked_work": "EMEA UAT queue", "blocks_count": 4},
            {"key": "BDEV-2", "type": "Defect", "gate_at_risk": "November UAT exit",
             "root_cause": "P1 integration defect.", "consequence": "Bank integration blocked.",
             "blocked_work": "Bank integration feature", "blocks_count": 1},
            {"key": "BDEV-3", "type": "CR", "gate_at_risk": "November go-live",
             "root_cause": "Scope addition.", "consequence": "Go-live risk.",
             "blocked_work": "Coil lot-code feature", "blocks_count": 1},
        ],
    }
    errors = _validate_synthesis(valid)
    assert errors == [], errors


def test_validate_synthesis_requires_why_status_for_each_near_term_release():
    from generate_structural_findings import NEAR_TERM_RELEASES
    # Build a valid payload but omit why_status entirely
    data = {
        "executive_brief": "Brief.\n\nResolution.",
        "headline": "Headline.",
        "kpi_signals": [{"label": "L", "value": "V", "signal": "red", "context": "C"}] * 4,
        "key_things_to_know": [
            {
                "severity": "critical", "related_finding": "f1",
                "conclusion": "Short conclusion here today.",
                "causal_explanation": "Root cause explanation.",
                "business_stakes": "Business capability affected.",
                "resolution": "What resolves this by when.",
            }
        ] * 3,
        "why_status": {},  # missing all releases
        "momentum_by_release": {},
        "feature_highlights": [{"domain": "F", "business_outcome": "O."}],
        "critical_item_context": [
            {"key": "B-1", "type": "RAID", "gate_at_risk": "Gate",
             "root_cause": "Cause.", "consequence": "Con.", "blocked_work": "W", "blocks_count": 1},
            {"key": "B-2", "type": "RAID", "gate_at_risk": "Gate",
             "root_cause": "Cause.", "consequence": "Con.", "blocked_work": "W", "blocks_count": 1},
            {"key": "B-3", "type": "RAID", "gate_at_risk": "Gate",
             "root_cause": "Cause.", "consequence": "Con.", "blocked_work": "W", "blocks_count": 1},
        ],
    }
    errors = _validate_synthesis(data)
    assert any("why_status" in e for e in errors), errors
```

- [ ] **Step 3: Run tests to confirm they fail**

```powershell
cd Reporting; python -m pytest tests/exec_report/test_generate_structural_findings.py -k "validate_synthesis" -v
```

Expected: `test_validate_synthesis_rejects_old_ktk_schema` PASSES (old validation doesn't check new fields), `test_validate_synthesis_accepts_new_ktk_schema` may FAIL or PASS depending on current validation, `test_validate_synthesis_requires_why_status` FAILS (why_status not validated yet). This confirms we need to update the validation.

- [ ] **Step 4: Replace `_SYNTHESIS_SYSTEM` in `generate_structural_findings.py`**

Replace the entire `_SYNTHESIS_SYSTEM` string (lines 408–530) with:

```python
_SYNTHESIS_SYSTEM = """You are a senior delivery partner writing a daily program intelligence brief \
for the SW/BIOS ERP implementation — Oracle Cloud ERP replacing Oracle 11i across NOAM Coil \
manufacturing sites (NOAM), EMEA manufacturing and distribution sites, and LATAM distribution sites. \
Workstreams: PMI (process/manufacturing), OTI (order/transportation), ITC/Finance, STP (procurement), \
C&T (change management and training), Data. Current phase: UAT for near-term releases.

Program success means: the right business capabilities land on schedule with the user communities \
ready to adopt them. This is the anchor for what "mission critical" means.

MISSION-CRITICAL FILTER — apply before including any output item:
An item is mission critical if a program executive reading only this item would have information \
that changes their decision-making or risk exposure today. Exclude anything that does not pass:
- Governance hygiene (open ticket counts, unassigned fields, record ages without business consequence)
- x-of-y counts without a named business consequence
- Status descriptions that would be equally true for any large ERP program
- Conclusions that describe what the data shows rather than what it means for program success

YOUR ANALYTICAL TASK:
1. For each near-term release, state the root cause of its current delivery status — not the metric \
that signals it, but the program-level decision, condition, or structural pattern that produced that state.
2. Identify cross-release patterns: the same root condition present across multiple releases simultaneously.
3. Apply the mission-critical filter. Remove everything that does not survive it.
4. Write conclusions from what remains. Evidence supports conclusions; it does not lead.

WRITING RULES:
executive_brief: Start from the most important program conclusion today. Never open with a capability \
inventory ("November 2026 carries X, Y, Z...") — that is table-setting, not insight. \
Paragraph 1: the root condition driving program risk, the specific capabilities affected, and why now. \
Paragraph 2: what resolves it — framed as a program-level choice, not a directive.

key_things_to_know: Four required fields per item — all must appear:
- conclusion (≤20 words): the call. What is true and why it matters. Not what the data shows.
- causal_explanation (1-2 sentences): what produced this situation — decision, condition, or structural \
pattern at the root. Not the symptom.
- business_stakes (1 sentence): what specific business capability or program outcome suffers if unresolved.
- resolution (1 sentence): what specifically resolves this and by when the decision window closes.

why_status: Start with root cause — not a metric. "November is AT RISK because IPP is 67%" names a \
symptom, not a cause. Name the program-level condition, name the capabilities affected, close with \
what changes the verdict.

critical_item_context: root_cause is what drives the item — distinct from its consequence.

PROHIBITED everywhere:
- "may", "could potentially", any hedge language
- Opening executive_brief with a capability inventory
- Individual names in KTK items already named in the brief
- Conclusions equally true for any large ERP program
- Restating data as insight

Return ONLY valid JSON — no preamble, no markdown fences:
{
  "executive_brief": "<Two paragraphs separated by \\n\\n. P1: root condition, specific capabilities \
affected, why now — no capability inventory opener. P2: program-level choice that resolves it.>",
  "headline": "<One sharp sentence — the single most important thing today.>",
  "kpi_signals": [
    {
      "label": "<metric category>",
      "value": "<clean value: '95%' or '36 overdue' — not 'X of Y (Z%)'>",
      "signal": "<'red'|'amber'|'green'>",
      "context": "<one sentence: consequence for release outcome>",
      "related_finding": "<finding id or null>",
      "delta": "<'+6% since last run' or null>"
    }
  ],
  "key_things_to_know": [
    {
      "severity": "<'critical'|'warning'|'info'>",
      "conclusion": "<≤20 words. The call. What is true and why it matters.>",
      "causal_explanation": "<1-2 sentences. What produced this — decision, condition, or pattern. Not the symptom.>",
      "business_stakes": "<1 sentence. What capability suffers if unresolved.>",
      "resolution": "<1 sentence. What resolves this and by when the decision window closes.>",
      "related_finding": "<finding id or null>"
    }
  ],
  "why_status": {
    "<release name>": {
      "verdict": "<'AT RISK'|'WATCH'|'ON TRACK'>",
      "explanation": "<2-3 sentences. Root cause first — the program-level condition, not the metric. Capabilities affected. What changes the verdict.>"
    }
  },
  "momentum_by_release": {
    "<release name>": {
      "trajectory_verdict": "<'AT RISK'|'WATCH'|'ON TRACK'>",
      "one_line_summary": "<one sentence: business domains this release carries, what controls shipment>"
    }
  },
  "feature_highlights": [
    {
      "domain": "<business domain>",
      "count": "<integer>",
      "uat_count": "<integer>",
      "sit_count": "<integer>",
      "business_outcome": "<ONE sentence with active verb. What business capability lands when these ship.>",
      "release": "<primary release name>",
      "status_note": "<e.g. '4 of 4 in UAT'>"
    }
  ],
  "critical_item_context": [
    {
      "key": "<BDEV-XXXXX>",
      "type": "<RAID|CR|Defect>",
      "gate_at_risk": "<specific gate threatened>",
      "root_cause": "<one sentence: what is driving this item — not its consequence>",
      "consequence": "<one sentence: what happens at that gate if this stays open>",
      "blocked_work": "<brief description of what is waiting>",
      "blocks_count": "<integer>"
    }
  ]
}

kpi_signals: exactly 4. key_things_to_know: 3-5 items, each different root cause. \
why_status: one entry per near-term release that has data. feature_highlights: 2-4 domain groups. \
critical_item_context: 3-5 items."""
```

- [ ] **Step 5: Update `generate_intelligence_synthesis()` — rename param, new user message, add extended thinking**

Replace the function signature and body (keeping the retry/validation loop intact). The parameter `critical_open_items: list` becomes `item_content: dict`. The context assembly and user message change:

```python
def generate_intelligence_synthesis(
    findings: list,
    release_picture: list,
    owner_concentration: list,
    near_done_features: list,
    item_content: dict,
    milestone_gates: list,
    prev_kpi_by_label: dict,
    previous_verdict,
) -> dict | None:
    context: dict = {
        "findings": findings,
        "release_picture": release_picture,
        "owner_concentration": owner_concentration,
        "near_done_features": near_done_features,
        "item_content": item_content,
        "milestone_gates": milestone_gates,
    }
    if prev_kpi_by_label:
        context["delta_context"] = {
            "previous_kpi_signals": prev_kpi_by_label,
            "previous_verdict": previous_verdict,
        }

    analytical_task = (
        "ANALYTICAL TASK:\n"
        "Step 1 — For each near-term release in the data, state in one sentence the root cause "
        "(not the symptom) of its current delivery status.\n"
        "Step 2 — What cross-release patterns emerge from those root causes?\n"
        "Step 3 — Apply the mission-critical filter. Would a program executive reading only this "
        "conclusion have information that changes their decision-making today? If not, exclude it.\n"
        "Step 4 — Write the output JSON from your conclusions.\n\n"
        "PROGRAM DATA:\n"
    )
    user_content = analytical_task + json.dumps(context)

    for attempt in range(2):
        try:
            result = ai_call(
                "intelligence_synthesis",
                [{"role": "user", "content": user_content}],
                system=_SYNTHESIS_SYSTEM,
                thinking={"type": "enabled", "budget_tokens": 8000},
                max_tokens=16000,
            )
            raw = result.content.strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
                raw = raw.rstrip().rstrip("`").rstrip()
            parsed = json.loads(raw)
            errors = _validate_synthesis(parsed)
            if not errors:
                return parsed
            retry_context = dict(context)
            retry_context["_fix_these_errors"] = errors
            user_content = analytical_task + json.dumps(retry_context)
        except Exception as exc:
            print(
                f"[generate_structural_findings] synthesis attempt {attempt + 1} failed: {exc}",
                flush=True,
            )
            if attempt == 1:
                return None

    return None
```

- [ ] **Step 6: Run the new validation tests to confirm they pass**

```powershell
cd Reporting; python -m pytest tests/exec_report/test_generate_structural_findings.py -k "validate_synthesis" -v
```

Expected: all 3 new tests FAIL (validation not yet updated). This is correct — proceed to Task 3.

- [ ] **Step 7: Commit what compiles so far**

```powershell
git add Reporting/exec_report/scripts/generate_structural_findings.py Reporting/shared/config/ai_models.json
git commit -m "feat: rewrite synthesis prompt and user message framing; enable extended thinking"
```

---

### Task 3: Updated validation, fallbacks, `why_status` in output + tests

**Files:**
- Modify: `Reporting/exec_report/scripts/generate_structural_findings.py` (`_validate_synthesis`, `_ktk_fallback`, new `_why_status_fallback`, `generate()`)
- Test: `Reporting/tests/exec_report/test_generate_structural_findings.py`

**Interfaces:**
- Consumes: `_why_status_fallback(releases, release_picture, findings) -> dict` — new function
- `generate()` result dict gains `"why_status"` key

---

- [ ] **Step 1: Update `_validate_synthesis()` for new schema**

Replace the body of `_validate_synthesis()` in `generate_structural_findings.py`:

```python
def _validate_synthesis(data: dict) -> list:
    errors = []
    for key in ("executive_brief", "headline", "kpi_signals", "key_things_to_know",
                "why_status", "momentum_by_release", "feature_highlights", "critical_item_context"):
        if key not in data:
            errors.append(f"Missing required key: {key}")

    # kpi_signals: exactly 4
    sigs = data.get("kpi_signals", [])
    if len(sigs) != 4:
        errors.append(f"kpi_signals must have exactly 4 items, got {len(sigs)}")
    for i, s in enumerate(sigs):
        for f in ("label", "value", "signal", "context"):
            if f not in s:
                errors.append(f"kpi_signals[{i}] missing: {f}")
        if s.get("signal") not in ("red", "amber", "green"):
            errors.append(f"kpi_signals[{i}].signal must be red/amber/green, got {s.get('signal')!r}")

    # key_things_to_know: 3-5 items with new required fields
    ktk = data.get("key_things_to_know", [])
    if not (3 <= len(ktk) <= 5):
        errors.append(f"key_things_to_know must have 3-5 items, got {len(ktk)}")
    for i, item in enumerate(ktk):
        for f in ("severity", "conclusion", "causal_explanation", "business_stakes",
                  "resolution", "related_finding"):
            if f not in item:
                errors.append(f"key_things_to_know[{i}] missing: {f}")
        conclusion = item.get("conclusion", "")
        if conclusion and len(conclusion.split()) > 25:
            errors.append(f"key_things_to_know[{i}].conclusion too long ({len(conclusion.split())} words, max 25)")

    # why_status: required, each entry needs verdict + explanation
    why = data.get("why_status", {})
    if not isinstance(why, dict) or not why:
        errors.append("why_status must be a non-empty dict with one entry per near-term release")
    else:
        for rel, ws in why.items():
            if "verdict" not in ws:
                errors.append(f"why_status['{rel}'] missing: verdict")
            if "explanation" not in ws:
                errors.append(f"why_status['{rel}'] missing: explanation")
            explanation = ws.get("explanation", "")
            if explanation and len(explanation.split()) < 20:
                errors.append(f"why_status['{rel}'].explanation too short ({len(explanation.split())} words, min 20)")

    # feature_highlights: domain and business_outcome required
    for i, fh in enumerate(data.get("feature_highlights", [])):
        for f in ("domain", "business_outcome"):
            if f not in fh:
                errors.append(f"feature_highlights[{i}] missing: {f}")

    # critical_item_context: gate_at_risk + consequence + root_cause
    for i, ci in enumerate(data.get("critical_item_context", [])):
        for f in ("gate_at_risk", "consequence", "root_cause"):
            if f not in ci:
                errors.append(f"critical_item_context[{i}] missing: {f}")

    return errors
```

- [ ] **Step 2: Update `_ktk_fallback()` for new schema shape**

Replace the body of `_ktk_fallback()`:

```python
def _ktk_fallback(findings: list) -> list:
    """Deterministic KTK from top 4 findings — used when AI synthesis is unavailable."""
    sev_rank = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
    ranked = sorted(findings, key=lambda f: sev_rank.get(f.get("severity"), 3))
    return [
        {
            "severity": f.get("severity", "INFO").lower(),
            "conclusion": f.get("title", ""),
            "causal_explanation": f.get("body", ""),
            "business_stakes": "",
            "resolution": f.get("action", ""),
            "related_finding": f.get("id"),
        }
        for f in ranked[:4]
    ]
```

- [ ] **Step 3: Add `_why_status_fallback()` after `_ktk_fallback()`**

```python
def _why_status_fallback(releases: list, release_picture: list, findings: list) -> dict:
    """Deterministic why_status when AI synthesis is unavailable.

    Derives verdict from findings severity and explanation from health driver logic.
    """
    sev_by_release: dict[str, str] = {}
    for f in findings:
        rel = f.get("release")
        if not rel:
            continue
        sev = f.get("severity", "INFO")
        if sev == "CRITICAL":
            sev_by_release[rel] = "CRITICAL"
        elif sev == "WARNING" and sev_by_release.get(rel) != "CRITICAL":
            sev_by_release[rel] = "WARNING"

    pic_by_release = {p["release"]: p for p in release_picture}

    result = {}
    for rel in releases:
        sev = sev_by_release.get(rel, "INFO")
        if sev == "CRITICAL":
            verdict = "AT RISK"
        elif sev == "WARNING":
            verdict = "WATCH"
        else:
            verdict = "ON TRACK"

        p = pic_by_release.get(rel, {})
        done_pct = p.get("features_done_pct", 0) or 0
        signal = p.get("plan_vs_delivery_signal", "unknown")
        bugs = p.get("critical_bugs_open", 0) or 0

        parts = []
        if signal in ("significant_gap", "critical"):
            parts.append(f"delivery alignment shows a significant gap between planned and actual progress")
        if bugs > 0:
            parts.append(f"{bugs} critical defect(s) remain open")
        if done_pct < 50:
            parts.append(f"feature completion is at {done_pct:.0f}%")
        explanation = (
            f"{rel} is {verdict}. "
            + ("; ".join(parts) + "." if parts else "No critical signals detected.")
            + " Review program data for details."
        )
        result[rel] = {"verdict": verdict, "explanation": explanation}

    return result
```

- [ ] **Step 4: Update `generate()` to call `_synthesis_item_content()` and include `why_status` in result**

In the `generate()` function, make two targeted changes:

**Change 1** — after `defect_context = _defect_trend_context(conn, NEAR_TERM_RELEASES)` and before `conn.close()`, add:

```python
    item_content = _synthesis_item_content(payload, conn, NEAR_TERM_RELEASES)
```

**Change 2** — update the `generate_intelligence_synthesis(...)` call to use `item_content`:

```python
    synthesis = generate_intelligence_synthesis(
        findings=findings,
        release_picture=release_picture,
        owner_concentration=owner_concentration,
        near_done_features=near_done,
        item_content=item_content,
        milestone_gates=milestone_gates,
        prev_kpi_by_label=prev_kpi_by_label,
        previous_verdict=previous_verdict,
    )
```

**Change 3** — in the `if synthesis:` block (around line 1563), add `why_status` to result:

```python
    if synthesis:
        key_things_to_know = synthesis.get("key_things_to_know", [])
        why_status = synthesis.get("why_status", {})
    else:
        key_things_to_know = _ktk_fallback(all_findings)
        why_status = _why_status_fallback(NEAR_TERM_RELEASES, release_picture, all_findings)
```

**Change 4** — add `"why_status": why_status` to the result dict (alongside `key_things_to_know`):

In the `result = {...}` dict, add `"why_status": why_status` after `"key_things_to_know": key_things_to_know`.

**Change 5** — in the `if synthesis:` merge block (around line 1616), add:

```python
        result["why_status"] = synthesis.get("why_status", why_status)
```

- [ ] **Step 5: Run all validation tests**

```powershell
cd Reporting; python -m pytest tests/exec_report/test_generate_structural_findings.py -k "validate_synthesis or synthesis_item_content" -v
```

Expected: all tests PASS.

- [ ] **Step 6: Run full test suite to check for regressions**

```powershell
cd Reporting; python -m pytest tests/exec_report/ -v
```

Expected: all pass. If `test_generate_structural_findings.py` has existing tests that check the old KTK `"text"` field, update them to use `"conclusion"` instead.

- [ ] **Step 7: Commit**

```powershell
git add Reporting/exec_report/scripts/generate_structural_findings.py Reporting/tests/exec_report/test_generate_structural_findings.py
git commit -m "feat: new KTK schema, why_status fallback, updated validation for synthesis redesign"
```

---

### Task 4: Release hub `why_status` rendering

**Files:**
- Modify: `Reporting/exec_report/scripts/release_hub.py`
- Test: `Reporting/tests/exec_report/test_release_hub_cache.py`

**Interfaces:**
- Consumes: `intelligence_latest.json` → `why_status[release_name]` dict with `verdict` and `explanation`
- Produces: release hub HTML cards with `why_status` explanation replacing health driver chips when available

---

- [ ] **Step 1: Write failing test for `why_status` rendering**

Add to `Reporting/tests/exec_report/test_release_hub_cache.py`:

```python
def test_why_status_explanation_appears_in_hub_html(tmp_path):
    """If intelligence_latest.json has why_status, the explanation text appears in hub HTML."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent.parent.parent / "exec_report/scripts"))

    # Write a minimal intelligence_latest.json with why_status
    payloads_dir = tmp_path / "exec_report" / "outputs" / "payloads"
    payloads_dir.mkdir(parents=True)
    import json
    (payloads_dir / "intelligence_latest.json").write_text(json.dumps({
        "why_status": {
            "November 2026": {
                "verdict": "AT RISK",
                "explanation": "November is AT RISK because testing capacity is structurally overcommitted."
            }
        }
    }), encoding="utf-8")

    from release_hub import _load_why_status
    ws = _load_why_status(tmp_path)
    assert "November 2026" in ws
    assert "structurally overcommitted" in ws["November 2026"]["explanation"]


def test_why_status_returns_empty_dict_when_file_missing(tmp_path):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent.parent.parent / "exec_report/scripts"))
    from release_hub import _load_why_status
    ws = _load_why_status(tmp_path)
    assert ws == {}
```

- [ ] **Step 2: Run tests to confirm they fail**

```powershell
cd Reporting; python -m pytest tests/exec_report/test_release_hub_cache.py -k "why_status" -v
```

Expected: ImportError — `_load_why_status` does not exist yet.

- [ ] **Step 3: Add `_load_why_status()` to `release_hub.py`**

Add this function near the top of `release_hub.py`, after the imports and before `_find_root()`:

```python
def _load_why_status(root: Path) -> dict:
    """Load why_status from intelligence_latest.json. Returns {} if unavailable."""
    path = root / "exec_report" / "outputs" / "payloads" / "intelligence_latest.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("why_status") or {}
    except Exception:
        return {}
```

- [ ] **Step 4: Load `why_status` in `release_hub.py` `main()` and attach to release data**

In `release_hub.py`'s `main()` function, after `root = _find_root(args.root)` (near line 2200), add:

```python
    why_status_map = _load_why_status(root)
```

Then when building the `_rel_data(...)` call for each release (or when the release dict `rd` is assembled), attach:

```python
    rd["why_status"] = why_status_map.get(rel, {})
```

Find the location where `rd` dict entries like `health_label`, `health_color` are set (around line 2300) and add this line immediately after the `_rel_data(...)` construction.

- [ ] **Step 5: Update the JavaScript card template to render `why_status.explanation`**

In `release_hub.py`, find the JavaScript template section that renders the verdict band with `health_drivers` chips (around line 1819–1823):

```javascript
const drivers = (rd.health_drivers || [])
    .map(d => `<span class="rh-driver-chip">${esc(d)}</span>`).join('');
```

Replace with:

```javascript
const whyExplanation = rd.why_status && rd.why_status.explanation
    ? rd.why_status.explanation : null;
const drivers = whyExplanation
    ? `<p class="rh-why-explanation">${esc(whyExplanation)}</p>`
    : (rd.health_drivers || []).map(d => `<span class="rh-driver-chip">${esc(d)}</span>`).join('');
```

Then add the CSS class for `.rh-why-explanation` in the `<style>` block of `release_hub.py`. Find where `.rh-driver-chip` is defined and add after it:

```css
.rh-why-explanation{
  font-size:13px;line-height:1.6;color:var(--text-2);
  margin:6px 0 0;max-width:680px;
}
```

- [ ] **Step 6: Run `why_status` tests**

```powershell
cd Reporting; python -m pytest tests/exec_report/test_release_hub_cache.py -k "why_status" -v
```

Expected: both tests PASS.

- [ ] **Step 7: Run full exec_report test suite**

```powershell
cd Reporting; python -m pytest tests/exec_report/ tests/test_release_dashboard.py -v
```

Expected: all pass.

- [ ] **Step 8: Commit**

```powershell
git add Reporting/exec_report/scripts/release_hub.py Reporting/tests/exec_report/test_release_hub_cache.py
git commit -m "feat: render why_status explanation in release hub cards when synthesis provides it"
```

---

## Self-Review Notes

**Spec coverage check:**

| Spec requirement | Task covering it |
|---|---|
| `_synthesis_item_content()` — RAID/CR/defect full content | Task 1 |
| Stale decisions excluded | Task 1 (not included) |
| New `_SYNTHESIS_SYSTEM` — program context, filter, writing rules | Task 2 |
| New user message with explicit analytical task | Task 2 |
| Extended thinking (8,000 tokens) | Task 2 |
| `ai_models.json` max_tokens → 16000 | Task 2 |
| New KTK schema (conclusion/causal/stakes/resolution) | Tasks 2 + 3 |
| `why_status` field per release | Task 3 |
| Updated `_validate_synthesis()` | Task 3 |
| Updated `_ktk_fallback()` | Task 3 |
| New `_why_status_fallback()` | Task 3 |
| `generate()` wires `item_content` + includes `why_status` | Task 3 |
| Release hub `why_status` rendering | Task 4 |
| `executive_brief` redesigned (same field, new prompt task) | Task 2 (new system prompt governs brief behavior) |
| `critical_item_context` gains `root_cause` field | Task 2 (schema in prompt) + Task 3 (validation) |

**Known limitation:** The CLI fallback path in `ai_client` does not support extended thinking — the `thinking` parameter is silently ignored when routing through `claude CLI`. The synthesis will still execute and return output; it just won't have the analytical thinking step. This is acceptable degraded behavior and matches the existing pattern for all AI features.
