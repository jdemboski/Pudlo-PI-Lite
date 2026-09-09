import sys
import os
import json
import tempfile
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"
_REPORTING_ROOT = _SCRIPTS_DIR.parent.parent
sys.path.insert(0, str(_REPORTING_ROOT / "shared" / "scripts"))
sys.path.insert(0, str(_SCRIPTS_DIR))

from meeting_minutes_ingest import _has_new_htm_files


def _make_manifest(directory, generated_at):
    p = Path(directory) / "manifest.json"
    p.write_text(json.dumps({"generated_at": generated_at}), encoding="utf-8")
    return str(p)


def test_no_htm_files_returns_false():
    with tempfile.TemporaryDirectory() as tmp:
        manifest = _make_manifest(tmp, "2026-09-08T20:00:00Z")
        inputs = Path(tmp) / "inputs"
        inputs.mkdir()
        assert _has_new_htm_files(str(inputs), manifest) is False


def test_htm_newer_than_manifest_returns_true():
    with tempfile.TemporaryDirectory() as tmp:
        inputs = Path(tmp) / "inputs"
        inputs.mkdir()
        (inputs / "meeting.htm").write_text("<html/>", encoding="utf-8")
        manifest = _make_manifest(tmp, "2020-01-01T00:00:00Z")
        assert _has_new_htm_files(str(inputs), manifest) is True


def test_htm_older_than_manifest_returns_false():
    with tempfile.TemporaryDirectory() as tmp:
        inputs = Path(tmp) / "inputs"
        inputs.mkdir()
        htm = inputs / "old_meeting.htm"
        htm.write_text("<html/>", encoding="utf-8")
        os.utime(str(htm), (1_000_000.0, 1_000_000.0))
        manifest = _make_manifest(tmp, "2026-09-09T00:00:00Z")
        assert _has_new_htm_files(str(inputs), manifest) is False


def test_no_manifest_returns_true():
    with tempfile.TemporaryDirectory() as tmp:
        inputs = Path(tmp) / "inputs"
        inputs.mkdir()
        (inputs / "meeting.htm").write_text("<html/>", encoding="utf-8")
        assert _has_new_htm_files(str(inputs), str(Path(tmp) / "nonexistent.json")) is True


def test_bad_manifest_returns_true():
    with tempfile.TemporaryDirectory() as tmp:
        inputs = Path(tmp) / "inputs"
        inputs.mkdir()
        (inputs / "meeting.htm").write_text("<html/>", encoding="utf-8")
        manifest = Path(tmp) / "manifest.json"
        manifest.write_text("not valid json{{{", encoding="utf-8")
        assert _has_new_htm_files(str(inputs), str(manifest)) is True
