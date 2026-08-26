"""
validate_intelligence.py — Fact-checks intelligence_latest.json against the DB
================================================================================
Every claim Claude Code writes into intelligence_latest.json (JIRA keys,
release names, headline numbers) gets cross-checked against the live
database before the file is trusted by the UI. This exists because the
Intelligence page has shipped fabricated/stale numbers twice: once from a
mislabeled DB field, once from narrative text that went stale between
regenerations.

What it checks
---------------
1. Every JIRA-style key mentioned in headline/findings/actions/narratives
   (e.g. BDEV-52155) actually exists in issue_current.
2. Every `release` field on a finding matches a real ipp_release in
   release_mapping.
3. Within each finding/action/narrative field, flags a sentence that
   substantially repeats the content words of an earlier sentence in the
   same field — this is what "slop" padding actually looks like (a second
   sentence restating the first in fancier words) rather than "any long
   sentence with no digit in it," which flagged good analytical writing
   too. Still a heuristic warning, not a hard failure.
4. Numeric claims in a finding's `metric` field are cross-checked against
   live DB-derived counts for that release.
5. A finding's `issue_filter.q` search term must still appear in that
   finding's own title/body/metric — catches the case where a finding gets
   rewritten (new bottleneck, new person, new theme) but the issue_filter
   underneath it is left pointing at the old subject. The filter still
   "works" (valid query, real results) — it's just silently wrong.

Exit codes
----------
    0  clean — no hard failures (warnings may still print)
    1  could not load the file / DB
    2  hard failure — a referenced JIRA key or release does not exist
       (the file is making claims that are not real; do not trust it)

Usage
-----
    python exec_report/scripts/validate_intelligence.py --root .
    python exec_report/scripts/validate_intelligence.py --root . --strict
        (--strict also fails on filler-sentence warnings)
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

_INTELLIGENCE_REL = "exec_report/outputs/payloads/intelligence_latest.json"
_DB_REL = "shared/db/reporting.db"

_KEY_RE = re.compile(r"\b([A-Z]{2,10}-\d{3,6})\b")
_DIGIT_RE = re.compile(r"\d")


def _find_root(start: str = ".") -> Path:
    p = Path(start).resolve()
    for candidate in [p, *p.parents]:
        if (candidate / "run_pipeline.ps1").exists():
            return candidate
    return p


def _all_text(intel: dict) -> list[tuple[str, str]]:
    """Return (location, text) pairs for every prose field worth checking."""
    out: list[tuple[str, str]] = []
    if intel.get("headline"):
        out.append(("headline", intel["headline"]))
    for f in intel.get("key_findings", []):
        fid = f.get("id", "?")
        for field in ("title", "body", "metric", "action"):
            if f.get(field):
                out.append((f"finding[{fid}].{field}", f[field]))
        for i, ev in enumerate(f.get("evidence_items", [])):
            text = " ".join(str(ev.get(k, "")) for k in ("key", "label", "detail"))
            if text.strip():
                out.append((f"finding[{fid}].evidence_items[{i}]", text))
    for a in intel.get("recommended_actions", []):
        if a.get("action"):
            out.append((f"action[{a.get('priority','?')}]", a["action"]))
    for name, text in (intel.get("release_narratives") or {}).items():
        out.append((f"narrative[{name}]", text))
    for k, v in (intel.get("kpi_context") or {}).items():
        out.append((f"kpi_context.{k}", v))
    for i, item in enumerate(intel.get("key_things_to_know", [])):
        if item.get("text"):
            out.append((f"key_things_to_know[{i}]", item["text"]))
    return out


def _extract_keys(text: str) -> set[str]:
    return set(_KEY_RE.findall(text))


_FUNNEL_STAGE_MAP = {
    "Backlog": "backlog", "New": "backlog", "To Do": "backlog",
    "Refinement": "backlog", "Analysis": "backlog", "Plan": "backlog",
    "In Progress": "in_progress", "Ready for Development": "in_progress",
    "Assessment": "in_progress", "Review": "in_progress",
    "Workstream Review": "in_progress", "Endorser Review": "in_progress",
    "Ready for SIT": "sit", "SIT Testing": "sit",
    "UAT Testing": "uat", "Test": "uat",
    "Done": "done", "Done / Change Implemented": "done",
}  # kept in sync with platform_server.py's _FUNNEL_STAGE_MAP by hand


def _funnel_numbers_for_release(conn: sqlite3.Connection, release: str) -> set[int]:
    """All whole numbers derivable from real DB data for one release — the
    set any honest numeric claim about that release's features should draw
    from (per-status counts, per-bucket totals, and the release total)."""
    nums: set[int] = set()
    try:
        rows = conn.execute("""
            SELECT ifv.status, COUNT(*) AS n
            FROM issue_fix_version ifv
            JOIN release_mapping rm ON rm.jira_fix_version = ifv.fix_version_name
            WHERE ifv.issue_type = 'Feature' AND rm.ipp_release = ?
              AND ifv.client = 'SW' AND ifv.account = 'BIOS'
            GROUP BY ifv.status
        """, (release,)).fetchall()
    except Exception:
        return nums
    total = 0
    buckets: dict = {}
    for r in rows:
        bucket = _FUNNEL_STAGE_MAP.get(r["status"], "other")
        buckets[bucket] = buckets.get(bucket, 0) + r["n"]
        nums.add(r["n"])
        total += r["n"]
    for v in buckets.values():
        nums.add(v)
    nums.add(total)
    # Common derived phrasings: "N open" (= total - done), "N in late-stage"
    # (= sit + uat combined, matching the older pressure-table definition)
    done = buckets.get("done", 0)
    nums.add(total - done)
    nums.add(buckets.get("sit", 0) + buckets.get("uat", 0))
    return nums


def _ipp_numbers_for_release(conn: sqlite3.Connection, release: str) -> set[int]:
    """All whole numbers derivable from real IPP milestone data (Smartsheet)
    for one release — many findings cite milestone/owner counts, not JIRA
    feature counts, so these need their own source of truth."""
    nums: set[int] = set()
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM ss_ipp_row_current WHERE release = ?", (release,)
        ).fetchone()[0]
        nums.add(total)
        late = conn.execute(
            "SELECT COUNT(*) FROM ss_ipp_row_current WHERE release = ? AND flags LIKE '%late%'",
            (release,)
        ).fetchone()[0]
        nums.add(late)
        owner_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM ss_ipp_row_current WHERE release = ? "
            "GROUP BY activity_owner ORDER BY n DESC LIMIT 5",
            (release,)
        ).fetchall()
        for r in owner_rows:
            nums.add(r[0])
        # Same grouping, but restricted to overdue/late rows — this is what
        # concentration findings about *overdue* milestones actually cite
        # (e.g. "Andria Adya: 21 overdue"), not raw per-owner row totals.
        late_owner_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM ss_ipp_row_current WHERE release = ? AND flags LIKE '%late%' "
            "GROUP BY activity_owner ORDER BY n DESC LIMIT 5",
            (release,)
        ).fetchall()
        for r in late_owner_rows:
            nums.add(r[0])
    except Exception:
        pass
    return nums


def _percent_numbers_for_release(conn: sqlite3.Connection, release: str) -> set[int]:
    """Rounded percentage figures (delivery %, planning %) a claim could
    legitimately cite for this release, e.g. '72.8% delivered'."""
    nums: set[int] = set()
    try:
        row = conn.execute(
            "SELECT ipp_completion_pct, jira_done_pct FROM cross_source_qualification "
            "WHERE ipp_release = ? AND run_ts = (SELECT MAX(run_ts) FROM cross_source_qualification)",
            (release,)
        ).fetchone()
        if row:
            for v in row:
                if v is not None:
                    nums.add(round(v))
        row2 = conn.execute(
            "SELECT features_done_pct FROM cs_jira_release_pressure "
            "WHERE ipp_release = ? AND run_ts = (SELECT MAX(run_ts) FROM cs_jira_release_pressure)",
            (release,)
        ).fetchone()
        if row2 and row2[0] is not None:
            nums.add(round(row2[0]))
    except Exception:
        pass
    return nums


_YEAR_RE = re.compile(r"^20\d{2}$")


def _extract_numbers(text: str) -> set[int]:
    """Whole numbers mentioned in text. Decimals (e.g. '72.8%') are rounded
    to one int, not split into two spurious ones ('72' and '8'). Bare
    4-digit numbers that look like calendar years (2020-2099, as in
    'October 2026') are excluded — they're never a count being claimed."""
    nums: set[int] = set()
    for m in re.findall(r"\b\d{1,5}(?:\.\d+)?\b", text):
        if _YEAR_RE.match(m):
            continue
        nums.add(round(float(m)))
    return nums


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "this", "that", "these", "those", "and", "or", "but", "not", "no",
    "to", "of", "in", "on", "at", "for", "with", "by", "from", "as",
    "it", "its", "they", "them", "their", "will", "would", "can", "could",
    "has", "have", "had", "than", "then", "so", "if", "any", "all",
    "which", "who", "what", "when", "where", "one", "two", "regardless",
}


