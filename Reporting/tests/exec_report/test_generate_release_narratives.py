"""Tests for generate_release_narratives() in generate_structural_findings.py."""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

# Matches the ACTUAL hub cache structure (update dict nested inside entry)
HUB_CACHE = {
    "aug_2026_key": {
        "release": "August 2026",
        "health_code": "G",
        "health_label": "On Track",
        "update": {
            "at_risk": [],
            "accomplished": ["Phase 2 testing closed"],
            "actions": ["Complete UAT sign-off by Aug 28"],
            "key_ask": "Complete UAT sign-off by Aug 28",
        },
    },
    "nov_2026_key": {
        "release": "November 2026",
        "health_code": "R",
        "health_label": "At Risk",
        "update": {
            "at_risk": [
                "Training milestone stalled — no sub-task movement in 14 days",
                "SCADA dependency unresolved; cascades into Coil readiness",
            ],
            "accomplished": ["Partial Lot Yield foundation delivered"],
            "actions": ["Confirm BDEV-64715 resolution date before UAT opens"],
            "key_ask": "Confirm BDEV-64715 resolution date before UAT opens",
        },
    },
}

MOCK_HEADLINE = "Scope absorbed without velocity loss — Nov window now load-bearing for Q1 2027"


def _make_root(tmp_path: Path, cache: dict) -> Path:
    output_dir = tmp_path / "exec_report" / "outputs" / "release_pages"
    output_dir.mkdir(parents=True)
    (output_dir / ".hub_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    return tmp_path


def test_generate_release_narratives_writes_headlines(tmp_path):
    from exec_report.scripts.generate_structural_findings import generate_release_narratives

    root = _make_root(tmp_path, HUB_CACHE)

    mock_result = MagicMock()
    mock_result.ok = True
    mock_result.content = MOCK_HEADLINE

    with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
        narratives = generate_release_narratives(root, run_id="test-run")

    assert "August 2026" in narratives
    assert "November 2026" in narratives
    assert narratives["November 2026"]["headline"] == MOCK_HEADLINE
    assert narratives["November 2026"]["at_risk_bullets"] == HUB_CACHE["nov_2026_key"]["update"]["at_risk"]
    assert narratives["November 2026"]["key_ask"] == HUB_CACHE["nov_2026_key"]["update"]["key_ask"]


def test_generate_release_narratives_headline_null_on_ai_failure(tmp_path):
    from exec_report.scripts.generate_structural_findings import generate_release_narratives

    root = _make_root(tmp_path, HUB_CACHE)

    mock_result = MagicMock()
    mock_result.ok = False
    mock_result.content = ""

    with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
        narratives = generate_release_narratives(root, run_id="test-run")

    assert narratives["November 2026"]["headline"] is None


def test_generate_release_narratives_returns_empty_when_no_cache(tmp_path):
    from exec_report.scripts.generate_structural_findings import generate_release_narratives
    # No hub cache file — should return {}
    narratives = generate_release_narratives(tmp_path, run_id="test-run")
    assert narratives == {}


def test_generate_release_narratives_headline_null_when_too_long(tmp_path):
    from exec_report.scripts.generate_structural_findings import generate_release_narratives

    root = _make_root(tmp_path, HUB_CACHE)

    mock_result = MagicMock()
    mock_result.ok = True
    # 21 words — exceeds the 20-word limit enforced by the generation prompt
    mock_result.content = (
        "one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty twentyone"
    )

    with patch("exec_report.scripts.generate_structural_findings.ai_call", return_value=mock_result):
        narratives = generate_release_narratives(root, run_id="test-run")

    # Headline over 20 words must be suppressed to None
    assert narratives["November 2026"]["headline"] is None
