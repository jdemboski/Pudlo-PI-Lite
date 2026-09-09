# Pipeline Speedup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut full-refresh pipeline runtime from ~40 min to under 15 min by enabling parallelism, skipping unchanged-data steps, and eliminating redundant work.

**Architecture:** Four independent changes to the existing Python pipeline + orchestrator config. No new dependencies. Each task is independently testable and safe to ship alone.

**Tech Stack:** Python 3.14, SQLite, PowerShell, orchestrator_config.json

**Spec:** This plan is self-contained — derived from direct runtime observation on 2026-09-09.

## Global Constraints

- Python at `C:\Python314\python.exe`
- Reporting root: `C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting`
- All scripts exit 0 on success, 1 on error, 2 on "nothing to do" (pipeline continues on 2)
- Never break existing `--dry-run` or `--force` semantics
- No new pip dependencies

---

## File Map

| File | Change |
|---|---|
| `orchestrator/config/orchestrator_config.json` | Task 1: flip `parallel_waves` to true |
| `JIRA/scripts/jira_pipeline.py` | Task 2: high-water mark filter on input_files |
| `meeting_minutes/scripts/meeting_minutes_ingest.py` | Task 3: early-exit when no new .htm files |
| `run_refresh.ps1` (new) | Task 4: server-first launch script |

---

## Task 1: Enable Parallel Wave Execution

The orchestrator already implements wave-based parallelism via `ThreadPoolExecutor` — it's just disabled by default. Wave 0 includes `jira`, `ss_extract`, and `meeting_minutes_ingest` (no dependencies). Enabling this runs them concurrently.

**Files:**
- Modify: `orchestrator/config/orchestrator_config.json` line 33

- [ ] **Step 1: Enable parallel_waves in config**

In `orchestrator/config/orchestrator_config.json`, change:
```json
"parallel_waves": false
```
to:
```json
"parallel_waves": true
```

- [ ] **Step 2: Verify wave assignment with dry-run**

```powershell
cd "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting"
C:\Python314\python.exe orchestrator/scripts/orchestrator.py `
  --root "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting" `
  --dry-run --no-sentinel 2>&1 | Select-String "wave|step="
```

Expected: `jira`, `ss_extract`, `meeting_minutes_ingest` appear in the same wave (Wave 0). Steps with `depends_on: ["jira"]` appear in Wave 1.

- [ ] **Step 3: Commit**

```powershell
git add orchestrator/config/orchestrator_config.json
git commit -m "perf: enable parallel wave execution in orchestrator"
```

---

## Task 2: JIRA Ingest High-Water Mark

**Problem:** `jira_pipeline.py` calls `os.listdir("Extracts/")` and then SHA-256 hashes every `.csv` file (64 files today) to check for duplicates. This takes 3-5 minutes of pure I/O on every run even when all files are already ingested.

**Fix:** Before the file loop, query `ingest_batch` for the most recent completed `run_ts_utc`. Parse the UTC timestamp embedded in each filename (`_20260909T170352Z.csv`). Skip files whose embedded timestamp predates the high-water mark.

**Files:**
- Modify: `JIRA/scripts/jira_pipeline.py` lines 3286–3292

- [ ] **Step 1: Write the failing test**

Add to `JIRA/tests/test_jira_pipeline_hwm.py` (create file):

