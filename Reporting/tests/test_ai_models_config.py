import json
from pathlib import Path

CFG = json.loads(
    (Path(__file__).parent.parent / "shared/config/ai_models.json").read_text()
)

def test_intelligence_synthesis_task_present():
    tasks = CFG.get("tasks", CFG)  # handle top-level or nested
    assert "intelligence_synthesis" in tasks
    t = tasks["intelligence_synthesis"]
    assert t["model"] == "claude-sonnet-4-6"
    assert t["max_tokens"] == 4000

def test_retired_tasks_removed():
    tasks = CFG.get("tasks", CFG)
    assert "ktk_insights" not in tasks
    assert "delivery_insights" not in tasks
