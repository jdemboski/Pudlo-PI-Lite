import json
import sqlite3
import sys
from pathlib import Path

from fastapi.testclient import TestClient

_REPORTING = Path(__file__).resolve().parent.parent
if str(_REPORTING) not in sys.path:
    sys.path.insert(0, str(_REPORTING))

_JIRA_SCRIPTS = _REPORTING / "JIRA" / "scripts"
if str(_JIRA_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_JIRA_SCRIPTS))

import platform_server as ps  # noqa: E402
import assemble_ccb_brief as assembler  # noqa: E402
import ccb_api_runner as runner  # noqa: E402


def test_atlassian_to_text_renders_date_nodes() -> None:
    raw = json.dumps(
        {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "text", "text": "Previous Soft Go-Live: "},
                        {"type": "date", "attrs": {"timestamp": "1793836800000"}},
                    ],
                },
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "text", "text": "New Soft Go-Live: "},
                        {"type": "date", "attrs": {"timestamp": "1793664000000"}},
                    ],
                },
            ],
        }
    )

    text = runner.atlassian_to_text(raw)

    assert "Previous Soft Go-Live:" in text
    assert "Nov 05, 2026" in text
    assert "New Soft Go-Live:" in text
    assert "Nov 03, 2026" in text


def test_parse_brief_response_salvages_brief_from_partial_json() -> None:
    raw = """```json
{
  "record": {
    "issue_key": "BDEV-12345",
    "recommended_decision": "approve"
  },
  "brief": "## BDEV-12345 — Example change\\n*Descriptor line.*\\n\\n### Change Summary\\nSummary text."
"""

    record, brief, parse_error = runner._parse_brief_response(raw)

    assert record["issue_key"] == "BDEV-12345"
    assert parse_error
    assert brief.startswith("## BDEV-12345 — Example change")
    assert "### Change Summary" in brief


