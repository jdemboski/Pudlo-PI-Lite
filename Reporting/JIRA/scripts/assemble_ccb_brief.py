"""assemble_ccb_brief.py — CCB brief assembler.

Reads individual CR and RAID briefs from a run directory's responses/ folder
and composes the full CCB Readiness Briefing document per the authoring spec:

  Section 1 — Document Header
  Section 2 — Key Things to Know       (AI-synthesised from all individual briefs)
  Section 3 — Decision Summary tables  (CRs + RAID)
  Section 4 — Conditions Outstanding   (previously-approved CRs with open conditions)
  Section 5 — Full CR write-ups        (from individual _brief.md files)
  Section 6 — Full RAID write-ups      (from individual _brief.md files)
  Section 7 — Footer

Usage
-----
    python assemble_ccb_brief.py --root <JIRA/> --run-dir <path/to/run>
        [--engagement "SW / BIOS ERP Implementation"]
        [--output    <path/to/output.md>]           # default: <run_dir>/CCB_Readiness_Briefing_<date>.md
        [--use-claude-cli]                           # use claude CLI for synthesis (recommended)
        [--skip-synthesis]                           # skip Key Things to Know AI call; leave placeholder
"""

import argparse
import json
import os
import re
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

# ── Path injection ────────────────────────────────────────────────────────────
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
_SHARED_SCRIPTS_DIR = os.path.normpath(os.path.join(_SCRIPT_DIR, "..", "..", "shared", "scripts"))
if _SHARED_SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SHARED_SCRIPTS_DIR)
from shared_lib import get_db_path, get_model  # noqa: E402

try:
    from ai_client import AIUnavailableError
    from ai_client import call as _ai_call
except ImportError:
    _ai_call = None  # type: ignore[assignment]
    class AIUnavailableError(Exception):
        pass  # type: ignore[no-redef]


_CCB_EXCLUSION_FILE = "excluded_issues.json"


# ── DB metadata helpers ───────────────────────────────────────────────────────

def _get_db_meta(jira_root: str) -> dict:
    """Pull batch ID and max updated_at watermark from the shared DB."""
    try:
        import sqlite3
        db = get_db_path(jira_root)
        conn = sqlite3.connect(db)
        row = conn.execute(
            "SELECT batch_id, MAX(ingested_at) FROM ingest_batch ORDER BY batch_id DESC LIMIT 1"
        ).fetchone()
        batch_id = row[0] if row else "unknown"
        ingested_at = row[1][:16] if row and row[1] else "unknown"

        wm = conn.execute(
            "SELECT MAX(updated_at) FROM issue_current"
        ).fetchone()
        watermark = wm[0][:16] if wm and wm[0] else "unknown"
        conn.close()
        return {"batch_id": batch_id, "ingested_at": ingested_at, "watermark": watermark}
    except Exception:
        return {"batch_id": "unknown", "ingested_at": "unknown", "watermark": "unknown"}


# ── Brief file loaders ────────────────────────────────────────────────────────

def _load_briefs(responses_dir: str, suffix: str = "_brief.md") -> list[dict]:
    """Load individual brief files; return list of {key, content, record} dicts."""
    items = []
    if not os.path.isdir(responses_dir):
        return items
    for fname in sorted(os.listdir(responses_dir)):
        if not fname.endswith(suffix):
            continue
        fpath = os.path.join(responses_dir, fname)
        content = Path(fpath).read_text(encoding="utf-8")

        # Try to load matching JSON record (written alongside .md)
        json_path = fpath.replace("_brief.md", "_record.json")
        record = {}
        if os.path.isfile(json_path):
            try:
                record = json.loads(Path(json_path).read_text(encoding="utf-8"))
            except Exception:
                pass

        # Normalise: if record has a nested "record" key (runner format), unwrap it
        if "record" in record and isinstance(record["record"], dict):
            record = record["record"]

        key = fname.replace("_brief.md", "")
        items.append({"key": key, "content": content, "record": record, "path": fpath})
    return items