def _content_words(sentence: str) -> set[str]:
    words = re.findall(r"[a-zA-Z]{3,}", sentence.lower())
    return {w for w in words if w not in _STOPWORDS}


def _redundant_pairs(text: str) -> list[tuple[str, str, float]]:
    """Within one text field, find sentence pairs that share most of their
    content words — a second sentence restating the first, not adding a
    new fact. Returns (earlier, later, overlap_ratio) for flagged pairs."""
    sents = _sentences(text)
    flagged = []
    for i in range(len(sents)):
        words_i = _content_words(sents[i])
        if len(words_i) < 5:
            continue
        for j in range(i + 1, len(sents)):
            words_j = _content_words(sents[j])
            if len(words_j) < 5:
                continue
            overlap = len(words_i & words_j) / max(1, min(len(words_i), len(words_j)))
            if overlap >= 0.45:
                flagged.append((sents[i], sents[j], overlap))
    return flagged


def validate(root: Path, strict: bool = False) -> int:
    intel_path = root / _INTELLIGENCE_REL
    if not intel_path.exists():
        print(f"[validate_intelligence] ERROR: not found: {intel_path}")
        return 1
    intel = json.loads(intel_path.read_text(encoding="utf-8"))

    db_path = root / _DB_REL
    if not db_path.exists():
        print(f"[validate_intelligence] ERROR: DB not found: {db_path}")
        return 1
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    real_keys = {r[0] for r in conn.execute(
        "SELECT issue_key FROM issue_current WHERE client='SW' AND account='BIOS'"
    ).fetchall()}
    real_releases = {r[0] for r in conn.execute(
        "SELECT ipp_release FROM release_mapping"
    ).fetchall()}

    hard_failures: list[str] = []
    warnings: list[str] = []

    text_fields = _all_text(intel)

    # 1. JIRA key existence
    for loc, text in text_fields:
        for key in _extract_keys(text):
            if key not in real_keys:
                hard_failures.append(f"{loc}: references {key}, which does not exist in issue_current")

    # 2. Release name validity
    for f in intel.get("key_findings", []):
        rel = f.get("release")
        if rel and rel not in real_releases:
            hard_failures.append(f"finding[{f.get('id','?')}].release: '{rel}' is not a known ipp_release")
    for name in (intel.get("release_narratives") or {}):
        if name not in real_releases:
            warnings.append(f"release_narratives['{name}']: not a known ipp_release (ok if intentionally a rollup label)")

    # 3. Redundant-sentence heuristic (the actual shape of "slop" padding)
    for loc, text in text_fields:
        for earlier, later, overlap in _redundant_pairs(text):
            warnings.append(
                f"{loc}: sentence restates an earlier one ({overlap:.0%} content overlap) — "
                f"consider cutting: \"{later[:110]}\""
            )

    # 4. Numeric claims vs. live data — this is the exact bug class that
    #    shipped twice: a chart or a sentence citing a number that the
    #    current DB does not back up for that release.
    for f in intel.get("key_findings", []):
        rel = f.get("release")
        metric = f.get("metric")
        if not rel or not metric or rel not in real_releases:
            continue
        claimed = _extract_numbers(metric)
        claimed = {n for n in claimed if n >= 2}  # skip trivial 0/1 noise
        if not claimed:
            continue
        real_nums = (_funnel_numbers_for_release(conn, rel)
                     | _ipp_numbers_for_release(conn, rel)
                     | _percent_numbers_for_release(conn, rel))
        # Percentages can be off by rounding; allow ±1 tolerance too.
        real_nums |= {n + 1 for n in real_nums} | {n - 1 for n in real_nums}
        if real_nums and not (claimed & real_nums):
            warnings.append(
                f"finding[{f.get('id','?')}].metric: numbers {sorted(claimed)} do not match any "
                f"current feature/milestone count for '{rel}' {sorted(real_nums)} — "
                f"verify this wasn't written from stale data, or that it's a legitimate cross-release sum"
            )

    # 5. issue_filter staleness — a filter's search term should still appear
    #    somewhere in its own finding's text. This is the failure mode that
    #    matters most for issue_filter specifically: the filter keeps working
    #    (it's a valid, live query) but silently points at the wrong subject
    #    once the finding above it has been rewritten to be about something
    #    else. A hard-coded query never announces that it went stale.
    for f in intel.get("key_findings", []):
        filt = f.get("issue_filter")
        if not filt:
            continue  # no issue_filter is a legitimate choice (e.g. milestone-only findings) — not flagged
        q = filt.get("q")
        if q:
            haystack = " ".join([f.get("title", ""), f.get("body", ""), f.get("metric", "")]).lower()
            if q.lower() not in haystack:
                warnings.append(
                    f"finding[{f.get('id','?')}].issue_filter.q: searches for '{q}', but that term does not "
                    f"appear anywhere in this finding's own title/body/metric — likely left over from a "
                    f"previous version of this finding and now pointing at the wrong subject"
                )

    conn.close()

    print(f"[validate_intelligence] Checked {len(text_fields)} text fields, "
          f"{sum(len(_extract_keys(t)) for _,t in text_fields)} key references, "
          f"{len(intel.get('key_findings',[]))} findings.")

    if hard_failures:
        print(f"\n[validate_intelligence] {len(hard_failures)} HARD FAILURE(S):")
        for h in hard_failures:
            print(f"  ✗ {h}")

    if warnings:
        print(f"\n[validate_intelligence] {len(warnings)} warning(s):")
        for w in warnings:
            print(f"  ⚠ {w}")

    if hard_failures:
        print("\n[validate_intelligence] FAILED — file makes claims that are not real. Do not ship.")
        return 2
    if warnings and strict:
        print("\n[validate_intelligence] FAILED (--strict) — warnings present.")
        return 2
    print("\n[validate_intelligence] OK" + (" (with warnings above)" if warnings else ""))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=".")
    ap.add_argument("--strict", action="store_true", help="also fail on warnings")
    args = ap.parse_args()
    root = _find_root(args.root)
    return validate(root, strict=args.strict)


if __name__ == "__main__":
    sys.exit(main())
