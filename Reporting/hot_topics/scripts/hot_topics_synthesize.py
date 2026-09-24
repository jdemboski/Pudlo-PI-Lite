from __future__ import annotations
import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

import anthropic

_SCRIPTS = Path(__file__).parent
sys.path.insert(0, str(_SCRIPTS))

from hot_topics_tools import (
    get_jira_features, get_raid_items, get_cr_summary,
    get_milestone_signals, get_task_signals, get_meeting_insights,
)
from hot_topics_render import render_html
from hot_topics_qc import run_qc

_SYSTEM = """You are the author of the BIOS Weekly Update | Key Things to Know.

DATA GUIDANCE:
- Each active release in the context has both ss_release (Smartsheet) and jira_fix_version (JIRA).
- Pass ss_release to: get_milestone_signals, get_task_signals
- Pass jira_fix_version to: get_jira_features, get_raid_items, get_cr_summary
- Pass the week_window date range to get_meeting_insights

AUTHORING RULES (non-negotiable):
- Draft exactly 7-12 items total across all sections.
- Section order: Program Operations (with Program Pulse sub-section) -> NOAM Coil -> August Releases (omit if empty) -> November Q4.
- February 2027 Q1 / Q2 content goes in Program Pulse only - never its own section.
- Each item: bold title + one paragraph (~50-70 words). Facts first. No separate implication sentence.
- No relative time (no "last week", "next week", "recently", "soon").
- No adverbs. No filler phrases. No urgency language.
- No named individuals - refer to role or team only.
- Completed events: mark COMPLETE in the title.
- Governance criticism or pointed process critique -> put in "excluded" with routing_reason "Leadership Brief - governance content".
- Prior issue context: update language to reflect this week. Never repeat prior phrasing verbatim.

OUTPUT FORMAT (required - return a fenced JSON block):
```json
{
  "issue_date": "YYYY-MM-DD",
  "items": [
    {
      "section": "Program Operations|NOAM Coil|August Releases|November Q4|Program Pulse",
      "title": "string",
      "body": "string",
      "status": "on_track|open_risk",
      "august_prefix": "August Retro|August Q3|null"
    }
  ],
  "excluded": [
    {"title": "string", "body": "string", "routing_reason": "string"}
  ]
}
```
"""


def _build_tool_definitions() -> list[dict]:
    return [
        {
            "name": "get_jira_features",
            "description": "Get JIRA features/bugs for a release. Pass jira_fix_version (e.g. '2026.Q4.Nov') not the SS release name.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string", "description": "JIRA fix_version_name"},
                    "status": {"type": "string", "description": "Optional status filter"},
                    "date_range": {"type": "object", "description": "Optional {start, end} ISO dates"},
                },
                "required": ["release"],
            },
        },
        {
            "name": "get_raid_items",
            "description": "Get open RAID items for a release. Pass jira_fix_version.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string", "description": "JIRA fix_version_name"},
                    "severity": {"type": "string", "description": "Optional priority filter"},
                },
                "required": ["release"],
            },
        },
        {
            "name": "get_cr_summary",
            "description": "Get Change Requests for a release. Pass jira_fix_version.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string", "description": "JIRA fix_version_name"},
                    "status": {"type": "string"},
                },
                "required": ["release"],
            },
        },
        {
            "name": "get_milestone_signals",
            "description": "Get Smartsheet project milestones for a release. Pass ss_release (e.g. 'Q4 Nov 2026') not the JIRA fix version.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string", "description": "SS release column value"},
                    "date_range": {"type": "object", "description": "Optional {start, end} ISO dates"},
                },
                "required": ["release"],
            },
        },
        {
            "name": "get_task_signals",
            "description": "Get Smartsheet task rows (depth 3-4) for a release. Pass ss_release.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "release": {"type": "string", "description": "SS release column value"},
                    "status": {"type": "string"},
                    "date_range": {"type": "object"},
                },
                "required": ["release"],
            },
        },
        {
            "name": "get_meeting_insights",
            "description": "Get meeting session briefs, decisions, risks, and action items for a date range.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "date_range": {"type": "object", "description": "{start, end} ISO dates (required)"},
                    "topic": {"type": "string", "description": "Optional keyword filter"},
                },
                "required": ["date_range"],
            },
        },
    ]


def _dispatch_tool(name: str, args: dict, db_path: Path) -> dict | list:
    dispatch = {
        "get_jira_features": lambda a: get_jira_features(db_path, **a),
        "get_raid_items": lambda a: get_raid_items(db_path, **a),
        "get_cr_summary": lambda a: get_cr_summary(db_path, **a),
        "get_milestone_signals": lambda a: get_milestone_signals(db_path, **a),
        "get_task_signals": lambda a: get_task_signals(db_path, **a),
        "get_meeting_insights": lambda a: get_meeting_insights(db_path, **a),
    }
    fn = dispatch.get(name)
    if fn is None:
        return {"error": f"Unknown tool: {name}"}
    try:
        return fn(args)
    except Exception as exc:
        return {"error": str(exc)}


