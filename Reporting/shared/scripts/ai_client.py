"""
Unified AI client for PI Enablement Lite.
Single entry point for all Claude API calls: auth, model routing,
prompt caching, retry, and cost telemetry.

Usage:
    from ai_client import call as ai_call, AIUnavailableError
    try:
        result = ai_call(task="brief_generation", messages=[...], system="...")
        text = result.content
    except AIUnavailableError:
        text = deterministic_fallback()
"""
from __future__ import annotations

import inspect
import json
import os
import random
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    from env_loader import find_env_value
except ImportError:  # pragma: no cover - package import fallback
    from .env_loader import find_env_value

_CONFIG: Optional[dict] = None
_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "ai_models.json"
_SONNET_DOWNGRADE = "claude-sonnet-4-6"
_RETRY_DELAYS = [1.0, 2.0, 4.0]
_DB_PATH = Path(__file__).resolve().parent.parent / "db" / "reporting.db"
_SEMAPHORE = threading.Semaphore(5)  # max 5 concurrent AI calls across all threads


class AIUnavailableError(Exception):
    """Raised when both SDK and CLI fallback fail. Caller handles graceful degrade."""


@dataclass
class AIResult:
    content: str
    model: str
    task: str
    call_method: str  # "sdk" | "cli_fallback"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0


def _load_config() -> dict:
    global _CONFIG
    if _CONFIG is None:
        try:
            with open(_CONFIG_PATH, encoding="utf-8") as f:
                _CONFIG = json.load(f)
        except Exception:
            _CONFIG = {}
    return _CONFIG


def _resolve_api_key() -> Optional[str]:
    """Return API key from env var or .env files; None if not found."""
    return find_env_value("ANTHROPIC_API_KEY", Path(__file__).resolve())


def _get_model(task: str) -> str:
    """Resolve model for task; enforce Opus allowlist."""
    cfg = _load_config()
    model = cfg.get("tasks", {}).get(task, {}).get("model", "claude-haiku-4-5-20251001")
    allowlist = cfg.get("opus_allowlist", [])
    if "opus" in model and task not in allowlist:
        print(
            f"[ai_client] WARNING: '{task}' resolved to Opus but not in allowlist — "
            f"downgrading to {_SONNET_DOWNGRADE}",
            flush=True,
        )
        return _SONNET_DOWNGRADE
    return model


def _estimate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_creation_tokens: int,
    cache_read_tokens: int,
) -> float:
    rates = _load_config().get("cost_rates", {}).get(model, {})
    m = 1_000_000
    return round(
        input_tokens * rates.get("input", 0) / m
        + output_tokens * rates.get("output", 0) / m
        + cache_creation_tokens * rates.get("cache_write", 0) / m
        + cache_read_tokens * rates.get("cache_read", 0) / m,
        8,
    )


# ── token logging ─────────────────────────────────────────────────────────────

