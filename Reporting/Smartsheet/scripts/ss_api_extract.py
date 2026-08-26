"""ss_api_extract.py — Smartsheet REST API connector for PI Enablement Lite.

Pulls a Smartsheet sheet (full or incremental), writes a timestamped CSV
extract, and emits a run manifest.  Mirrors the structure of jira_api_extract.py.

Usage
-----
    python ss_api_extract.py --root <Reporting/Smartsheet> [--run-type full|incremental]

Environment variables (set in engagements/<name>/.env or shell):
    SMARTSHEET_API_TOKEN   Personal access token from Smartsheet Settings → API Access
    SMARTSHEET_SHEET_ID    Numeric sheet ID (from sheet URL or File → Properties)

The sheet ID can also be supplied via the config's sheet.sheet_id field as a
fallback when the env var is not set.
"""

import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.request

# ---------------------------------------------------------------------------
# Path setup — same pattern as jira_shared.py / ss_shared.py
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)  # ensure ss_shared is importable

from ss_shared import (  # noqa: E402
    load_ss_config,
    safe_token,
    utc_now,
    utc_stamp,
    write_json,
)

# Sentinel import — optional; fingerprint writing is best-effort
try:
    _SENTINEL_DIR = os.path.dirname(os.path.abspath(__file__))
    import sys as _sys
    if _SENTINEL_DIR not in _sys.path:
        _sys.path.insert(0, _SENTINEL_DIR)
    from ss_schema_sentinel import compute_fingerprint as _compute_fingerprint
    _HAS_SENTINEL = True
except ImportError:
    _HAS_SENTINEL = False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SS_API_BASE = "https://api.smartsheet.com/2.0"
_DEFAULT_PAGE_SIZE = 500   # rows per page (Smartsheet max is 500)

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def make_auth_header(api_cfg: dict) -> str:
    """Return a Bearer auth header from the configured env var."""
    token_env = api_cfg.get("token_env_var", "SMARTSHEET_API_TOKEN")
    token = os.environ.get(token_env, "").strip()
    if not token:
        raise RuntimeError(
            f"Missing Smartsheet API token.  Set the '{token_env}' environment variable."
        )
    return f"Bearer {token}"


def resolve_sheet_id(sheet_cfg: dict) -> str:
    """Resolve the sheet ID from env var (preferred) or config fallback."""
    id_env = sheet_cfg.get("sheet_id_env_var", "SMARTSHEET_SHEET_ID")
    sheet_id = os.environ.get(id_env, "").strip()
    if not sheet_id:
        sheet_id = str(sheet_cfg.get("sheet_id", "")).strip()
    if not sheet_id:
        raise RuntimeError(
            f"Sheet ID not found.  Set the '{id_env}' env var or add 'sheet_id' "
            f"to the config's sheet section."
        )
    return sheet_id


# ---------------------------------------------------------------------------
# HTTP helper
# ---------------------------------------------------------------------------