def _parse_draft(text: str) -> dict:
    m = re.search(r'```json\s*([\s\S]+?)\s*```', text)
    raw = m.group(1) if m else text.strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"No parseable JSON in Opus response: {exc}") from exc
    if "items" not in data:
        raise ValueError("Opus response JSON missing 'items' key")
    return data


def run_agentic_loop(ctx: dict, db_path: Path, api_key: str,
                     config: dict, feedback: Optional[str] = None) -> dict:
    client = anthropic.Anthropic(api_key=api_key)
    tools = _build_tool_definitions()
    max_calls: int = config.get("max_tool_calls", 20)
    model: str = config.get("opus_model", "claude-opus-4-8")

    user_content = (
        f"Program context for this week:\n\n```json\n{json.dumps(ctx, indent=2)}\n```\n\n"
        "Note: for JIRA tools pass jira_fix_version; for SS tools pass ss_release.\n"
        "Draft the weekly issue. Use tools to query whatever context you need first."
    )
    if feedback:
        user_content += f"\n\nRevision instructions from the author:\n{feedback}"

    messages = [{"role": "user", "content": user_content}]
    call_count = 0

    while True:
        resp = client.messages.create(
            model=model,
            max_tokens=8192,
            system=[{"type": "text", "text": _SYSTEM,
                     "cache_control": {"type": "ephemeral"}}],
            tools=tools,
            messages=messages,
        )

        if resp.stop_reason == "end_turn":
            text = next((b.text for b in resp.content if b.type == "text"), "")
            return _parse_draft(text)

        elif resp.stop_reason == "tool_use":
            messages.append({"role": "assistant", "content": resp.content})
            tool_results = []
            for block in resp.content:
                if block.type == "tool_use":
                    call_count += 1
                    result = _dispatch_tool(block.name, block.input, db_path)
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(result, default=str),
                    })
            messages.append({"role": "user", "content": tool_results})

            if call_count >= max_calls:

                messages.append({
                    "role": "user",
                    "content": "Tool call limit reached. Draft the weekly issue now using the context you have gathered.",
                })
                resp2 = client.messages.create(
                    model=model, max_tokens=8192,
                    system=[{"type": "text", "text": _SYSTEM,
                             "cache_control": {"type": "ephemeral"}}],
                    tools=[], messages=messages,
                )
                text = next((b.text for b in resp2.content if b.type == "text"), "")
                return _parse_draft(text)

        else:
            raise ValueError(f"Unexpected Opus stop_reason: {resp.stop_reason!r}")


def _resolve_api_key(root: Path) -> str:
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        env_file = root / ".env"
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if line.startswith("ANTHROPIC_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY not found in environment or .env")
    return key


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--feedback", type=str, default=None)
    args = parser.parse_args()
    root = args.root.resolve()

    from hot_topics_assemble import load_config
    cfg = load_config(root)
    outputs_dir = root / cfg["outputs_dir"]
    ctx_path = outputs_dir / "hot_topics_context.json"

    if not ctx_path.exists():
        print("[synthesize] FATAL: hot_topics_context.json not found - run assemble first")
        return 1

    ctx = json.loads(ctx_path.read_text())
    db_path = root / cfg.get("db_path", "shared/db/reporting.db")
    api_key = _resolve_api_key(root)

    print("[synthesize] Starting agentic loop...")
    try:
        draft = run_agentic_loop(ctx, db_path=db_path, api_key=api_key,
                                 config=cfg, feedback=args.feedback)
    except ValueError as exc:
        error_out = outputs_dir / "hot_topics_error.json"
        error_out.write_text(json.dumps({"error": str(exc)}))
        print(f"[synthesize] FATAL: {exc}")
        return 1

    items = draft.get("items", [])
    excluded = draft.get("excluded", [])
    issue_date = draft.get("issue_date", "")

    html = render_html(items, issue_date)
    qc = run_qc(html, len(items))

    (outputs_dir / "hot_topics_latest.html").write_text(html, encoding="utf-8")
    (outputs_dir / "hot_topics_qc.json").write_text(json.dumps(qc, indent=2))
    (outputs_dir / "hot_topics_excluded.json").write_text(json.dumps(excluded, indent=2))

    hard_fails = [c["id"] for c in qc["checks"] if c["result"] == "fail"]
    status_str = f"QC: {qc['overall']}" + (f", hard fails: {hard_fails}" if hard_fails else "")
    print(f"[synthesize] Done - {len(items)} items, {status_str}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
