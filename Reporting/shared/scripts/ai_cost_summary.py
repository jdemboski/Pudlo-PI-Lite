"""Generates AI cost summary HTML report and JSON for platform hub."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _find_root(start: Path) -> Path:
    for p in [start, start.parent, start.parent.parent]:
        if (p / "shared" / "db" / "reporting.db").exists():
            return p
    raise FileNotFoundError("Cannot find Reporting root")


def _query_summary(conn, days: int = 30) -> dict:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = conn.execute("""
        SELECT task, model, call_method, input_tokens, output_tokens,
               cache_creation_tokens, cache_read_tokens, estimated_cost_usd,
               run_id, created_at
        FROM ai_cost_log WHERE created_at >= ?
        ORDER BY created_at DESC
    """, (cutoff,)).fetchall()
    cols = ["task", "model", "call_method", "input_tokens", "output_tokens",
            "cache_creation_tokens", "cache_read_tokens", "cost", "run_id", "created_at"]
    return [dict(zip(cols, r)) for r in rows]


def _build_summary(rows: list, ceiling: float) -> dict:
    if not rows:
        return {"total_cost": 0.0, "cache_hit_rate": 0.0, "fallback_count": 0,
                "ceiling_usd": ceiling, "ceiling_status": "green",
                "projected_monthly_usd": 0.0, "by_task": {}, "fallback_steps": []}
    total = sum(r["cost"] for r in rows)
    cache_reads = sum(r["cache_read_tokens"] for r in rows)
    total_input = sum(r["input_tokens"] + r["cache_creation_tokens"] + r["cache_read_tokens"] for r in rows)
    cache_hit_rate = cache_reads / total_input if total_input else 0.0
    fallbacks = [r for r in rows if r["call_method"] == "cli_fallback"]
    by_task: dict = {}
    for r in rows:
        by_task.setdefault(r["task"], {"cost": 0.0, "calls": 0})
        by_task[r["task"]]["cost"] += r["cost"]
        by_task[r["task"]]["calls"] += 1
    # Project monthly from actual days spanned
    if len(rows) >= 2:
        first = datetime.fromisoformat(rows[-1]["created_at"].replace("Z", ""))
        last = datetime.fromisoformat(rows[0]["created_at"].replace("Z", ""))
        days_spanned = max((last - first).days, 1)
        projected = total / days_spanned * 30
    else:
        projected = total * 30
    pct = projected / ceiling if ceiling else 0
    status = "red" if pct >= 1.0 else "amber" if pct >= 0.75 else "green"
    return {
        "total_cost": round(total, 4),
        "cache_hit_rate": round(cache_hit_rate, 3),
        "fallback_count": len(fallbacks),
        "fallback_steps": list({r["task"] for r in fallbacks}),
        "ceiling_usd": ceiling,
        "ceiling_status": status,
        "projected_monthly_usd": round(projected, 2),
        "by_task": by_task,
    }


def _last_run_summary(conn) -> dict:
    run_id = conn.execute(
        "SELECT run_id FROM ai_cost_log WHERE run_id IS NOT NULL ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    if not run_id:
        return {"total_cost": 0.0, "calls": 0, "fallback_count": 0, "fallback_steps": []}
    rows = conn.execute(
        "SELECT task, call_method, estimated_cost_usd FROM ai_cost_log WHERE run_id=?",
        (run_id[0],)
    ).fetchall()
    fallbacks = [r[0] for r in rows if r[1] == "cli_fallback"]
    return {
        "run_id": run_id[0],
        "total_cost": round(sum(r[2] for r in rows), 6),
        "calls": len(rows),
        "fallback_count": len(fallbacks),
        "fallback_steps": fallbacks,
    }


def _write_html(payload: dict, out: Path, sd) -> None:
    status_color = {
        "green": "var(--pi-success)", "amber": "var(--pi-warning)", "red": "var(--pi-danger)"
    }.get(payload.get("ceiling_status", "green"), "var(--pi-success)")
    by_task_rows = "".join(
        f"<tr><td>{t}</td><td>{d['calls']}</td><td>${d['cost']:.4f}</td></tr>"
        for t, d in sorted(payload.get("by_task", {}).items(),
                           key=lambda x: x[1]["cost"], reverse=True)
    )
    fallback_badge = ""
    if payload.get("fallback_count", 0):
        steps = ", ".join(payload.get("fallback_steps", []))
        fallback_badge = f'<span class="pi-badge pi-badge-warning">CLI fallback used: {steps}</span>'
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
{sd.head_block(title="AI Cost Summary")}
</head>
<body>
<header class="pi-header">
  <span class="pi-header__title">AI Cost Summary</span>
  <span style="color:{status_color};font-weight:700;">
    ${payload['projected_monthly_usd']:.2f}/mo projected
    vs ${payload['ceiling_usd']} ceiling
  </span>
</header>
<main style="padding:var(--sp-5)">
  {fallback_badge}
  <div class="pi-grid pi-grid--3" style="margin-top:var(--sp-4)">
    <div class="pi-card">
      <div class="pi-card__label">Last Run Cost</div>
      <div class="pi-card__value">${payload['last_run'].get('total_cost', 0):.6f}</div>
      <div class="pi-card__sub">{payload['last_run'].get('calls', 0)} calls</div>
    </div>
    <div class="pi-card">
      <div class="pi-card__label">Cache Hit Rate (30d)</div>
      <div class="pi-card__value">{payload['cache_hit_rate']:.1%}</div>
    </div>
    <div class="pi-card">
      <div class="pi-card__label">30-Day Spend</div>
      <div class="pi-card__value">${payload['total_cost']:.4f}</div>
    </div>
  </div>
  <section style="margin-top:var(--sp-5)">
    <h2>Cost by Task (30 days)</h2>
    <table class="pi-table">
      <thead><tr><th>Task</th><th>Calls</th><th>Cost</th></tr></thead>
      <tbody>{by_task_rows}</tbody>
    </table>
  </section>
</main>
</body></html>"""
    out.write_text(html, encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    sys.path.insert(0, str(Path(__file__).parent))
    import shared_design  # noqa: E402
    import shared_lib  # noqa: E402

    root = _find_root(Path(args.root).resolve())
    cfg_path = root / "shared" / "config" / "ai_models.json"
    ceiling = json.loads(cfg_path.read_text()).get("monthly_budget_usd", 75)

    conn = shared_lib.open_db(str(root / "shared" / "db" / "reporting.db"))
    rows_30d = _query_summary(conn, days=30)
    summary = _build_summary(rows_30d, ceiling)
    last_run = _last_run_summary(conn)
    conn.close()

    generated_at = shared_lib.utc_now().isoformat()
    payload = {"last_run": last_run, **summary, "generated_at": generated_at}

    out_dir = root / "shared" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)

    if not args.dry_run:
        (out_dir / "ai_cost_summary.json").write_text(json.dumps(payload, indent=2))
        _write_html(payload, out_dir / "ai_cost_summary.html", shared_design)
        print(f"[ai_cost_summary] written to {out_dir}", flush=True)
    else:
        print(f"[ai_cost_summary] dry-run — projected ${payload['projected_monthly_usd']}/mo, "
              f"cache hit rate {payload['cache_hit_rate']:.1%}", flush=True)

    status = payload.get("ceiling_status", "green")
    if status == "red":
        print(
            f"[ai_cost_summary] SIGNAL: projected ${payload['projected_monthly_usd']:.2f}/mo "
            f"exceeds ${ceiling} ceiling",
            flush=True,
        )
        return 2
    if status == "amber":
        print(
            f"[ai_cost_summary] WARNING: projected ${payload['projected_monthly_usd']:.2f}/mo "
            f"approaching ${ceiling} ceiling",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