```python
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from jira_pipeline import _parse_extract_timestamp, _filter_new_extract_files

def test_parse_extract_timestamp_valid():
    name = "jira_api_sw_bios_defects_daily_20260909T170352Z.csv"
    ts = _parse_extract_timestamp(name)
    assert ts == "20260909T170352Z"

def test_parse_extract_timestamp_no_match():
    assert _parse_extract_timestamp("some_other_file.csv") is None

def test_filter_new_extract_files_filters_old():
    files = [
        "/extracts/jira_api_sw_bios_defects_daily_20260908T120000Z.csv",
        "/extracts/jira_api_sw_bios_defects_daily_20260909T120000Z.csv",
        "/extracts/jira_api_sw_bios_defects_daily_20260909T170000Z.csv",
        "/extracts/no_timestamp_file.csv",
    ]
    # high-water mark: last completed batch was 2026-09-09T13:00:00Z
    result = _filter_new_extract_files(files, hwm_utc="2026-09-09T13:00:00+00:00")
    # should keep: 20260909T170000Z (after hwm) and no_timestamp_file.csv (can't parse → keep)
    # should drop: 20260908T120000Z and 20260909T120000Z (before/at hwm)
    names = [os.path.basename(f) for f in result]
    assert "jira_api_sw_bios_defects_daily_20260909T170000Z.csv" in names
    assert "no_timestamp_file.csv" in names
    assert "jira_api_sw_bios_defects_daily_20260908T120000Z.csv" not in names
    assert "jira_api_sw_bios_defects_daily_20260909T120000Z.csv" not in names

def test_filter_new_extract_files_no_hwm_keeps_all():
    files = [
        "/extracts/jira_api_sw_bios_defects_daily_20260908T120000Z.csv",
        "/extracts/jira_api_sw_bios_defects_daily_20260909T120000Z.csv",
    ]
    result = _filter_new_extract_files(files, hwm_utc=None)
    assert result == files
```

- [ ] **Step 2: Run test to confirm it fails**

```powershell
cd "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA"
C:\Python314\python.exe -m pytest tests/test_jira_pipeline_hwm.py -v
```
Expected: ImportError — `_parse_extract_timestamp` and `_filter_new_extract_files` not defined.

- [ ] **Step 3: Add the two helper functions to jira_pipeline.py**

Find the `sha256_file` function (around line 60) and add these two functions directly after it:

```python
import re as _re
import datetime as _dt

_EXTRACT_TS_RE = _re.compile(r"_(\d{8}T\d{6}Z)\.csv$", _re.IGNORECASE)


def _parse_extract_timestamp(filename: str):
    """Return the embedded UTC stamp string from an extract filename, or None."""
    m = _EXTRACT_TS_RE.search(os.path.basename(filename))
    return m.group(1) if m else None


def _filter_new_extract_files(files: list, hwm_utc: str | None) -> list:
    """Return only files whose embedded timestamp is strictly after hwm_utc.

    Files with no parseable timestamp are always kept (safe default).
    hwm_utc is an ISO-8601 string as stored in ingest_batch.run_ts_utc, or None
    (meaning no prior ingest — keep everything).
    """
    if not hwm_utc:
        return files
    try:
        hwm = _dt.datetime.fromisoformat(hwm_utc)
        if hwm.tzinfo is None:
            hwm = hwm.replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return files  # unparseable hwm — safe default: keep all

    result = []
    for f in files:
        ts_str = _parse_extract_timestamp(f)
        if ts_str is None:
            result.append(f)  # can't parse → keep
            continue
        try:
            ts = _dt.datetime.strptime(ts_str, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=_dt.timezone.utc
            )
            if ts > hwm:
                result.append(f)
        except ValueError:
            result.append(f)  # can't parse → keep
    return result
```

- [ ] **Step 4: Wire the filter into the ingest file-scan block**

In `jira_pipeline.py` around line 3286, find this block:

```python
    extracts_dir = os.path.join(root, "Extracts")
    input_files = [
        os.path.join(extracts_dir, name)
        for name in os.listdir(extracts_dir)
        if name.lower().endswith(".csv")
    ]
    input_files.sort()
```

Replace with:

```python
    extracts_dir = os.path.join(root, "Extracts")
    input_files = [
        os.path.join(extracts_dir, name)
        for name in os.listdir(extracts_dir)
        if name.lower().endswith(".csv")
    ]
    input_files.sort()

    # High-water mark: skip files already ingested in a prior completed batch.
    # Query the DB for the last completed run_ts_utc; files with an embedded
    # timestamp at or before that mark are guaranteed duplicates.
    if operation_mode == "ingest" and not getattr(args, "allow_duplicate_hash", False):
        _hwm = None
        _db_path = get_db_path(root)
        if os.path.exists(_db_path):
            try:
                _hwm_conn = sqlite3.connect(_db_path)
                try:
                    _row = _hwm_conn.execute(
                        """
                        SELECT run_ts_utc FROM ingest_batch
                        WHERE client = ? AND account = ? AND status = 'completed'
                          AND mode IN ('ingest', 'reprocess')
                        ORDER BY batch_id DESC LIMIT 1
                        """,
                        (client, account),
                    ).fetchone()
                    _hwm = _row[0] if _row else None
                finally:
                    _hwm_conn.close()
            except Exception:
                pass  # DB unreadable — safe default: keep all files
        before_count = len(input_files)
        input_files = _filter_new_extract_files(input_files, _hwm)
        skipped = before_count - len(input_files)
        if skipped:
            print(
                f"[jira_pipeline] High-water mark ({_hwm}): skipped {skipped} already-ingested "
                f"file(s), processing {len(input_files)} new file(s).",
                flush=True,
            )
```

- [ ] **Step 5: Run tests to confirm they pass**

```powershell
cd "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA"
C:\Python314\python.exe -m pytest tests/test_jira_pipeline_hwm.py -v
```
Expected: 4 PASSED.

- [ ] **Step 6: Smoke-test against the live Extracts folder**

```powershell
cd "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting"
C:\Python314\python.exe JIRA/scripts/jira_pipeline.py `
  --root "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA" `
  --config "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\JIRA\config\profiles\jira_pipeline_config_sw_bios.json" `
  --client SW --account BIOS --mode ingest 2>&1 | Select-String "High-water|skipped|processing|duplicate_skipped" | Select-Object -First 10
```

Expected: log line showing `skipped N already-ingested file(s), processing M new file(s)` where N ≈ 60 and M ≈ 4 (today's fresh extract files only).

- [ ] **Step 7: Commit**

```powershell
git add JIRA/scripts/jira_pipeline.py JIRA/tests/test_jira_pipeline_hwm.py
git commit -m "perf(jira): high-water mark filter — skip already-ingested extract files"
```

---

## Task 3: Meeting Minutes Skip Gate

**Problem:** Meeting minutes ingest runs on every pipeline execution. It parses 57 sessions and upserts 0 — wasted I/O. Today it ran twice and consumed ~2 min total.

**Fix:** At startup, compare the mtime of the newest `.htm` file in `inputs/` against the `generated_at` timestamp in the orchestrator's `meeting_minutes_ingest_manifest.json`. If no `.htm` is newer, print "nothing to do" and exit 0.

**Files:**
- Modify: `meeting_minutes/scripts/meeting_minutes_ingest.py` (near the top of `main()`)
- Reference: `orchestrator/manifests/meeting_minutes_ingest_manifest.json` for last-run timestamp

- [ ] **Step 1: Write the failing test**

Create `meeting_minutes/tests/test_mm_skip_gate.py`:

```python
import sys, os, json, tempfile, pathlib, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from meeting_minutes_ingest import _has_new_htm_files

def test_no_htm_files_returns_false(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"generated_at": "2026-09-08T20:00:00Z"}))
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    assert _has_new_htm_files(str(inputs), str(manifest)) is False

def test_htm_newer_than_manifest_returns_true(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    htm = inputs / "meeting.htm"
    htm.write_text("<html/>")
    # manifest timestamp is in the past
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"generated_at": "2020-01-01T00:00:00Z"}))
    assert _has_new_htm_files(str(inputs), str(manifest)) is True

def test_htm_older_than_manifest_returns_false(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    htm = inputs / "old_meeting.htm"
    htm.write_text("<html/>")
    # set mtime to the past
    old_time = 1000000.0
    os.utime(str(htm), (old_time, old_time))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"generated_at": "2026-09-09T00:00:00Z"}))
    assert _has_new_htm_files(str(inputs), str(manifest)) is False

def test_no_manifest_returns_true(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "meeting.htm").write_text("<html/>")
    assert _has_new_htm_files(str(inputs), str(tmp_path / "nonexistent.json")) is True