def _load_excluded_issue_keys(run_dir: str) -> set[str]:
    path = Path(run_dir) / _CCB_EXCLUSION_FILE
    if not path.exists():
        return set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    items = payload if isinstance(payload, list) else payload.get("items", []) if isinstance(payload, dict) else []
    keys: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        key = str(item.get("issue_key") or item.get("key") or "").strip().upper()
        if key:
            keys.add(key)
    return keys


def _separate_cr_raid(items: list[dict]) -> tuple[list, list]:
    """Split items into CR and RAID lists based on record type or content heuristics."""
    crs, raids = [], []
    for item in items:
        rec = item.get("record", {})
        # If record has raid_type it's a RAID item
        if rec.get("raid_type") or "RAID:" in item["content"][:200]:
            raids.append(item)
        else:
            crs.append(item)
    return crs, raids


def _item_inclusion(item: dict) -> dict:
    record = item.get("record") or {}
    inclusion = record.get("inclusion")
    return inclusion if isinstance(inclusion, dict) else {}


def _markdown_cell(value) -> str:
    text = str(value or "—").strip()
    text = re.sub(r"\s+", " ", text)
    return text.replace("|", "/")


def _impact_label(flag: str) -> str:
    labels = {
        "action_needed": "Affects recommendation",
        "monitor": "Monitor during discussion",
        "informational": "Context for discussion",
    }
    return labels.get((flag or "").strip().lower(), "Context for discussion")


def _render_related_issues_section(item: dict) -> str:
    record = item.get("record") or {}
    linked_issues = record.get("linked_issues")
    if not isinstance(linked_issues, list):
        return ""
    rows = []
    for linked in linked_issues:
        if not isinstance(linked, dict):
            continue
        key = linked.get("key", "")
        if not key:
            continue
        rows.append(
            "| `{}` | {} | {} | {} | {} |".format(
                _markdown_cell(key),
                _markdown_cell(linked.get("type", "")),
                _markdown_cell(linked.get("status", "")),
                _markdown_cell(linked.get("relevance", "")),
                _markdown_cell(_impact_label(linked.get("flag", ""))),
            )
        )
    if not rows:
        return ""
    return "\n".join([
        "### Related Issues and Dependencies",
        "",
        "| Key | Type | Status | Why it matters | Potential impact |",
        "|---|---|---|---|---|",
        *rows,
    ])


def _inject_related_issues_section(content: str, item: dict) -> str:
    if re.search(r"^### Related Issues(?: and Dependencies)?\s*$", content, flags=re.MULTILINE):
        return content
    section = _render_related_issues_section(item)
    if not section:
        return content
    for heading in ("### CCB Decision Points", "### CCB Action Required", "### Recommended Decision", "### CCB Posture"):
        idx = content.find(heading)
        if idx >= 0:
            return content[:idx].rstrip() + "\n\n" + section + "\n\n" + content[idx:].lstrip()
    return content.rstrip() + "\n\n" + section + "\n"


def _clean_written_brief_content(text: str) -> str:
    emoji_re = re.compile(
        "["
        "\U0001F300-\U0001FAFF"
        "\U00002300-\U000027BF"
        "\U0000FE00-\U0000FE0F"
        "\U00002702-\U000027B0"
        "\U000024C2-\U0001F251"
        "]+",
        flags=re.UNICODE,
    )
    lines = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#"):
            line = emoji_re.sub("", line).strip()
            line = re.sub(r"(#+)\s{2,}", r"\1 ", line)
        else:
            line = re.sub(r"[⚠️✅⏸🔴🟡🟢🔵⬆️⬇️⏩⏪]+\s*", "", line)
        if line.startswith("**RAID:"):
            line = re.sub(r"^\*\*RAID:\s+RAID:\s+", "**", line)
            line = re.sub(r"^\*\*RAID:\s+", "**", line)
            line = line.replace(" | ", " · ")
            line = line.replace("ESCALATED", "Escalated")
            line = line.replace("Exposure Score:", "Exposure")
        lines.append(line)
    return "\n".join(lines)


# ── Decision table builders ───────────────────────────────────────────────────

