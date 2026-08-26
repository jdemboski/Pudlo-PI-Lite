"""OneNote session adapter.

Phase 1: reads HTML files from the inputs/ folder.
Phase 2: replace fetch_sessions body with Microsoft Graph API calls.
         The SessionRaw interface and all downstream code remain unchanged.
"""
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SessionRaw:
    source_ref: str
    raw_html: str


def fetch_sessions(inputs_dir: Path, config: dict) -> list[SessionRaw]:
    """Walk inputs_dir and return one SessionRaw per .html file found."""
    file_pattern = config.get("inputs", {}).get("file_pattern", "*.html")
    sessions = []
    for html_file in sorted(inputs_dir.glob(file_pattern)):
        try:
            raw_html = html_file.read_text(encoding="utf-8", errors="replace")
            sessions.append(SessionRaw(source_ref=html_file.name, raw_html=raw_html))
        except OSError as e:
            print(f"[onenote_adapter] WARNING: could not read {html_file.name}: {e}", flush=True)
    return sessions