```

- [ ] **Step 2: Run test to confirm it fails**

```powershell
cd "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\meeting_minutes"
C:\Python314\python.exe -m pytest tests/test_mm_skip_gate.py -v
```
Expected: ImportError — `_has_new_htm_files` not defined.

- [ ] **Step 3: Add the helper function to meeting_minutes_ingest.py**

Find the imports block at the top of `meeting_minutes/scripts/meeting_minutes_ingest.py`. Add after the existing imports:

```python
import datetime as _dt_gate


def _has_new_htm_files(inputs_dir: str, manifest_path: str) -> bool:
    """Return True if any .htm/.html in inputs_dir is newer than the last manifest run.

    Returns True (run the ingest) when:
    - No manifest exists (first run)
    - No .htm files exist but manifest is missing (nothing to ingest — handled upstream)
    - Any .htm mtime > manifest generated_at
    Returns False (skip) when all .htm files predate the last successful ingest.
    """
    if not os.path.exists(manifest_path):
        return True  # first run — always proceed

    try:
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        generated_at_str = manifest.get("generated_at", "")
        last_run = _dt_gate.datetime.fromisoformat(
            generated_at_str.replace("Z", "+00:00")
        )
    except Exception:
        return True  # unreadable manifest — safe default

    htm_files = [
        f for f in pathlib.Path(inputs_dir).iterdir()
        if f.suffix.lower() in (".htm", ".html")
    ]
    if not htm_files:
        return False  # no inputs at all — nothing to do

    newest_mtime = max(f.stat().st_mtime for f in htm_files)
    newest_dt = _dt_gate.datetime.fromtimestamp(newest_mtime, tz=_dt_gate.timezone.utc)
    return newest_dt > last_run
```

Also add `import json` and `import pathlib` to imports if not already present (search the top of the file first).

- [ ] **Step 4: Wire the gate into main()**

In `meeting_minutes_ingest.py`, find the `main()` function. After the `mm_root` and `inputs_dir` are resolved (where `inputs_dir` is set), add:

```python
    manifest_path = os.path.join(
        root, "orchestrator", "manifests", "meeting_minutes_ingest_manifest.json"
    )
    if not getattr(args, "force", False) and not _has_new_htm_files(str(inputs_dir), manifest_path):
        print(
            f"[{SCRIPT_NAME}] No new .htm files since last ingest — skipping (use --force to override).",
            flush=True,
        )
        return 0
```

- [ ] **Step 5: Run tests to confirm they pass**

```powershell
cd "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\meeting_minutes"
C:\Python314\python.exe -m pytest tests/test_mm_skip_gate.py -v
```
Expected: 4 PASSED.

- [ ] **Step 6: Smoke-test the gate**

```powershell
cd "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting"
C:\Python314\python.exe meeting_minutes/scripts/meeting_minutes_ingest.py `
  --root "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\meeting_minutes" 2>&1
```
Expected (when no new .htm files): `No new .htm files since last ingest — skipping` in under 1 second.

- [ ] **Step 7: Commit**

```powershell
git add meeting_minutes/scripts/meeting_minutes_ingest.py meeting_minutes/tests/test_mm_skip_gate.py
git commit -m "perf(meeting-minutes): skip ingest when no new .htm files"
```

---

## Task 4: Server-First Launch Script + Remove Redundant Post-Pipeline Calls

**Problem:** Our manual run sequence does:
1. Orchestrator (which already runs `exec_report --narrative` and `structural_findings` internally via the config)
2. THEN manually runs `exec_report --narrative` again
3. THEN `release_hub --narrative` again
4. THEN `structural_findings` again
5. THEN starts the server

This means the server isn't up until 40+ min in, and the AI narrative steps run twice.

**Fix:** Create `Reporting/run_refresh.ps1` that:
1. Runs the orchestrator (which handles everything including narrative)
2. Immediately starts the server
3. Runs `release_hub --narrative` in background if not already in orchestrator

**Verify first:** Check whether `release_hub` has `--narrative` in orchestrator config args. If yes, nothing extra needed. If no, add it.