def _cr_decision_table(crs: list[dict]) -> str:
    rows = ["| Issue | Title | Recommendation | Condition to Clear |",
            "|---|---|---|---|"]
    for item in crs:
        rec = item["record"]
        inclusion = _item_inclusion(item)
        key = f"`{item['key']}`"
        if inclusion.get("mode") == "exception":
            key += " *(Additional item for review)*"
        decision = rec.get("recommended_decision", "—").replace("_", " ").title()
        intent = rec.get("change_intent", "")
        # Extract short title from content — handles both old and new heading styles:
        #   Old: "# CCB Brief — BDEV-XXXXX: Title"
        #   New: "## BDEV-XXXXX — Title"
        title_match = (
            re.search(r"#\s+CCB Brief\s+[—–-]+\s+BDEV-\d+:\s+(.+)", item["content"])
            or re.search(r"##\s+BDEV-\d+\s+[—–-]\s+(.+)", item["content"])
            or re.search(r"#\s+BDEV-\d+\s+[—–-]\s+(.+)", item["content"])
        )
        title = title_match.group(1).strip()[:55] if title_match else (rec.get("change_intent", "")[:55] or intent[:55])
        blocking = rec.get("blocking_fact", rec.get("business_impact", "—"))
        rows.append(f"| {key} | {title} | **{decision}** | {blocking[:70]} |")
    return "\n".join(rows)


def _load_raid_priorities(run_dir: str) -> dict[str, str]:
    """Return {issue_key: priority} from raid_readiness_report.csv if present."""
    csv_path = os.path.join(run_dir, "raid_readiness_report.csv")
    if not os.path.isfile(csv_path):
        return {}
    import csv as _csv
    with open(csv_path, newline="", encoding="utf-8") as f:
        return {row["issue_key"]: row.get("priority", "") for row in _csv.DictReader(f)}


def _raid_decision_table(raids: list[dict], priority_map: dict[str, str] | None = None) -> str:
    rows = ["| Issue | Type | Priority | Title | Board Action |",
            "|---|---|---|---|---|"]
    for item in raids:
        rec = item["record"]
        key = f"`{item['key']}`"
        raid_type = rec.get("raid_type", "Risk")
        priority = (priority_map or {}).get(item["key"], "")
        if not priority:
            # Fall back to scanning brief content for "P1 Critical" / "P2 High" etc.
            p_match = re.search(r"\bP[1-4]\s+(?:Critical|High|Medium|Low)\b", item["content"])
            priority = p_match.group(0) if p_match else "—"
        title_match = re.search(r"##\s+BDEV-\d+\s+[—–-]\s+(.+)", item["content"])
        title = title_match.group(1).strip()[:55] if title_match else item["key"]
        # Pull first CCB action
        action_match = re.search(r"### CCB Action Required\n+\d+\.\s+(.+?)(?:\n|$)", item["content"])
        action = action_match.group(1).strip()[:70] if action_match else "See write-up"
        rows.append(f"| {key} | {raid_type} | {priority} | {title} | {action} |")
    return "\n".join(rows)


# ── Key Things to Know synthesis ──────────────────────────────────────────────

