"""meeting_minutes_fetch.py — Stage 0: pull new OneNote pages into inputs/ via Windows COM."""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf-8", buffering=1)

# Bootstrap: add Reporting/shared/scripts/ to path so we can import shared_lib
_SCRIPTS_DIR = Path(__file__).parent
_MM_ROOT = _SCRIPTS_DIR.parent          # Reporting/meeting_minutes/
_REPORTING_ROOT = _MM_ROOT.parent       # Reporting/

sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
import shared_lib  # noqa: E402

SCRIPT_NAME = "meeting_minutes_fetch"

_ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|]')


def _parse_onenote_dt(dt_str: str) -> datetime:
    """Parse OneNote dateTime attribute (ISO 8601, Z suffix) to UTC datetime."""
    s = dt_str.rstrip("Z").split(".")[0]
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def _resolve_watermark(inputs_dir: Path, watermark_path: Path) -> datetime:
    """Return UTC datetime cutoff for page filtering.

    Reads watermark_path if present; otherwise takes max mtime of existing
    .html/.htm files in inputs_dir.  Returns epoch when no files exist.
    """
    if watermark_path.exists():
        data = json.loads(watermark_path.read_text(encoding="utf-8"))
        return _parse_onenote_dt(data["watermark_date"])
    htm_files = list(inputs_dir.glob("*.html")) + list(inputs_dir.glob("*.htm"))
    if not htm_files:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    newest_mtime = max(f.stat().st_mtime for f in htm_files)
    return datetime.fromtimestamp(newest_mtime, tz=timezone.utc)


def _save_watermark(watermark_path: Path, watermark_dt: datetime, fetched_count: int) -> None:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = {
        "watermark_date": watermark_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_fetch_at": now_iso,
        "pages_fetched_last_run": fetched_count,
    }
    watermark_path.parent.mkdir(parents=True, exist_ok=True)
    watermark_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _derive_filename(page_title: str, page_dt_str: str) -> str:
    """Return filesystem-safe filename: '{M-D} {title}.html'."""
    dt = _parse_onenote_dt(page_dt_str)
    date_prefix = f"{dt.month}-{dt.day}"
    safe_title = _ILLEGAL_CHARS.sub("", page_title)
    safe_title = " ".join(safe_title.split())
    return f"{date_prefix} {safe_title}.html"


def main() -> int:
    """Fetch new OneNote pages."""
    parser = argparse.ArgumentParser(
        description="Fetch new OneNote pages into meeting_minutes/inputs/"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Path to Reporting/ root (auto-detected if omitted)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview mode (no files written)"
    )
    args = parser.parse_args()

    if args.root is None:
        args.root = shared_lib.find_root()

    print(f"[{SCRIPT_NAME}] Starting OneNote fetch (root={args.root}, dry_run={args.dry_run})")
    return 0


if __name__ == "__main__":
    exit(main())