def _log_call(result: AIResult, run_id: Optional[str] = None) -> None:
    """Write cost telemetry row. Silent on failure — logging must not break callers."""
    try:
        import shared_lib
        if not _DB_PATH.exists():
            return
        conn = shared_lib.open_db(str(_DB_PATH))
        frames = inspect.stack()
        script = next(
            (Path(f.filename).name for f in frames if "ai_client" not in f.filename),
            "unknown",
        )
        cost = _estimate_cost(
            result.model, result.input_tokens, result.output_tokens,
            result.cache_creation_tokens, result.cache_read_tokens,
        )
        effective_run_id = run_id or os.environ.get("PIPELINE_RUN_ID")
        conn.execute(
            """INSERT OR IGNORE INTO ai_cost_log
               (id, task, model, script, run_id, call_method,
                input_tokens, output_tokens, cache_creation_tokens,
                cache_read_tokens, estimated_cost_usd, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (str(uuid.uuid4()), result.task, result.model, script,
             effective_run_id, result.call_method,
             result.input_tokens, result.output_tokens,
             result.cache_creation_tokens, result.cache_read_tokens,
             cost, shared_lib.utc_now().isoformat()),
        )
        conn.commit()
        conn.close()
    except Exception as exc:
        print(f"[ai_client] cost log write failed (non-fatal): {exc}", flush=True)


# ── helpers exposed for testing ───────────────────────────────────────────────

def _make_sdk_client(api_key: str):
    import anthropic
    return anthropic.Anthropic(api_key=api_key)


# ── prompt caching + API params ───────────────────────────────────────────────

def _build_api_params(task: str, messages: list, system: Optional[str],
                      **overrides) -> dict:
    cfg = _load_config()
    task_cfg = cfg.get("tasks", {}).get(task, {})
    model = overrides.pop("model", _get_model(task))
    max_tokens = overrides.pop("max_tokens", task_cfg.get("max_tokens", 1024))
    params: dict = {"model": model, "max_tokens": max_tokens,
                    "messages": messages, **overrides}
    if system:
        params["system"] = [{"type": "text", "text": system,
                              "cache_control": {"type": "ephemeral"}}]
    return params


# ── SDK call with retry ───────────────────────────────────────────────────────

def _call_sdk(task: str, messages: list, system: Optional[str],
              api_key: str, **overrides) -> AIResult:
    import importlib.util

    if importlib.util.find_spec("anthropic") is None:
        raise AIUnavailableError("anthropic package not installed")

    client = _make_sdk_client(api_key)
    params = _build_api_params(task, messages, system, **overrides)
    last_error: Exception = RuntimeError("no attempts made")

    for attempt, base_delay in enumerate(_RETRY_DELAYS):
        try:
            resp = client.messages.create(**params)
            u = resp.usage
            # Extract text block: if blocks have type attribute, find "text" type;
            # otherwise use first block's text (backward compat with non-thinking calls)
            text_content = next(
                (b.text.strip() for b in resp.content if getattr(b, "type", None) == "text"),
                None,
            )
            if text_content is None and resp.content:
                text_content = resp.content[0].text.strip()
            return AIResult(
                content=text_content or "",
                model=resp.model,
                task=task,
                call_method="sdk",
                input_tokens=getattr(u, "input_tokens", 0),
                output_tokens=getattr(u, "output_tokens", 0),
                cache_creation_tokens=getattr(u, "cache_creation_input_tokens", 0),
                cache_read_tokens=getattr(u, "cache_read_input_tokens", 0),
            )
        except Exception as exc:
            import anthropic as _a
            if isinstance(exc, (_a.AuthenticationError, _a.BadRequestError)):
                raise AIUnavailableError(f"Non-retryable API error: {exc}") from exc
            last_error = exc
            if attempt < len(_RETRY_DELAYS) - 1:
                delay = base_delay + random.uniform(0, 1)
                print(f"[ai_client] attempt {attempt + 1} failed ({type(exc).__name__}); retry in {delay:.1f}s", flush=True)
                time.sleep(delay)

    raise AIUnavailableError(f"SDK call failed after {len(_RETRY_DELAYS)} attempts: {last_error}") from last_error


# ── CLI fallback ──────────────────────────────────────────────────────────────

def _call_cli(task: str, messages: list, system: Optional[str]) -> AIResult:
    model = _get_model(task)
    user_text = messages[-1].get("content", "") if messages else ""
    prompt = f"{system}\n\n{user_text}" if system else user_text
    try:
        proc = subprocess.run(
            ["claude", "--model", model, "--print", prompt],
            capture_output=True, text=True, timeout=120,
            encoding="utf-8", errors="replace",
        )
        if proc.returncode != 0:
            raise AIUnavailableError(f"claude CLI exited {proc.returncode}: {proc.stderr[:200]}")
        return AIResult(content=proc.stdout.strip(), model=model,
                        task=task, call_method="cli_fallback")
    except FileNotFoundError as exc:
        raise AIUnavailableError("claude CLI not found in PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise AIUnavailableError("claude CLI timed out after 120s") from exc


# ── public entry point ────────────────────────────────────────────────────────

def call(
    task: str,
    messages: list,
    system: Optional[str] = None,
    run_id: Optional[str] = None,
    **overrides,
) -> AIResult:
    """Call Claude. Resolves model, injects prompt caching, retries, falls back to CLI.
    Raises AIUnavailableError if all paths fail — caller handles graceful degrade."""
    if os.environ.get("AI_NARRATIVE_OFF", "").strip() == "1":
        raise AIUnavailableError("AI disabled via AI_NARRATIVE_OFF=1")

    api_key = _resolve_api_key()
    result: Optional[AIResult] = None

    with _SEMAPHORE:
        if api_key:
            try:
                result = _call_sdk(task, messages, system, api_key, **overrides)
            except AIUnavailableError:
                print(f"[ai_client] SDK failed for '{task}'; falling back to CLI", flush=True)

        if result is None:
            result = _call_cli(task, messages, system)

    _log_call(result, run_id=run_id)
    return result


# ── batch entry point ─────────────────────────────────────────────────────────

def call_batch(
    task: str,
    requests: list[dict],  # each: {"custom_id": str, "messages": list, "system": str|None}
    run_id: Optional[str] = None,
    poll_interval: int = 60,
    timeout: int = 86400,
) -> list[AIResult]:
    """Submit a batch of requests; poll until complete. Falls back to sequential call() if batch unavailable.

    Args:
        requests: list of dicts with keys: custom_id, messages, system (optional)
        poll_interval: seconds between status checks
        timeout: max seconds to wait
    Returns:
        list of AIResult in same order as requests
    """
    api_key = _resolve_api_key()
    if not api_key:
        # No key — fall back to sequential CLI calls
        return [call(task, r["messages"], r.get("system")) for r in requests]

    try:
        import anthropic  # noqa: F401
        client = _make_sdk_client(api_key)
        model = _get_model(task)
        cfg = _load_config().get("tasks", {}).get(task, {})
        max_tokens = cfg.get("max_tokens", 1024)

        batch_requests = [
            {
                "custom_id": r["custom_id"],
                "params": {
                    "model": model,
                    "max_tokens": max_tokens,
                    "messages": r["messages"],
                    **({"system": [{"type": "text", "text": r["system"],
                                    "cache_control": {"type": "ephemeral"}}]}
                       if r.get("system") else {}),
                },
            }
            for r in requests
        ]
        batch = client.beta.messages.batches.create(requests=batch_requests)
        print(f"[ai_client] batch submitted: {batch.id} ({len(requests)} requests)", flush=True)

        elapsed = 0
        while elapsed < timeout:
            time.sleep(poll_interval)
            elapsed += poll_interval
            status = client.beta.messages.batches.retrieve(batch.id)
            print(f"[ai_client] batch {batch.id}: {status.processing_status} "
                  f"({status.request_counts.succeeded}/{len(requests)} done)", flush=True)
            if status.processing_status == "ended":
                break

        results_map = {}
        for item in client.beta.messages.batches.results(batch.id):
            if item.result.type == "succeeded":
                msg = item.result.message
                u = msg.usage
                # Extract text block: if blocks have type attribute, find "text" type;
                # otherwise use first block's text (backward compat with non-thinking calls)
                text_content = next(
                    (b.text.strip() for b in msg.content if getattr(b, "type", None) == "text"),
                    None,
                )
                if text_content is None and msg.content:
                    text_content = msg.content[0].text.strip()
                results_map[item.custom_id] = AIResult(
                    content=text_content or "",
                    model=msg.model, task=task, call_method="sdk",
                    input_tokens=getattr(u, "input_tokens", 0),
                    output_tokens=getattr(u, "output_tokens", 0),
                    cache_creation_tokens=getattr(u, "cache_creation_input_tokens", 0),
                    cache_read_tokens=getattr(u, "cache_read_input_tokens", 0),
                )
            else:
                results_map[item.custom_id] = AIResult(
                    content="", model=model, task=task, call_method="sdk"
                )

        ordered = [results_map.get(r["custom_id"],
                   AIResult("", model, task, "sdk")) for r in requests]
        for r in ordered:
            _log_call(r, run_id=run_id)
        return ordered

    except Exception as exc:
        print(f"[ai_client] batch failed ({exc}); falling back to sequential", flush=True)
        return [call(task, r["messages"], r.get("system"), run_id=run_id) for r in requests]