def _api_get(url: str, auth_header: str, request_cfg: dict) -> dict:
    """Execute a GET request against the Smartsheet API with retries.

    Returns the parsed JSON response body.
    """
    timeout   = int(request_cfg.get("timeout_seconds", 60))
    max_tries = max(1, int(request_cfg.get("max_attempts", 4)))
    backoff   = max(1, int(request_cfg.get("backoff_seconds", 2)))
    max_back  = max(backoff, int(request_cfg.get("max_backoff_seconds", 30)))

    last_error = None
    for attempt in range(1, max_tries + 1):
        req = urllib.request.Request(
            url=url,
            method="GET",
            headers={
                "Authorization": auth_header,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise RuntimeError(
                    "Smartsheet API authentication failed (401 Unauthorized). "
                    "Check SMARTSHEET_API_TOKEN."
                )
            if exc.code == 429:
                # Rate limited — back off longer
                wait = min(max_back, backoff * (2 ** (attempt - 1)) + 10)
                print(f"  [rate-limit] 429 on attempt {attempt}; sleeping {wait}s …")
                time.sleep(wait)
                last_error = exc
                continue
            if exc.code >= 500 and attempt < max_tries:
                wait = min(max_back, backoff * (2 ** (attempt - 1)))
                print(f"  [retry] HTTP {exc.code} on attempt {attempt}; sleeping {wait}s …")
                time.sleep(wait)
                last_error = exc
                continue
            raise
        except (OSError, TimeoutError) as exc:
            if attempt < max_tries:
                wait = min(max_back, backoff * (2 ** (attempt - 1)))
                print(f"  [retry] Network error on attempt {attempt}; sleeping {wait}s …")
                time.sleep(wait)
                last_error = exc
                continue
            raise

    raise RuntimeError(f"All {max_tries} attempts failed.  Last error: {last_error}")


# ---------------------------------------------------------------------------
# Auth verification
# ---------------------------------------------------------------------------

def verify_auth(api_cfg: dict, auth_header: str) -> dict:
    """Verify the API token by calling the /token/info endpoint.

    Returns a dict with 'name' and 'email' of the authenticated user.
    Falls back gracefully if the endpoint is unavailable.
    """
    base_url = api_cfg.get("base_url", SS_API_BASE).rstrip("/")
    request_cfg = api_cfg.get("request", {})
    try:
        payload = _api_get(f"{base_url}/token/info", auth_header, request_cfg)
        return {
            "name": payload.get("name", ""),
            "email": payload.get("email", ""),
        }
    except Exception:
        # /token/info is not available on all token types — not fatal
        return {"name": "unknown", "email": "unknown"}


# ---------------------------------------------------------------------------
# Sheet fetch
# ---------------------------------------------------------------------------

def fetch_sheet_page(
    base_url: str,
    sheet_id: str,
    auth_header: str,
    request_cfg: dict,
    page: int = 1,
    page_size: int = _DEFAULT_PAGE_SIZE,
    include_parent_ids: bool = True,
) -> dict:
    """Fetch one page of rows from the sheet.

    The Smartsheet GET /sheets/{id} endpoint returns columns + rows.
    For sheets with more than page_size rows, subsequent pages are fetched
    by incrementing the page parameter.

    Returns the raw parsed JSON response dict.
    """
    params = f"pageSize={page_size}&page={page}"
    # includeAll=true skips pagination but can be very large — we paginate instead
    url = f"{base_url}/sheets/{sheet_id}?{params}"
    return _api_get(url, auth_header, request_cfg)


def fetch_all_rows(
    api_cfg: dict,
    sheet_cfg: dict,
    auth_header: str,
    sheet_id: str,
) -> tuple:
    """Fetch all rows from the sheet, handling pagination.

    Returns:
        (columns, rows) where:
          columns: list of {id, title, type} dicts (from first page)
          rows:    list of all raw row dicts across all pages
    """
    base_url = api_cfg.get("base_url", SS_API_BASE).rstrip("/")
    request_cfg = api_cfg.get("request", {})
    page_size = _DEFAULT_PAGE_SIZE

    print("  Fetching sheet page 1 …")
    first_page = fetch_sheet_page(
        base_url, sheet_id, auth_header, request_cfg, page=1, page_size=page_size
    )

    columns = first_page.get("columns", [])
    rows    = list(first_page.get("rows", []))
    total   = int(first_page.get("totalRowCount", len(rows)))
    pages_total = max(1, -(-total // page_size))  # ceiling division

    print(f"  Sheet '{first_page.get('name', sheet_id)}': "
          f"{total} rows, {len(columns)} columns, {pages_total} page(s)")

    for page in range(2, pages_total + 1):
        print(f"  Fetching sheet page {page} of {pages_total} …")
        page_data = fetch_sheet_page(
            base_url, sheet_id, auth_header, request_cfg, page=page, page_size=page_size
        )
        rows.extend(page_data.get("rows", []))

    print(f"  Fetched {len(rows)} rows total.")
    return columns, rows


# ---------------------------------------------------------------------------
# Row → flat dict
# ---------------------------------------------------------------------------

def flatten_row(row: dict, col_id_to_title: dict) -> dict:
    """Convert a Smartsheet row dict to a flat {column_title: value} dict.

    Adds the special keys _ss_row_id, _ss_parent_id, _ss_modified_at,
    _ss_created_at for pipeline use.
    """
    flat: dict = {
        "_ss_row_id":      str(row.get("id", "")),
        "_ss_parent_id":   str(row.get("parentId", "")) if row.get("parentId") else "",
        "_ss_modified_at": row.get("modifiedAt", ""),
        "_ss_created_at":  row.get("createdAt", ""),
    }
    for cell in row.get("cells", []):
        col_id    = str(cell.get("columnId", ""))
        col_title = col_id_to_title.get(col_id, f"col_{col_id}")
        # Prefer displayValue (formatted string) over raw value for text columns
        display = cell.get("displayValue")
        value   = cell.get("value")
        flat[col_title] = str(display if display is not None else (value if value is not None else ""))
    return flat


# ---------------------------------------------------------------------------
# CSV writer
# ---------------------------------------------------------------------------

def write_extract_csv(
    flat_rows: list,
    all_column_titles: list,
    output_path: str,
) -> int:
    """Write flattened rows to a CSV extract file.

    The four _ss_* metadata columns are always the first four columns,
    followed by sheet columns in their original order.

    Returns the number of data rows written.
    """
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    meta_cols = ["_ss_row_id", "_ss_parent_id", "_ss_modified_at", "_ss_created_at"]
    fieldnames = meta_cols + [c for c in all_column_titles if c not in meta_cols]

    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in flat_rows:
            writer.writerow(row)

    return len(flat_rows)


# ---------------------------------------------------------------------------
# Archive filter
# ---------------------------------------------------------------------------

def apply_archive_filter(flat_rows: list, archive_cfg: dict, archive_col_title: str) -> tuple:
    """Split rows into (live_rows, excluded_rows) based on the archive_filter config.

    live_rows    — rows to ingest (blank archive value OR flag values like "Pending")
    excluded_rows — rows with exclude_values (e.g. "Y") — dropped from the extract
    """
    exclude_vals = {v.strip() for v in archive_cfg.get("exclude_values", ["Y"])}
    live, excluded = [], []
    for row in flat_rows:
        archive_val = (row.get(archive_col_title) or "").strip()
        if archive_val in exclude_vals:
            excluded.append(row)
        else:
            live.append(row)
    return live, excluded


# ---------------------------------------------------------------------------
# Fingerprint writing
# ---------------------------------------------------------------------------

def write_fingerprint_for_extract(extract_path: str, col_map: dict) -> str:
    """Compute and write a _fingerprint.json alongside the CSV extract.

    Returns the fingerprint file path.  No-op (returns "") if sentinel
    module is unavailable.
    """
    if not _HAS_SENTINEL:
        return ""
    fp = _compute_fingerprint(extract_path, col_map)
    fp_path = extract_path.replace(".csv", "_fingerprint.json")
    write_json(fp_path, fp)
    return fp_path


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------

def run_extract(root: str, run_type: str = "full", run_label: str = "") -> dict:
    """Execute a full Smartsheet sheet pull and write a CSV extract.

    Args:
        root:      Root directory of the Smartsheet module (Reporting/Smartsheet/).
        run_type:  "full" (all rows) or "incremental" (future — treated as full today).
        run_label: Optional label appended to extract filename for identification.

    Returns a summary dict suitable for a run manifest.
    """
    cfg      = load_ss_config(root)
    api_cfg  = cfg.get("api", {})
    sheet_cfg = cfg.get("sheet", {})
    col_map  = cfg.get("column_mappings", {})
    archive_cfg = cfg.get("archive_filter", {})
    outputs_cfg = cfg.get("outputs", {})
    client   = cfg.get("client", "unknown_client")
    account  = cfg.get("account", "unknown_account")

    run_ts   = utc_now()
    stamp    = utc_stamp(run_ts)
    label    = safe_token(run_label) if run_label else ""
    filename = f"ss_ipp_{safe_token(client)}_{safe_token(account)}_{stamp}"
    if label:
        filename += f"_{label}"
    filename += ".csv"

    extracts_dir = os.path.join(root, outputs_cfg.get("extracts_dir", "Extracts"))
    output_path  = os.path.join(extracts_dir, filename)

    print(f"[ss_api_extract] {stamp}  client={client}  account={account}  run_type={run_type}")

    # 1. Auth
    auth_header = make_auth_header(api_cfg)
    sheet_id    = resolve_sheet_id(sheet_cfg)
    identity    = verify_auth(api_cfg, auth_header)
    print(f"  Authenticated as: {identity.get('name')} ({identity.get('email')})")

    # 2. Fetch
    if run_type == "incremental":
        print("  NOTE: incremental mode not yet implemented — falling back to full pull.")
    columns, rows = fetch_all_rows(api_cfg, sheet_cfg, auth_header, sheet_id)

    # 3. Build column lookup
    col_id_to_title: dict = {str(c["id"]): c["title"] for c in columns}
    all_column_titles: list = [c["title"] for c in columns]

    # 4. Flatten
    flat_rows = [flatten_row(r, col_id_to_title) for r in rows]
    raw_count = len(flat_rows)

    # 5. Archive filter
    archive_col_title = col_map.get("archive", "Archive")
    live_rows, excluded_rows = apply_archive_filter(flat_rows, archive_cfg, archive_col_title)
    print(f"  Archive filter: {len(live_rows)} live rows, {len(excluded_rows)} excluded (Archive=Y).")

    # 6. Write extract
    row_count = write_extract_csv(live_rows, all_column_titles, output_path)
    print(f"  Extract written: {output_path}  ({row_count} rows)")

    # Write structural fingerprint alongside extract
    # Note: fingerprint uses raw JSON col_map; DB overrides are not accessible at extract time
    fp_path = write_fingerprint_for_extract(output_path, col_map)
    if fp_path:
        print(f"  Fingerprint written: {fp_path}")

    # 7. Manifest
    manifest = {
        "run_ts_utc":       run_ts.isoformat(),
        "run_type":         run_type,
        "client":           client,
        "account":          account,
        "sheet_id":         sheet_id,
        "sheet_name":       sheet_cfg.get("name", ""),
        "authenticated_as": identity,
        "raw_row_count":    raw_count,
        "excluded_archive_count": len(excluded_rows),
        "live_row_count":   row_count,
        "column_count":     len(columns),
        "extract_path":     output_path,
        "status":           "success",
    }
    manifest_path = output_path.replace(".csv", "_manifest.json")
    write_json(manifest_path, manifest)
    print(f"  Manifest written: {manifest_path}")

    return manifest


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Pull a Smartsheet IPP sheet and write a CSV extract.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--root",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")),
        help="Root directory of the Smartsheet module (default: parent of scripts/).",
    )
    p.add_argument(
        "--run-type",
        choices=["full", "incremental"],
        default="full",
        help="Pull mode.  'incremental' falls back to full until implemented.",
    )
    p.add_argument(
        "--label",
        default="",
        help="Optional label appended to the extract filename.",
    )
    return p


def main():
    args = build_arg_parser().parse_args()
    root = os.path.abspath(args.root)
    try:
        manifest = run_extract(root, run_type=args.run_type, run_label=args.label)
        print(f"\n[ss_api_extract] Done.  {manifest['live_row_count']} rows written.")
    except Exception as exc:
        print(f"\n[ss_api_extract] FAILED: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