_SYNTHESIS_SYSTEM = textwrap.dedent("""
You are a senior program analyst preparing the executive summary of a CCB briefing.
Your job is to write the "Key Things to Know" section: 5–7 bullets that give the board
portfolio-level orientation before they read the individual write-ups.

═══ STRUCTURE RULES ═══

Bullet 1 — Scorecard (required, always first):
  State the overall distribution: "X of Y CRs are recommended Approve; Y-X are recommended
  Defer. All N RAID items are escalated." Follow with one sentence on the dominant pattern
  if notable (e.g., most Defers share a common gap).

Bullets 2–6 — Cross-cutting observations:
  Each bullet covers ONE theme that spans multiple items or identifies a shared constraint.
  Do not write one bullet per item — that is what the full review is for.
  Prioritize by impact: financial exposure first, schedule risk second, governance gaps third.

  Good bullet types:
  - Two items sharing the same approver pool, team, or dependent feature: name both keys,
    state the shared constraint, suggest discussing them together.
  - The highest-exposure item: state facts only (days past EOL, revenue percentage, severity
    score). Do not dramatize.
  - An item where status is unverified: state the last update date and what the board needs
    to confirm before acting.
  - A systemic pattern: if multiple defers share the same root gap (missing SIT plan,
    incomplete SR mapping), call it as a pattern, not per-item.

Final bullet — Clean decisions (if any):
  If one or more CRs are ready for immediate approval (full documentation, no open conditions),
  name them and say why. This should be the last bullet so the board knows what they can
  close quickly.

═══ TONE RULES ═══

- State facts. Do not prescribe board behavior ("the board must," "every item requires").
- Do not use negative-first framing ("These are not duplicates — they are..."). State what
  items are, not what they are not.
- Do not editorialize about when problems should have been caught. Report current facts.
- Do not dramatize: "accrues with every transaction" and "controls failure, not a scheduling
  inconvenience" are prohibited. State the factual consequence and let the numbers speak.
- Short date format throughout: "Aug 4" not "August 4, 2026."
- Bullet format: bold lead clause (5–10 words), then 2–3 sentences of elaboration.
  Total bullet length: 2–4 sentences. If you need more, split into two bullets or cut.

═══ WHAT TO EXCLUDE ═══

- Per-item summaries that restate the Change Summary (those appear in the full review).
- Governance lectures or references to unnamed policies.
- Speculation about organizational failures.
- Any sentence that prescribes how the board should characterize a risk.
- The phrase "approve and move on" or any similar directive framing.

═══ REFERENCE EXAMPLE (correct style) ═══

"**BDEV-62509 and BDEV-63779 are two sides of the same constraint.** One delays OTM features;
the other tries to accelerate different OTM features. Both involve Scott Custer and the same
approver pool — discuss together."

This is correct: states a factual relationship, names both keys, identifies the shared
constraint, ends with a concrete preparation note — without prescribing the board's decision.
""").strip()


def _synthesize_key_things(all_content: str, use_cli: bool, model: str,
                           jira_root: str = "") -> str:
    """Call Claude to synthesize Key Things to Know from all brief content.

    Delegates to ai_client.call() which handles SDK auth, retry, and CLI fallback.
    """
    prompt = (
        "Below are all individual CR and RAID write-ups for this CCB cycle.\n"
        "Write ONLY the Key Things to Know section — 5 to 7 bullets as specified.\n"
        "Do not include a heading. Output only the bullet lines, nothing else.\n\n"
        + all_content[:30000]  # cap to avoid token limits
    )
    try:
        ai_result = _ai_call(
            task="brief_generation",
            messages=[{"role": "user", "content": prompt}],
            system=_SYNTHESIS_SYSTEM,
            max_tokens=1500,
        )
        return ai_result.content.strip()
    except AIUnavailableError:
        return None
    except Exception as exc:
        return f"- *(Key Things to Know synthesis failed: {exc})*"