def _setup_issue_db(root: Path) -> None:
    db_path = root / "shared" / "db" / "reporting.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE issue_current (
            client TEXT,
            account TEXT,
            issue_key TEXT,
            summary TEXT,
            priority TEXT,
            status TEXT,
            assignee TEXT,
            due_date TEXT,
            issue_type TEXT,
            extras_json TEXT
        );
        CREATE TABLE issue_fix_version (
            client TEXT,
            account TEXT,
            issue_key TEXT,
            fix_version_name TEXT,
            issue_type TEXT,
            status TEXT
        );
        """
    )
    conn.execute(
        """
        INSERT INTO issue_current (client, account, issue_key, summary, priority, status, assignee, due_date, issue_type, extras_json)
        VALUES ('SW', 'BIOS', 'BDEV-12345', 'Exception candidate summary', 'P1 - Critical', 'Backlog', 'Jamie Doe', '2026-08-28', 'Change Request', '{}')
        """
    )
    conn.execute(
        """
        INSERT INTO issue_fix_version (client, account, issue_key, fix_version_name, issue_type, status)
        VALUES ('SW', 'BIOS', 'BDEV-12345', '2026.Nov', 'Change Request', 'Backlog')
        """
    )
    conn.commit()
    conn.close()


def _setup_run_dir(root: Path, run_name: str) -> Path:
    run_dir = root / "JIRA" / "outputs" / "insight" / "runs" / run_name
    (run_dir / "responses").mkdir(parents=True, exist_ok=True)
    return run_dir


def test_ccb_issue_lookup_and_candidates_include_exception(tmp_path: Path) -> None:
    _setup_issue_db(tmp_path)
    run_name = "SW_BIOS_20260828T130000Z_cr_review"
    run_dir = _setup_run_dir(tmp_path, run_name)
    ps._save_ccb_exception_items(run_dir, ["BDEV-12345"])

    client = TestClient(ps.create_app(tmp_path), raise_server_exceptions=False)

    lookup = client.get(f"/api/ccb/issue-lookup?run={run_name}&key=BDEV-12345")
    assert lookup.status_code == 200
    assert lookup.json()["exception_item"] is True

    candidates = client.get(f"/api/ccb/candidates-rich?run={run_name}")
    assert candidates.status_code == 200
    body = candidates.json()
    assert len(body) == 1
    assert body[0]["key"] == "BDEV-12345"
    assert body[0]["exception_item"] is True
    assert "additional item for review" in body[0]["inclusion_note"]


def test_load_agenda_marks_response_only_exception_item(tmp_path: Path) -> None:
    run_name = "SW_BIOS_20260828T130000Z_cr_review"
    run_dir = _setup_run_dir(tmp_path, run_name)
    ps._save_ccb_exception_items(run_dir, ["BDEV-12345"])
    (run_dir / "responses" / "BDEV-12345_brief.md").write_text("## BDEV-12345 — Example\n\nBody", encoding="utf-8")
    (run_dir / "responses" / "BDEV-12345_record.json").write_text(
        json.dumps(
            {
                "record": {
                    "recommended_decision": "approve",
                    "change_intent": "Allow additional review item in session",
                    "inclusion": {
                        "mode": "exception",
                        "label": "Additional item for review",
                        "note": "Included by session request as an additional item for review alongside the standard CCB scope.",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    agenda = ps._load_agenda(tmp_path, run_name)

    assert agenda["in_scope"][0]["key"] == "BDEV-12345"
    assert agenda["in_scope"][0]["has_brief"] is True
    assert agenda["in_scope"][0]["exception_item"] is True
    assert agenda["in_scope"][0]["inclusion_label"] == "Additional item for review"


def test_load_agenda_keeps_added_review_item_in_scope_when_candidate_exists(tmp_path: Path) -> None:
    _setup_issue_db(tmp_path)
    run_name = "SW_BIOS_20260828T130000Z_cr_review"
    run_dir = _setup_run_dir(tmp_path, run_name)
    ps._save_ccb_exception_items(run_dir, ["BDEV-12345"])
    (run_dir / "cr_review_candidates.csv").write_text(
        "issue_key,summary,priority,status,verdict,warn_count,fail_count,ai_eligible\n"
        "BDEV-12345,Exception candidate summary,P1 - Critical,Approved,HOLD_APPROVED,3,0,false\n",
        encoding="utf-8",
    )
    (run_dir / "responses" / "BDEV-12345_brief.md").write_text("## BDEV-12345 — Example\n\nBody", encoding="utf-8")
    (run_dir / "responses" / "BDEV-12345_record.json").write_text(
        json.dumps(
            {
                "record": {
                    "recommended_decision": "approve",
                    "change_intent": "Allow additional review item in session",
                    "inclusion": {
                        "mode": "exception",
                        "label": "Additional item for review",
                        "note": "Included by session request as an additional item for review alongside the standard CCB scope.",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    agenda = ps._load_agenda(tmp_path, run_name)

    assert any(item["key"] == "BDEV-12345" for item in agenda["in_scope"])
    added = next(item for item in agenda["in_scope"] if item["key"] == "BDEV-12345")
    assert added["exception_item"] is True
    assert added["has_brief"] is True


def test_load_agenda_moves_excluded_item_out_of_scope(tmp_path: Path) -> None:
    _setup_issue_db(tmp_path)
    run_name = "SW_BIOS_20260828T130000Z_cr_review"
    run_dir = _setup_run_dir(tmp_path, run_name)
    (run_dir / "ccb_readiness_report.csv").write_text(
        "issue_key,summary,priority,status,verdict,warn_count,fail_count,ai_eligible\n"
        "BDEV-12345,Exception candidate summary,P1 - Critical,Ready for CCB,GO_READY_FOR_CCB,0,0,true\n",
        encoding="utf-8",
    )
    ps._save_ccb_excluded_items(run_dir, ["BDEV-12345"])

    agenda = ps._load_agenda(tmp_path, run_name)

    assert agenda["in_scope"] == []
    assert agenda["out_of_scope"][0]["key"] == "BDEV-12345"
    assert agenda["out_of_scope"][0]["excluded"] is True
    assert agenda["out_of_scope"][0]["hold_reason"] == "Removed from this session"


def test_save_cr_result_persists_exception_inclusion(tmp_path: Path) -> None:
    result = runner._save_cr_result(
        "BDEV-12345",
        json.dumps(
            {
                "record": {"recommended_decision": "approve", "change_intent": "Example change"},
                "brief": "## BDEV-12345 — Example change\n\nBody text",
            }
        ),
        "claude-sonnet-4-6",
        500,
        1.2,
        str(tmp_path),
        inclusion={
            "mode": "exception",
            "label": "Additional item for review",
            "note": "Included by session request as an additional item for review alongside the standard CCB scope.",
        },
    )

    record = json.loads(Path(result["record_path"]).read_text(encoding="utf-8"))
    assert record["record"]["inclusion"]["mode"] == "exception"
    assert record["record"]["inclusion"]["label"] == "Additional item for review"


def test_assemble_marks_exception_items_in_output(tmp_path: Path) -> None:
    run_dir = _setup_run_dir(tmp_path, "SW_BIOS_20260828T130000Z_cr_review")
    responses = run_dir / "responses"
    (responses / "BDEV-12345_brief.md").write_text(
        "<!-- Generated 2026-08-28 13:00 UTC | model=claude-sonnet-4-6 -->\n\n## BDEV-12345 — Example change\n\nDecision content",
        encoding="utf-8",
    )
    (responses / "BDEV-12345_record.json").write_text(
        json.dumps(
            {
                "record": {
                    "recommended_decision": "approve",
                    "change_intent": "Example change",
                    "inclusion": {
                        "mode": "exception",
                        "label": "Additional item for review",
                        "note": "Included by session request as an additional item for review alongside the standard CCB scope.",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    output_path = run_dir / "CCB_Readiness_Briefing_20260828.md"
    assembler.assemble(
        jira_root=str(tmp_path / "JIRA"),
        run_dir=str(run_dir),
        engagement="SW / BIOS ERP Implementation",
        output_path=str(output_path),
        use_cli=False,
        skip_synthesis=True,
        model="claude-sonnet-4-6",
    )

    assembled = output_path.read_text(encoding="utf-8")
    assert "`BDEV-12345` *(Additional item for review)*" in assembled
    assert "> **Additional item for review** — Included by session request as an additional item for review alongside the standard CCB scope." in assembled


def test_assemble_omits_session_excluded_items(tmp_path: Path) -> None:
    run_dir = _setup_run_dir(tmp_path, "SW_BIOS_20260828T130000Z_cr_review")
    responses = run_dir / "responses"
    (responses / "BDEV-11111_brief.md").write_text(
        "<!-- Generated 2026-08-28 13:00 UTC | model=claude-sonnet-4-6 -->\n\n## BDEV-11111 — Included change\n\nDecision content",
        encoding="utf-8",
    )
    (responses / "BDEV-11111_record.json").write_text(
        json.dumps({"record": {"recommended_decision": "approve", "change_intent": "Included change"}}),
        encoding="utf-8",
    )
    (responses / "BDEV-22222_brief.md").write_text(
        "<!-- Generated 2026-08-28 13:00 UTC | model=claude-sonnet-4-6 -->\n\n## BDEV-22222 — Removed change\n\nDecision content",
        encoding="utf-8",
    )
    (responses / "BDEV-22222_record.json").write_text(
        json.dumps({"record": {"recommended_decision": "defer", "change_intent": "Removed change"}}),
        encoding="utf-8",
    )
    (run_dir / "excluded_issues.json").write_text(
        json.dumps({"items": [{"issue_key": "BDEV-22222", "reason": "Removed from this session"}]}),
        encoding="utf-8",
    )

    output_path = run_dir / "CCB_Readiness_Briefing_20260828.md"
    assembler.assemble(
        jira_root=str(tmp_path / "JIRA"),
        run_dir=str(run_dir),
        engagement="SW / BIOS ERP Implementation",
        output_path=str(output_path),
        use_cli=False,
        skip_synthesis=True,
        model="claude-sonnet-4-6",
    )

    assembled = output_path.read_text(encoding="utf-8")
    assert "BDEV-11111" in assembled
    assert "BDEV-22222" not in assembled


def test_assemble_injects_related_issues_and_cleans_raid_headers(tmp_path: Path) -> None:
    run_dir = _setup_run_dir(tmp_path, "SW_BIOS_20260828T130000Z_cr_review")
    responses = run_dir / "responses"
    (responses / "BDEV-12345_brief.md").write_text(
        "\n".join(
            [
                "<!-- Generated 2026-08-28 13:00 UTC | model=claude-sonnet-4-6 -->",
                "",
                "## BDEV-12345 — Example change",
                "*Descriptor line.*",
                "",
                "### Change Summary",
                "Summary text.",
                "",
                "### Items in Scope",
                "| Key | Feature | Status |",
                "|---|---|---|",
                "| `BDEV-12345` | Example feature | In Progress |",
                "",
                "### CCB Decision Points",
                "1. Confirm ownership.",
            ]
        ),
        encoding="utf-8",
    )
    (responses / "BDEV-12345_record.json").write_text(
        json.dumps(
            {
                "record": {
                    "recommended_decision": "approve",
                    "change_intent": "Example change",
                    "linked_issues": [
                        {
                            "key": "BDEV-54321",
                            "type": "RAID: Risk",
                            "status": "Mitigate",
                            "relevance": "Open dependency affecting approval timing.",
                            "flag": "action_needed",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    (responses / "BDEV-99999_brief.md").write_text(
        "\n".join(
            [
                "<!-- Generated 2026-08-28 13:00 UTC | model=claude-sonnet-4-6 | mode=raid -->",
                "",
                "## BDEV-99999 — RAID example",
                "**RAID: RAID: Risk · P1 Critical · Assessment | ESCALATED · Severity 20 · Exposure Score: 20**",
                "",
                "### Situation",
                "Situation text.",
                "",
                "### CCB Action Required",
                "1. Resolve the issue.",
                "",
                "### CCB Posture: Escalate to CCB",
                "Posture text.",
            ]
        ),
        encoding="utf-8",
    )
    (responses / "BDEV-99999_record.json").write_text(
        json.dumps(
            {
                "record": {
                    "raid_type": "RAID: Risk",
                    "linked_issues": [
                        {
                            "key": "BDEV-11111",
                            "type": "Change Request",
                            "status": "In Progress",
                            "relevance": "Shares the same delivery dependency.",
                            "flag": "monitor",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    output_path = run_dir / "CCB_Readiness_Briefing_20260828.md"
    assembler.assemble(
        jira_root=str(tmp_path / "JIRA"),
        run_dir=str(run_dir),
        engagement="SW / BIOS ERP Implementation",
        output_path=str(output_path),
        use_cli=False,
        skip_synthesis=True,
        model="claude-sonnet-4-6",
    )

    assembled = output_path.read_text(encoding="utf-8")
    assert "## Decision Summary — RAID Items for Board Attention" in assembled
    assert "## Decision Summary — RAID ESCALATE\\_TO\\_CCB" not in assembled
    assert "### Related Issues and Dependencies" in assembled
    assert "| `BDEV-54321` | RAID: Risk | Mitigate | Open dependency affecting approval timing. | Affects recommendation |" in assembled
    assert "| `BDEV-11111` | Change Request | In Progress | Shares the same delivery dependency. | Monitor during discussion |" in assembled
    assert "**Risk · P1 Critical · Assessment · Escalated · Severity 20 · Exposure 20**" in assembled


def test_assemble_uses_user_facing_conditions_placeholder(tmp_path: Path) -> None:
    run_dir = _setup_run_dir(tmp_path, "SW_BIOS_20260828T130000Z_cr_review")
    responses = run_dir / "responses"
    (responses / "BDEV-12345_brief.md").write_text(
        "<!-- Generated 2026-08-28 13:00 UTC | model=claude-sonnet-4-6 -->\n\n## BDEV-12345 — Example change\n\n### Change Summary\nSummary text.\n",
        encoding="utf-8",
    )
    (responses / "BDEV-12345_record.json").write_text(
        json.dumps({"record": {"recommended_decision": "approve", "change_intent": "Example change"}}),
        encoding="utf-8",
    )

    output_path = run_dir / "CCB_Readiness_Briefing_20260828.md"
    assembler.assemble(
        jira_root=str(tmp_path / "JIRA"),
        run_dir=str(run_dir),
        engagement="SW / BIOS ERP Implementation",
        output_path=str(output_path),
        use_cli=False,
        skip_synthesis=True,
        model="claude-sonnet-4-6",
    )

    assembled = output_path.read_text(encoding="utf-8")
    assert "No previously approved change requests with tracked open conditions are currently included in this session." in assembled
    assert "No conditions outstanding file found." not in assembled