**Files:**
- Create: `Reporting/run_refresh.ps1`
- Possibly modify: `orchestrator/config/orchestrator_config.json` (release_hub args)

- [ ] **Step 1: Check release_hub args in orchestrator config**

```powershell
Select-String "release_hub" "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\orchestrator\config\orchestrator_config.json" -Context 5
```

If `release_hub` step does NOT have `--narrative` in its `args`, add it to the config:
```json
"args": ["--root", "{{REPORTING_ROOT}}", "--narrative"]
```

- [ ] **Step 2: Create run_refresh.ps1**

Create `C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting\run_refresh.ps1`:

```powershell
<#
.SYNOPSIS
    Full platform refresh: pipeline → server up → done.
    Narrative AI is handled inside the orchestrator (exec_report + release_hub --narrative).
.PARAMETER Port
    Port for the platform server. Default 8427.
.PARAMETER Skip
    Comma-separated step IDs to skip (passed to --skip).
.PARAMETER NoBrowser
    Suppress browser launch.
#>
param(
    [int]$Port = 8427,
    [string]$Skip = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$Python = "C:\Python314\python.exe"

Set-Location $Root

# Kill any existing server on this port
$existing = Get-WmiObject Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*platform_server*" -and $_.CommandLine -like "*$Port*" }
if ($existing) {
    $existing | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Write-Host "[run_refresh] Killed existing server on port $Port."
}

# Build orchestrator args
$orchArgs = @(
    "orchestrator/scripts/orchestrator.py",
    "--root", $Root,
    "--no-gate",
    "--continue-on-error",
    "--no-diag"
)
if ($Skip) { $orchArgs += "--skip", $Skip }

Write-Host "[run_refresh] Starting pipeline..."
$sw = [System.Diagnostics.Stopwatch]::StartNew()
& $Python @orchArgs
$sw.Stop()
Write-Host "[run_refresh] Pipeline complete in $([math]::Round($sw.Elapsed.TotalMinutes, 1)) min."

# Start server
$serverArgs = @("platform_server.py", "--root", ".", "--port", $Port, "--no-browser")
Write-Host "[run_refresh] Starting server on port $Port..."
Start-Process -FilePath $Python -ArgumentList $serverArgs -WorkingDirectory $Root -WindowStyle Hidden

Start-Sleep 2
Write-Host "[run_refresh] Server up → http://localhost:$Port"

if (-not $NoBrowser) {
    Start-Process "http://localhost:$Port"
}
```

- [ ] **Step 3: Test the script dry-run**

```powershell
cd "C:\Users\bpudlo\OneDrive - Deloitte (O365D)\Documents\PI_Enablement_Lite\Reporting"
.\run_refresh.ps1 -Port 8427 -NoBrowser 2>&1 | Select-Object -First 5
```
Expected: sentinel passes, first step starts, no errors.

- [ ] **Step 4: Commit**

```powershell
git add run_refresh.ps1
# also add orchestrator config if release_hub args were updated
git commit -m "perf: run_refresh.ps1 — single-command refresh, server up after pipeline"
```

---

## Self-Review

**Spec coverage:**
- ✅ Parallel waves: Task 1
- ✅ JIRA high-water mark: Task 2
- ✅ Meeting minutes skip gate: Task 3
- ✅ Remove redundant post-pipeline calls: Task 4
- ✅ Structural findings double-run: handled by Task 4 (pipeline already runs it at order 22; we stopped running it manually)
- ✅ Server-first: Task 4 (`run_refresh.ps1` starts server immediately after orchestrator)

**Expected time savings:**
| Step | Before | After |
|---|---|---|
| Wave 0 (jira + ss_extract + mm_ingest) | sequential ~10 min | parallel ~4 min |
| JIRA file scan (64 files → 4 new) | ~4 min | <10 sec |
| Meeting minutes (when unchanged) | ~2 min | <1 sec |
| Redundant post-pipeline AI calls | ~8 min | 0 (pipeline handles it) |
| **Total estimate** | **~40 min** | **~15 min** |