def _load_api_key_assembler(jira_root: str = "") -> str:
    """Find ANTHROPIC_API_KEY from env or engagement .env file."""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if key:
        return key
    if jira_root:
        env_paths = [
            os.path.join(jira_root, "engagements", "sw_bios", ".env"),
            os.path.join(jira_root, ".env"),
        ]
        for env_path in env_paths:
            if os.path.isfile(env_path):
                with open(env_path, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if line.startswith("ANTHROPIC_API_KEY="):
                            val = line.split("=", 1)[1].strip().strip('"').strip("'")
                            if val:
                                return val
    return ""


# ── Master brief assembler ────────────────────────────────────────────────────

def assemble(
    jira_root: str,
    run_dir: str,
    engagement: str,
    output_path: str,
    use_cli: bool,
    skip_synthesis: bool,
    model: str,
) -> str:
    responses_dir = os.path.join(run_dir, "responses")
    all_items = _load_briefs(responses_dir)
    excluded_keys = _load_excluded_issue_keys(run_dir)
    if excluded_keys:
        all_items = [item for item in all_items if str(item.get("key", "")).strip().upper() not in excluded_keys]
    crs, raids = _separate_cr_raid(all_items)
    raid_priority_map = _load_raid_priorities(run_dir)

    _now = datetime.now(timezone.utc)
    today = f"{_now.strftime('%B')} {_now.day}, {_now.strftime('%Y')}"

    # ── Section 1: Header ─────────────────────────────────────────────────────
    cr_count  = len(crs)
    raid_count = len(raids)
    item_summary = f"{cr_count} CR{'s' if cr_count != 1 else ''} + {raid_count} RAID Escalation{'s' if raid_count != 1 else ''}"

    header = textwrap.dedent(f"""\
        # CCB Readiness Briefing — {today}
        **{engagement} &nbsp;·&nbsp; {item_summary} &nbsp;·&nbsp; Prepared for Change Control Board**

        *Confidential — for CCB members only &nbsp;·&nbsp; {today}*

        ---
    """)

    # ── Section 2: Key Things to Know ─────────────────────────────────────────
    if skip_synthesis:
        # Preserve existing KTK from output file if one was already synthesised
        ktk_bullets = None
        if os.path.isfile(output_path):
            existing = Path(output_path).read_text(encoding="utf-8")
            m = re.search(
                r"## Key Things to Know\s*\n(.*?)(?=\n\s*##|\Z)",
                existing, re.DOTALL,
            )
            if m:
                candidate = m.group(1).strip()
                # Only keep it if it isn't just the placeholder line
                if candidate and "run without --skip-synthesis" not in candidate and "run with --use-claude-cli" not in candidate:
                    ktk_bullets = candidate
                    print("[assembler] Reusing existing Key Things to Know (--skip-synthesis).")
        if ktk_bullets is None:
            ktk_bullets = "- *(Key Things to Know — run without --skip-synthesis to generate.)*"
    else:
        print("[assembler] Synthesising Key Things to Know...")
        all_content = "\n\n---\n\n".join(item["content"] for item in all_items)
        ktk_bullets = _synthesize_key_things(all_content, use_cli, model, jira_root)

    ktk = f"## Key Things to Know\n\n{ktk_bullets}\n"

    # ── Section 3: Decision Summary tables ────────────────────────────────────
    cr_table   = _cr_decision_table(crs)   if crs   else "*No CR items this cycle.*"
    raid_table = _raid_decision_table(raids, raid_priority_map) if raids else "*No RAID escalations this cycle.*"

    decision_summary = textwrap.dedent(f"""\
        ## Decision Summary — Change Requests

        {cr_table}

        ---

        ## Decision Summary — RAID Items for Board Attention

        {raid_table}

        ---
    """)

    # ── Section 4: Conditions Outstanding ────────────────────────────────────
    # Reads from a conditions_outstanding.json if present in run_dir;
    # otherwise emits a placeholder for manual completion.
    conditions_path = os.path.join(run_dir, "conditions_outstanding.json")
    if os.path.isfile(conditions_path):
        try:
            conds = json.loads(Path(conditions_path).read_text(encoding="utf-8"))
            rows = ["| Issue | Approval Date | Outstanding Condition | Owner | Due | Status |",
                    "|---|---|---|---|---|---|"]
            for c in conds:
                due = c.get("due", "—")
                if "OVERDUE" in due.upper() or _is_overdue(due):
                    due = f"**{due} — OVERDUE**"
                rows.append(
                    f"| `{c['issue']}` | {c['approval_date']} | {c['condition']} "
                    f"| {c['owner']} | {due} | {c['status']} |"
                )
            conditions_table = "\n".join(rows)
        except Exception:
            conditions_table = "*conditions_outstanding.json found but could not be parsed.*"
    else:
        conditions_table = (
            "*No previously approved change requests with tracked open conditions are currently included in this session.*"
        )

    conditions_section = textwrap.dedent(f"""\
        ## Conditions Outstanding — Previously Approved CRs

        *These items have board approval on record. No re-decision is requested.*

        {conditions_table}

        ---
    """)

    # ── Sections 5 & 6: Full write-ups ───────────────────────────────────────
    # Emoji pattern — covers common Unicode emoji ranges
    def _write_ups(items: list[dict], section_title: str) -> str:
        if not items:
            return ""
        parts = [f"# {section_title}\n"]
        for item in items:
            # Strip the HTML comment header if present (<!-- Generated ... -->)
            content = re.sub(r"^<!--.*?-->\n+", "", item["content"], flags=re.DOTALL)
            content = _inject_related_issues_section(content, item)
            content = _clean_written_brief_content(content)
            inclusion = _item_inclusion(item)
            if inclusion.get("mode") == "exception":
                note = inclusion.get("note") or (
                    "Included by session request as an additional item for review alongside the standard CCB scope."
                )
                content = f"> **Additional item for review** — {note}\n\n{content.strip()}"
            parts.append(content.strip())
            parts.append("\n---\n")
        return "\n\n".join(parts)

    cr_writeups   = _write_ups(crs,   "Change Requests — Full Review")
    raid_writeups = _write_ups(raids, "RAID Escalations — Board Action Required")

    # ── Section 7: Footer ─────────────────────────────────────────────────────
    footer = f"\n*AI-assisted briefing prepared {today} &nbsp;·&nbsp; SW / BIOS ERP Implementation &nbsp;·&nbsp; Confidential*"

    # ── Assemble ──────────────────────────────────────────────────────────────
    doc = "\n\n".join(filter(None, [
        header,
        ktk,
        decision_summary,
        conditions_section,
        cr_writeups,
        raid_writeups,
        footer,
    ]))

    Path(output_path).write_text(doc, encoding="utf-8")
    print(f"[assembler] Brief written -> {output_path}")
    return output_path


def _is_overdue(date_str: str) -> bool:
    """Return True if date_str (YYYY-MM-DD or similar) is in the past."""
    try:
        due = datetime.strptime(date_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return due < datetime.now(timezone.utc)
    except Exception:
        return False


# ── CLI ───────────────────────────────────────────────────────────────────────

def _find_latest_run_dir(jira_root: str) -> str | None:
    """Find the run directory with the most-recent embedded timestamp.

    Sort by the YYYYMMDDTHHMMSSZ token in the directory name, not filesystem mtime.
    """
    runs = os.path.join(jira_root, "outputs", "insight", "runs")
    if not os.path.isdir(runs):
        return None
    ts_pattern = re.compile(r"(\d{8}T\d{6}Z)")
    dirs = []
    for d in os.listdir(runs):
        if "cr_review" not in d:
            continue
        full = os.path.join(runs, d)
        if not os.path.isdir(full):
            continue
        m = ts_pattern.search(d)
        ts = m.group(1) if m else "00000000T000000Z"
        dirs.append((ts, full))
    if not dirs:
        return None
    return max(dirs, key=lambda x: x[0])[1]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Assemble CCB Readiness Briefing from individual briefs")
    p.add_argument("--root",           required=True, help="Path to JIRA/ directory")
    p.add_argument("--run-dir",        default="",    help="Path to insight run directory (defaults to latest)")
    p.add_argument("--engagement",     default="SW / BIOS ERP Implementation",
                   help="Engagement name for brief header")
    p.add_argument("--output",         default="",    help="Output .md path (default: <run_dir>/CCB_Readiness_Briefing_<date>.md)")
    p.add_argument("--use-claude-cli", action="store_true", help="Use claude CLI for Key Things to Know synthesis")
    p.add_argument("--skip-synthesis", action="store_true", help="Skip AI synthesis; leave KTK placeholder")
    p.add_argument("--model",          default=get_model("brief_generation"))
    args = p.parse_args(argv)

    jira_root = os.path.normpath(args.root)
    run_dir   = args.run_dir or _find_latest_run_dir(jira_root) or ""
    if not run_dir or not os.path.isdir(run_dir):
        print("[assembler] ERROR: run directory not found. Pass --run-dir.", file=sys.stderr)
        return 1

    today_short = datetime.now(timezone.utc).strftime("%Y%m%d")
    output_path = args.output or os.path.join(
        run_dir, f"CCB_Readiness_Briefing_{today_short}.md"
    )

    assemble(
        jira_root    = jira_root,
        run_dir      = run_dir,
        engagement   = args.engagement,
        output_path  = output_path,
        use_cli      = args.use_claude_cli,
        skip_synthesis = args.skip_synthesis,
        model        = args.model,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
