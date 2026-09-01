# tests/test_ai_client.py
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "shared" / "scripts"))

import ai_client
from ai_client import AIResult, AIUnavailableError


def test_airesult_is_dataclass():
    r = AIResult(content="hello", model="claude-haiku-4-5-20251001",
                 task="extraction", call_method="sdk")
    assert r.content == "hello"
    assert r.input_tokens == 0


def test_resolve_api_key_from_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
    assert ai_client._resolve_api_key() == "sk-test-key"


def test_resolve_api_key_returns_none_when_absent(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # Patch .env search to find nothing
    with patch("ai_client.Path.exists", return_value=False):
        result = ai_client._resolve_api_key()
    assert result is None


def test_get_model_returns_haiku_for_extraction():
    model = ai_client._get_model("meeting_minutes_extraction")
    assert model == "claude-haiku-4-5-20251001"


def test_get_model_returns_sonnet_for_brief_generation():
    model = ai_client._get_model("brief_generation")
    assert model == "claude-sonnet-4-6"


def test_opus_guard_downgrades_unlisted_task(monkeypatch):
    monkeypatch.setattr(ai_client, "_CONFIG", {
        "tasks": {"rogue_task": {"model": "claude-opus-4-8"}},
        "opus_allowlist": ["ccb_selected_brief", "escalation_scoring"],
        "cost_rates": {},
    })
    model = ai_client._get_model("rogue_task")
    assert "opus" not in model
    assert model == "claude-sonnet-4-6"


def test_opus_allowed_for_escalation_scoring(monkeypatch):
    monkeypatch.setattr(ai_client, "_CONFIG", {
        "tasks": {"escalation_scoring": {"model": "claude-opus-4-8"}},
        "opus_allowlist": ["ccb_selected_brief", "escalation_scoring"],
        "cost_rates": {},
    })
    model = ai_client._get_model("escalation_scoring")
    assert model == "claude-opus-4-8"


def test_estimate_cost_haiku(monkeypatch):
    monkeypatch.setattr(ai_client, "_CONFIG", {
        "tasks": {}, "opus_allowlist": [], "cost_rates": {
            "claude-haiku-4-5-20251001": {
                "input": 0.80, "output": 4.00, "cache_write": 1.00, "cache_read": 0.08
            }
        }
    })
    cost = ai_client._estimate_cost("claude-haiku-4-5-20251001", 1_000_000, 0, 0, 0)
    assert abs(cost - 0.80) < 0.0001


def test_estimate_cost_with_cache_read(monkeypatch):
    monkeypatch.setattr(ai_client, "_CONFIG", {
        "tasks": {}, "opus_allowlist": [], "cost_rates": {
            "claude-haiku-4-5-20251001": {
                "input": 0.80, "output": 4.00, "cache_write": 1.00, "cache_read": 0.08
            }
        }
    })
    # 1M cache read tokens at $0.08/M = $0.08
    cost = ai_client._estimate_cost("claude-haiku-4-5-20251001", 0, 0, 0, 1_000_000)
    assert abs(cost - 0.08) < 0.0001


# ── Task 4 tests: caching, retry, and call() entry point ─────────────────────


def test_build_api_params_injects_cache_control():
    params = ai_client._build_api_params(
        "meeting_minutes_extraction",
        [{"role": "user", "content": "hello"}],
        "You are a helpful assistant.",
    )
    assert isinstance(params["system"], list)
    assert params["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert params["system"][0]["text"] == "You are a helpful assistant."


def test_build_api_params_no_system_when_none():
    params = ai_client._build_api_params(
        "meeting_minutes_extraction",
        [{"role": "user", "content": "hello"}],
        None,
    )
    assert "system" not in params


def test_call_sdk_retries_on_rate_limit(monkeypatch):
    import anthropic
    call_count = 0

    def fake_create(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise anthropic.RateLimitError(
                "rate limited",
                response=MagicMock(status_code=429, headers={}),
                body={},
            )
        m = MagicMock()
        m.content = [MagicMock(text="success")]
        m.model = "claude-haiku-4-5-20251001"
        m.usage.input_tokens = 10
        m.usage.output_tokens = 5
        m.usage.cache_creation_input_tokens = 0
        m.usage.cache_read_input_tokens = 0
        return m

    fake_client = MagicMock()
    fake_client.messages.create.side_effect = fake_create
    monkeypatch.setattr(ai_client, "_make_sdk_client", lambda key: fake_client)
    monkeypatch.setattr(time, "sleep", lambda x: None)

    result = ai_client._call_sdk(
        "extraction", [{"role": "user", "content": "hi"}], None, "sk-test"
    )
    assert result.content == "success"
    assert result.call_method == "sdk"
    assert call_count == 3


def test_call_sdk_raises_after_max_retries(monkeypatch):
    import anthropic
    fake_client = MagicMock()
    fake_client.messages.create.side_effect = anthropic.RateLimitError(
        "rate limited", response=MagicMock(status_code=429, headers={}), body={}
    )
    monkeypatch.setattr(ai_client, "_make_sdk_client", lambda key: fake_client)
    monkeypatch.setattr(time, "sleep", lambda x: None)

    with pytest.raises(AIUnavailableError):
        ai_client._call_sdk(
            "extraction", [{"role": "user", "content": "hi"}], None, "sk-test"
        )


def test_call_dispatches_to_sdk_when_key_present(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    fake_result = AIResult(content="ok", model="claude-haiku-4-5-20251001",
                           task="extraction", call_method="sdk")
    monkeypatch.setattr(ai_client, "_call_sdk", lambda *a, **kw: fake_result)
    monkeypatch.setattr(ai_client, "_log_call", lambda *a, **kw: None)

    result = ai_client.call("extraction", [{"role": "user", "content": "hi"}])
    assert result.content == "ok"
    assert result.call_method == "sdk"


def test_call_falls_back_to_cli_when_sdk_fails(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(ai_client, "_call_sdk",
                        lambda *a, **kw: (_ for _ in ()).throw(AIUnavailableError("sdk failed")))
    fake_result = AIResult(content="cli ok", model="claude-haiku-4-5-20251001",
                           task="extraction", call_method="cli_fallback")
    monkeypatch.setattr(ai_client, "_call_cli", lambda *a, **kw: fake_result)
    monkeypatch.setattr(ai_client, "_log_call", lambda *a, **kw: None)

    result = ai_client.call("extraction", [{"role": "user", "content": "hi"}])
    assert result.call_method == "cli_fallback"


def test_call_raises_when_ai_narrative_off(monkeypatch):
    monkeypatch.setenv("AI_NARRATIVE_OFF", "1")
    with pytest.raises(AIUnavailableError, match="AI_NARRATIVE_OFF"):
        ai_client.call("extraction", [{"role": "user", "content": "hi"}])


def test_semaphore_limits_concurrency(monkeypatch):
    import threading
    active = []
    peak = []
    lock = threading.Lock()

    def fake_sdk(task, messages, system, api_key, **kw):
        with lock:
            active.append(1)
            peak.append(len(active))
        time.sleep(0.05)
        with lock:
            active.pop()
        return AIResult("ok", "claude-haiku-4-5-20251001", task, "sdk")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(ai_client, "_call_sdk", fake_sdk)
    monkeypatch.setattr(ai_client, "_log_call", lambda *a, **kw: None)
    monkeypatch.setattr(ai_client, "_SEMAPHORE", threading.Semaphore(3))

    threads = [
        threading.Thread(target=lambda: ai_client.call("extraction", [{"role": "user", "content": "x"}]))
        for _ in range(10)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max(peak) <= 3


def test_log_call_writes_row(tmp_path, monkeypatch):
    import sqlite3
    db_path = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("""
        CREATE TABLE ai_cost_log (
            id TEXT PRIMARY KEY, task TEXT NOT NULL, model TEXT NOT NULL,
            script TEXT, run_id TEXT,
            call_method TEXT NOT NULL CHECK (call_method IN ('sdk', 'cli_fallback')),
            input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
            cache_creation_tokens INTEGER DEFAULT 0, cache_read_tokens INTEGER DEFAULT 0,
            estimated_cost_usd REAL DEFAULT 0.0, created_at TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()

    monkeypatch.setattr(ai_client, "_DB_PATH", db_path)
    monkeypatch.setattr(ai_client, "_CONFIG", {
        "tasks": {}, "opus_allowlist": [],
        "cost_rates": {"claude-haiku-4-5-20251001": {
            "input": 0.80, "output": 4.00, "cache_write": 1.00, "cache_read": 0.08
        }}
    })

    result = AIResult(
        content="test", model="claude-haiku-4-5-20251001",
        task="extraction", call_method="sdk",
        input_tokens=100, output_tokens=50,
    )
    ai_client._log_call(result, run_id="run-001")

    conn2 = sqlite3.connect(str(db_path))
    rows = conn2.execute("SELECT task, model, call_method, input_tokens, run_id FROM ai_cost_log").fetchall()
    conn2.close()
    assert len(rows) == 1
    assert rows[0] == ("extraction", "claude-haiku-4-5-20251001", "sdk", 100, "run-001")


# ── Task 21 tests: call_batch() ───────────────────────────────────────────────

from ai_client import call_batch  # noqa: E402


def test_call_batch_no_key_falls_back_to_sequential(monkeypatch):
    """When no API key is available, call_batch falls back to sequential call()."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with patch("ai_client.Path.exists", return_value=False):
        calls = []

        def fake_call(task, messages, system=None, run_id=None, **kw):
            calls.append(messages[0]["content"])
            return AIResult(content=f"ok-{len(calls)}", model="claude-haiku-4-5-20251001",
                            task=task, call_method="cli_fallback")

        monkeypatch.setattr(ai_client, "call", fake_call)
        requests = [
            {"custom_id": f"req-{i}", "messages": [{"role": "user", "content": f"msg-{i}"}]}
            for i in range(3)
        ]
        results = call_batch("meeting_minutes_extraction", requests)

    assert len(results) == 3
    assert len(calls) == 3
    assert all(r.content.startswith("ok-") for r in results)


def test_call_batch_sdk_path_success(monkeypatch):
    """When API key present and batch API succeeds, returns ordered AIResult list."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")

    # Build fake batch items (succeeded)
    def _make_item(custom_id, text):
        item = MagicMock()
        item.custom_id = custom_id
        item.result.type = "succeeded"
        item.result.message.content = [MagicMock(text=text)]
        item.result.message.model = "claude-haiku-4-5-20251001"
        u = item.result.message.usage
        u.input_tokens = 10
        u.output_tokens = 5
        u.cache_creation_input_tokens = 0
        u.cache_read_input_tokens = 0
        return item

    fake_batch = MagicMock()
    fake_batch.id = "batch-abc123"
    fake_batch.processing_status = "ended"
    fake_batch.request_counts.succeeded = 2

    fake_client = MagicMock()
    fake_client.beta.messages.batches.create.return_value = fake_batch
    fake_client.beta.messages.batches.retrieve.return_value = fake_batch
    fake_client.beta.messages.batches.results.return_value = [
        _make_item("req-0", "result-0"),
        _make_item("req-1", "result-1"),
    ]

    monkeypatch.setattr(ai_client, "_make_sdk_client", lambda key: fake_client)
    monkeypatch.setattr(ai_client, "_log_call", lambda *a, **kw: None)
    monkeypatch.setattr(time, "sleep", lambda x: None)

    requests = [
        {"custom_id": "req-0", "messages": [{"role": "user", "content": "hello"}]},
        {"custom_id": "req-1", "messages": [{"role": "user", "content": "world"}]},
    ]
    results = call_batch("meeting_minutes_extraction", requests, poll_interval=0)

    assert len(results) == 2
    assert results[0].content == "result-0"
    assert results[1].content == "result-1"
    assert results[0].call_method == "sdk"


def test_call_batch_sdk_failure_falls_back_to_sequential(monkeypatch):
    """When SDK batch raises, falls back to sequential call() for all requests."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")

    fake_client = MagicMock()
    fake_client.beta.messages.batches.create.side_effect = RuntimeError("batch API down")
    monkeypatch.setattr(ai_client, "_make_sdk_client", lambda key: fake_client)

    seq_calls = []

    def fake_call(task, messages, system=None, run_id=None, **kw):
        seq_calls.append(1)
        return AIResult(content="fallback", model="claude-haiku-4-5-20251001",
                        task=task, call_method="cli_fallback")

    monkeypatch.setattr(ai_client, "call", fake_call)

    requests = [
        {"custom_id": f"req-{i}", "messages": [{"role": "user", "content": "hi"}]}
        for i in range(3)
    ]
    results = call_batch("meeting_minutes_extraction", requests)

    assert len(results) == 3
    assert len(seq_calls) == 3
    assert all(r.content == "fallback" for r in results)


def test_call_batch_failed_item_returns_empty_content(monkeypatch):
    """A 'errored' batch item produces an AIResult with empty content."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")

    failed_item = MagicMock()
    failed_item.custom_id = "req-0"
    failed_item.result.type = "errored"

    fake_batch = MagicMock()
    fake_batch.id = "batch-xyz"
    fake_batch.processing_status = "ended"
    fake_batch.request_counts.succeeded = 0

    fake_client = MagicMock()
    fake_client.beta.messages.batches.create.return_value = fake_batch
    fake_client.beta.messages.batches.retrieve.return_value = fake_batch
    fake_client.beta.messages.batches.results.return_value = [failed_item]

    monkeypatch.setattr(ai_client, "_make_sdk_client", lambda key: fake_client)
    monkeypatch.setattr(ai_client, "_log_call", lambda *a, **kw: None)
    monkeypatch.setattr(time, "sleep", lambda x: None)

    requests = [{"custom_id": "req-0", "messages": [{"role": "user", "content": "hi"}]}]
    results = call_batch("meeting_minutes_extraction", requests, poll_interval=0)

    assert len(results) == 1
    assert results[0].content == ""


def test_sdk_call_extracts_text_block_when_thinking_present(monkeypatch):
    """ai_call must return text block content when thinking blocks precede it."""
    thinking_block = MagicMock()
    thinking_block.type = "thinking"
    thinking_block.thinking = "some reasoning..."

    text_block = MagicMock()
    text_block.type = "text"
    text_block.text = '{"result": "ok"}'

    mock_resp = MagicMock()
    mock_resp.content = [thinking_block, text_block]
    mock_resp.model = "claude-sonnet-4-6"
    mock_resp.usage.input_tokens = 10
    mock_resp.usage.output_tokens = 5
    mock_resp.usage.cache_creation_input_tokens = 0
    mock_resp.usage.cache_read_input_tokens = 0

    fake_client = MagicMock()
    fake_client.messages.create.return_value = mock_resp
    monkeypatch.setattr(ai_client, "_make_sdk_client", lambda key: fake_client)

    result = ai_client._call_sdk(
        "test_task", [{"role": "user", "content": "hello"}], None, "sk-test"
    )

    assert result.content == '{"result": "ok"}'
